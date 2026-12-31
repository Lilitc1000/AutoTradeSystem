"""停止/删除策略实例后纯占位 ownership 释放回归。

真实 SIM 重演发现：未成交订单被撤/拒后停止实例，``_release_instance_reservations``
因历史终态 Order 行存在而跳过释放，随后删除实例也不清理。这里覆盖：
终止态历史订单允许释放、活动订单/活动 outbox 必须保留、重复调用幂等、
删除实例前拒绝仍有活动执行的实例，终态历史订单不阻塞删除与释放。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from futures_trading.trading.application.execution.order_outbox import enqueue as enqueue_outbox
from futures_trading.trading.application.strategy import intent as strategy_intent_service
from futures_trading.trading.application.strategy.contract.schema import StrategyContractError
from futures_trading.trading.application.strategy.instance import lifecycle as strategy_instance_lifecycle
from futures_trading.trading.application.strategy.instance import service as strategy_instance_service
from futures_trading.trading.application.strategy.instance.lifecycle import stop_instance
from futures_trading.trading.application.strategy.instance.service import delete_instance
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database
from tests.support.strategy_db import patch_strategy_service_db, seed_strategy_instance

pytestmark = pytest.mark.db

ACCOUNT_ID = 9917
INSTANCE_ID = "si-f2-orphan"
SYMBOL = "TF"
CONTRACT = "TF2703"


@pytest.fixture
async def services(db: Database, monkeypatch: pytest.MonkeyPatch) -> Database:
    patch_strategy_service_db(monkeypatch, db)

    async def _no_runtime_state(_instance_id: str) -> None:
        return None

    monkeypatch.setattr(strategy_instance_lifecycle, "delete_runtime_state", _no_runtime_state)
    monkeypatch.setattr(strategy_instance_service, "delete_runtime_state", _no_runtime_state)
    return db


async def _seed_account(db: Database) -> None:
    async with db.session() as session:
        session.add(
            models.TradeAccount(
                id=ACCOUNT_ID,
                owner_id=None,
                name="f2-account",
                broker_id="9999",
                environment="SIM",
                user_id="f2-user",
                encrypted_password="x",
                md_front="tcp://md",
                trade_front="tcp://td",
                is_active=False,
            )
        )


async def _seed_instance(db: Database, *, status: str = "RUNNING") -> None:
    await seed_strategy_instance(
        db,
        instance_id=INSTANCE_ID,
        owner_id=None,
        account_id=ACCOUNT_ID,
        status=status,
    )


async def _seed_reserved_ownership(db: Database) -> None:
    async with db.session() as session:
        session.add(
            models.StrategyPositionOwnership(
                instance_id=INSTANCE_ID,
                account_id=ACCOUNT_ID,
                symbol=SYMBOL,
                contract=CONTRACT,
                direction="LONG",
                rule_id="f2-rule",
                opened_qty=Decimal("1"),
                remaining_qty=Decimal("0"),
                reserved_qty=Decimal("1"),
                acquired_at=datetime.now(UTC),
            )
        )


async def _seed_order(db: Database, *, status: str) -> None:
    async with db.session() as session:
        session.add(
            models.Order(
                order_id=f"f2-order-{status.lower()}",
                idempotency_key=f"f2-order-key-{status.lower()}",
                account_id=ACCOUNT_ID,
                instance_id=INSTANCE_ID,
                contract=CONTRACT,
                symbol=SYMBOL,
                direction="LONG",
                offset="OPEN",
                quantity=Decimal("1"),
                price_type="LIMIT",
                limit_price=Decimal("110.0"),
                status=status,
                filled_quantity=Decimal("1") if status == "FILLED" else Decimal("0"),
            )
        )


async def _seed_intent(db: Database, *, status: str = "PENDING") -> None:
    async with db.session() as session:
        session.add(
            models.StrategyOrderIntent(
                intent_id="f2-intent",
                intent_key="f2-intent-key",
                instance_id=INSTANCE_ID,
                account_id=ACCOUNT_ID,
                rule_id="f2-rule",
                symbol=SYMBOL,
                contract=CONTRACT,
                action="OPEN",
                direction="LONG",
                quantity_mode="RISK",
                requested_lots=None,
                signal_bar_close_ts=datetime.now(UTC),
                signal_bar_close=Decimal("110"),
                signal_timeframe="15m",
                execution_timeframe="1m",
                execution_open_ts=datetime.now(UTC),
                status=status,
            )
        )


async def _seed_outbox(db: Database, *, status: str) -> None:
    async with db.session() as session:
        row = await enqueue_outbox(
            outbox_id=f"f2-outbox-{status.lower()}",
            source="STRATEGY",
            account_id=ACCOUNT_ID,
            instance_id=INSTANCE_ID,
            idempotency_key=f"f2-outbox-key-{status.lower()}",
            contract=CONTRACT,
            symbol=SYMBOL,
            direction="LONG",
            offset="OPEN",
            quantity=Decimal("1"),
            payload={},
            expires_at=datetime.now(UTC) + timedelta(seconds=60),
            signal_id="intent-f2",
            session=session,
        )
        row.status = status


async def _ownership(db: Database) -> models.StrategyPositionOwnership:
    async with db.session() as session:
        return (
            await session.execute(
                select(models.StrategyPositionOwnership).where(
                    models.StrategyPositionOwnership.instance_id == INSTANCE_ID,
                    models.StrategyPositionOwnership.symbol == SYMBOL,
                )
            )
        ).scalar_one()


async def _release_audit_count(db: Database) -> int:
    async with db.session() as session:
        return int(
            (
                await session.execute(
                    select(func.count(models.AuditLog.id)).where(
                        models.AuditLog.action == strategy_intent_service.AUDIT_RESERVATION_RELEASED
                    )
                )
            ).scalar_one()
        )


async def _instance_exists(db: Database) -> bool:
    async with db.session() as session:
        row = (
            await session.execute(
                select(models.StrategyInstance.id).where(models.StrategyInstance.instance_id == INSTANCE_ID)
            )
        ).scalar_one_or_none()
    return row is not None


@pytest.mark.parametrize("order_status", [None, "CANCELLED", "REJECTED"])
async def test_stop_releases_reservation_without_active_order(services: Database, order_status: str | None) -> None:
    """未发单（None）/已撤/已拒的历史订单不得再阻塞停止路径释放。"""
    await _seed_account(services)
    await _seed_instance(services)
    await _seed_reserved_ownership(services)
    if order_status is not None:
        await _seed_order(services, status=order_status)

    await stop_instance(INSTANCE_ID, actor_name="tester", is_admin=True)

    row = await _ownership(services)
    assert row.released_at is not None
    assert Decimal(row.reserved_qty) == Decimal("0")
    assert row.release_reason == strategy_intent_service.RESERVATION_RELEASE_REASON
    assert await _release_audit_count(services) == 1


@pytest.mark.parametrize("order_status", ["PENDING", "SUBMITTED", "PARTIAL"])
async def test_stop_keeps_reservation_with_active_order(services: Database, order_status: str) -> None:
    """活跃订单仍可能产生成交 → 预留必须保留，不得提前释放。"""
    await _seed_account(services)
    await _seed_instance(services)
    await _seed_reserved_ownership(services)
    await _seed_order(services, status=order_status)

    await stop_instance(INSTANCE_ID, actor_name="tester", is_admin=True)

    row = await _ownership(services)
    assert row.released_at is None
    assert Decimal(row.reserved_qty) == Decimal("1")
    assert await _release_audit_count(services) == 0


async def test_stop_keeps_reservation_with_published_outbox(services: Database) -> None:
    """PUBLISHED 策略 outbox 在途 → 预留保留（停止只取消 PENDING/CLAIMED）。"""
    await _seed_account(services)
    await _seed_instance(services)
    await _seed_reserved_ownership(services)
    await _seed_outbox(services, status="PUBLISHED")

    await stop_instance(INSTANCE_ID, actor_name="tester", is_admin=True)

    row = await _ownership(services)
    assert row.released_at is None
    assert Decimal(row.reserved_qty) == Decimal("1")
    assert await _release_audit_count(services) == 0


async def test_release_reservations_is_idempotent(services: Database) -> None:
    """重复调用释放：只第一次计数/审计，释放时间与预留状态保持不变。"""
    await _seed_account(services)
    await _seed_instance(services)
    await _seed_reserved_ownership(services)
    await _seed_order(services, status="CANCELLED")

    async with services.session() as session:
        first = await strategy_intent_service.release_instance_reservations_in_session(
            session, instance_id=INSTANCE_ID, actor="tester"
        )
    first_row = await _ownership(services)
    async with services.session() as session:
        second = await strategy_intent_service.release_instance_reservations_in_session(
            session, instance_id=INSTANCE_ID, actor="tester"
        )
    second_row = await _ownership(services)

    assert first == 1
    assert second == 0
    assert first_row.released_at is not None
    assert second_row.released_at == first_row.released_at
    assert Decimal(second_row.reserved_qty) == Decimal("0")
    assert await _release_audit_count(services) == 1


async def test_delete_instance_releases_reservation_without_active_order(services: Database) -> None:
    """删除已停止实例路径本身也会清理（无需再依赖 stop）：历史终态订单不阻塞。"""
    await _seed_account(services)
    await _seed_instance(services, status="STOPPED")
    await _seed_reserved_ownership(services)
    await _seed_order(services, status="CANCELLED")

    await delete_instance(INSTANCE_ID, actor_name="tester", is_admin=True)

    assert await _instance_exists(services) is False
    row = await _ownership(services)
    assert row.released_at is not None
    assert Decimal(row.reserved_qty) == Decimal("0")
    assert row.release_reason == strategy_intent_service.RESERVATION_RELEASE_REASON
    assert await _release_audit_count(services) == 1


@pytest.mark.parametrize("blocker", ["intent", "order", "outbox"])
async def test_delete_instance_rejected_while_active_execution(services: Database, blocker: str) -> None:
    """活动 intent/订单/outbox 存在时拒绝删除，避免删除后预留无归属。"""
    await _seed_account(services)
    await _seed_instance(services, status="STOPPED")
    await _seed_reserved_ownership(services)
    if blocker == "intent":
        await _seed_intent(services)
    elif blocker == "order":
        await _seed_order(services, status="SUBMITTED")
    else:
        await _seed_outbox(services, status="PUBLISHED")

    with pytest.raises(StrategyContractError) as exc:
        await delete_instance(INSTANCE_ID, actor_name="tester", is_admin=True)

    assert exc.value.status_code == 409
    assert exc.value.code == "INSTANCE_ACTIVE_EXECUTION"
    assert await _instance_exists(services) is True
    row = await _ownership(services)
    assert row.released_at is None
    assert Decimal(row.reserved_qty) == Decimal("1")
    assert await _release_audit_count(services) == 0


async def test_delete_instance_after_active_execution_settles(services: Database) -> None:
    """活动订单转为历史终态后可删除并释放预留。"""
    await _seed_account(services)
    await _seed_instance(services, status="STOPPED")
    await _seed_reserved_ownership(services)
    await _seed_order(services, status="CANCELLED")
    await _seed_order(services, status="FILLED")

    await delete_instance(INSTANCE_ID, actor_name="tester", is_admin=True)

    assert await _instance_exists(services) is False
    row = await _ownership(services)
    assert row.released_at is not None
    assert Decimal(row.reserved_qty) == Decimal("0")
