"""监控名单买入信号。当前只启用爆量上涨。

窗口拉升、相对昨收、行业情绪的类都还在，只是没有挂进买入链。
爆量上涨要求这一笔成交量放大，并且相对近 N 笔最低价的涨幅达到配置。
价跌、持平或涨幅不够都不买。

买入链尾：``BuyPlanSubSignal`` 补数量/价格，``CashGateSubSignal`` 按 ``max_cash``
限制总占用（``pos_data`` 派生的 ``deployed_cash`` = 持仓成本 + 在途买单）；
回测不启用该上限。
"""

from __future__ import annotations

from collections import deque
from statistics import median

from vnpy.trader.object import BarData, TickData

from vnpy_portfoliostrategy.signals.base import (
    SignalAggregator,
    SignalResult,
    SignalType,
    SubSignal,
)
from vnpy_portfoliostrategy.signals.sentiment_signals import (
    SectorBuySignal,
    format_market_context,
    format_sentiment_context,
)


def _listed(strategy, vt_symbol: str, tick: TickData) -> bool:
    """在当天名单里，且最新价有效。"""
    if vt_symbol not in strategy.target_names:
        return False
    return bool(tick.last_price and tick.last_price > 0)


class WindowSurgeSubSignal(SubSignal):
    """窗口拉升。

    只保留最近 ``surge_window`` 秒（默认 300）里的最新价。窗口里最早一笔到
    当前这一笔不足 ``MIN_SURGE_SPAN`` 秒（默认 180）时不判断，避免刚订阅或
    窗口被裁短后，一两笔跳动就当成拉升。

    涨幅 = (最新价 - 窗口内最低价) / 窗口内最低价。
    最低价只取大于 0 的价格。涨幅达到 ``window_gain_pct``（默认 3%）才买入。
    """

    def __init__(self, vt_symbol: str, strategy) -> None:
        super().__init__(vt_symbol, strategy)
        self.window: deque = deque()
        self._result = SignalResult()

    def on_tick(self, tick: TickData, prev: SignalResult) -> SignalResult:
        strategy = self.strategy
        if not _listed(strategy, self.vt_symbol, tick):
            self._result = SignalResult()
            return self._result

        # 先收下这一笔，再丢掉早于窗口的样本。窗口按行情时间，不按本地时钟。
        self.window.append((tick.datetime, tick.last_price))
        while self.window and (tick.datetime - self.window[0][0]).total_seconds() > strategy.surge_window:
            self.window.popleft()
        self._result = SignalResult()
        # 最早一笔到现在不够最短跨度，样本还不能代表一段拉升。
        if (tick.datetime - self.window[0][0]).total_seconds() < strategy.MIN_SURGE_SPAN:
            return self._result
        low_price = min(price for _, price in self.window if price > 0)
        if low_price <= 0:
            return self._result
        # (最新价 - 窗口最低价) / 窗口最低价
        gain = (tick.last_price - low_price) / low_price
        if gain < strategy.window_gain_pct:
            return self._result
        self._result = SignalResult(
            type=SignalType.BUY,
            reason=(
                f"窗口涨幅 {gain * 100:.2f}%"
                f"（最低 {low_price:.2f}，最高 {tick.last_price:.2f}）"
            ),
        )
        return self._result

    def on_bar(self, bar: BarData, prev: SignalResult) -> SignalResult:
        self._result = prev
        return prev

    def signal_result(self) -> SignalResult:
        return self._result


class DayGainSubSignal(SubSignal):
    """相对昨收。

    涨幅 = (最新价 - 昨收) / 昨收。昨收无效（小于等于 0）时没有基准，不判断。
    涨幅达到 ``day_gain_pct``（默认 2%）才买入。和窗口拉升的门槛分开配置。
    """

    def __init__(self, vt_symbol: str, strategy) -> None:
        super().__init__(vt_symbol, strategy)
        self._result = SignalResult()

    def on_tick(self, tick: TickData, prev: SignalResult) -> SignalResult:
        strategy = self.strategy
        self._result = SignalResult()
        if not _listed(strategy, self.vt_symbol, tick) or tick.pre_close <= 0:
            return self._result
        # (最新价 - 昨收) / 昨收
        gain = (tick.last_price - tick.pre_close) / tick.pre_close
        if gain < strategy.day_gain_pct:
            return self._result
        self._result = SignalResult(
            type=SignalType.BUY,
            reason=f"昨收 {tick.pre_close:.2f} 涨幅 {gain * 100:.2f}%",
        )
        return self._result

    def on_bar(self, bar: BarData, prev: SignalResult) -> SignalResult:
        self._result = prev
        return prev

    def signal_result(self) -> SignalResult:
        return self._result


