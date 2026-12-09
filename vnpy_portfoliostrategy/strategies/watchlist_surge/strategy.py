"""监控名单拉升策略：只买不卖。

每天 ``on_trading_open`` 从 SqlApp 的 ``stock_watchlist`` 读一次名单。
买入信号目前只留爆量上涨。窗口拉升、相对昨收和行业情绪先停用，代码还在。
委托类型看名单上的买入方式：市价发交易所市价单，限价发限价单。
持仓以 ``pos_data`` 为准（策略成交累加 + ``EVENT_POSITION`` 与券商对齐）；
``get_pos`` 达到名单目标量就停止，不足则按差额继续买。App 手工卖出后仓位
会随持仓事件下降，但**当天不再买入该标的**（记入 ``manual_sell_dates``）；
次日解除。同标的尽量不要多个组合策略一起买。
买单发出后 120 秒内不再发第二笔，超时用行情时间撤掉剩余。

资金约束：实盘总占用（``context.deployed_cash`` = 持仓成本 + 在途买单）不超过
``max_cash`` 元。回测不使用这个上限，由回测引擎初始资金决定能不能买。资金校验
在买入链尾的 ``CashGateSubSignal`` 完成；不足时不发单，同一标的当日只告警一次。
"""

from __future__ import annotations

from datetime import datetime, time, timedelta

from vnpy.trader.constant import Direction, Interval, OrderType, Status
from vnpy.trader.object import BarData, OrderData, TickData, TradeData
from vnpy.trader.utility import extract_vt_symbol

from vnpy_sqlapp import APP_NAME as SQLAPP_NAME

from vnpy_portfoliostrategy import OrderMonitor, StrategyTemplate, StrategyEngine
from vnpy_portfoliostrategy.signals.base import SignalType
from vnpy_watchlist.base import ORDER_MARKET, TABLE_NAME, code_to_vt_symbol

from .buy_signals import WatchlistBuySignal


