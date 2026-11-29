"""回测引擎现金账：初始资金限制买入，与策略参数无关。"""

from __future__ import annotations

from datetime import date, datetime

import pytest
from vnpy.trader.constant import Direction, Exchange, Interval, Offset
from vnpy.trader.object import BarData, TickData

from vnpy_portfoliostrategy.backtesting import BacktestingEngine
from vnpy_portfoliostrategy.signals.base import SignalResult, SignalType
from vnpy_portfoliostrategy.strategies.halt_downturn_surge.buy_signals import (
    CashGateSubSignal as HaltCashGate,
)
from vnpy_portfoliostrategy.strategies.near_ma_surge.buy_signals import (
    CashGateSubSignal as NearMaCashGate,
)
from vnpy_portfoliostrategy.template import StrategyTemplate


class _Stub:
    strategy_name = "stub"

    def update_order(self, order) -> None:
        return None

    def update_trade(self, trade) -> None:
        return None


def _engine(capital: float, rate: float = 0.0, slippage: float = 0.0) -> BacktestingEngine:
    engine = BacktestingEngine()
    engine.output = lambda msg: None
    engine.set_parameters(
        vt_symbols=["600000.SSE"],
        interval=Interval.MINUTE,
        start=datetime(2024, 1, 2),
        end=datetime(2024, 1, 5),
        rates={"600000.SSE": rate},
        slippages={"600000.SSE": slippage},
        sizes={"600000.SSE": 1},
        priceticks={"600000.SSE": 0.01},
        capital=capital,
    )
    engine.strategy = _Stub()  # type: ignore[assignment]
    engine.datetime = datetime(2024, 1, 2, 9, 31)
    return engine


def _bar(price: float) -> BarData:
    return BarData(
        symbol="600000",
        exchange=Exchange.SSE,
        datetime=datetime(2024, 1, 2, 9, 31),
        open_price=price,
        high_price=price,
        low_price=price,
        close_price=price,
        gateway_name="BACKTESTING",
    )


def _buy(engine: BacktestingEngine, price: float, volume: float) -> list[str]:
    return engine.send_order(
        engine.strategy, "600000.SSE", Direction.LONG, Offset.OPEN, price, volume, False, False
    )


def test_buy_within_capital_freezes_cash() -> None:
    engine = _engine(10_000)
    ids = _buy(engine, 10, 500)
    assert ids
    assert engine.cash == 5_000
    assert engine._frozen_cash[ids[0]] == 5_000


def test_buy_over_capital_is_rejected() -> None:
    engine = _engine(10_000)
    ids = _buy(engine, 10, 1_100)
    assert ids == []
    assert engine.cash == 10_000
    assert engine.active_limit_orders == {}
    assert engine.limit_order_count == 0


def test_second_buy_sees_remaining_cash() -> None:
    engine = _engine(10_000)
    assert _buy(engine, 10, 600)
    assert _buy(engine, 10, 500) == []
    assert engine.cash == 4_000


def test_cancel_returns_frozen_cash() -> None:
    engine = _engine(10_000)
    ids = _buy(engine, 10, 400)
    engine.cancel_order(engine.strategy, ids[0])
    assert engine.cash == 10_000
    assert engine._frozen_cash == {}


def test_fill_settles_at_trade_price_including_fee() -> None:
    engine = _engine(10_000, rate=0.0003)
    ids = _buy(engine, 10, 500)
    # 限价 10。这一分钟开盘 9.5、最低 9.5，仍按限价成交，不拿更低的开盘价。
    engine.bars["600000.SSE"] = _bar(9.5)
    engine.bars["600000.SSE"].high_price = 10
    engine.bars["600000.SSE"].low_price = 9.5
    engine.cross_limit_order()
    assert ids[0] not in engine.active_limit_orders
    assert engine._frozen_cash == {}
    assert engine.cash == pytest.approx(10_000 - 10 * 500 * 1.0003)
    assert engine.trades[next(iter(engine.trades))].price == 10


def test_sell_close_returns_cash() -> None:
    engine = _engine(10_000, rate=0.0003)
    _buy(engine, 10, 500)
    engine.bars["600000.SSE"] = _bar(10)
    engine.cross_limit_order()
    cash_after_buy = engine.cash

    engine.send_order(
        engine.strategy, "600000.SSE", Direction.SHORT, Offset.CLOSE, 11, 500, False, False
    )
    engine.bars["600000.SSE"] = _bar(11)
    engine.cross_limit_order()
    assert engine.cash == pytest.approx(cash_after_buy + 11 * 500 * (1 - 0.0003))


def test_short_open_does_not_create_cash() -> None:
    engine = _engine(10_000)
    ids = engine.send_order(
        engine.strategy, "600000.SSE", Direction.SHORT, Offset.OPEN, 10, 500, False, False
    )
    assert ids
    assert engine.cash == 10_000
    engine.bars["600000.SSE"] = _bar(10)
    engine.cross_limit_order()
    assert engine.cash == 10_000


class _MiniStrategy(StrategyTemplate):
    def on_init(self) -> None:
        return None

    def on_bars(self, bars) -> None:
        return None


def test_any_strategy_ignores_own_cash_limit_in_backtest() -> None:
    engine = _engine(1_000_000)
    strategy = _MiniStrategy(engine, "other", ["600000.SSE"], {})
    assert strategy.uses_own_cash_limit() is False