class VolumeUpSurgeSubSignal(SubSignal):
    """爆量上涨。只认价格往上的放量，价跌或持平的放量不买。

    ``last_volume`` 是这一笔相对上一笔新增的成交量，不是当天累计成交量。
    实盘由行情网关用累计成交量相减得到；回测里用这一根 K 线的成交量代替。
    ``last_volume`` 小于等于 0 的行情没有成交，不更新基准，也不比较价格。

    比较基准是这一笔之前的成交量，不含本笔，避免本笔大单抬高中位数。
    只保留最近 ``volume_surge_count`` 笔（默认 200）。前序不足
    ``MIN_VOLUME_SAMPLES`` 笔（默认 5）时不判断。

    典型量 = 前序成交量的中位数。用中位数是为了不被更早的某一笔大单拉高。
    本笔成交量 >= 典型量 * ``volume_surge_ratio``（默认 15）才算放量。

    涨幅相对近 ``volume_surge_gain_lookback`` 笔（默认 15）有成交价的最低价：
    (最新价 - 近 N 笔最低价) / 最低价。达到 ``volume_surge_gain_pct``（默认 1.5%）
    才算上涨。同时本笔价格必须高于上一笔有成交的价格，价跌或持平不买。
    涨幅不够时，成交量和价格仍记进窗口，但信号为空。
    """

    def __init__(self, vt_symbol: str, strategy) -> None:
        super().__init__(vt_symbol, strategy)
        self._volumes: deque = deque()
        self._prices: deque = deque()
        self._prev_price = 0.0
        self._result = SignalResult()

    def on_tick(self, tick: TickData, prev: SignalResult) -> SignalResult:
        strategy = self.strategy
        self._result = SignalResult()
        if not _listed(strategy, self.vt_symbol, tick):
            return self._result
        last_volume = float(tick.last_volume or 0)
        price = float(tick.last_price)
        if last_volume <= 0 or price <= 0:
            return self._result

        # 基准先取本笔加入之前的序列，本笔不参与自己的中位数。
        baseline = list(self._volumes)
        prev_price = self._prev_price
        self._volumes.append(last_volume)
        keep = max(int(strategy.volume_surge_count), 1)
        while len(self._volumes) > keep:
            self._volumes.popleft()

        self._prices.append(price)
        lookback = max(int(strategy.volume_surge_gain_lookback), 1)
        while len(self._prices) > lookback:
            self._prices.popleft()
        self._prev_price = price

        # 价跌或持平不买；价格窗口未满时也不判断涨幅。
        if prev_price <= 0 or price <= prev_price:
            return self._result
        if len(self._prices) < lookback:
            return self._result
        low_price = min(self._prices)
        if low_price <= 0:
            return self._result
        gain = (price - low_price) / low_price
        if gain < float(strategy.volume_surge_gain_pct):
            return self._result
        if len(baseline) < strategy.MIN_VOLUME_SAMPLES:
            return self._result
        # 本笔量 >= 前序中位数 * 放大倍数
        typical = float(median(baseline))
        if typical <= 0 or last_volume < typical * float(strategy.volume_surge_ratio):
            return self._result
        self._result = SignalResult(
            type=SignalType.BUY,
            reason=(
                f"爆量上涨 本笔 {last_volume:.0f} 前序中位 {typical:.0f} "
                f"近{lookback}笔最低 {low_price:.2f} -> {price:.2f} "
                f"涨幅 {gain * 100:.2f}%"
            ),
        )
        return self._result

    def on_bar(self, bar: BarData, prev: SignalResult) -> SignalResult:
        self._result = prev
        return prev

    def signal_result(self) -> SignalResult:
        return self._result


