"""组合策略信号框架。

买卖规则不放这里：每个策略在自己的包里维护 ``buy_signals`` / ``sell_signals``。
本包只提供结果类型、子信号骨架，以及情绪快照的只读适配。
"""

from .base import (
    SignalAggregator,
    SignalResult,
    SignalType,
    SubSignal,
)
from .sentiment_signals import (
    MarketRiskOffSignal,
    SectorBuyResult,
    SectorBuySignal,
    SectorSellResult,
    SectorSellSignal,
    SentimentSignal,
    format_market_context,
    format_sentiment_context,
)

__all__ = [
    "SignalType",
    "SignalResult",
    "SubSignal",
    "SignalAggregator",
    "SentimentSignal",
    "SectorBuySignal",
    "SectorBuyResult",
    "SectorSellSignal",
    "SectorSellResult",
    "MarketRiskOffSignal",
    "format_sentiment_context",
    "format_market_context",
]
