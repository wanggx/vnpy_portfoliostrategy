from datetime import date, datetime, time, timedelta

import numpy as np

from vnpy.trader.constant import Exchange, Direction, Status, Interval
from vnpy.trader.object import TickData, BarData, TradeData, OrderData
from vnpy.trader.utility import extract_vt_symbol

from vnpy_sqlapp import APP_NAME as SQLAPP_NAME

from vnpy_portfoliostrategy import OrderMonitor, StrategyTemplate, StrategyEngine
from vnpy_portfoliostrategy.signals import (
    SignalResult,
    SignalType,
    SellAggregator,
    BuyAggregator,
)


# xtquant 代码后缀 -> vnpy 交易所映射
CODE_SUFFIX_EXCHANGE: dict[str, Exchange] = {
    ".SH": Exchange.SSE,
    ".SZ": Exchange.SZSE,
    ".BJ": Exchange.BSE,
}

# vnpy 交易所值 -> xtquant 代码后缀（上面映射的反转，用于 vt_symbol 反查大 QMT 代码）
EXCHANGE_CODE_SUFFIX: dict[str, str] = {
    exchange.value: suffix for suffix, exchange in CODE_SUFFIX_EXCHANGE.items()
}


class NearMaSurgeStrategy(StrategyTemplate):
    """Near-Ma 快速拉升策略

    每日盘前从 SqlApp 的 ``stock_near_ma`` 表按行业名取当日成分股，订阅行情；
    09:15 刷新标的池，09:30 连续竞价开始后才开始买卖判定与拉升检测；
    退订不在当日池中且无持仓的旧标的；在无持仓标的上用 tick 实时检测「快速拉升」
    （窗口内涨幅或相对昨收涨幅 >= surge_pct），命中即开 fixed_size 股固定仓位并持有；
    相对昨收涨幅达到 ``max_day_gain_pct``（默认 4%）则不再买入，避免卖出腾资后追高。

    卖出信号由两类信号器组合，情绪卖出优先：行业情绪卖出信号在收益低于 3%（含亏损）
    且所属行业评级转为中性以下（偏弱/极弱）时主动离场全清，不等价格止损（弱市里亏
    0.5% 也走）；价格卖出信号负责分档止损（10:00 前相对开仓价 4%、10:00 后 2%，情绪档
    不在岗时全天 2% 不放宽）、收益达 clear_profit_pct(默认 20%) 清仓、达
    half_profit_pct(默认 10%) 仓位减半（剩余可卖量不足 fixed_size 后不再减半）、
    回撤超过 10% 卖出，以及最大收益 >= 10% 保底 5%、>= 5% 保底 2%、>= 3% 不赔钱的
    保底收益线。**离场冷却**：任何标的当天有卖出成交（止损 / 情绪离场 / 清仓止盈 /
    回撤 / 保底 / 布林上轨 / 减半）即登记买入**禁入截止日**（``cooldown_dates``，随策略
    持久化，盘中重启当天仍生效）——**当天一律不再买入**（清仓后价格继续走高、昨收涨幅
    仍达标也不回头）；亏损离场（成交价低于开仓价，即止损 / 情绪离场）额外再锁
    ``COOLDOWN_DAYS`` 个自然日，抑制"清仓→再买→再清"的反复止损。亏损离场即便卖单被
    拒/撤单也先登记，其余离场由成交回报登记；盘前刷新时清掉已过期的记录，避免持久化
    数据无限增长。

    布林上轨止盈（兜底）：每日盘前按**当天可卖出的持仓**批量取日线，算当日日线布林上轨
    （MA + boll_dev × σ，σ 用总体标准差，与 ``ArrayManager.boll`` 同口径）存入
    ``boll_up``；盘中现价触及上轨且当前收益不低于 ``BOLL_MIN_PROFIT_PCT``（默认 5%）
    时全清（收益不足不卖：含亏损时的反弹假突破）。它排在价格卖出之后，只在未触发止损、
    未达 10%/20% 止盈档、未回撤、未跌破保底时生效（即 5% ≤ 收益 < 10%）。
    日线经 ``strategy_engine.query_bar_from_datafeed``（实盘走 datafeed；回测同名方法
    读 DuckDB）；前一交易日由策略查 ``stock_near_ma``；回测用引擎时钟
    ``strategy_engine.datetime``。

    资金约束：本策略**总占用资金**（持仓成本 + 在途买单）不超过 ``max_cash`` 元上限，
    单笔买入仍是 ``fixed_size`` 股，不按单笔金额限制。资金校验由买入链尾的
    ``CashGateSubSignal`` 完成（刷新 ``context.deployed_cash`` = 持仓成本 + 在途买单，
    超上限则否定买入并推企微提示）。资金不足**不写 ``entered``**（不足 ≠ 已买入，后续
    资金释放后仍可买入），同一标的当日只告警一次防刷屏，每 tick 仍重新校验资金。

    信号架构分两层：买入/卖出各一个总信号（``BuyAggregator`` / ``SellAggregator``），
    内部按 ``vt_symbol`` 维护子信号映射并分发行情；子信号经 ``signal_result()`` 返回
    ``SignalResult``（type=买入/卖出/清仓 + 数量 + 价格 + 原因），策略据此下单。
    需持久化的全局状态（开仓价/最大收益/标的池等）仍由策略持有，子信号经引用访问。

    卖单发出后会纳入**卖出委托监控**（通用件 ``OrderMonitor``，见 ``order_monitor``
    模块）：全部成交/撤单/拒单即去掉监控；挂满 ``SELL_ORDER_TIMEOUT``（默认 5 分钟）
    仍未全部成交则企微告警并撤单，**不重发**（撤单释放的 T+1 冻结量会让可卖量恢复，
    若卖出条件仍成立，卖出信号会在后续 tick 自然重新下单）。监控状态仅存活在进程内，
    不持久化。
    """

    author: str = "用Python的交易员"

    # 行业过滤与数据源
    industry_name: str = ""
    TABLE_NAME: str = "stock_near_ma"

    # 交易参数
    fixed_size: int = 500
    price_add: float = 0.05
    # 资金约束：本策略总占用资金上限（元）= 持仓成本 + 在途买单；单笔买入仍是
    # fixed_size 股，不按单笔金额限制。超出上限时跳过本次买入。
    max_cash: float = 100000.0
    # T+1 开关（A 股现货 True：仅可卖昨仓；期货 False：T+0）
    t1: bool = True

    # 卖出委托监控：卖单发出后跟踪成交；全部成交/撤单/拒单即去掉监控，
    # 挂满 SELL_ORDER_TIMEOUT 仍未全部成交则企微告警并撤单，**不重发**
    SELL_ORDER_TIMEOUT: float = 300.0    # 秒（默认 5 分钟），作为 OrderMonitor 的 timeout

    # 快速拉升检测参数
    surge_pct: float = 0.03
    surge_window: int = 300        # 拉升检测时间窗口（秒），默认 5 分钟
    MIN_SURGE_SPAN: int = 180      # 窗口至少覆盖 3 分钟才判定拉升
    # 追高上限：相对昨收涨幅达到/超过此值不再买入（卖出腾出资金后不追已涨高的票）
    max_day_gain_pct: float = 0.04

    # 每日盘前刷新订阅标的池的固定时刻（09:15）
    REFRESH_TIME: time = time(9, 15)
    # 刷新查空后的重试间隔（秒）：只在拿到当日池后才记 last_refresh_date，
    # 查空/异常时按此间隔重试，避免数据晚到就整天用不上的同时不刷库
    REFRESH_RETRY_SEC: float = 60.0
    # 连续竞价开始时刻（09:30）；此前为集合竞价，波动大，不做买卖判定
    MARKET_OPEN_TIME: time = time(9, 30)

    # 止损 / 移动止盈参数（固定，不暴露为策略参数）
    # 止损分档：开盘 10:00 前用宽档（容忍低开与早盘噪声），10:00 后回到常规档；
    # 情绪档不在岗（大盘快照过期/未加载，或该标的取不到行业评级）时全天按常规档，不放宽
    STOP_LOSS_PCT: float = 0.02             # 常规档止损：相对开仓价亏损 2% 即卖
    WIDE_STOP_LOSS_PCT: float = 0.04        # 开盘宽档止损：相对开仓价亏损 4% 即卖
    WIDE_STOP_END_TIME: time = time(10, 0)  # 宽档截止时刻，之后回到常规档
    MAX_DRAWDOWN_PCT: float = 0.10       # 最大回撤上限：相对最大收益回撤 10% 即卖
    TIER_HIGH_PCT: float = 0.10          # 最大收益 >= 10% 时，最低保底 5%
    TIER_HIGH_FLOOR: float = 0.05
    TIER_LOW_PCT: float = 0.05           # 最大收益 >= 5% 时，最低保底 2%
    TIER_LOW_FLOOR: float = 0.02
    # 最大收益 >= 3% 时，不能赔钱（保底 0%）
    # 亦作情绪卖出阈值：收益低于此值（含亏损）且行业评级中性以下时主动离场，不等价格止损
    TIER_BREAKEVEN_PCT: float = 0.03
    TIER_BREAKEVEN_FLOOR: float = 0.0

    # 离场冷却：任何离场（含止盈）当天起不再买入该标的（当天一律禁买）；**亏损离场**
    # （成交价低于开仓价）在此基础上额外再锁 COOLDOWN_DAYS 个自然日
    # （D 日亏损离场 → D、D+1、D+2 三天不买，D+3 起释放），抑制"清仓→再买→再清"。
    # 用自然日近似交易日，规避交易日历依赖；记录里存的是禁入截止日，
    # 改本值只对之后新登记的记录生效
    COOLDOWN_DAYS: int = 2

    # 分档止盈参数（可配置）：收益达 half_profit_pct 仓位减半，达 clear_profit_pct 清仓
    half_profit_pct: float = 0.10        # 收益率达此值时仓位减半（默认 10%）
    clear_profit_pct: float = 0.20       # 收益率达此值时清仓（默认 20%）

    # 布林上轨止盈（卖出兜底，可配置）：盘前按"当天可卖出的持仓"算当日上轨
    boll_window: int = 20                    # 日线布林周期数
    boll_dev: float = 2.0                    # 标准差倍数
    # 收益门槛：不足此值不按上轨卖（含亏损——挡反弹假突破；也避免只赚一两点就离场）
    BOLL_MIN_PROFIT_PCT: float = 0.05
    BOLL_LOOKBACK_DAYS: int = 60             # 取数回溯自然日（≈40 交易日，含节假日/停牌冗余）
    # 日线经 strategy_engine.query_bar_from_datafeed（不再策略内直连 xtdata）

    parameters: list = [
        "industry_name",
        "fixed_size",
        "price_add",
        "max_cash",
        "surge_pct",
        "surge_window",
        "max_day_gain_pct",
        "half_profit_pct",
        "clear_profit_pct",
        "boll_window",
        "boll_dev",
    ]

    variables: list = [
        "target_symbols",
        "last_refresh_date",
        "surge_count",
        "entry_prices",
        "max_profit_pct",
        "cooldown_dates",
    ]

    def __init__(
        self,
        strategy_engine: StrategyEngine,
        strategy_name: str,
        vt_symbols: list[str],
        setting: dict
    ) -> None:
        """构造函数"""
        super().__init__(strategy_engine, strategy_name, vt_symbols, setting)

        # 当前已订阅的标的集合
        self.subscribed_symbols: set[str] = set(vt_symbols)
        # 当日标的池：vt_symbol -> name（用于日志展示）
        self.target_symbols: dict[str, str] = {}
        # 当日标的池全行数据：vt_symbol -> row(dict)，保留库表所有列
        self.universe_data: dict[str, dict] = {}
        # 最近一次**成功**刷新日期（YYYYMMDD），用于日切判断；查空/异常时不写，
        # 由 last_refresh_attempt 节流重试
        self.last_refresh_date: str = ""
        # 最近一次刷新**尝试**时间（仅内存，不持久化）：查空后按 REFRESH_RETRY_SEC 重试
        self.last_refresh_attempt: datetime | None = None
        # 累计触发拉升买入次数
        self.surge_count: int = 0

        # 本轮已触发买入的标的，避免同一波拉升重复下单（含行业拦截也标记）。
        # 只在 update_trade 平仓归零、或 refresh_universe 退订时清除；经纪商 0 仓
        # 回报（尤其买入委托在途未成交时）不得清空它，否则下一 tick 会重复触发下单
        self.entered: set[str] = set()

        # 资金约束运行时状态（仅内存，不落盘）：当日因可用资金不足跳过的买入次数
        self.cash_short_count: int = 0
        # 资金不足企微推送的全局节流时间戳（秒）：同日多个标的先后资金不足时，
        # 60 秒内只推一条，避免整屏刷屏（日志不受影响）
        self.cash_short_last_alert_ts: float = 0.0

        # 卖出委托监控（通用件，仅运行时状态，不持久化）：全部成交/撤单/拒单即摘除，
        # 超时未全部成交则告警并撤单（不重发）。label="卖出" 让告警文案为
        # "卖出委托超时告警 …"
        self.sell_monitor: OrderMonitor = OrderMonitor(
            self, timeout=self.SELL_ORDER_TIMEOUT, label="卖出"
        )

        # 买入禁入：vt_symbol -> 禁入截止日（YYYYMMDD，持久化，重启不丢）。当天有卖出
        # 成交（止损 / 情绪离场 / 止盈 / 减半）即写入——至少锁离场当天；亏损离场（成交价
        # 低于开仓价）额外再锁 COOLDOWN_DAYS 个自然日（见 _record_cooldown / is_buy_cooldown）
        self.cooldown_dates: dict[str, str] = {}

        # 持仓追踪：开仓价与开仓后最大收益率，用于移动止盈。
        # 开仓价在一轮持仓内不可变：只在建仓成交时确定一次，之后的涨跌比例、止损、
        # 清仓/减半止盈、回撤与保底全部以它为准；分笔成交、加仓、经纪商持仓回报都不得改动
        self.entry_prices: dict[str, float] = {}
        self.max_profit_pct: dict[str, float] = {}

        # 布林上轨（当日）：vt_symbol -> 上轨价，盘前按"当天可卖出的持仓"算一次；
        # 0 表示不可用（样本不足 / 前复权数据未落地）。运行时派生量，不落盘
        self.boll_up: dict[str, float] = {}
        # 最近一次刷新布林上轨的日期（YYYYMMDD）：内存标记（非持久化变量），
        # 盘中重启当天也会补算一次，不会整天没有上轨
        self.boll_date: str = ""

        # 回测 on_bars→tick 用：昨收（当日首根前一交易日收盘）与上一根收盘
        self._bar_day: dict[str, str] = {}
        self._day_pre_close: dict[str, float] = {}
        self._last_bar_close: dict[str, float] = {}

    def _now(self) -> datetime:
        """策略时钟：回测用 ``strategy_engine.datetime``，实盘用墙钟。"""
        dt = getattr(self.strategy_engine, "datetime", None)
        return dt if isinstance(dt, datetime) else datetime.now()

    def on_init(self) -> None:
        """策略初始化回调

        引擎在 ``on_init`` 返回后即按 ``vt_symbols`` 订阅并把 ``inited`` 置 True，
        此后就会收到 ``on_tick`` / ``on_time``。此处仅还原订阅集合；当日标的池
        由默认开盘回调 ``on_trading_open``（09:15）触发。
        """
        self.write_log("策略初始化")
        t = datetime.now()
        self._restore_subscribed_symbols()
        self.write_log(f"还原订阅总耗时 {(datetime.now() - t).total_seconds():.2f}s")
        # 买入总信号：按 vt_symbol 聚合拉升 + 行业过滤子信号链，分发 tick、取 SignalResult
        self.buy_signal: BuyAggregator = BuyAggregator(self)
        # 卖出总信号：按 vt_symbol 聚合卖出子信号，情绪卖出优先，其次价格卖出
        self.sell_signal: SellAggregator = SellAggregator(self)

    def on_trading_open(self) -> None:
        """开盘锚点（09:15）：刷新当日标的池与布林上轨。"""
        if self._refresh_allowed():
            self.refresh_universe()
        today: str = self._now().strftime("%Y%m%d")
        if today != self.boll_date:
            self.boll_date = today
            self._refresh_boll_bands()

    def on_time(self) -> None:
        """时钟回调：先走模板开/收盘钩子；查空后按 ``REFRESH_RETRY_SEC`` 重试选股。"""
        super().on_time()
        now: datetime = self._now()
        today: str = now.strftime("%Y%m%d")
        if (
            today != self.last_refresh_date
            and now.time() >= self.REFRESH_TIME
            and self._refresh_allowed()
        ):
            self.refresh_universe()

    def on_start(self) -> None:
        """策略启动回调"""
        self.write_log("策略启动")
        # 标的池为空时用订阅集合兜底：否则买入判定会在 target_symbols 检查处静默短路，
        # 整个交易日不产生任何信号（手工清过持久化数据、或前一交易日无数据时会这样）
        self._fallback_pool_from_subscriptions()

    def _restore_subscribed_symbols(self) -> None:
        """还原订阅集合并补订行情

        ``on_init`` 阶段引擎尚未把 variables 回填到实例（见 ``_init_strategy``：
        回填发生在 ``on_init`` 返回之后），此时 ``self.target_symbols`` 必然为空，
        因此只能读 ``strategy_engine.strategy_data`` 里上一次落盘的标的池。
        """
        restored: set[str] = set(self.vt_symbols)
        restored.update(
            vt_symbol for vt_symbol, position in self.pos_data.items()
            if position != 0
        )

        # 读取持久化数据（strategy_data 已在引擎启动时 load_json 进内存，此处为字典查找）
        t_read: datetime = datetime.now()
        data: dict = self.strategy_engine.strategy_data.get(self.strategy_name, {}) or {}
        saved_targets: dict = data.get("target_symbols") or {}
        if isinstance(saved_targets, dict):
            restored.update(saved_targets.keys())
        saved_pos: dict = data.get("pos_data") or {}
        if isinstance(saved_pos, dict):
            restored.update(
                vt_symbol for vt_symbol, position in saved_pos.items()
                if position
            )
        self.write_log(
            f"还原-读取持久化数据耗时 {(datetime.now() - t_read).total_seconds():.4f}s"
        )

        to_subscribe: list[str] = [
            vt_symbol for vt_symbol in restored
            if vt_symbol not in self.subscribed_symbols
        ]
        t_sub: datetime = datetime.now()
        if to_subscribe:
            self.strategy_engine.subscribe_symbols(self, to_subscribe)
        self.write_log(
            f"还原-订阅行情耗时 {(datetime.now() - t_sub).total_seconds():.2f}s "
            f"补订 {len(to_subscribe)} 只"
        )
        self.subscribed_symbols = restored
        if restored:
            self.write_log(f"订阅集合已还原：{len(restored)} 只")

    def _fallback_pool_from_subscriptions(self) -> None:
        """标的池为空时回退到当前订阅集合

        ``target_symbols`` 只由 ``refresh_universe`` 写入；前一交易日查不到数据、
        或手工清过 ``portfolio_strategy_data.json`` 时它是空的，买入判定会在
        ``target_symbols`` 检查处静默短路，整个交易日不产生任何信号。此时按已订阅
        标的兜底，让策略继续在自己订阅过的标的上判定；池非空时不做任何改动，
        后续每日刷新拿到数据后仍按原逻辑整体替换。
        """
        if self.target_symbols:
            return

        targets: dict[str, str] = {
            vt_symbol: self._get_symbol_name(vt_symbol)
            for vt_symbol in self.subscribed_symbols
            if vt_symbol
        }
        if not targets:
            self.write_log("标的池为空且无已订阅标的，本次不会产生买入信号")
            return

        self.target_symbols = targets
        self.write_log(f"标的池为空，回退到现有订阅标的 {len(targets)} 只")

    def _get_symbol_name(self, vt_symbol: str) -> str:
        """取标的名称：直接查 MainEngine 的合约缓存。

        vnpy_xt 网关连上时已通过 on_contract 把全市场合约灌入 MainEngine，
        ``get_contract(vt_symbol).name`` 即标的名称，无需策略自行维护映射。
        取不到（合约未就绪）时返回空串。
        """
        contract = self.strategy_engine.main_engine.get_contract(vt_symbol)
        if contract:
            return contract.name or ""
        return ""

    def on_stop(self) -> None:
        """策略停止回调"""
        self.write_log("策略停止")

    def sync_t1_position(
        self,
        vt_symbol: str,
        volume: float,
        yd_volume: float,
        price: float = 0,
    ) -> None:
        """同步 T+1 持仓，并（仅在本地缺失时）用经纪商持仓均价兜底开仓成本"""
        super().sync_t1_position(vt_symbol, volume, yd_volume, price)

        broker_price: float = self.get_pos_price(vt_symbol)
        if int(volume) > 0:
            # 经纪商成本价只在本地没有开仓价时兜底（重启后手工建仓、JSON 丢失）；
            # 不能用它覆盖已有开仓价：A 股券商/QMT 返回的多为「摊薄成本价」，部分卖出
            # 后已实现盈利会摊低成本价（如 10 元买 500 股、11 元卖 300 股后成本变 8.5 元），
            # 覆盖会让剩余仓位的收益率从 10% 瞬间跳到 29%，立刻误触 clear_profit_pct 清仓。
            if broker_price > 0 and vt_symbol not in self.entry_prices:
                self.entry_prices[vt_symbol] = broker_price
                self._sync_tracking_state()
            self.entered.add(vt_symbol)
        else:
            # 0 仓回报只清开仓追踪，不清 entered：entered 是"本轮已触发买入"标记，
            # 只在 update_trade 平仓归零时清除。在途买入未成交时经纪商可能仍报 0 仓，
            # 若这里清掉 entered，下一 tick 拉升信号会重复触发下单 + 重复推送
            if vt_symbol in self.entry_prices or vt_symbol in self.max_profit_pct:
                self.entry_prices.pop(vt_symbol, None)
                self.max_profit_pct.pop(vt_symbol, None)
                self._sync_tracking_state()

    def _sync_tracking_state(self) -> None:
        """持久化策略变量（开仓价 / 最大收益 / 离场冷却日）到 portfolio_strategy_data.json"""
        self.sync_data()

    def _init_max_profit_from_tick(self, vt_symbol: str, tick: TickData) -> None:
        """JSON 无历史峰值时，用首个 tick 相对开仓价初始化 max_profit_pct"""
        if not tick.last_price or tick.last_price <= 0:
            return

        entry_price: float = self.entry_prices.get(vt_symbol) or self.get_pos_price(vt_symbol)
        if entry_price <= 0:
            return

        if vt_symbol not in self.entry_prices:
            self.entry_prices[vt_symbol] = entry_price

        profit_pct: float = (tick.last_price - entry_price) / entry_price
        self.max_profit_pct[vt_symbol] = profit_pct
        self._sync_tracking_state()

    def _refresh_allowed(self) -> bool:
        """刷新节流：查空/异常后按 ``REFRESH_RETRY_SEC`` 重试一次，避免每 tick 打数据库"""
        if self.last_refresh_attempt is None:
            return True
        elapsed: float = (self._now() - self.last_refresh_attempt).total_seconds()
        return elapsed >= self.REFRESH_RETRY_SEC

    def _is_trading_session(self, tick: TickData) -> bool:
        """是否处于连续竞价时段（09:30 起）

        09:15~09:30 为集合竞价，价格波动大且不可连续成交，跳过买卖与窗口采样。
        """
        return tick.datetime.time() >= self.MARKET_OPEN_TIME

    def on_tick(self, tick: TickData) -> None:
        """行情推送回调：信号分发 + 下单

        策略为协调器：转发行情给信号器、按 ``SignalResult`` 下单；日切选股 /
        布林由 ``on_trading_open`` / ``on_time`` 负责，不在 tick 里重复日切。
        """
        # 未启动（仅初始化 / 已停止）时不做买卖判定：send_order 在 trading=False 时
        # 直接返回空列表，若继续判定仍会写 entered / entry_prices 并推送"已买入"消息，
        # 实际一张委托都没有，且当天再也不会买这只票
        if not self.trading:
            return

        # 集合竞价时段不做买卖判定与窗口采样（选股已在 09:15 on_trading_open）
        if not self._is_trading_session(tick):
            return

        # 1. 卖出委托监控：挂满 SELL_ORDER_TIMEOUT 仍未全部成交则告警并撤单
        self.sell_monitor.check()

        vt_symbol: str = tick.vt_symbol
        pos: int = self.get_pos(vt_symbol)

        # 2. 有持仓且可卖量 > 0 才走卖出分支（情绪卖出 / 止损 / 移动止盈 / 分档止盈）
        if pos > 0:
            sellable: int = self.get_sellable(vt_symbol)
            if sellable > 0:
                if vt_symbol not in self.max_profit_pct:
                    self._init_max_profit_from_tick(vt_symbol, tick)
                self.sell_signal.on_tick(tick)
                result: SignalResult = self.sell_signal.signal_result(vt_symbol)
                if result.type in (SignalType.SELL, SignalType.CLEAR) and result.volume > 0:
                    vt_orderids: list[str] = self.sell(
                        vt_symbol, result.price, result.volume, mark=result.reason
                    )
                    self.sell_monitor.track(
                        vt_orderids, vt_symbol, mark=result.reason
                    )
                    msg: str = self._fmt_sell_msg(vt_symbol, tick, result)
                    self.write_log(msg)
                    self.send_wecom(msg)
                    # 亏损离场（止损 / 情绪离场）即便卖单被拒/撤单也先登记禁入截止日、
                    # 立即落盘，额外锁 COOLDOWN_DAYS 天；其余离场（含止盈）由成交回报
                    # 登记，只锁离场当天
                    if result.type == SignalType.CLEAR and self._profit_pct(vt_symbol, tick) < 0:
                        end: str = self._set_cooldown(
                            vt_symbol, tick.datetime, self.COOLDOWN_DAYS
                        )
                        self.write_log(
                            f"{vt_symbol} 亏损离场，买入冷却至 {end}（含）"
                        )
            return

        # 3. 无持仓标的走买入分支：仅当日池内标的才做拉升检测（总信号维护窗口 +
        #    拉升判定 + 行业过滤）；非池内标的不创建子信号，避免无谓采样与残留
        if vt_symbol not in self.target_symbols:
            return
        self.buy_signal.on_tick(tick)
        result = self.buy_signal.signal_result(vt_symbol)
        if result.type == SignalType.BUY and result.volume > 0:
            name: str = self._get_symbol_name(vt_symbol)

            # 防重复下单：该标的已有在途委托（未成交/部分成交）时不再发新买单，
            # 等其终结后再由信号决定；同时保证单标的仓位不会超过 fixed_size
            if self.context.has_active_order(vt_symbol):
                self.write_log(f"{vt_symbol}({name}) 已有在途委托，跳过重复买入")
                self.entered.add(vt_symbol)
                return

            self.buy(vt_symbol, result.price, result.volume, mark=result.reason)
            self.entered.add(vt_symbol)
            self.surge_count += 1

            # 记录开仓价（用触发买入的现价近似）与初始最大收益。是否已减半由可卖量
            # 与 fixed_size 比较推断，无需额外的减半标记或复位
            self.entry_prices[vt_symbol] = tick.last_price
            self.max_profit_pct[vt_symbol] = 0.0
            self._sync_tracking_state()

            msg = self._fmt_buy_msg(vt_symbol, name, result)
            self.write_log(msg)
            self.send_wecom(msg)
            self.put_event()

    def _fmt_buy_msg(self, vt_symbol: str, name: str, result: SignalResult) -> str:
        """拼接买入信号消息（日志/企微复用）"""
        return f"快速拉升买入 {vt_symbol}({name}) {result.reason}"

    def _profit_pct(self, vt_symbol: str, tick: TickData) -> float:
        """当前持仓收益率（相对开仓价）；无开仓价记录或价格无效时返回 0。"""
        entry_price: float = self.entry_prices.get(vt_symbol, 0.0)
        if entry_price <= 0 or not tick.last_price:
            return 0.0
        return (tick.last_price - entry_price) / entry_price

    def is_buy_cooldown(self, vt_symbol: str, today: str) -> bool:
        """该标的今天是否处于买入禁入期（离场当天一律禁买 + 亏损离场的额外冷却）。

        ``cooldown_dates`` 存的是**禁入截止日**（YYYYMMDD），固定宽度下字符串比较即
        时间先后，供每 tick 买入前置低开销调用；记录由任何卖出成交登记
        （见 ``_record_cooldown``），因此天然覆盖"当天卖出后当天不再买回"。
        """
        return today <= self.cooldown_dates.get(vt_symbol, "")

    def _is_loss_exit(self, vt_symbol: str, price: float) -> bool:
        """卖出成交是否亏损离场（成交价低于开仓价）。

        用**成交价**而非信号触发时的现价比较：止损 / 情绪离场的判定发生在信号层，
        成交价才是已实现的离场价。开仓价缺失（重启且 JSON 丢失）时按不亏损处理，
        只锁离场当天。
        """
        entry_price: float = self.entry_prices.get(vt_symbol, 0.0)
        return entry_price > 0 and price < entry_price

    def _record_cooldown(self, vt_symbol: str, when: datetime, days: int) -> bool:
        """登记该标的的买入禁入截止日（YYYYMMDD），返回是否发生变化。

        ``days`` 为该次离场额外锁定的自然日数：``0`` = 只锁离场当天（任何离场都至少
        如此），``COOLDOWN_DAYS`` = 亏损离场的额外冷却。同一笔离场可能登记两次
        （亏损离场在卖单发出时先记、成交回报时再记），因此只在**新截止日更晚**时才更新，
        绝不把窗口改短。
        """
        end: str = (when + timedelta(days=days)).strftime("%Y%m%d")
        if end <= self.cooldown_dates.get(vt_symbol, ""):
            return False
        self.cooldown_dates[vt_symbol] = end
        return True

    def _set_cooldown(self, vt_symbol: str, when: datetime, days: int) -> str:
        """登记禁入截止日并立即落盘，返回截止日（YYYYMMDD）。

        登记后立即落盘：若卖单被拒/撤单就不会有成交回调触发保存，重启会丢掉这条冷却。
        """
        self._record_cooldown(vt_symbol, when, days)
        self._sync_tracking_state()
        return self.cooldown_dates[vt_symbol]

    def _fmt_sell_msg(self, vt_symbol: str, tick: TickData, result: SignalResult) -> str:
        """拼接卖出信号消息（日志/企微复用）"""
        name: str = self._get_symbol_name(vt_symbol)
        profit_pct: float = self._profit_pct(vt_symbol, tick)
        max_profit: float = self.max_profit_pct.get(vt_symbol, 0.0)
        return (
            f"卖出信号 {vt_symbol}({name}) {result.reason} "
            f"卖出价格 {result.price:.2f} 当前收益 {profit_pct * 100:.2f}% "
            f"最大收益 {max_profit * 100:.2f}%"
        )

    def on_bars(self, bars: dict[str, BarData]) -> None:
        """K线切片回调：回测引擎只推 bars，合成 tick 后复用 ``on_tick`` 全链路。

        每根 K 线用收盘价生成一根合成 tick（带推算的 ``pre_close``），再走日切 /
        买卖信号 / 下单。实盘仍由网关推真实 tick，一般不会进这里。
        """
        for bar in bars.values():
            if bar.close_price <= 0:
                continue
            tick: TickData = self._bar_to_tick(bar)
            # 与实盘 process_tick_event 对齐：先刷 last_prices 再进 on_tick
            self.context.last_prices[tick.vt_symbol] = tick.last_price
            self.on_tick(tick)

    def _bar_to_tick(self, bar: BarData) -> TickData:
        """Bar → 合成 Tick：last=收盘价；跨日时用上一交易日最后收盘作 pre_close。"""
        vt_symbol: str = bar.vt_symbol
        day: str = bar.datetime.strftime("%Y%m%d")
        if self._bar_day.get(vt_symbol) != day:
            if vt_symbol in self._last_bar_close:
                self._day_pre_close[vt_symbol] = self._last_bar_close[vt_symbol]
            self._bar_day[vt_symbol] = day

        tick: TickData = TickData(
            symbol=bar.symbol,
            exchange=bar.exchange,
            datetime=bar.datetime,
            name="",
            last_price=bar.close_price,
            open_price=bar.open_price,
            high_price=bar.high_price,
            low_price=bar.low_price,
            volume=bar.volume,
            turnover=bar.turnover,
            open_interest=bar.open_interest,
            pre_close=self._day_pre_close.get(vt_symbol, 0.0),
            gateway_name=bar.gateway_name,
        )
        self._last_bar_close[vt_symbol] = bar.close_price
        return tick

    def update_trade(self, trade: TradeData) -> None:
        """成交数据更新：维护开仓价，平仓后清理止盈追踪，推送企业微信通知"""
        super().update_trade(trade)

        vt_symbol: str = trade.vt_symbol
        tracking_changed: bool = False
        if trade.direction == Direction.LONG:
            # 建仓成交（成交前仓位为 0）：用实际成交价确定开仓价，替代下单时的触发价近似。
            # 建仓之后开仓价不再被任何事件改动（分笔成交、加仓、经纪商持仓回报都不动）：
            # 涨跌比例全部以这一次确定的开仓价为准，这是减半/清仓/止损判定的唯一基准。
            pos_before: int = self.get_pos(vt_symbol) - int(trade.volume)
            if pos_before <= 0:
                self.entry_prices[vt_symbol] = trade.price
                self.max_profit_pct[vt_symbol] = 0.0
                tracking_changed = True
        else:
            # 离场冷却：任何卖出成交（止损 / 情绪离场 / 止盈 / 减半）都登记禁入截止日——
            # 至少锁"离场当天不再买入"；亏损离场（成交价低于开仓价）额外锁 COOLDOWN_DAYS 天。
            # 用成交价判断盈亏，此刻 entry_prices 尚未被下面的归零清理移除
            days: int = self.COOLDOWN_DAYS if self._is_loss_exit(vt_symbol, trade.price) else 0
            if self._record_cooldown(vt_symbol, trade.datetime, days):
                tracking_changed = True

            # 平仓后仓位归零则清理追踪；再见拉升要等禁入期过去后才能再进
            if self.get_pos(vt_symbol) <= 0:
                if vt_symbol in self.entry_prices or vt_symbol in self.max_profit_pct:
                    self.entry_prices.pop(vt_symbol, None)
                    self.max_profit_pct.pop(vt_symbol, None)
                    tracking_changed = True
                self.entered.discard(vt_symbol)

        if tracking_changed:
            self._sync_tracking_state()

        name: str = self._get_symbol_name(vt_symbol)
        direction: str = trade.direction.value if trade.direction else ""
        offset: str = trade.offset.value if trade.offset else ""
        self.send_wecom(
            f"成交通知 {vt_symbol}({name}) 方向 {direction} 开平 {offset} "
            f"价格 {trade.price:.2f} 数量 {trade.volume}"
        )

    def update_order(self, order: OrderData) -> None:
        """委托数据更新：维护卖出委托监控，并推送关键状态通知"""
        super().update_order(order)

        # 委托终结（全部成交/撤单/拒单）即去掉卖出委托监控
        self.sell_monitor.update_order(order)

        # 只推撤单/拒单：全部成交由 update_trade 的成交通知逐笔覆盖，
        # 再推一条"委托全部成交"只是重复消息
        if order.status not in {Status.CANCELLED, Status.REJECTED}:
            return

        name: str = self._get_symbol_name(order.vt_symbol)
        direction: str = order.direction.value if order.direction else ""
        offset: str = order.offset.value if order.offset else ""
        status: str = order.status.value if order.status else ""
        self.send_wecom(
            f"委托通知 {order.vt_symbol}({name}) 状态 {status} 方向 {direction} "
            f"开平 {offset} 价格 {order.price:.2f} 委托 {order.volume} 成交 {order.traded}"
        )

    def get_day_subscribe_symbols(self, day: date) -> set[str]:
        """回测预取：``day`` 对应选股池（前一选股日成分），不含持仓。"""
        return self._pool_vt_symbols_for_asof(day)

    def refresh_universe(self) -> None:
        """每日刷新标的池：按前一交易日查库取当日成分 → 订阅新标的 → 退订不在池中且无持仓的旧标的

        DB 数据按前一交易日生成（screening 基于前一交易日收盘价），因此取数日期
        取前一交易日（策略查 ``stock_near_ma`` 的 MAX(trade_date)）。
        若前一交易日查不到数据，不做任何订阅/退订处理，维持昨天的订阅数据（现有订阅保持不变）；
        此时若标的池为空（手工清过持久化数据 / 首次初始化），回退为当前订阅集合，
        避免空池让买入判定全天静默短路。
        """
        if self._get_sql_engine() is None:
            return

        # 记录本次尝试时间：查空/异常时不写 last_refresh_date，on_time 会按
        # REFRESH_RETRY_SEC 节流重试（09:15 后数据才落地的场景）
        self.last_refresh_attempt = self._now()

        # 取数日期：DB 数据按前一交易日生成，直接查前一交易日的行
        today: str = self._now().strftime("%Y%m%d")
        t_trade_date: datetime = self._now()
        trade_date: str = self._previous_trade_date()
        self.write_log(
            f"刷新-取前一交易日耗时 {(self._now() - t_trade_date).total_seconds():.2f}s "
            f"trade_date={trade_date}"
        )
        t_query: datetime = self._now()
        try:
            rows: list[dict] = self._load_pool_rows(trade_date)
            self.write_log(
                f"刷新-数据库查询耗时 {(self._now() - t_query).total_seconds():.2f}s "
                f"返回 {len(rows)} 行"
            )
        except Exception as exc:  # noqa: BLE001 - 查询失败写日志，不影响策略运行
            self.write_log(
                f"查询 {self.TABLE_NAME} 失败（耗时 "
                f"{(self._now() - t_query).total_seconds():.2f}s）：{exc}"
            )
            return

        # 清理已过禁入期的记录（截止日早于今天），避免持久化数据无限增长
        self.cooldown_dates = {
            symbol: end
            for symbol, end in self.cooldown_dates.items()
            if end >= today
        }
        if not rows:
            self.write_log(
                f"前一交易日(trade_date={trade_date})行业“{self.industry_name}”无数据，维持现有订阅"
                f"（{self.REFRESH_RETRY_SEC:.0f}s 后重试）"
            )
            # 池为空时回退到订阅集合，避免空池让全天买入判定静默短路
            self._fallback_pool_from_subscriptions()
            self.strategy_engine.sync_strategy_data(self)
            self.put_event()
            return

        # code -> vt_symbol 转换，过滤无法识别的；同时保留库表全行数据
        new_targets: dict[str, str] = {}
        new_universe: dict[str, dict] = {}
        for row in rows:
            code: str = str(row.get("code", "")).strip()
            name: str = str(row.get("name", "")).strip()
            vt_symbol: str = self._code_to_vt_symbol(code)
            if vt_symbol:
                new_targets[vt_symbol] = name
                new_universe[vt_symbol] = row

        if not new_targets:
            self.write_log("查询结果中没有有效标的，维持现有订阅")
            self.put_event()
            return

        new_set: set[str] = set(new_targets.keys())
        held_symbols: set[str] = {
            vt_symbol for vt_symbol, position in self.pos_data.items()
            if position != 0
        }
        required_subscriptions: set[str] = new_set | held_symbols

        # 新订阅：当日池以及策略已有持仓中尚未订阅的
        to_subscribe: list[str] = list(
            required_subscriptions - self.subscribed_symbols
        )
        if to_subscribe:
            self.strategy_engine.subscribe_symbols(self, to_subscribe)

        # 退订：已订阅但不在当日池、且无持仓、无挂单的（有持仓/挂单的不退）
        to_unsubscribe: list[str] = [
            vt_symbol for vt_symbol in (self.subscribed_symbols - new_set)
            if self.get_pos(vt_symbol) == 0
            and not self._has_active_order(vt_symbol)
        ]
        if to_unsubscribe:
            self.strategy_engine.unsubscribe_symbols(self, to_unsubscribe)
            # 清理已退订标的的买入/卖出子信号实例与已触发缓存
            for vt_symbol in to_unsubscribe:
                self.buy_signal.remove(vt_symbol)
                self.sell_signal.remove(vt_symbol)
                self.entered.discard(vt_symbol)

        # 更新状态
        self.subscribed_symbols = self.subscribed_symbols | required_subscriptions
        # 退订的从已订阅集合移除
        self.subscribed_symbols -= set(to_unsubscribe)
        self.target_symbols = new_targets
        self.universe_data = new_universe

        # 动态标的池变化后重新读取经纪商持仓，确保每个标的独立完成 T+1 同步。
        self.strategy_engine.init_t1_position(self)

        # 只有成功拿到当日池才标记今天已刷新：查空/异常路径不写，留待节流重试
        self.last_refresh_date = today

        self.write_log(
            f"标的池刷新完成：trade_date={trade_date} 行业“{self.industry_name}” "
            f"池内 {len(new_targets)} 只，"
            f"新订阅 {len(to_subscribe)} 只，退订 {len(to_unsubscribe)} 只"
        )
        self.strategy_engine.sync_strategy_data(self)
        self.put_event()

    def _refresh_boll_bands(self) -> None:
        """盘前刷新当日布林上轨：只算"当天可卖出的持仓"，整体替换 ``self.boll_up``。

        日线经 ``strategy_engine.query_bar_from_datafeed``（与 ``load_bar`` 同源接口；
        回测引擎同名方法读 DuckDB）。end 取策略时钟的前一自然日。取不到 / 不足
        ``boll_window`` / 价格异常则不上轨。

        取数失败只记日志，**绝不抛异常**：``call_strategy_func`` 会把异常当致命错误
        停掉整个策略。
        """
        targets: list[str] = [
            vt_symbol for vt_symbol, pos in self.pos_data.items()
            if pos > 0 and self.get_sellable(vt_symbol) > 0
        ]
        if not targets:
            self.boll_up = {}
            return

        t: datetime = self._now()
        end_dt: datetime = (t - timedelta(days=1)).replace(
            hour=23, minute=59, second=59, microsecond=0
        )
        start_dt: datetime = (t - timedelta(days=self.BOLL_LOOKBACK_DAYS)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )

        bands: dict[str, float] = {}
        empty: list[str] = []
        try:
            for vt_symbol in targets:
                symbol, exchange = extract_vt_symbol(vt_symbol)
                bars: list[BarData] = self.strategy_engine.query_bar_from_datafeed(
                    symbol, exchange, Interval.DAILY, start_dt, end_dt
                )
                up: float = self._boll_upper_from_bars(bars)
                if up > 0:
                    bands[vt_symbol] = up
                else:
                    empty.append(vt_symbol)
        except Exception as exc:  # noqa: BLE001 - 取数失败不影响策略运行
            self.boll_up = {}
            self.write_log(f"布林上轨取数失败，当日不启用该兜底止盈：{exc}")
            return

        self.boll_up = bands
        msg: str = (
            f"布林上轨刷新 {len(bands)}/{len(targets)} 只，"
            f"耗时 {(self._now() - t).total_seconds():.2f}s"
        )
        if empty:
            msg += f"，无上轨 {len(empty)} 只（{'、'.join(empty[:5])}）"
        self.write_log(msg)

    def _boll_upper_from_bars(self, bars: list[BarData]) -> float:
        """由日线 ``BarData`` 收盘价算布林上轨；样本不足或价格异常返回 0。"""
        if not bars:
            return 0.0
        closes = np.asarray(
            [float(bar.close_price) for bar in bars], dtype=float
        )[-self.boll_window:]
        return self._boll_upper_closes(closes)

    def _boll_upper_closes(self, closes: np.ndarray) -> float:
        """与 ``ArrayManager.boll`` 同口径：均值 + boll_dev × 总体标准差（ddof=0）。"""
        if closes.size < self.boll_window:
            return 0.0
        if not np.isfinite(closes).all() or (closes <= 0).any():
            return 0.0
        return float(closes.mean()) + self.boll_dev * float(closes.std(ddof=0))

    @staticmethod
    def _vt_symbol_to_code(vt_symbol: str) -> str:
        """vnpy vt_symbol（如 600000.SSE）转大 QMT 代码（如 600000.SH）；无法识别返回空串。"""
        symbol, dot, exchange_value = vt_symbol.rpartition(".")
        if not dot:
            return ""
        suffix: str | None = EXCHANGE_CODE_SUFFIX.get(exchange_value)
        if suffix is None:
            return ""
        return f"{symbol}{suffix}"

    def _get_sql_engine(self, *, log_missing: bool = True) -> any:
        """获取 SqlApp 引擎，取不到时可选写日志返回 None。"""
        sql_engine = self.strategy_engine.main_engine.get_engine(SQLAPP_NAME)
        if sql_engine is None and log_missing:
            self.write_log(f"未加载 SqlApp（{SQLAPP_NAME}），无法刷新标的池")
        return sql_engine

    def _has_active_order(self, vt_symbol: str) -> bool:
        """该标的是否仍有未完成委托（退订前需保留）。"""
        for vt_orderid in self.active_orderids:
            order = self.orders.get(vt_orderid)
            if order is not None and order.vt_symbol == vt_symbol:
                return True
        return False

    def _resolve_pool_trade_date(self, asof_str: str) -> str:
        """严格小于 asof、且限定本行业的最大选股日；查不到返回空串。"""
        sql_engine = self._get_sql_engine(log_missing=False)
        if sql_engine is None:
            return ""
        try:
            sector: str = str(self.industry_name or "").strip()
            if sector:
                value = sql_engine.scalar(
                    f"SELECT MAX(trade_date) FROM {self.TABLE_NAME} "
                    f"WHERE sector_name = ? AND trade_date < ?",
                    (sector, asof_str),
                )
            else:
                value = sql_engine.scalar(
                    f"SELECT MAX(trade_date) FROM {self.TABLE_NAME} "
                    f"WHERE trade_date < ?",
                    (asof_str,),
                )
            return str(value) if value else ""
        except Exception as exc:  # noqa: BLE001
            self.write_log(f"查选股表取前一交易日失败：{exc}")
            return ""

    def _load_pool_rows(self, trade_date: str) -> list[dict]:
        """按行业 + 选股日读取 stock_near_ma 全行。"""
        sql_engine = self._get_sql_engine(log_missing=False)
        if sql_engine is None or not trade_date:
            return []
        sector: str = self.industry_name.replace("'", "''")
        sql: str = (
            f"SELECT trade_date, sector_name, code, name, close, high52w, "
            f"score, near_dates, near_days, near_values "
            f"FROM {self.TABLE_NAME} "
            f"WHERE sector_name = '{sector}' AND trade_date = '{trade_date}'"
        )
        return list(sql_engine.query_all(sql) or [])

    def _pool_vt_symbols_for_asof(self, asof: date | datetime) -> set[str]:
        """会话日 asof 对应选股池（前一选股日成分）的 vt_symbol 集合。"""
        if isinstance(asof, datetime):
            asof_str: str = asof.strftime("%Y%m%d")
        else:
            asof_str = asof.strftime("%Y%m%d")
        trade_date: str = self._resolve_pool_trade_date(asof_str)
        if not trade_date:
            return set()
        try:
            rows: list[dict] = self._load_pool_rows(trade_date)
        except Exception as exc:  # noqa: BLE001
            self.write_log(f"取选股池失败 asof={asof_str}：{exc}")
            return set()
        pool: set[str] = set()
        for row in rows:
            vt_symbol: str = self._code_to_vt_symbol(str(row.get("code", "")))
            if vt_symbol:
                pool.add(vt_symbol)
        return pool

    def _previous_trade_date(self) -> str:
        """前一交易日（严格小于策略时钟「今天」、且限定本行业的最大选股日）。

        与 ``get_day_subscribe_symbols`` / 回测预取同口径（按 sector_name 过滤）。
        无引擎/无行时回退跳过周末。
        """
        asof: datetime = self._now()
        asof_str: str = asof.strftime("%Y%m%d")
        value: str = self._resolve_pool_trade_date(asof_str)
        if value:
            return value
        d: datetime = asof - timedelta(days=1)
        while d.weekday() >= 5:
            d -= timedelta(days=1)
        return d.strftime("%Y%m%d")

    @staticmethod
    def _code_to_vt_symbol(code: str) -> str:
        """xtquant 代码（如 000001.SZ）转 vnpy vt_symbol（如 000001.SZSE）"""
        for suffix, exchange in CODE_SUFFIX_EXCHANGE.items():
            if code.endswith(suffix):
                symbol: str = code[:-len(suffix)]
                return f"{symbol}.{exchange.value}"
        return ""