class SurgeOrSignal(SubSignal):
    """价格信号。窗口拉升和相对昨收先停用，只留爆量上涨。

    停用的类还留着，恢复时把工厂加回来。每一笔行情都会更新爆量的
    成交量基准，再看这一笔是否买入。
    """

    sub_factories = [
        # WindowSurgeSubSignal,
        # DayGainSubSignal,
        VolumeUpSurgeSubSignal,
    ]

    def __init__(self, vt_symbol: str, strategy) -> None:
        super().__init__(vt_symbol, strategy)
        self._subs: list[SubSignal] = [factory(vt_symbol, strategy) for factory in self.sub_factories]
        self._result = SignalResult()

    def on_tick(self, tick: TickData, prev: SignalResult) -> SignalResult:
        # 不能在第一条成立后停掉后面的信号，否则爆量的中位数窗口会缺样本。
        chosen = SignalResult()
        for sub in self._subs:
            result = sub.on_tick(tick, prev)
            if chosen.type == SignalType.NONE and result.type != SignalType.NONE:
                chosen = result
        self._result = chosen
        return chosen

    def on_bar(self, bar: BarData, prev: SignalResult) -> SignalResult:
        self._result = prev
        return prev

    def signal_result(self) -> SignalResult:
        return self._result


class SectorBuySubSignal(SubSignal):
    """价格信号成立之后的情绪过滤，自己不计算涨幅。

    前一条不是买入时直接返回空，不去查情绪。大盘评级在中性以下时，
    任何标的都不买。大盘在中性以上时，行业要在中性及以上；大盘刚好
    中性时，行业要高于中性。情绪数据缺失时不买。拦住时每只股票每天记一次。
    """

    def __init__(self, vt_symbol: str, strategy) -> None:
        super().__init__(vt_symbol, strategy)
        self._sector = SectorBuySignal(self.strategy)
        self._result = SignalResult()
        self._market_block_date = ""
        self._sector_block_date = ""

    def on_tick(self, tick: TickData, prev: SignalResult) -> SignalResult:
        if prev.type != SignalType.BUY:
            self._result = SignalResult()
            return self._result
        sector_result = self._sector.is_buyable(self.vt_symbol)
        if sector_result.market_blocked:
            self._log_market_block(tick, sector_result)
            self._result = SignalResult()
            return self._result
        if not sector_result.buyable:
            self._log_sector_block(tick, sector_result)
            self._result = SignalResult()
            return self._result
        context = format_sentiment_context(
            sector_result.market_level,
            sector_result.market_score,
            sector_result.sector_name,
            sector_result.sector_level,
            sector_result.sector_score,
        )
        self._result = SignalResult(type=SignalType.BUY, reason=f"{prev.reason} {context}")
        return self._result

    def on_bar(self, bar: BarData, prev: SignalResult) -> SignalResult:
        self._result = prev
        return prev

    def signal_result(self) -> SignalResult:
        return self._result

    def _log_market_block(self, tick: TickData, sector_result) -> None:
        today = tick.datetime.strftime("%Y%m%d")
        if self._market_block_date == today:
            return
        self._market_block_date = today
        name = self.strategy.symbol_name(self.vt_symbol)
        context = format_market_context(sector_result.market_level, sector_result.market_score)
        message = f"大盘情绪拦截 {self.vt_symbol}({name}) {context}，大盘中性以下不买入任何标的"
        self.strategy.write_log(message)
        self.strategy.send_wecom(message)

    def _log_sector_block(self, tick: TickData, sector_result) -> None:
        today = tick.datetime.strftime("%Y%m%d")
        if self._sector_block_date == today:
            return
        self._sector_block_date = today
        name = self.strategy.symbol_name(self.vt_symbol)
        context = format_sentiment_context(
            sector_result.market_level,
            sector_result.market_score,
            sector_result.sector_name,
            sector_result.sector_level,
            sector_result.sector_score,
        )
        message = f"行业情绪拦截 {self.vt_symbol}({name}) {context}，未达准入，不买入"
        self.strategy.write_log(message)
        self.strategy.send_wecom(message)


