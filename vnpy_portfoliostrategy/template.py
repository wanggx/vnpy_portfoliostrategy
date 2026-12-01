from __future__ import annotations

from abc import ABC, abstractmethod
from copy import copy
from collections import defaultdict
from collections.abc import Callable
from datetime import date, datetime, time, timedelta
from typing import Any, cast

from vnpy.trader.constant import Interval, Direction, Offset, OrderType
from vnpy.trader.object import BarData, TickData, OrderData, TradeData, AccountData

from .base import EngineType


# 资金/派生字段名：并入 get_variables 用于界面展示，但持久化时剔除（重启由账户事件重建）
CONTEXT_FUND_FIELDS: tuple = (
    "balance", "available", "frozen", "deployed_cash", "market_value", "pnl"
)

# 交易日开/收盘默认锚点（A 股：集合竞价开始 / 收盘后清理窗口）
TRADING_OPEN_TIME: time = time(9, 15)
TRADING_CLOSE_TIME: time = time(15, 15)


def _is_json_safe(value) -> bool:
    """是否可 JSON 序列化（bool/int/float/str/None/list/dict 递归判定）。"""
    if value is None or isinstance(value, (bool, int, float, str)):
        return True
    if isinstance(value, (list, tuple)):
        return all(_is_json_safe(v) for v in value)
    if isinstance(value, dict):
        return all(isinstance(k, str) and _is_json_safe(v) for k, v in value.items())
    return False


class StrategyContext:
    """组合策略运行上下文：聚合账户资金等通用状态，并提供 extra_data 扩展区。

    作为 ``StrategyTemplate`` 的属性存在（``strategy.context``）。资金字段
    （``balance / available / frozen``）由引擎在账户事件时同步；``deployed_cash`` /
    ``market_value`` / ``pnl`` 为派生值，``refresh()`` 现算；``extra_data`` 为策略
    独特变量（任意结构，JSON-safe 部分随策略持久化）。
    """

    def __init__(self, strategy: StrategyTemplate) -> None:
        """构造函数：绑定所属策略。"""
        self.strategy: StrategyTemplate = strategy

        # 账户资金（引擎在账户事件时同步；重启重建）
        self.account_id: str = ""
        self.gateway_name: str = ""
        self.balance: float = 0.0        # 总资产/权益
        self.available: float = 0.0      # 可用资金
        self.frozen: float = 0.0         # 冻结资金

        # 派生值（refresh() 现算）
        self.deployed_cash: float = 0.0  # 已占用资金：持仓成本 + 在途买单
        self.market_value: float = 0.0   # 持仓市值（最新价 × 持仓量）
        self.pnl: float = 0.0            # 浮动盈亏：市值 - 成本

        # 最新价缓存（引擎 process_tick_event 时写入，仅运行时，不落盘）
        self.last_prices: dict[str, float] = {}

        # 策略独特变量扩展区（任意结构，JSON-safe 部分随策略持久化）
        self.extra_data: dict = {}

        # 阶段四：统一情绪上下文（实盘 LiveSentimentContext / 回测 ReplaySentimentContext）。
        # 引擎/回测入口注入；策略源文件不直接读它，由信号器经 _get_context 查找链解析。
        self.sentiment: Any = None

    def update_account(self, account: AccountData) -> None:
        """用账户回报更新资金字段。"""
        self.account_id = account.accountid
        self.gateway_name = account.gateway_name
        self.balance = account.balance
        self.available = account.available
        self.frozen = account.frozen

    # ------------------------------------------------------------------
    # 只读聚合（透传 strategy）
    # ------------------------------------------------------------------
    @property
    def pos(self) -> dict:
        """实际持仓（vt_symbol -> volume）。"""
        return self.strategy.pos_data

    @property
    def orders(self) -> dict:
        """委托缓存（vt_orderid -> OrderData）。"""
        return self.strategy.orders

    @property
    def active_orderids(self) -> set:
        """活动委托号集合。"""
        return self.strategy.active_orderids

    def get_pos(self, vt_symbol: str) -> int:
        """查询当前持仓。"""
        return self.strategy.get_pos(vt_symbol)

    def get_sellable(self, vt_symbol: str) -> int:
        """查询可卖量。"""
        return self.strategy.get_sellable(vt_symbol)

    def get_pos_price(self, vt_symbol: str) -> float:
        """查询经纪商持仓均价。"""
        return self.strategy.get_pos_price(vt_symbol)

    def has_active_order(self, vt_symbol: str) -> bool:
        """该标的是否存在在途（未成交/部分成交）委托。"""
        for vt_orderid in self.active_orderids:
            order = self.orders.get(vt_orderid)
            if order is not None and order.vt_symbol == vt_symbol:
                return True
        return False

    # ------------------------------------------------------------------
    # 派生字段现算
    # ------------------------------------------------------------------
    def refresh(self) -> None:
        """现算派生字段：deployed_cash / market_value / pnl。"""
        s = self.strategy
        deployed: float = 0.0
        market_value: float = 0.0
        cost: float = 0.0

        for vt_symbol, position in s.pos_data.items():
            if position <= 0:
                continue
            entry: float = getattr(s, "entry_prices", {}).get(vt_symbol, 0.0)
            entry = entry or s.get_pos_price(vt_symbol)
            cost += position * entry
            last: float = self.last_prices.get(vt_symbol, 0.0) or entry
            market_value += position * last

        # 在途买单未成交部分占用（已成交部分已计入持仓）
        for vt_orderid in s.active_orderids:
            order = s.orders.get(vt_orderid)
            if order is None or order.direction != Direction.LONG:
                continue
            remaining: float = max(order.volume - order.traded, 0)
            deployed += remaining * order.price

        self.deployed_cash = deployed + cost
        self.market_value = market_value
        self.pnl = market_value - cost

    # ------------------------------------------------------------------
    # 展示与持久化
    # ------------------------------------------------------------------
    def fund_fields(self) -> dict:
        """资金与派生字段快照（供界面展示；不入持久化）。"""
        self.refresh()
        return {
            "balance": self.balance,
            "available": self.available,
            "frozen": self.frozen,
            "deployed_cash": self.deployed_cash,
            "market_value": self.market_value,
            "pnl": self.pnl,
        }

    def serializable_extra_data(self) -> dict:
        """extra_data 的 JSON-safe 子集（随策略落盘）。"""
        return {
            key: value for key, value in self.extra_data.items()
            if _is_json_safe(value)
        }


