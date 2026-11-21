"""回测 T+1 交易日切换：今仓滚成昨仓。"""

from __future__ import annotations

from datetime import date, datetime
from types import SimpleNamespace

from vnpy.trader.constant import Interval

from vnpy_portfoliostrategy.backtesting import BacktestingEngine


def _engine_with_t1_strategy(*, t1: bool = True) -> BacktestingEngine:
    engine = BacktestingEngine()
    engine.set_parameters(
        vt_symbols=["600000.SSE"],
        interval=Interval.MINUTE,
        start=datetime(2024, 1, 2),
        end=datetime(2024, 1, 5),
        rates={"600000.SSE": 0.0},
        slippages={"600000.SSE": 0.0},
        sizes={"600000.SSE": 1},
        priceticks={"600000.SSE": 0.01},
        capital=1_000_000,
    )
    # 不跑完整策略：只挂一个带 T+1 字段的轻量对象
    strategy = SimpleNamespace(
        t1=t1,
        pos_data={"600000.SSE": 500},
        yd_pos_data={"600000.SSE": 0},
        td_pos_data={"600000.SSE": 500},
        sell_frozen_data={"600000.SSE": 100},
    )
    engine.strategy = strategy  # type: ignore[assignment]
    return engine


def test_rollover_skips_first_day() -> None:
    engine = _engine_with_t1_strategy()
    day = date(2024, 1, 2)
    engine._rollover_t1_positions(day)
    assert engine._t1_trading_date == day
    assert engine.strategy.yd_pos_data["600000.SSE"] == 0
    assert engine.strategy.td_pos_data["600000.SSE"] == 500


def test_rollover_promotes_td_to_yd_on_new_day() -> None:
    engine = _engine_with_t1_strategy()
    engine._rollover_t1_positions(date(2024, 1, 2))
    engine._rollover_t1_positions(date(2024, 1, 3))

    assert engine.strategy.yd_pos_data["600000.SSE"] == 500
    assert engine.strategy.td_pos_data["600000.SSE"] == 0
    assert engine.strategy.sell_frozen_data == {}
    assert engine._t1_trading_date == date(2024, 1, 3)


def test_rollover_noop_when_t1_disabled() -> None:
    engine = _engine_with_t1_strategy(t1=False)
    engine._rollover_t1_positions(date(2024, 1, 2))
    engine._rollover_t1_positions(date(2024, 1, 3))
    assert engine.strategy.yd_pos_data["600000.SSE"] == 0
    assert engine.strategy.td_pos_data["600000.SSE"] == 500
    assert engine._t1_trading_date is None


def test_clear_data_resets_t1_date() -> None:
    engine = _engine_with_t1_strategy()
    engine._rollover_t1_positions(date(2024, 1, 2))
    engine.clear_data()
    assert engine._t1_trading_date is None
