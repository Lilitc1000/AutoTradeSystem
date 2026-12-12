"""strategy_core 纯 helper：bar 频道/源消息选源/intent_key 解析。

从 ``processes/strategy_core.py`` 拆出（LF5-C）。这些函数不访问 DB/Redis，
不带实例状态，供 bar 消费、执行门禁与 outbox 收敛共用。
"""

from __future__ import annotations

from ..trading.application.strategy.live.strategy_live_bar_payload import (
    _TF_BY_MINUTES,
    _parse_live_bar,
)
from ..trading.application.strategy.live.strategy_live_bar_source import (
    BAR_SOURCE_CTP,
    BAR_SOURCE_TQ,
    BarSelection,
    LateSourceDrop,
    LiveBarSelector,
    PendingGrace,
)
from ..trading.application.strategy.live.strategy_live_service import LiveInstance
from .strategy_core_types import (
    CTP_SOURCE_CHANNEL_PREFIX,
    TQ_SOURCE_CHANNEL_PREFIX,
    LiveRuntime,
)


def live_bar_channels(live: LiveInstance, *, is_live: bool) -> list[str]:
    """本实例订阅的 bar 源频道。

    LIVE：本账号 ``md.bar.ctp.*`` + ``md.bar.tq.*``（选源在策略侧完成）；
    SIM：只 ``md.bar.tq.*``（TQ 是主源，不消费 CTP bar）。
    """
    prefixes = (CTP_SOURCE_CHANNEL_PREFIX, TQ_SOURCE_CHANNEL_PREFIX) if is_live else (TQ_SOURCE_CHANNEL_PREFIX,)
    return [f"{prefix}.{symbol}" for symbol in live.symbols for prefix in prefixes]


def offer_live_bar(
    selector: LiveBarSelector,
    channel: str,
    raw: object,
    allowed: set[str],
) -> BarSelection | LateSourceDrop | PendingGrace | None:
    """源频道消息 → 选源结论（立即决策/迟到/待宽限）。"""
    if not isinstance(raw, dict):
        return None
    bar = _parse_live_bar(raw, allowed)
    if bar is None:
        return None
    timeframe = _TF_BY_MINUTES[bar.interval_minutes]
    if channel.startswith(f"{CTP_SOURCE_CHANNEL_PREFIX}."):
        raw_account = raw.get("account_id")
        account_id = int(raw_account) if isinstance(raw_account, int) and not isinstance(raw_account, bool) else None
        return selector.offer(
            bar=bar,
            timeframe=timeframe,
            source=BAR_SOURCE_CTP,
            account_id=account_id,
        )
    if channel.startswith(f"{TQ_SOURCE_CHANNEL_PREFIX}."):
        return selector.offer(
            bar=bar,
            timeframe=timeframe,
            source=BAR_SOURCE_TQ,
            account_id=None,
        )
    return None


def intent_key_for_signal(runtime: LiveRuntime, signal_id: str) -> str:
    """trade.order.status 的 signal_id 是 intent_id；回写动作使用 intent_key。"""
    for intent in runtime.intents:
        if intent.intent_id == signal_id:
            return intent.intent_key
    return signal_id
