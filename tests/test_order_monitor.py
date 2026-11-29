"""卖出超时按行情 bar 根数撤单，不使用墙钟。"""

from datetime import datetime, timedelta

from vnpy_portfoliostrategy.order_monitor import OrderMonitor


class _Strategy:
    trading = True

    def __init__(self) -> None:
        self.cancelled: list[str] = []

    def cancel_order(self, vt_orderid: str) -> None:
        self.cancelled.append(vt_orderid)

    def get_order(self, vt_orderid: str):
        return None

    def write_log(self, msg: str) -> None:
        return None

    def send_wecom(self, msg: str) -> None:
        return None


def _step(monitor: OrderMonitor, start: datetime, bars: int) -> None:
    for i in range(1, bars + 1):
        monitor.check(start + timedelta(minutes=i))


def test_five_bars_cancel_on_the_fifth() -> None:
    strategy = _Strategy()
    monitor = OrderMonitor(strategy, timeout=300, alert=False)
    start = datetime(2026, 6, 8, 10, 0)
    monitor.track(["1"], "603360.SSE", mark="减半", moment=start)

    _step(monitor, start, 4)
    assert strategy.cancelled == []

    monitor.check(start + timedelta(minutes=5))
    assert strategy.cancelled == ["1"]


def test_lunch_gap_counts_as_one_bar() -> None:
    strategy = _Strategy()
    monitor = OrderMonitor(strategy, timeout=300, alert=False)
    start = datetime(2026, 6, 8, 11, 29)
    monitor.track(["1"], "603360.SSE", moment=start)
    monitor.check(datetime(2026, 6, 8, 13, 0))
    assert strategy.cancelled == []


def test_without_market_clock_does_not_use_wall_time() -> None:
    strategy = _Strategy()
    monitor = OrderMonitor(strategy, timeout=300, alert=False)
    monitor.track(["1"], "603360.SSE")
    assert monitor.check() == []
    assert strategy.cancelled == []
