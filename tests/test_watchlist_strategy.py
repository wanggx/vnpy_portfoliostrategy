"""监控名单策略：按差额买入、2 分钟内不重复发、成交累计到达目标后停止。"""

from datetime import datetime, timedelta

from vnpy.trader.constant import Direction, Exchange, Offset, Status
from vnpy.trader.object import OrderData, TickData, TradeData

from vnpy_portfoliostrategy.signals.base import SignalResult, SignalType
from vnpy_portfoliostrategy.strategies.watchlist_surge.strategy import WatchlistSurgeStrategy


class _AlwaysBuy:
    def on_tick(self, tick: TickData) -> SignalResult:
        return SignalResult(type=SignalType.BUY, reason="测试拉升")


class _Engine:
    def __init__(self, orders: list[str] | None = None) -> None:
        self.sent: list[tuple] = []
        self.cancelled: list[str] = []
        self.messages: list[str] = []
        self._orders = orders
        self.main_engine = self
        self.datetime = datetime(2026, 6, 8, 10, 0)

    def get_engine(self, name: str):
        return None

    def get_contract(self, vt_symbol: str):
        return None

    def send_order(self, strategy, vt_symbol, direction, offset, price, volume, lock, net, mark=""):
        self.sent.append((vt_symbol, price, volume, mark))
        if self._orders is not None and not self._orders:
            return []
        orderid = f"TEST.{len(self.sent)}"
        return [orderid]

    def cancel_order(self, strategy, vt_orderid: str) -> None:
        self.cancelled.append(vt_orderid)

    def write_log(self, msg: str, strategy=None) -> None:
        self.messages.append(msg)

    def send_wecom(self, msg: str, strategy=None) -> None:
        self.messages.append(msg)

    def put_strategy_event(self, strategy) -> None:
        return None

    def sync_strategy_data(self, strategy) -> None:
        return None

    def subscribe_symbols(self, strategy, vt_symbols) -> None:
        return None

    def unsubscribe_symbols(self, strategy, vt_symbols) -> None:
        return None


def _strategy(engine: _Engine | None = None) -> WatchlistSurgeStrategy:
    engine = engine or _Engine()
    strategy = WatchlistSurgeStrategy(engine, "watch", [], {})
    strategy.trading = True
    strategy.inited = True
    strategy.buy_signal = _AlwaysBuy()
    strategy.target_names = {"600519.SSE": "贵州茅台"}
    strategy.target_volumes = {"600519.SSE": 300}
    strategy.target_order_types = {"600519.SSE": "限价"}
    strategy.price_add = 0.05
    return strategy


def _tick(moment: datetime, last: float = 10.0) -> TickData:
    return TickData(
        gateway_name="TEST",
        symbol="600519",
        exchange=Exchange.SSE,
        datetime=moment,
        last_price=last,
        pre_close=9.0,
    )


def test_limit_buy_uses_price_add_and_blocks_for_two_minutes() -> None:
    engine = _Engine()
    strategy = _strategy(engine)
    start = datetime(2026, 6, 8, 10, 0)
    strategy.on_tick(_tick(start))
    assert engine.sent == [("600519.SSE", 10.05, 300, "测试拉升")]

    strategy.on_tick(_tick(start + timedelta(seconds=90)))
    assert len(engine.sent) == 1

    strategy.on_tick(_tick(start + timedelta(seconds=120)))
    assert engine.cancelled == ["TEST.1"]
    assert len(engine.sent) == 1

    strategy.update_order(OrderData(
        gateway_name="TEST",
        symbol="600519",
        exchange=Exchange.SSE,
        orderid="1",
        status=Status.CANCELLED,
        direction=Direction.LONG,
        offset=Offset.OPEN,
        price=10.05,
        volume=300,
    ))
    strategy.on_tick(_tick(start + timedelta(seconds=121)))
    assert len(engine.sent) == 2
    assert engine.sent[1][1:] == (10.05, 300, "测试拉升")


def test_market_order_uses_last_price_and_stops_at_target() -> None:
    strategy = _strategy()
    strategy.target_order_types["600519.SSE"] = "市价"
    strategy.target_volumes["600519.SSE"] = 250
    start = datetime(2026, 6, 8, 10, 0)
    strategy.on_tick(_tick(start, 12))
    assert strategy.strategy_engine.sent[0][1:3] == (12.0, 200)

    strategy.update_trade(TradeData(
        gateway_name="TEST",
        symbol="600519",
        exchange=Exchange.SSE,
        orderid="1",
        tradeid="1",
        direction=Direction.LONG,
        offset=Offset.OPEN,
        price=12,
        volume=200,
        datetime=start,
    ))
    assert strategy.bought_positions["600519.SSE"]["volume"] == 200

    strategy.buy_monitor.untrack("TEST.1")
    strategy._block_until.clear()
    strategy.on_tick(_tick(start + timedelta(minutes=3), 12))
    assert len(strategy.strategy_engine.sent) == 1


def test_failed_send_is_reported_and_not_repeated_inside_the_lock() -> None:
    engine = _Engine(orders=[])
    strategy = _strategy(engine)
    start = datetime(2026, 6, 8, 10, 0)
    strategy.on_tick(_tick(start))
    assert engine.sent == [("600519.SSE", 10.05, 300, "测试拉升")]
    assert any("买入失败" in message for message in engine.messages)

    strategy.on_tick(_tick(start + timedelta(seconds=30)))
    assert len(engine.sent) == 1


def test_window_surge_needs_three_minutes() -> None:
    from vnpy_portfoliostrategy.strategies.watchlist_surge.buy_signals import WatchlistBuySignal

    strategy = _strategy()
    signal = WatchlistBuySignal(strategy)
    start = datetime(2026, 6, 8, 10, 0)
    assert signal._window_gain("600519.SSE", _tick(start, 10))[0] is False
    hit, text = signal._window_gain("600519.SSE", _tick(start + timedelta(seconds=180), 10.4))
    assert hit is True
    assert "窗口涨幅" in text