class WatchlistSurgeStrategy(StrategyTemplate):
    """按监控名单买入，不卖出。"""

    author: str = "用Python的交易员"

    # 限价买入时在最新价上加的偏移（元），市价单不用
    price_add: float = 0.05
    # 市价保护价相对最新价的百分比滑点（默认 1%）；与 price_add 取较大者
    market_slippage_pct: float = 0.01
    # 窗口拉升：相对 surge_window 内最低价的涨幅门槛（当前信号链已停用）
    window_gain_pct: float = 0.03
    # 相对昨收涨幅门槛（当前信号链已停用）
    day_gain_pct: float = 0.02
    # 窗口拉升看的行情时间跨度（秒），默认 5 分钟（当前信号链已停用）
    surge_window: int = 300
    # 爆量：本笔成交量相对前序中位数的放大倍数，达到才算放量（默认 15 倍）
    volume_surge_ratio: float = 15.0
    # 爆量：用于算前序中位数的最近成交笔数（默认 200）
    volume_surge_count: int = 200
    # 爆量上涨：相对近 N 笔最低价的涨幅门槛（默认 1.5%）
    volume_surge_gain_pct: float = 0.015
    # 爆量上涨：涨幅参照的近 N 笔有成交价格（默认 15，约 45 秒）
    volume_surge_gain_lookback: int = 15
    # 实盘总占用上限（元）。回测不使用，由引擎初始资金约束。
    max_cash: float = 100000.0
    # T+1：True 时按 A 股现货规则（本策略只买不卖，主要留给模板/持仓口径）
    t1: bool = True

    # 窗口拉升：窗口内最早一笔到现在至少覆盖这么多秒才判定（当前信号链已停用）
    MIN_SURGE_SPAN: int = 180
    # 爆量：前序成交量样本少于此笔数时不判断
    MIN_VOLUME_SAMPLES: int = 5
    # 连续竞价开始时刻；此前集合竞价不做买卖判定
    MARKET_OPEN_TIME: time = time(9, 30)
    # 买单发出后监控超时（秒）；超时用行情时间撤剩余，期间不发第二笔
    BUY_ORDER_TIMEOUT: float = 120.0
    # 名单未写数量时的默认买入股数
    DEFAULT_LOT: int = 100

    parameters: list = [
        "price_add",
        "market_slippage_pct",
        "window_gain_pct",
        "day_gain_pct",
        "surge_window",
        "volume_surge_ratio",
        "volume_surge_count",
        "volume_surge_gain_pct",
        "volume_surge_gain_lookback",
        "max_cash",
    ]

    variables: list = [
        "target_names",
        "target_volumes",
        "target_order_types",
        "last_refresh_date",
        "manual_sell_dates",
    ]

    def __init__(
        self,
        strategy_engine: StrategyEngine,
        strategy_name: str,
        vt_symbols: list[str],
        setting: dict,
    ) -> None:
        super().__init__(strategy_engine, strategy_name, vt_symbols, setting)
        self.target_names: dict[str, str] = {}
        self.target_volumes: dict[str, int] = {}
        self.target_order_types: dict[str, str] = {}
        self.last_refresh_date: str = ""
        # 外部减仓（App 卖出等）日期：vt_symbol -> YYYYMMDD，当天禁买，落盘重启仍有效
        self.manual_sell_dates: dict[str, str] = {}
        # 资金不足运行时状态（仅内存）：当日跳过次数、企微全局节流时间戳
        self.cash_short_count: int = 0
        self.cash_short_last_alert_ts: float = 0.0
        self.buy_signal: WatchlistBuySignal = WatchlistBuySignal(self)
        self.buy_monitor: OrderMonitor = OrderMonitor(
            self, timeout=self.BUY_ORDER_TIMEOUT, label="买入"
        )
        self.buy_monitor.format_timeout_message = self._format_buy_timeout
        # 行情时间上的禁买截止。发出、失败、拒单都锁 120 秒。
        self._block_until: dict[str, datetime] = {}
        self._bar_day: dict[str, str] = {}
        self._day_pre_close: dict[str, float] = {}
        self._last_bar_close: dict[str, float] = {}
        self._pre_close_cache: dict[tuple[str, str], float] = {}

    def on_init(self) -> None:
        self.write_log("策略初始化")

    def on_trading_open(self) -> None:
        """开盘锚点读一次监控名单并订阅。"""
        self._refresh_watchlist()
        market_count = sum(
            1 for value in self.target_order_types.values() if value == ORDER_MARKET
        )
        total = len(self.target_order_types)
        self.write_log(
            f"开盘读取监控名单：{total} 只，市价 {market_count} 只，限价 {total - market_count} 只"
        )

    def on_time(self) -> None:
        """回测在撮合前撤掉已超时的买单，避免这根 K 线还去成交它。"""
        clock = getattr(self.strategy_engine, "datetime", None)
        if isinstance(clock, datetime) and clock.year > 1970:
            self.buy_monitor.check(clock)
        self._fire_due_session_hooks()

    def on_tick(self, tick: TickData) -> None:
        if not self.trading:
            return
        self.buy_monitor.check(tick.datetime)
        if tick.datetime.time() < self.MARKET_OPEN_TIME:
            return

        vt_symbol = tick.vt_symbol
        if vt_symbol not in self.target_volumes:
            return
        result = self.buy_signal.on_tick(tick)
        if self.is_manual_sell_blocked(vt_symbol):
            return
        if self.get_pos(vt_symbol) >= int(self.target_volumes[vt_symbol]):
            return
        if self.buy_monitor.is_pending(vt_symbol):
            return
        blocked = self._block_until.get(vt_symbol)
        if blocked is not None and tick.datetime < blocked:
            return
        if result.type != SignalType.BUY:
            return

        # 买入链里的 BuyPlan 已填好数量和价格；测试替身没有时再现算
        volume = int(result.volume) if result.volume > 0 else self._order_volume(vt_symbol)
        if volume <= 0:
            return
        market = self.target_order_types.get(vt_symbol) == ORDER_MARKET
        if result.price > 0:
            price = float(result.price)
        else:
            price = self._market_price(tick) if market else self._order_price(tick.last_price)
        order_type = OrderType.MARKET if market else OrderType.LIMIT
        self._block_until[vt_symbol] = tick.datetime + timedelta(seconds=self.BUY_ORDER_TIMEOUT)
        vt_orderids = self.buy(
            vt_symbol, price, volume, mark=result.reason, order_type=order_type
        )
        kind = self._order_kind_text(market)
        if not vt_orderids:
            self._report_failure(vt_symbol, price, volume, "委托没有发出去", kind)
            return
        self.buy_monitor.track(vt_orderids, vt_symbol, mark=result.reason, moment=tick.datetime)
        name = self.symbol_name(vt_symbol)
        price_text = f"保护价 {price:.2f}" if market else f"价格 {price:.2f}"
        message = (
            f"买入 {vt_symbol}({name}) {kind} {result.reason} "
            f"{price_text} 数量 {volume}"
        )
        self.write_log(message)
        self.send_wecom(message)
        self.put_event()

    def on_bars(self, bars: dict[str, BarData]) -> None:
        """回测只推 K 线，合成 tick 后走买入链。"""
        for bar in bars.values():
            if bar.close_price <= 0:
                continue
            tick = self._bar_to_tick(bar)
            self.context.last_prices[tick.vt_symbol] = tick.last_price
            self.on_tick(tick)

    def update_order(self, order: OrderData) -> None:
        super().update_order(order)
        self.buy_monitor.update_order(order)
        if order.status != Status.REJECTED:
            return
        name = self.symbol_name(order.vt_symbol)
        kind = self._order_kind_text(order.type == OrderType.MARKET)
        message = (
            f"委托被拒 {order.vt_symbol}({name}) {kind} 价格 {order.price:.2f} "
            f"委托 {order.volume} 成交 {order.traded}"
        )
        self.write_log(message)
        self.send_wecom(message)

    def update_trade(self, trade: TradeData) -> None:
        super().update_trade(trade)
        if trade.direction != Direction.LONG:
            return
        vt_symbol = trade.vt_symbol
        filled = int(trade.volume)
        if filled <= 0:
            return
        self.sync_data()
        name = self.symbol_name(vt_symbol)
        kind = self._order_kind_text(self.target_order_types.get(vt_symbol) == ORDER_MARKET)
        message = (
            f"成交通知 {vt_symbol}({name}) {kind} 价格 {trade.price:.2f} 数量 {filled} "
            f"累计 {self.get_pos(vt_symbol)}"
        )
        self.write_log(message)
        self.send_wecom(message)
        self.put_event()

    def symbol_name(self, vt_symbol: str) -> str:
        """日志里的名称优先用合约，合约没有时用名单里的名称。"""
        main = getattr(self.strategy_engine, "main_engine", None)
        contract = main.get_contract(vt_symbol) if main is not None else None
        if contract is not None and getattr(contract, "name", ""):
            return str(contract.name)
        return self.target_names.get(vt_symbol, "")

    def _refresh_watchlist(self) -> None:
        sql_engine = self._sql_engine()
        if sql_engine is None:
            self.write_log("未加载 SqlApp，无法读取监控名单")
            return
        try:
            rows = list(sql_engine.query_all(
                f"SELECT code, name, volume, order_type FROM {TABLE_NAME} ORDER BY code",
                [],
            ) or [])
        except Exception as exc:  # noqa: BLE001 - 读名单失败不影响已有订阅
            self.write_log(f"读取 {TABLE_NAME} 失败：{exc}")
            return

        names: dict[str, str] = {}
        volumes: dict[str, int] = {}
        order_types: dict[str, str] = {}
        for row in rows:
            vt_symbol = code_to_vt_symbol(str(row.get("code", "")))
            if not vt_symbol:
                continue
            names[vt_symbol] = str(row.get("name", "") or "")
            volumes[vt_symbol] = int(row.get("volume") or 0)
            order_types[vt_symbol] = str(row.get("order_type") or "")

        self.target_names = names
        self.target_volumes = volumes
        self.target_order_types = order_types
        self.last_refresh_date = self._now().strftime("%Y%m%d")

        new_set = set(names)
        subscribed = {vt_symbol for vt_symbol in self.vt_symbols if vt_symbol}
        to_subscribe = [vt_symbol for vt_symbol in new_set if vt_symbol not in subscribed]
        if to_subscribe:
            self.strategy_engine.subscribe_symbols(self, to_subscribe)
        to_unsubscribe = [
            vt_symbol for vt_symbol in subscribed - new_set
            if not self.buy_monitor.is_pending(vt_symbol)
        ]
        if to_unsubscribe:
            self.strategy_engine.unsubscribe_symbols(self, to_unsubscribe)

        self.write_log(f"监控名单刷新完成：{len(names)} 只，新订阅 {len(to_subscribe)} 只，退订 {len(to_unsubscribe)} 只")
        self.sync_data()
        self.put_event()

    def sync_t1_position(
        self,
        vt_symbol: str,
        volume: float,
        yd_volume: float,
        price: float = 0,
    ) -> None:
        """同步券商持仓；已同步过的标的若仓位变少，视为外部卖出，当天禁买。"""
        already = self.is_position_synced(vt_symbol)
        old = self.get_pos(vt_symbol)
        super().sync_t1_position(vt_symbol, volume, yd_volume, price)
        new = int(volume)
        if not already or new >= old:
            return
        today = self._now().strftime("%Y%m%d")
        if self.manual_sell_dates.get(vt_symbol) == today:
            return
        self.manual_sell_dates[vt_symbol] = today
        name = self.symbol_name(vt_symbol)
        message = (
            f"外部减仓 {vt_symbol}({name}) {old} -> {new}，"
            f"当天不再买入（截止 {today}）"
        )
        self.write_log(message)
        self.send_wecom(message)
        self.sync_data()
        self.put_event()

    def is_manual_sell_blocked(self, vt_symbol: str) -> bool:
        """App 等外部卖出后，当天禁止再买该标的。"""
        return self.manual_sell_dates.get(vt_symbol) == self._now().strftime("%Y%m%d")

    def calc_deployed_cash(self) -> float:
        """已占用资金：``pos_data`` 持仓成本 + 在途买单（与 near_ma 同一口径）。"""
        self.context.refresh()
        return float(self.context.deployed_cash)

    def _order_volume(self, vt_symbol: str) -> int:
        if self.is_manual_sell_blocked(vt_symbol):
            return 0
        remaining = int(self.target_volumes.get(vt_symbol, 0)) - self.get_pos(vt_symbol)
        lot = self._lot_size(vt_symbol)
        if lot <= 0:
            lot = self.DEFAULT_LOT
        return max(remaining // lot * lot, 0)

    def _plan_buy_price(self, tick: TickData) -> float:
        """按名单买入方式给出本笔委托价（市价用保护价，限价用最新价加偏移）。"""
        if self.target_order_types.get(tick.vt_symbol) == ORDER_MARKET:
            return self._market_price(tick)
        return self._order_price(tick.last_price)

    def _lot_size(self, vt_symbol: str) -> int:
        main = getattr(self.strategy_engine, "main_engine", None)
        contract = main.get_contract(vt_symbol) if main is not None else None
        minimum = int(getattr(contract, "min_volume", 0) or 0)
        return minimum if minimum > 0 else self.DEFAULT_LOT

    def _order_price(self, last_price: float) -> float:
        """限价：最新价加上策略里的 price_add。"""
        return float(last_price) + float(self.price_add)

    def _market_price(self, tick: TickData) -> float:
        """市价保护价：最新价上浮 max(百分比滑点, price_add)。"""
        last = float(tick.last_price)
        if last <= 0:
            return 0.0
        slip = last * float(self.market_slippage_pct)
        add = max(slip, float(self.price_add))
        return round(last + add, 2)

    def _order_kind_text(self, market: bool) -> str:
        return "市价单" if market else "限价单"

    def _format_buy_timeout(self, record, order, elapsed: float) -> str:
        text = OrderMonitor.format_timeout_message(self.buy_monitor, record, order, elapsed)
        kind = self._order_kind_text(self.target_order_types.get(record.vt_symbol) == ORDER_MARKET)
        return text.replace("委托超时告警", f"{kind}委托超时告警", 1)

    def _report_failure(
        self, vt_symbol: str, price: float, volume: int, reason: str, kind: str
    ) -> None:
        name = self.symbol_name(vt_symbol)
        message = f"买入失败 {vt_symbol}({name}) {kind} {reason} 价格 {price:.2f} 数量 {volume}"
        self.write_log(message)
        self.send_wecom(message)

    def _sql_engine(self):
        main = getattr(self.strategy_engine, "main_engine", None)
        if main is None:
            return None
        return main.get_engine(SQLAPP_NAME)

    def _now(self) -> datetime:
        clock = getattr(self.strategy_engine, "datetime", None)
        if isinstance(clock, datetime) and clock.year > 1970:
            return clock
        return datetime.now()

    def _bar_to_tick(self, bar: BarData) -> TickData:
        vt_symbol = bar.vt_symbol
        day = bar.datetime.strftime("%Y%m%d")
        if self._bar_day.get(vt_symbol) != day:
            pre_close = self._resolve_pre_close(vt_symbol, bar.datetime)
            if pre_close <= 0 and vt_symbol in self._last_bar_close:
                pre_close = self._last_bar_close[vt_symbol]
            if pre_close > 0:
                self._day_pre_close[vt_symbol] = pre_close
            self._bar_day[vt_symbol] = day
        tick = TickData(
            symbol=bar.symbol,
            exchange=bar.exchange,
            datetime=bar.datetime,
            last_price=bar.close_price,
            open_price=bar.open_price,
            high_price=bar.high_price,
            low_price=bar.low_price,
            volume=bar.volume,
            turnover=bar.turnover,
            open_interest=bar.open_interest,
            pre_close=self._day_pre_close.get(vt_symbol, 0.0),
            last_volume=bar.volume,
            gateway_name=bar.gateway_name,
        )
        self._last_bar_close[vt_symbol] = bar.close_price
        return tick

    def _resolve_pre_close(self, vt_symbol: str, dt: datetime) -> float:
        day_key = dt.strftime("%Y%m%d")
        cache_key = (vt_symbol, day_key)
        cached = self._pre_close_cache.get(cache_key)
        if cached is not None:
            return cached
        end_dt = (dt - timedelta(days=1)).replace(hour=23, minute=59, second=59, microsecond=0)
        start_dt = (dt - timedelta(days=15)).replace(hour=0, minute=0, second=0, microsecond=0)
        pre = 0.0
        try:
            symbol, exchange = extract_vt_symbol(vt_symbol)
            bars = self.strategy_engine.query_bar_from_datafeed(
                symbol, exchange, Interval.DAILY, start_dt, end_dt
            )
            if bars and bars[-1].close_price > 0:
                pre = float(bars[-1].close_price)
        except Exception:  # noqa: BLE001
            pre = 0.0
        self._pre_close_cache[cache_key] = pre
        return pre
