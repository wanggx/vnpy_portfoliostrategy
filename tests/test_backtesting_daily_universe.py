"""按日换池回测：日切保留 last bar、空池种子回退、退订挂单保护、盯市仓位链。"""

from __future__ import annotations

from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

from vnpy.trader.constant import Direction, Exchange, Interval, Offset, Status
from vnpy.trader.object import BarData, OrderData

from vnpy_portfoliostrategy.backtesting import (
    BacktestingEngine,
    PortfolioDailyResult,
)


def _bar(vt_symbol: str, dt: datetime, close: float) -> BarData:
    symbol, exchange = vt_symbol.split(".")
    return BarData(
        symbol=symbol,
        exchange=Exchange(exchange),
        datetime=dt,
        interval=Interval.MINUTE,
        open_price=close,
        high_price=close,
        low_price=close,
        close_price=close,
        gateway_name="TEST",
    )


def _engine(*, seeds: list[str] | None = None) -> BacktestingEngine:
    seeds = seeds or ["600000.SSE"]
    engine = BacktestingEngine()
    engine.set_parameters(
        vt_symbols=seeds,
        interval=Interval.MINUTE,
        start=datetime(2024, 1, 2),
        end=datetime(2024, 1, 5),
        rates={s: 0.0 for s in seeds},
        slippages={s: 0.0 for s in seeds},
        sizes={s: 1.0 for s in seeds},
        priceticks={s: 0.01 for s in seeds},
        capital=1_000_000,
    )
    engine.strategy = SimpleNamespace(  # type: ignore[assignment]
        vt_symbols=list(seeds),
        pos_data={},
        yd_pos_data={},
        td_pos_data={},
        sell_frozen_data={},
        t1=False,
    )
    return engine


def test_set_parameters_copies_seed_list() -> None:
    shared = ["600000.SSE"]
    engine = _engine(seeds=shared)
    engine._register_symbol("000001.SZSE")
    assert shared == ["600000.SSE"]
    assert engine._seed_symbols == ["600000.SSE"]
    assert "000001.SZSE" in engine.vt_symbols


def test_register_symbol_uses_backtest_rate() -> None:
    engine = BacktestingEngine()
    engine.set_parameters(
        vt_symbols=["600000.SSE"],
        interval=Interval.MINUTE,
        start=datetime(2024, 1, 2),
        end=datetime(2024, 1, 5),
        rates={"600000.SSE": 0.0002},
        slippages={"600000.SSE": 0.01},
        sizes={"600000.SSE": 1.0},
        priceticks={"600000.SSE": 0.01},
        capital=30_000,
    )
    engine._register_symbol("000001.SZSE")
    assert engine.rates["000001.SZSE"] == 0.0002
    assert engine.slippages["000001.SZSE"] == 0.01
    assert engine.sizes["000001.SZSE"] == 1.0
    assert engine.priceticks["000001.SZSE"] == 0.01


def test_prepare_day_empty_pool_uses_seed_not_grown_list(monkeypatch) -> None:
    engine = _engine(seeds=["600000.SSE"])
    engine._register_symbol("000001.SZSE")
    engine._register_symbol("000002.SZSE")
    assert len(engine.vt_symbols) == 3

    loaded: list[str] = []

    def fake_load(vt_symbol: str, day: date) -> int:
        loaded.append(vt_symbol)
        return 0

    monkeypatch.setattr(engine, "_active_symbols", lambda: set())
    monkeypatch.setattr(engine, "_load_symbol_day", fake_load)
    engine.output = lambda msg: None

    engine._prepare_day(date(2024, 1, 3))
    assert loaded == ["600000.SSE"]


def test_prepare_day_loads_active_symbols(monkeypatch) -> None:
    engine = _engine(seeds=["600000.SSE"])
    loaded: list[str] = []

    def fake_load(vt_symbol: str, day: date) -> int:
        loaded.append(vt_symbol)
        return 0

    monkeypatch.setattr(
        engine, "_active_symbols", lambda: {"000001.SZSE", "000002.SZSE"}
    )
    monkeypatch.setattr(engine, "_load_symbol_day", fake_load)
    engine.output = lambda msg: None

    engine._prepare_day(date(2024, 1, 3))
    assert loaded == ["000001.SZSE", "000002.SZSE"]


