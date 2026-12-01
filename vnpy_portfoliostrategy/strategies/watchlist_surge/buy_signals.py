"""监控名单买入信号：窗口拉升或昨收涨幅，再到行业情绪。

不检查资金，也不产生卖出。数量和价格由策略按名单决定。
"""

from __future__ import annotations

from collections import deque
from datetime import datetime

from vnpy.trader.object import TickData

from vnpy_portfoliostrategy.signals.base import SignalResult, SignalType
from vnpy_portfoliostrategy.signals.sentiment_signals import (
    SectorBuySignal,
    format_market_context,
    format_sentiment_context,
)


class WatchlistBuySignal:
    """单策略一份。按 vt_symbol 维护价格窗口，行业拦截按日去重。"""

    def __init__(self, strategy) -> None:
        self.strategy = strategy
        self._windows: dict[str, deque] = {}
        self._sector = SectorBuySignal(strategy)
        self._market_block_date: dict[str, str] = {}
        self._sector_block_date: dict[str, str] = {}
        self._result = SignalResult()

    def on_tick(self, tick: TickData) -> SignalResult:
        """拉升成立且情绪允许时返回 BUY。数量和价格留给策略填写。"""
        self._result = SignalResult()
        vt_symbol = tick.vt_symbol
        if not self._context_ok(vt_symbol, tick):
            return self._result

        window_hit, window_text = self._window_gain(vt_symbol, tick)
        day_hit, day_text = self._day_gain(tick)
        if window_hit:
            reason = window_text
        elif day_hit:
            reason = day_text
        else:
            return self._result

        sector_result = self._sector.is_buyable(vt_symbol)
        if sector_result.market_blocked:
            self._log_market_block(tick, sector_result)
            return self._result
        if not sector_result.buyable:
            self._log_sector_block(tick, sector_result)
            return self._result

        context = format_sentiment_context(
            sector_result.market_level,
            sector_result.market_score,
            sector_result.sector_name,
            sector_result.sector_level,
            sector_result.sector_score,
        )
        self._result = SignalResult(
            type=SignalType.BUY,
            reason=f"{reason} {context}",
        )
        return self._result

    def _context_ok(self, vt_symbol: str, tick: TickData) -> bool:
        strategy = self.strategy
        if vt_symbol not in strategy.target_names:
            return False
        if not tick.last_price or tick.last_price <= 0:
            return False
        if strategy.max_day_gain_pct > 0 and tick.pre_close > 0:
            day_gain = (tick.last_price - tick.pre_close) / tick.pre_close
            if day_gain >= strategy.max_day_gain_pct:
                return False
        return True

    def _window_gain(self, vt_symbol: str, tick: TickData) -> tuple[bool, str]:
        strategy = self.strategy
        window = self._windows.setdefault(vt_symbol, deque())
        window.append((tick.datetime, tick.last_price))
        while window and (tick.datetime - window[0][0]).total_seconds() > strategy.surge_window:
            window.popleft()
        if (tick.datetime - window[0][0]).total_seconds() < strategy.MIN_SURGE_SPAN:
            return False, ""
        low_price = min(price for _, price in window if price > 0)
        if low_price <= 0:
            return False, ""
        gain = (tick.last_price - low_price) / low_price
        if gain < strategy.surge_pct:
            return False, ""
        text = (
            f"窗口涨幅 {gain * 100:.2f}%"
            f"（最低 {low_price:.2f}，最高 {tick.last_price:.2f}）"
        )
        return True, text

    def _day_gain(self, tick: TickData) -> tuple[bool, str]:
        if tick.pre_close <= 0:
            return False, ""
        gain = (tick.last_price - tick.pre_close) / tick.pre_close
        if gain < self.strategy.surge_pct:
            return False, ""
        text = f"昨收 {tick.pre_close:.2f} 涨幅 {gain * 100:.2f}%"
        return True, text

    def _log_market_block(self, tick: TickData, sector_result) -> None:
        today = tick.datetime.strftime("%Y%m%d")
        vt_symbol = tick.vt_symbol
        if self._market_block_date.get(vt_symbol) == today:
            return
        self._market_block_date[vt_symbol] = today
        name = self.strategy.symbol_name(vt_symbol)
        context = format_market_context(sector_result.market_level, sector_result.market_score)
        message = f"大盘情绪拦截 {vt_symbol}({name}) {context}，大盘中性以下不买入任何标的"
        self.strategy.write_log(message)
        self.strategy.send_wecom(message)

    def _log_sector_block(self, tick: TickData, sector_result) -> None:
        today = tick.datetime.strftime("%Y%m%d")
        vt_symbol = tick.vt_symbol
        if self._sector_block_date.get(vt_symbol) == today:
            return
        self._sector_block_date[vt_symbol] = today
        name = self.strategy.symbol_name(vt_symbol)
        context = format_sentiment_context(
            sector_result.market_level,
            sector_result.market_score,
            sector_result.sector_name,
            sector_result.sector_level,
            sector_result.sector_score,
        )
        message = f"行业情绪拦截 {vt_symbol}({name}) {context}，未达准入，不买入"
        self.strategy.write_log(message)
        self.strategy.send_wecom(message)
