"""开/收盘时刻钩子：默认 09:15 / 15:15，change_open/close 按秒偏移，同 offset 覆盖。"""

from __future__ import annotations

from datetime import date, datetime, time
from types import SimpleNamespace

from vnpy_portfoliostrategy.template import (
    TRADING_CLOSE_TIME,
    TRADING_OPEN_TIME,
    StrategyTemplate,
)


class _HookStrategy(StrategyTemplate):
    """仅用于单测的最小策略。"""

    def on_init(self) -> None:
        return

    def on_bars(self, bars: dict) -> None:
        return


def _strategy() -> _HookStrategy:
    engine = SimpleNamespace(datetime=None)
    return _HookStrategy(engine, "test", ["600000.SSE"], {})


def test_default_anchors_are_0915_and_1515() -> None:
    assert TRADING_OPEN_TIME == time(9, 15)
    assert TRADING_CLOSE_TIME == time(15, 15)


def test_default_hooks_fire_once_per_day() -> None:
    s = _strategy()
    opens: list[datetime] = []
    closes: list[datetime] = []
    s.on_trading_open = lambda: opens.append(s._session_now())  # type: ignore[method-assign]
    s.on_trading_close = lambda: closes.append(s._session_now())  # type: ignore[method-assign]
    # 重新绑到默认 offset=0（构造时已指向原方法）
    s.change_open(0, s.on_trading_open)
    s.change_close(0, s.on_trading_close)

    s.strategy_engine.datetime = datetime(2024, 1, 2, 9, 14, 59)
    s.on_time()
    assert opens == [] and closes == []

    s.strategy_engine.datetime = datetime(2024, 1, 2, 9, 15, 0)
    s.on_time()
    s.on_time()
    assert len(opens) == 1
    assert closes == []

    s.strategy_engine.datetime = datetime(2024, 1, 2, 15, 15, 0)
    s.on_time()
    s.on_time()
    assert len(opens) == 1
    assert len(closes) == 1


def test_change_open_offset_and_overwrite() -> None:
    s = _strategy()
    log: list[str] = []
    s.change_open(-600, lambda: log.append("pre"))
    s.change_open(0, lambda: log.append("open-a"))
    s.change_open(0, lambda: log.append("open-b"))  # 覆盖

    s.strategy_engine.datetime = datetime(2024, 1, 2, 9, 5, 0)
    s.on_time()
    assert log == ["pre"]

    s.strategy_engine.datetime = datetime(2024, 1, 2, 9, 15, 0)
    s.on_time()
    assert log == ["pre", "open-b"]


def test_iter_session_hook_datetimes_sorted() -> None:
    s = _strategy()
    s.change_open(-600, lambda: None)
    s.change_close(-300, lambda: None)
    times = s.iter_session_hook_datetimes(date(2024, 1, 2))
    assert times == [
        datetime(2024, 1, 2, 9, 5),
        datetime(2024, 1, 2, 9, 15),
        datetime(2024, 1, 2, 15, 10),
        datetime(2024, 1, 2, 15, 15),
    ]


def test_backtest_pre_and_post_bar_session_hooks() -> None:
    from zoneinfo import ZoneInfo

    from vnpy.trader.constant import Interval
    from vnpy.trader.database import DB_TZ
    from vnpy_portfoliostrategy.backtesting import BacktestingEngine

    engine = BacktestingEngine()
    engine.set_parameters(
        vt_symbols=["600000.SSE"],
        interval=Interval.MINUTE,
        start=datetime(2024, 1, 2),
        end=datetime(2024, 1, 2),
        rates={"600000.SSE": 0.0},
        slippages={"600000.SSE": 0.0},
        sizes={"600000.SSE": 1.0},
        priceticks={"600000.SSE": 0.01},
        capital=1_000_000,
    )
    strategy = _HookStrategy(engine, "bt", ["600000.SSE"], {})
    fired: list[tuple[str, datetime]] = []
    strategy.change_open(0, lambda: fired.append(("open", engine.datetime)))
    strategy.change_close(0, lambda: fired.append(("close", engine.datetime)))
    strategy.inited = True
    engine.strategy = strategy

    day = date(2024, 1, 2)
    # 与 DuckDB 行情一致：bar 时点带 DB_TZ，钩子原为 naive，应对齐后可比较
    tz = DB_TZ if isinstance(DB_TZ, ZoneInfo) else ZoneInfo("Asia/Shanghai")
    day_dts = [
        datetime(2024, 1, 2, 9, 31, tzinfo=tz),
        datetime(2024, 1, 2, 15, 0, tzinfo=tz),
    ]
    engine._fire_pre_bar_session_hooks(day, day_dts)
    engine._fire_post_bar_session_hooks(day, day_dts)
    assert [kind for kind, _ in fired] == ["open", "close"]
    assert fired[0][1] == datetime(2024, 1, 2, 9, 15, tzinfo=tz)
    assert fired[1][1] == datetime(2024, 1, 2, 15, 15, tzinfo=tz)