class StrategyTemplate(ABC):
    """组合策略模板"""

    author: str = ""
    # T+1 开关：True=A 股 T+1（仅可卖昨仓），False=期货 T+0（可卖全部持仓）。
    # 由策略子类在类属性上设定（参考 vnpy_ctastrategy）；T+1 持仓与可卖量
    # 由引擎从经纪商持仓回报同步，并在下单/撤单/成交时维护冻结量。
    t1: bool = False
    parameters: list = ["t1"]
    variables: list = []

    def __init__(
        self,
        strategy_engine: Any,
        strategy_name: str,
        vt_symbols: list[str],
        setting: dict
    ) -> None:
        """构造函数"""
        self.strategy_engine: Any = strategy_engine
        self.strategy_name: str = strategy_name
        self.vt_symbols: list[str] = vt_symbols

        # 状态控制变量
        self.inited: bool = False
        self.trading: bool = False

        # 开/收盘时刻回调：默认 offset=0 → on_trading_open(09:15) / on_trading_close(15:15)。
        # change_open / change_close 按秒偏移注册；同 offset 再注册则覆盖。
        self._open_hooks: dict[int, Callable[[], None]] = {0: self.on_trading_open}
        self._close_hooks: dict[int, Callable[[], None]] = {0: self.on_trading_close}
        # 已成功触发：(YYYYMMDD, "open"|"close", offset_sec)
        self._session_hook_fired: set[tuple[str, str, int]] = set()

        # 持仓数据字典
        self.pos_data: dict[str, int] = defaultdict(int)        # 实际持仓
        self.pos_price_data: dict[str, float] = {}              # 经纪商持仓均价
        self.target_data: dict[str, int] = defaultdict(int)     # 目标持仓

        # T+1 持仓管理（参考 vnpy_ctastrategy）：
        # yd_pos_data 昨仓（T+1 可卖）、td_pos_data 今仓（T+1 不可卖）、
        # sell_frozen_data 已发起卖出委托的冻结量；position_synced 是否已从
        # 经纪商持仓回报同步。T+0 策略这些字段保持 0/False，可卖量等于持仓。
        self.yd_pos_data: dict[str, int] = defaultdict(int)
        self.td_pos_data: dict[str, int] = defaultdict(int)
        self.sell_frozen_data: dict[str, int] = defaultdict(int)
        self.position_synced: bool = False
        self.position_synced_symbols: set[str] = set()

        # 委托缓存容器
        self.orders: dict[str, OrderData] = {}
        self.active_orderids: set[str] = set()

        # 策略运行上下文：聚合资金 + extra_data，统一供信号/策略逻辑访问
        self.context: StrategyContext = StrategyContext(self)

        # 复制变量名列表，插入默认变量内容
        self.variables: list = copy(self.variables)
        self.variables.insert(0, "inited")
        self.variables.insert(1, "trading")
        self.variables.insert(2, "pos_data")
        self.variables.insert(3, "pos_price_data")
        self.variables.insert(4, "target_data")
        self.variables.insert(5, "yd_pos_data")
        self.variables.insert(6, "td_pos_data")
        self.variables.insert(7, "sell_frozen_data")
        self.variables.insert(8, "position_synced")

        # 设置策略参数
        self.update_setting(setting)

    def update_setting(self, setting: dict) -> None:
        """设置策略参数"""
        for name in self.get_class_parameter_names():
            if name in setting:
                setattr(self, name, setting[name])

    @classmethod
    def get_class_parameter_names(cls) -> list:
        """查取参数名列表（含基类 t1 等公共参数）"""
        parameters: list = copy(cls.parameters)
        if "t1" not in parameters:
            parameters.insert(0, "t1")
        return parameters

    @classmethod
    def get_class_parameters(cls) -> dict:
        """查取策略默认参数"""
        class_parameters: dict = {}
        for name in cls.get_class_parameter_names():
            class_parameters[name] = getattr(cls, name)
        return class_parameters

    def get_parameters(self) -> dict:
        """查询策略参数"""
        strategy_parameters: dict = {}
        for name in self.get_class_parameter_names():
            strategy_parameters[name] = getattr(self, name)
        return strategy_parameters

    def get_variables(self) -> dict:
        """查询策略变量

        除 ``variables`` 名单外，并入资金/派生字段（仅展示）与 extra_data 的
        JSON-safe 部分（随策略持久化）；资金字段在持久化时由引擎剔除。
        """
        strategy_variables: dict = {}
        for name in self.variables:
            strategy_variables[name] = getattr(self, name)
        strategy_variables.update(self.context.fund_fields())
        strategy_variables["extra_data"] = self.context.serializable_extra_data()
        return strategy_variables

    def get_data(self) -> dict:
        """查询策略状态数据"""
        strategy_data: dict = {
            "strategy_name": self.strategy_name,
            "vt_symbols": self.vt_symbols,
            "class_name": self.__class__.__name__,
            "author": self.author,
            "parameters": self.get_parameters(),
            "variables": self.get_variables(),
        }
        return strategy_data

    @abstractmethod
    def on_init(self) -> None:
        """策略初始化回调"""
        return

    def on_start(self) -> None:
        """策略启动回调"""
        return

    def on_stop(self) -> None:
        """策略停止回调"""
        return

    def change_open(self, offset: int, callback: Callable[[], None]) -> None:
        """相对开盘锚点 ``TRADING_OPEN_TIME``（09:15）注册回调，偏移单位为秒。

        未调用时默认 ``offset=0`` → ``on_trading_open``。同 ``offset`` 再注册则覆盖。
        负值表示开盘前（如 ``-600`` → 09:05），正值表示开盘后。
        """
        self._open_hooks[int(offset)] = callback

    def change_close(self, offset: int, callback: Callable[[], None]) -> None:
        """相对收盘锚点 ``TRADING_CLOSE_TIME``（15:15）注册回调，偏移单位为秒。

        未调用时默认 ``offset=0`` → ``on_trading_close``。同 ``offset`` 再注册则覆盖。
        """
        self._close_hooks[int(offset)] = callback

    def on_trading_open(self) -> None:
        """默认开盘回调（09:15）。未 ``change_open(0, ...)`` 时由 ``on_time`` 触发。"""
        return

    def on_trading_close(self) -> None:
        """默认收盘回调（15:15）。未 ``change_close(0, ...)`` 时由 ``on_time`` 触发。"""
        return

    def on_time(self) -> None:
        """时钟回调：实盘由 ``EVENT_TIMER`` 约每秒调用；回测由引擎推进时间时调用。

        回测在本根 K 线撮合之前调用。卖出监控若在这里先撤掉已超时的单，
        这根 K 线就不会再成交它，随后 ``on_bars`` 按当时条件重新卖。
        """
        monitor = getattr(self, "sell_monitor", None)
        if monitor is not None:
            # 只用引擎行情时钟。没有行情时间就不动，避免用墙钟把超时算短或算长。
            clock = getattr(self.strategy_engine, "datetime", None)
            if isinstance(clock, datetime) and clock.year > 1970:
                monitor.check(clock)
        self._fire_due_session_hooks()

    def iter_session_hook_datetimes(self, day: date) -> list[datetime]:
        """返回 ``day`` 上全部已注册开/收盘钩子的计划时刻（已排序）。"""
        times: list[datetime] = []
        for offset in self._open_hooks:
            times.append(self._session_anchor_datetime(day, TRADING_OPEN_TIME, int(offset)))
        for offset in self._close_hooks:
            times.append(self._session_anchor_datetime(day, TRADING_CLOSE_TIME, int(offset)))
        return sorted(times)

    def _session_now(self) -> datetime:
        """策略时钟：回测用引擎 ``datetime``，实盘用墙钟。"""
        dt = getattr(self.strategy_engine, "datetime", None)
        return dt if isinstance(dt, datetime) else datetime.now()

    def _session_anchor_datetime(
        self,
        day: date,
        anchor: time,
        offset_sec: int,
    ) -> datetime:
        """锚点时刻 + 秒偏移；与当前策略时钟的 tzinfo 对齐，避免 naive/aware 混比。"""
        scheduled: datetime = datetime.combine(day, anchor) + timedelta(seconds=offset_sec)
        now: datetime = self._session_now()
        if now.tzinfo is not None and scheduled.tzinfo is None:
            scheduled = scheduled.replace(tzinfo=now.tzinfo)
        elif now.tzinfo is None and scheduled.tzinfo is not None:
            scheduled = scheduled.replace(tzinfo=None)
        return scheduled

    def _fire_due_session_hooks(self) -> None:
        """触发所有 ``计划时刻 <= 当前时钟`` 且本日尚未成功执行过的开/收盘钩子。"""
        now: datetime = self._session_now()
        day_key: str = now.strftime("%Y%m%d")
        day: date = now.date()

        for kind, hooks, anchor in (
            ("open", self._open_hooks, TRADING_OPEN_TIME),
            ("close", self._close_hooks, TRADING_CLOSE_TIME),
        ):
            for offset, callback in list(hooks.items()):
                key: tuple[str, str, int] = (day_key, kind, int(offset))
                if key in self._session_hook_fired:
                    continue
                scheduled: datetime = self._session_anchor_datetime(day, anchor, int(offset))
                # 双保险：时钟与计划时刻一侧带时区时再对齐一次
                if now.tzinfo is not None and scheduled.tzinfo is None:
                    scheduled = scheduled.replace(tzinfo=now.tzinfo)
                elif now.tzinfo is None and scheduled.tzinfo is not None:
                    now = now.replace(tzinfo=scheduled.tzinfo)
                if now < scheduled:
                    continue
                callback()
                self._session_hook_fired.add(key)

    def on_tick(self, tick: TickData) -> None:
        """行情推送回调"""
        return

    @abstractmethod
    def on_bars(self, bars: dict[str, BarData]) -> None:
        """K线切片回调"""
        return

    def update_trade(self, trade: TradeData) -> None:
        """成交数据更新"""
        if trade.direction == Direction.LONG:
            self.pos_data[trade.vt_symbol] += trade.volume
            if self.t1:
                # 开仓计入今仓（T+1 当日不可卖）
                self.td_pos_data[trade.vt_symbol] += trade.volume
        else:
            self.pos_data[trade.vt_symbol] -= trade.volume
            if self.t1:
                # 平仓消耗昨仓；冻结量由引擎在成交回报时释放
                self.yd_pos_data[trade.vt_symbol] = max(
                    self.yd_pos_data[trade.vt_symbol] - trade.volume, 0
                )

    def get_sellable(self, vt_symbol: str) -> int:
        """查询可卖量

        T+1：昨仓减去卖出冻结；T+0：当前持仓。卖出冻结由引擎在发起卖出委托时
        增加、在撤单/成交回报时释放，避免在成交回报到达前重复下单超卖。
        """
        if self.t1:
            return max(
                self.yd_pos_data.get(vt_symbol, 0)
                - self.sell_frozen_data.get(vt_symbol, 0),
                0
            )
        return self.pos_data.get(vt_symbol, 0)

    def sync_t1_position(
        self,
        vt_symbol: str,
        volume: float,
        yd_volume: float,
        price: float = 0,
    ) -> None:
        """从经纪商持仓回报同步 T+1 昨/今仓

        ``yd_volume`` 取经纪商返回的当前可卖量。加回本策略已冻结的卖单量后作为
        昨仓基数，避免经纪商回报已扣冻结量、策略本地又重复扣减。引擎在持仓事件
        与初始化查询时调用。

        ``price`` 为经纪商持仓均价，写入 ``pos_price_data``；空仓时清除对应记录。
        """
        position: int = int(volume)
        local_frozen: int = int(self.sell_frozen_data.get(vt_symbol, 0))
        yesterday_position: int = min(int(yd_volume) + local_frozen, position)

        self.pos_data[vt_symbol] = position
        self.yd_pos_data[vt_symbol] = yesterday_position
        self.td_pos_data[vt_symbol] = max(position - yesterday_position, 0)
        if position > 0:
            if price > 0:
                self.pos_price_data[vt_symbol] = price
        else:
            self.pos_price_data.pop(vt_symbol, None)
        self.position_synced_symbols.add(vt_symbol)
        self.position_synced = True

    def get_pos_price(self, vt_symbol: str) -> float:
        """查询经纪商同步的持仓均价"""
        return self.pos_price_data.get(vt_symbol, 0.0)

    def is_position_synced(self, vt_symbol: str) -> bool:
        """查询指定标的的 T+1 持仓是否已同步"""
        return vt_symbol in self.position_synced_symbols

    def update_order(self, order: OrderData) -> None:
        """委托数据更新"""
        self.orders[order.vt_orderid] = order

        if not order.is_active() and order.vt_orderid in self.active_orderids:
            self.active_orderids.remove(order.vt_orderid)

    def buy(self, vt_symbol: str, price: float, volume: float, lock: bool = False, net: bool = False, mark: str = "", order_type: OrderType = OrderType.LIMIT) -> list[str]:
        """买入开仓"""
        return self.send_order(vt_symbol, Direction.LONG, Offset.OPEN, price, volume, lock, net, mark, order_type)

    def sell(self, vt_symbol: str, price: float, volume: float, lock: bool = False, net: bool = False, mark: str = "") -> list[str]:
        """卖出平仓"""
        return self.send_order(vt_symbol, Direction.SHORT, Offset.CLOSE, price, volume, lock, net, mark)

    def short(self, vt_symbol: str, price: float, volume: float, lock: bool = False, net: bool = False, mark: str = "") -> list[str]:
        """卖出开仓"""
        return self.send_order(vt_symbol, Direction.SHORT, Offset.OPEN, price, volume, lock, net, mark)

    def cover(self, vt_symbol: str, price: float, volume: float, lock: bool = False, net: bool = False, mark: str = "") -> list[str]:
        """买入平仓"""
        return self.send_order(vt_symbol, Direction.LONG, Offset.CLOSE, price, volume, lock, net, mark)

    def send_order(
        self,
        vt_symbol: str,
        direction: Direction,
        offset: Offset,
        price: float,
        volume: float,
        lock: bool = False,
        net: bool = False,
        mark: str = "",
        order_type: OrderType = OrderType.LIMIT,
    ) -> list[str]:
        """发送委托"""
        if self.trading:
            vt_orderids: list = self.strategy_engine.send_order(
                self, vt_symbol, direction, offset, price, volume, lock, net, mark, order_type
            )

            for vt_orderid in vt_orderids:
                self.active_orderids.add(vt_orderid)

            return vt_orderids
        else:
            return []

    @staticmethod
    def get_order_mark(order: OrderData) -> str:
        """获取委托的触发标记（mark）"""
        return order.mark

    def cancel_order(self, vt_orderid: str) -> None:
        """撤销委托"""
        if self.trading:
            self.strategy_engine.cancel_order(self, vt_orderid)

    def cancel_all(self) -> None:
        """全撤活动委托"""
        for vt_orderid in list(self.active_orderids):
            self.cancel_order(vt_orderid)

    def get_pos(self, vt_symbol: str) -> int:
        """查询当前持仓"""
        return self.pos_data.get(vt_symbol, 0)

    def get_target(self, vt_symbol: str) -> int:
        """查询目标仓位"""
        return self.target_data[vt_symbol]

    def set_target(self, vt_symbol: str, target: int) -> None:
        """设置目标仓位"""
        self.target_data[vt_symbol] = target

    def rebalance_portfolio(self, bars: dict[str, BarData]) -> None:
        """基于目标执行调仓交易"""
        self.cancel_all()

        # 只发出当前K线切片有行情的合约的委托
        for vt_symbol, bar in bars.items():
            # 计算仓差
            target: int = self.get_target(vt_symbol)
            pos: int = self.get_pos(vt_symbol)
            diff: int = target - pos

            # 多头
            if diff > 0:
                # 计算多头委托价
                order_price: float = self.calculate_price(
                    vt_symbol,
                    Direction.LONG,
                    bar.close_price
                )

                # 计算买平和买开数量
                cover_volume: int = 0
                buy_volume: int = 0

                if pos < 0:
                    cover_volume = min(diff, abs(pos))
                    buy_volume = diff - cover_volume
                else:
                    buy_volume = diff

                # 发出对应委托
                if cover_volume:
                    self.cover(vt_symbol, order_price, cover_volume)

                if buy_volume:
                    self.buy(vt_symbol, order_price, buy_volume)
            # 空头
            elif diff < 0:
                # 计算空头委托价
                order_price = self.calculate_price(
                    vt_symbol,
                    Direction.SHORT,
                    bar.close_price
                )

                # 计算卖平和卖开数量
                sell_volume: int = 0
                short_volume: int = 0

                if pos > 0:
                    sell_volume = min(abs(diff), pos)
                    short_volume = abs(diff) - sell_volume
                else:
                    short_volume = abs(diff)

                # 发出对应委托
                if sell_volume:
                    self.sell(vt_symbol, order_price, sell_volume)

                if short_volume:
                    self.short(vt_symbol, order_price, short_volume)

    def calculate_price(
        self,
        vt_symbol: str,
        direction: Direction,
        reference: float
    ) -> float:
        """计算调仓委托价格（支持按需重载实现）"""
        return reference

    def get_order(self, vt_orderid: str) -> OrderData | None:
        """查询委托数据"""
        return self.orders.get(vt_orderid, None)

    def get_all_active_orderids(self) -> list[str]:
        """获取全部活动状态的委托号"""
        return list(self.active_orderids)

    def write_log(self, msg: str) -> None:
        """记录日志"""
        self.strategy_engine.write_log(msg, self)

    def get_engine_type(self) -> EngineType:
        """查询引擎类型"""
        return cast(EngineType, self.strategy_engine.get_engine_type())

    def uses_own_cash_limit(self) -> bool:
        """实盘才用策略自己的资金上限。回测只由引擎初始资金决定能不能买。"""
        return self.get_engine_type() != EngineType.BACKTESTING

    def get_pricetick(self, vt_symbol: str) -> float:
        """查询合约最小价格跳动"""
        return cast(float, self.strategy_engine.get_pricetick(self, vt_symbol))

    def get_size(self, vt_symbol: str) -> int:
        """查询合约乘数"""
        return cast(int, self.strategy_engine.get_size(self, vt_symbol))

    def load_bars(self, days: int, interval: Interval = Interval.MINUTE) -> None:
        """加载历史K线数据来执行初始化"""
        self.strategy_engine.load_bars(self, days, interval)

    def put_event(self) -> None:
        """推送策略数据更新事件"""
        if self.inited:
            self.strategy_engine.put_strategy_event(self)

    def send_notification(self, msg: str) -> None:
        """通过已配置渠道推送通知"""
        if self.inited:
            self.strategy_engine.send_notification(msg, self)

    send_email = send_notification

    def send_wecom(self, msg: str) -> None:
        """通过企业微信推送消息"""
        if self.inited:
            self.strategy_engine.send_wecom(msg, self)

    def sync_data(self) -> None:
        """同步策略状态数据到文件

        初始化完成后即允许落盘（不再要求 ``trading``）：初始化阶段写入的开仓价 /
        最大收益 / 冷却日同样需要持久化，只在 ``trading`` 时写会在"初始化但未启动"
        的窗口里静默丢状态。``on_init`` 阶段 ``inited`` 仍为 False，因此不会覆盖
        待恢复的历史数据（引擎在 ``on_init`` 返回后才回填 variables）。
        """
        if self.inited:
            self.strategy_engine.sync_strategy_data(self)
