"""F80-C1 需求注册表：引用合并、宽限退订、保护单硬保留、账号退役。

纯逻辑测试，不依赖 Redis/CTP/DB；宽限计时通过显式 ``now`` 控制，避免 sleep。
"""

from __future__ import annotations

from datetime import datetime, timedelta

from futures_trading.trading.application.ctp_subscription_registry import (
    MANUAL_VIEW,
    PENDING_ORDER,
    POSITION,
    PROTECTIVE,
    STRATEGY,
    CtpSubscriptionRegistry,
    InMemorySubscriptionStore,
)

NOW = datetime(2026, 11, 13, 10, 0, 0)
ACCOUNT = 331


def _registry(*, grace: int = 300, manual_ttl: int = 60) -> CtpSubscriptionRegistry:
    return CtpSubscriptionRegistry(
        InMemorySubscriptionStore(),
        grace_seconds=grace,
        manual_view_ttl_seconds=manual_ttl,
        now=lambda: NOW,
    )


async def test_sources_union_and_reference_summary() -> None:
    """C1-1：持仓/策略/保护单合约并集，来源摘要逐合约保留。"""
    registry = _registry()
    await registry.update_source(ACCOUNT, POSITION, ["rb2701"], now=NOW)
    await registry.update_source(ACCOUNT, STRATEGY, ["rb2701", "ag2701"], now=NOW)
    await registry.update_source(ACCOUNT, PROTECTIVE, ["rb2701"], now=NOW)

    plan = await registry.plan(ACCOUNT, now=NOW)

    assert plan.contracts == ("ag2701", "rb2701")
    assert plan.sources["rb2701"] == frozenset({POSITION, STRATEGY, PROTECTIVE})
    assert plan.sources["ag2701"] == frozenset({STRATEGY})
    assert plan.empty is False


async def test_same_source_update_is_idempotent() -> None:
    """重复提交同一来源同一集合：不产生新的订阅需求。"""
    registry = _registry()
    first = await registry.update_source(ACCOUNT, POSITION, ["rb2701"], now=NOW)
    second = await registry.update_source(ACCOUNT, POSITION, ["rb2701"], now=NOW)

    assert first.to_subscribe == ("rb2701",)
    assert second.to_subscribe == ()
    plan = await registry.plan(ACCOUNT, now=NOW)
    assert plan.contracts == ("rb2701",)


async def test_reference_zero_is_held_within_grace() -> None:
    """C1-2：引用归零后宽限内保持订阅，不进入退订集合。"""
    registry = _registry(grace=300)
    await registry.update_source(ACCOUNT, POSITION, ["rb2701"], now=NOW)
    await registry.update_source(ACCOUNT, POSITION, [], now=NOW)

    inside = await registry.plan(ACCOUNT, now=NOW + timedelta(seconds=299))
    assert inside.active == ()
    assert inside.contracts == ("rb2701",)  # 宽限中仍保持订阅
    assert inside.to_unsubscribe == ()

    expired = await registry.plan(ACCOUNT, now=NOW + timedelta(seconds=300))
    assert expired.contracts == ()
    assert expired.to_unsubscribe == ("rb2701",)
    assert expired.empty is True


async def test_reference_returns_within_grace_cancels_unsubscribe() -> None:
    """C1-2：宽限内重新引用 → 取消退订并重新进入订阅集合。"""
    registry = _registry(grace=300)
    await registry.update_source(ACCOUNT, POSITION, ["rb2701"], now=NOW)
    await registry.update_source(ACCOUNT, POSITION, [], now=NOW)

    delta = await registry.update_source(
        ACCOUNT, POSITION, ["rb2701"], now=NOW + timedelta(seconds=60)
    )
    plan = await registry.plan(ACCOUNT, now=NOW + timedelta(seconds=400))

    assert delta.to_subscribe == ("rb2701",)
    assert plan.contracts == ("rb2701",)
    assert plan.to_unsubscribe == ()


async def test_protective_reference_prevents_unsubscribe() -> None:
    """C1-3：保护单来源存在时，即使策略来源移除也不退订。"""
    registry = _registry(grace=0)
    await registry.update_source(ACCOUNT, STRATEGY, ["rb2701"], now=NOW)
    await registry.update_source(ACCOUNT, PROTECTIVE, ["rb2701"], now=NOW)
    await registry.drop_source(ACCOUNT, STRATEGY, now=NOW)

    plan = await registry.plan(ACCOUNT, now=NOW + timedelta(hours=1))

    assert plan.active == ("rb2701",)
    assert plan.contracts == ("rb2701",)
    assert plan.to_unsubscribe == ()