def test_release_day_keeps_bars_for_holdings() -> None:
    engine = _engine()
    held = "600000.SSE"
    other = "000001.SZSE"
    engine.strategy.pos_data[held] = 100
    engine._register_symbol(other)

    day = date(2024, 1, 3)
    dt = datetime(2024, 1, 3, 10, 0)
    engine.bars[held] = _bar(held, dt, 10.0)
    engine.bars[other] = _bar(other, dt, 20.0)
    engine.history_data[(dt, held)] = engine.bars[held]
    engine.history_data[(dt, other)] = engine.bars[other]

    engine._release_day(day)

    assert held in engine.bars
    assert other not in engine.bars
    assert engine.history_data == {}


def test_release_day_keeps_bars_for_active_orders() -> None:
    engine = _engine()
    sym = "600000.SSE"
    dt = datetime(2024, 1, 3, 10, 0)
    engine.bars[sym] = _bar(sym, dt, 10.0)
    order = OrderData(
        symbol="600000",
        exchange=Exchange.SSE,
        orderid="1",
        direction=Direction.SHORT,
        offset=Offset.CLOSE,
        price=9.5,
        volume=100,
        status=Status.NOTTRADED,
        gateway_name="BACKTESTING",
    )
    engine.active_limit_orders[order.vt_orderid] = order

    engine._release_day(date(2024, 1, 3))
    assert sym in engine.bars


def test_unsubscribe_skips_symbol_with_active_order() -> None:
    engine = _engine(seeds=["600000.SSE", "000001.SZSE"])
    strategy = SimpleNamespace(vt_symbols=["600000.SSE", "000001.SZSE"])
    order = OrderData(
        symbol="600000",
        exchange=Exchange.SSE,
        orderid="1",
        direction=Direction.SHORT,
        offset=Offset.CLOSE,
        price=9.5,
        volume=100,
        status=Status.NOTTRADED,
        gateway_name="BACKTESTING",
    )
    engine.active_limit_orders[order.vt_orderid] = order
    engine.output = lambda msg: None

    engine.unsubscribe_symbols(strategy, ["600000.SSE", "000001.SZSE"])  # type: ignore[arg-type]
    assert "600000.SSE" in strategy.vt_symbols
    assert "000001.SZSE" not in strategy.vt_symbols


def test_cross_limit_order_skips_missing_bar() -> None:
    engine = _engine()
    order = OrderData(
        symbol="600000",
        exchange=Exchange.SSE,
        orderid="1",
        direction=Direction.LONG,
        offset=Offset.OPEN,
        price=10.0,
        volume=100,
        status=Status.SUBMITTING,
        gateway_name="BACKTESTING",
    )
    engine.active_limit_orders[order.vt_orderid] = order
    engine.strategy = MagicMock()
    # bars 为空也不应抛 KeyError
    engine.cross_limit_order()
    assert order.vt_orderid in engine.active_limit_orders


def test_calculate_result_carries_held_position_without_close() -> None:
    """D1 有收盘价建仓；D2 无行情时用昨收延续仓位，避免 end_poses 丢仓。"""
    engine = _engine()
    sym = "600000.SSE"
    d1 = date(2024, 1, 2)
    d2 = date(2024, 1, 3)

    engine.daily_results[d1] = PortfolioDailyResult(d1, {sym: 10.0})
    engine.daily_results[d2] = PortfolioDailyResult(d2, {})  # 当日无任何收盘价

    from vnpy.trader.object import TradeData

    trade = TradeData(
        symbol="600000",
        exchange=Exchange.SSE,
        orderid="1",
        tradeid="1",
        direction=Direction.LONG,
        offset=Offset.OPEN,
        price=10.0,
        volume=100,
        datetime=datetime(2024, 1, 2, 10, 0),
        gateway_name="BACKTESTING",
    )
    engine.trades[trade.vt_tradeid] = trade

    df = engine.calculate_result()
    assert df is not None
    assert engine.daily_results[d2].end_poses.get(sym) == 100
    assert engine.daily_results[d2].close_prices.get(sym) == 10.0