def test_strategy_cash_gate_lets_buy_through_in_backtest() -> None:
    class _Strat:
        max_cash = 100.0

        def uses_own_cash_limit(self) -> bool:
            return False

    class _Ctx:
        strategy = _Strat()

    class _Wrap:
        context = _Ctx()

    tick = TickData(
        gateway_name="BACKTESTING",
        symbol="600000",
        exchange=Exchange.SSE,
        datetime=datetime(2024, 1, 2, 9, 31),
        last_price=10,
    )
    prev = SignalResult(type=SignalType.BUY, volume=500, price=10)
    for gate_cls in (NearMaCashGate, HaltCashGate):
        gate = gate_cls("600000.SSE", _Wrap())
        result = gate.on_tick(tick, prev)
        assert result.type == SignalType.BUY
        assert result.volume == 500


def test_clear_data_restores_capital() -> None:
    engine = _engine(10_000)
    _buy(engine, 10, 100)
    engine._sell_frozen_by_orderid["x"] = ("600000.SSE", 100)
    engine._sell_reject_logged.add("600000.SSE|2024-01-02")
    engine.clear_data()
    assert engine.cash == 10_000
    assert engine._frozen_cash == {}
    assert engine._sell_frozen_by_orderid == {}
    assert engine._sell_reject_logged == set()


def _held(engine: BacktestingEngine, volume: int = 500, t1: bool = True) -> _MiniStrategy:
    strategy = _MiniStrategy(engine, "held", ["600000.SSE"], {"t1": t1})
    strategy.pos_data["600000.SSE"] = volume
    if t1:
        strategy.yd_pos_data["600000.SSE"] = volume
    engine.strategy = strategy
    return strategy


def _sell(engine: BacktestingEngine, price: float, volume: float = 500) -> list[str]:
    return engine.send_order(
        engine.strategy,
        "600000.SSE",
        Direction.SHORT,
        Offset.CLOSE,
        price,
        volume,
        False,
        False,
    )


def test_unfilled_sell_freezes_sellable() -> None:
    engine = _engine(100_000)
    strategy = _held(engine)
    ids = _sell(engine, 20.74)
    assert ids
    assert strategy.get_sellable("600000.SSE") == 0
    assert strategy.get_pos("600000.SSE") == 500
    orders_before = engine.limit_order_count
    assert _sell(engine, 20.67) == []
    assert engine.limit_order_count == orders_before
    assert list(engine.active_limit_orders) == ids


def test_missed_sell_limit_does_not_fill_twice() -> None:
    """7 月 13 日那种情况：限价没打到就再发一笔，两笔不能一起成交。"""
    engine = _engine(100_000)
    strategy = _held(engine)
    ids = _sell(engine, 20.74)

    missed = _bar(20.68)
    missed.open_price = 20.71
    missed.high_price = 20.71
    missed.low_price = 20.47
    engine.bars["600000.SSE"] = missed
    engine.cross_limit_order()
    assert ids[0] in engine.active_limit_orders
    assert _sell(engine, 20.67) == []

    hit = _bar(20.73)
    hit.open_price = 20.75
    hit.high_price = 20.78
    hit.low_price = 20.65
    engine.bars["600000.SSE"] = hit
    engine.cross_limit_order()
    assert engine.active_limit_orders == {}
    assert strategy.get_pos("600000.SSE") == 0
    assert strategy.sell_frozen_data["600000.SSE"] == 0
    assert len(engine.trades) == 1
    assert _sell(engine, 20.0) == []


def test_cancel_releases_sell_freeze() -> None:
    engine = _engine(100_000)
    strategy = _held(engine)
    ids = _sell(engine, 20.74)
    engine.cancel_order(strategy, ids[0])
    assert strategy.get_sellable("600000.SSE") == 500
    assert strategy.sell_frozen_data["600000.SSE"] == 0
    assert _sell(engine, 20.74)


def test_sell_without_position_is_rejected() -> None:
    engine = _engine(100_000)
    _held(engine, volume=0)
    assert _sell(engine, 10) == []
    assert engine.limit_order_count == 0
    assert engine.active_limit_orders == {}


def test_t1_today_buy_cannot_be_sold() -> None:
    engine = _engine(100_000)
    strategy = _MiniStrategy(engine, "held", ["600000.SSE"], {"t1": True})
    strategy.pos_data["600000.SSE"] = 500
    strategy.td_pos_data["600000.SSE"] = 500
    engine.strategy = strategy
    assert strategy.get_sellable("600000.SSE") == 0
    assert _sell(engine, 10) == []


def test_day_rollover_keeps_working_sell_frozen() -> None:
    """隔夜未成交的卖单继续占可卖量，日切后不能把同一批股票再卖一次。"""
    engine = _engine(100_000)
    strategy = _held(engine)
    ids = _sell(engine, 20.74, 300)
    engine._rollover_t1_positions(date(2024, 1, 2))
    engine._rollover_t1_positions(date(2024, 1, 3))
    assert strategy.sell_frozen_data["600000.SSE"] == 300
    assert strategy.get_sellable("600000.SSE") == 200
    assert ids[0] in engine.active_limit_orders
    assert _sell(engine, 20.67, 300) == []

    hit = _bar(21)
    hit.open_price = 21
    hit.high_price = 21
    hit.low_price = 20
    engine.bars["600000.SSE"] = hit
    engine.cross_limit_order()
    assert strategy.get_pos("600000.SSE") == 200
    assert len(engine.trades) == 1


def test_resting_sell_is_cancelled_when_position_is_gone() -> None:
    engine = _engine(100_000)
    strategy = _held(engine)
    ids = _sell(engine, 10, 500)
    strategy.pos_data["600000.SSE"] = 0
    strategy.yd_pos_data["600000.SSE"] = 0
    hit = _bar(11)
    hit.open_price = 11
    hit.high_price = 11
    hit.low_price = 10
    engine.bars["600000.SSE"] = hit
    engine.cross_limit_order()
    assert engine.trades == {}
    assert ids[0] not in engine.active_limit_orders
    assert strategy.get_pos("600000.SSE") == 0
    assert strategy.sell_frozen_data["600000.SSE"] == 0