async def test_position_and_pending_order_are_hard_sources_on_retire() -> None:
    """账号退役：只移除策略/手动来源，持仓/保护单/未完成委托保留。"""
    registry = _registry()
    await registry.update_source(ACCOUNT, POSITION, ["rb2701"], now=NOW)
    await registry.update_source(ACCOUNT, PENDING_ORDER, ["cu2701"], now=NOW)
    await registry.update_source(ACCOUNT, PROTECTIVE, ["ag2701"], now=NOW)
    await registry.update_source(ACCOUNT, STRATEGY, ["rb2701"], now=NOW)
    await registry.add_manual_view(ACCOUNT, "au2701", now=NOW)

    result = await registry.retire_account(ACCOUNT, now=NOW)

    assert set(result.removed_sources) == {STRATEGY, MANUAL_VIEW}
    assert result.remaining == ("ag2701", "cu2701", "rb2701")
    assert result.close_session is False
    leftovers = await registry.want_contracts(ACCOUNT)
    assert leftovers["rb2701"] == frozenset({POSITION})
    assert "au2701" not in leftovers


async def test_retire_without_hard_sources_allows_session_close() -> None:
    """账号停用且无硬来源 → 可以关闭会话；注册表显式清空。"""
    registry = _registry()
    await registry.update_source(ACCOUNT, STRATEGY, ["rb2701"], now=NOW)

    result = await registry.retire_account(ACCOUNT, now=NOW)
    assert result.close_session is True
    await registry.clear(ACCOUNT)
    assert await registry.want_contracts(ACCOUNT) == {}


async def test_manual_view_renew_extends_ttl_without_duplicate_subscribe() -> None:
    """重复请求是续租：TTL 从续租时刻重算，不重复订阅、不产生退订。"""
    registry = _registry(manual_ttl=60, grace=300)
    first = await registry.add_manual_view(ACCOUNT, "cu2701", now=NOW)
    renew = await registry.add_manual_view(ACCOUNT, "cu2701", now=NOW + timedelta(seconds=50))

    assert first.to_subscribe == ("cu2701",)
    assert renew.to_subscribe == ()
    assert renew.to_unsubscribe == ()

    renewed = await registry.plan(ACCOUNT, now=NOW + timedelta(seconds=100))
    assert renewed.active == ("cu2701",)  # NOW+50+60 = +110 > +100
    assert renewed.sources["cu2701"] == frozenset({MANUAL_VIEW})

    expired = await registry.plan(ACCOUNT, now=NOW + timedelta(seconds=111))
    assert expired.active == ()
    assert expired.to_unsubscribe == ()


async def test_manual_view_does_not_replace_position_source() -> None:
    """手动查看只是附加来源：租约到期后持仓来源继续保留订阅。"""
    registry = _registry(manual_ttl=60, grace=0)
    await registry.update_source(ACCOUNT, POSITION, ["rb2701"], now=NOW)
    await registry.add_manual_view(ACCOUNT, "rb2701", now=NOW)

    plan = await registry.plan(ACCOUNT, now=NOW + timedelta(seconds=61))

    assert plan.active == ("rb2701",)
    assert plan.sources["rb2701"] == frozenset({POSITION})
    assert plan.to_unsubscribe == ()


async def test_manual_view_expires_into_grace_not_immediate_unsubscribe() -> None:
    """手动查看过期进入宽限，不当成持仓/保护单的替代来源。"""
    registry = _registry(manual_ttl=60, grace=300)
    await registry.add_manual_view(ACCOUNT, "rb2701", now=NOW)

    plan = await registry.plan(ACCOUNT, now=NOW + timedelta(seconds=61))
    assert plan.active == ()
    assert plan.contracts == ("rb2701",)  # 宽限未到期
    assert plan.to_unsubscribe == ()

    expired = await registry.plan(ACCOUNT, now=NOW + timedelta(seconds=360))
    assert expired.to_unsubscribe == ("rb2701",)


async def test_acknowledge_unsubscribed_does_not_delete_restored_reference() -> None:
    """退订结果迟到时，宽限内已恢复的引用绝不能被删除。"""
    registry = _registry(grace=0)
    await registry.update_source(ACCOUNT, POSITION, ["rb2701"], now=NOW)
    await registry.update_source(ACCOUNT, POSITION, [], now=NOW)
    await registry.update_source(ACCOUNT, PROTECTIVE, ["rb2701"], now=NOW)

    await registry.acknowledge_unsubscribed(ACCOUNT, ["rb2701"])

    plan = await registry.plan(ACCOUNT, now=NOW + timedelta(hours=1))
    assert plan.active == ("rb2701",)
    assert plan.sources["rb2701"] == frozenset({PROTECTIVE})