class BuyPlanSubSignal(SubSignal):
    """前序 BUY 后补齐本笔数量和委托价，供资金闸门与策略下单共用。

    数量按名单目标量减去 ``get_pos``（``pos_data``）的差额取整手；价格按市价/限价规则。
    外部卖出当天禁买、或差额为 0 时否定为 NONE。
    """

    def __init__(self, vt_symbol: str, strategy) -> None:
        super().__init__(vt_symbol, strategy)
        self._result = SignalResult()

    def on_tick(self, tick: TickData, prev: SignalResult) -> SignalResult:
        if prev.type != SignalType.BUY:
            self._result = SignalResult()
            return self._result
        strategy = self.strategy
        if strategy.is_manual_sell_blocked(self.vt_symbol):
            self._result = SignalResult()
            return self._result
        volume = strategy._order_volume(self.vt_symbol)
        if volume <= 0:
            self._result = SignalResult()
            return self._result
        price = strategy._plan_buy_price(tick)
        self._result = SignalResult(
            type=SignalType.BUY,
            volume=volume,
            price=price,
            reason=prev.reason,
        )
        return self._result

    def on_bar(self, bar: BarData, prev: SignalResult) -> SignalResult:
        self._result = prev
        return prev

    def signal_result(self) -> SignalResult:
        return self._result


class CashGateSubSignal(SubSignal):
    """链尾资金上限：前序有 BUY 才校验 ``deployed_cash`` + 本笔金额是否超过 ``max_cash``。

    ``deployed_cash`` 来自 ``pos_data`` 持仓成本 + 在途买单（与 near_ma 同口径）。
    超限则否定为 NONE（不发单），同一标的当日只告警一次；企微另有 60 秒全局节流。
    回测不看策略资金上限，交给引擎按初始资金收单或拒单。
    """

    CASH_SHORT_ALERT_SEC: float = 60.0

    def __init__(self, vt_symbol: str, strategy) -> None:
        super().__init__(vt_symbol, strategy)
        self._result = SignalResult()
        self._alert_date = ""

    def on_tick(self, tick: TickData, prev: SignalResult) -> SignalResult:
        if prev.type != SignalType.BUY:
            self._result = SignalResult()
            return self._result

        strategy = self.strategy
        if not strategy.uses_own_cash_limit():
            self._result = prev
            return self._result

        deployed = strategy.calc_deployed_cash()
        needed = float(prev.price) * int(prev.volume)
        if deployed + needed > float(strategy.max_cash):
            self._alert_cash_short(tick, prev, deployed)
            self._result = SignalResult()
            return self._result

        self._result = prev
        return self._result

    def _alert_cash_short(self, tick: TickData, prev: SignalResult, deployed: float) -> None:
        today = tick.datetime.strftime("%Y%m%d")
        if self._alert_date == today:
            return
        self._alert_date = today

        strategy = self.strategy
        strategy.cash_short_count += 1
        name = strategy.symbol_name(self.vt_symbol)
        message = (
            f"资金不足，跳过买入 {self.vt_symbol}({name}) "
            f"下单价 {prev.price:.2f} 数量 {prev.volume} "
            f"已占用资金 {deployed:.2f} "
            f"策略资金上限 {strategy.max_cash:.0f}"
            f"（当日已跳过 {strategy.cash_short_count} 笔）"
        )
        strategy.write_log(message)

        now_ts = tick.datetime.timestamp()
        if now_ts - strategy.cash_short_last_alert_ts >= self.CASH_SHORT_ALERT_SEC:
            strategy.cash_short_last_alert_ts = now_ts
            strategy.send_wecom(message)

    def on_bar(self, bar: BarData, prev: SignalResult) -> SignalResult:
        self._result = prev
        return prev

    def signal_result(self) -> SignalResult:
        return self._result


class WatchlistBuySignal(SignalAggregator):
    """爆量上涨 → 补齐数量价格 → 资金上限。行业情绪先停用，类还留着。"""

    sub_factories = [
        SurgeOrSignal,
        # SectorBuySubSignal,
        BuyPlanSubSignal,
        CashGateSubSignal,
    ]

    def on_tick(self, tick: TickData) -> SignalResult:
        super().on_tick(tick)
        return self.signal_result(tick.vt_symbol)
