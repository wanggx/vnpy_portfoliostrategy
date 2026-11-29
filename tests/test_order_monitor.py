"""卖出超时用行情时刻相减，不数 bar，也不用墙钟。"""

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


def test_cancels_when_market_time_reaches_timeout() -> None:
    strategy = _Strategy()
    monitor = OrderMonitor(strategy, timeout=300, alert=False)
    start = datetime(2026, 6, 8, 10, 0)
    monitor.track(["1"], "603360.SSE", mark="减半", moment=start)

    monitor.check(start + timedelta(minutes=4))
    assert strategy.cancelled == []

    monitor.check(start + timedelta(minutes=5))
    assert strategy.cancelled == ["1"]


def test_time_gap_uses_clock_difference() -> None:
    strategy = _Strategy()
    monitor = OrderMonitor(strategy, timeout=300, alert=False)
    start = datetime(2026, 6, 8, 11, 29)
    monitor.track(["1"], "603360.SSE", moment=start)
    monitor.check(datetime(2026, 6, 8, 13, 0))
    assert strategy.cancelled == ["1"]


def test_without_market_clock_does_not_use_wall_time() -> None:
    strategy = _Strategy()
    monitor = OrderMonitor(strategy, timeout=300, alert=False)
    monitor.track(["1"], "603360.SSE")
    assert monitor.check() == []
    assert strategy.cancelled == []
