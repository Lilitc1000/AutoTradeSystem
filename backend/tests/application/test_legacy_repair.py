"""P0-4：历史重复订单行一次性修复测试。

覆盖：
- 外部 ``ctp:{front}:{session}:{ref}`` 行与无三字段 manual 行唯一关联，
  补三字段并把成交迁移到 manual 行（行数不增、账本不删）；
- 多候选时不猜测，外部行标记 ``legacy_duplicate``；
- 正常外部订单（无重复）不误标；
- 修复幂等，可重复执行。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from futures_trading.trading.application.execution.legacy_repair import (
    apply_legacy_repair,
    find_legacy_duplicates,
)
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database

pytestmark = pytest.mark.asyncio


async def _seed_account(db: Database) -> int:
    async with db.session() as session:
        user = models.WebUser(
            username=f"legacy-repair-{datetime.now(UTC).timestamp()}",
            password_hash="x",
            role="user",
        )
        session.add(user)
        await session.flush()
        account = models.TradeAccount(
            owner_id=user.id,
            name="legacy-repair-account",
            broker_id="9999",
            user_id=f"legacy-repair-{datetime.now(UTC).timestamp()}",
            encrypted_password="x",
            app_id="",
            encrypted_auth_code="",
            md_front="tcp://a",
            trade_front="tcp://a",
        )
        session.add(account)
        await session.flush()
        return int(account.id)


async def _seed_order(
    db: Database,
    *,
    account_id: int,
    order_id: str,
    order_ref: str | None,
    front_id: int | None,
    session_id: int | None,
    status: str,
    filled: str,
    created_at: datetime,
    quantity: str = "1",
    limit_price: str = "3011",
    reject_reason: str | None = None,
) -> int:
    async with db.session() as session:
        order = models.Order(
            order_id=order_id,
            idempotency_key=f"legacy:{order_id}",
            account_id=account_id,
            instance_id="manual",
            contract="rb2701",
            symbol="rb",
            direction="LONG",
            offset="OPEN",
            quantity=Decimal(quantity),
            price_type="LIMIT",
            limit_price=Decimal(limit_price),
            status=status,
            reject_reason=reject_reason,
            filled_quantity=Decimal(filled),
            order_ref=order_ref,
            front_id=front_id,
            session_id=session_id,
            created_at=created_at,
            updated_at=created_at,
        )
        session.add(order)
        await session.flush()
        return int(order.id)


async def _seed_trade(
    db: Database, *, order_pk: int, trade_id: str, quantity: str = "1"
) -> int:
    async with db.session() as session:
        trade = models.Trade(
            order_pk=order_pk,
            quantity=Decimal(quantity),
            price=Decimal("2992"),
            trade_id=trade_id,
            trade_date="20261102",
            ts=datetime(2026, 11, 2, 8, 36, tzinfo=UTC),
        )
        session.add(trade)
        await session.flush()
        return int(trade.id)


async def test_repair_links_unique_manual_and_moves_trades(db: Database) -> None:
    """唯一候选：补三字段 + 迁移成交 + 外部行标记，行数不增。"""
    account_id = await _seed_account(db)
    now = datetime.now(UTC)
    manual_pk = await _seed_order(
        db,
        account_id=account_id,
        order_id="manual-923c9683b1393acc9e4a81d9",
        order_ref=None,
        front_id=None,
        session_id=None,
        status="PARTIAL",
        filled="0",
        created_at=now - timedelta(minutes=30),
    )
    external_pk = await _seed_order(
        db,
        account_id=account_id,
        order_id="ctp:1:-334493262:780751196",
        order_ref="780751196",
        front_id=1,
        session_id=-334493262,
        status="FILLED",
        filled="1",
        created_at=now,
    )
    await _seed_trade(db, order_pk=external_pk, trade_id="388")

    async with db.session() as session:
        candidates = await find_legacy_duplicates(session, account_id=account_id)
    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate.action == "link"
    assert candidate.manual_order_id == "manual-923c9683b1393acc9e4a81d9"
    assert candidate.order_ref == "780751196"
    assert candidate.front_id == 1
    assert candidate.session_id == -334493262
    assert candidate.trades_to_move == 1

    async with db.session() as session:
        stats = await apply_legacy_repair(session, candidates)
    assert stats == {"linked": 1, "marked": 1, "trades_moved": 1, "skipped": 0}

    async with db.session() as session:
        rows = (await session.execute(select(models.Order))).scalars().all()
        manual = next(row for row in rows if row.id == manual_pk)
        external = next(row for row in rows if row.id == external_pk)
        trade = (await session.execute(select(models.Trade))).scalars().one()
    assert len(rows) == 2  # 账本行不删除
    assert (manual.order_ref, manual.front_id, manual.session_id) == (
        "780751196",
        1,
        -334493262,
    )
    assert manual.filled_quantity == Decimal("1")
    assert manual.status == "FILLED"  # 外部行（柜台权威）状态已合并
    assert trade.order_pk == manual_pk
    assert external.reject_reason == "legacy_duplicate"

    # 幂等：再次 dry-run 只输出“已修复”的 skip 候选，不再有 link
    async with db.session() as session:
        remaining = await find_legacy_duplicates(session, account_id=account_id)
    assert [candidate.action for candidate in remaining] == ["skip"]


async def test_repair_marks_ambiguous_duplicate_without_guessing(db: Database) -> None:
    """同业务键多个本地行：不猜，外部行标记 legacy_duplicate。"""
    account_id = await _seed_account(db)
    now = datetime.now(UTC)
    for index in (1, 2):
        await _seed_order(
            db,
            account_id=account_id,
            order_id=f"manual-ambiguous-{index}",
            order_ref=None,
            front_id=None,
            session_id=None,
            status="PARTIAL",
            filled="0",
            created_at=now - timedelta(minutes=index),
        )
    await _seed_order(
        db,
        account_id=account_id,
        order_id="ctp:1:-334493262:780751196",
        order_ref="780751196",
        front_id=1,
        session_id=-334493262,
        status="FILLED",
        filled="1",
        created_at=now,
    )
    async with db.session() as session:
        candidates = await find_legacy_duplicates(session, account_id=account_id)
    assert len(candidates) == 1
    assert candidates[0].action == "ambiguous"
    assert candidates[0].manual_order_id is None

    async with db.session() as session:
        stats = await apply_legacy_repair(session, candidates)
    assert stats["marked"] == 1
    assert stats["linked"] == 0
    async with db.session() as session:
        rows = (await session.execute(select(models.Order))).scalars().all()
    assert len(rows) == 3
    locals_ = [row for row in rows if not row.order_id.startswith("ctp:")]
    assert all(row.order_ref is None for row in locals_)
    external = next(row for row in rows if row.order_id.startswith("ctp:"))
    assert external.reject_reason == "legacy_duplicate"


async def test_repair_does_not_mark_normal_external_order(db: Database) -> None:
    """没有本地重复候选的外部订单是正常数据，不得误标 legacy_duplicate。"""
    account_id = await _seed_account(db)
    await _seed_order(
        db,
        account_id=account_id,
        order_id="ctp:1:57681094:786737",
        order_ref="786737",
        front_id=1,
        session_id=57681094,
        status="FILLED",
        filled="1",
        created_at=datetime.now(UTC),
    )
    async with db.session() as session:
        candidates = await find_legacy_duplicates(session, account_id=account_id)
    assert len(candidates) == 1
    assert candidates[0].action == "skip"

    async with db.session() as session:
        stats = await apply_legacy_repair(session, candidates)
    assert stats["marked"] == 0
    async with db.session() as session:
        row = (await session.execute(select(models.Order))).scalars().one()
    assert row.reject_reason is None


async def test_repair_finalizes_previously_marked_duplicate(db: Database) -> None:
    """已在旧脚本中补三字段但状态/标记未合并的行，可再次收尾（dev 现场）。"""
    account_id = await _seed_account(db)
    now = datetime.now(UTC)
    manual_pk = await _seed_order(
        db,
        account_id=account_id,
        order_id="manual-923c9683b1393acc9e4a81d9",
        order_ref="780751196",
        front_id=1,
        session_id=-334493262,
        status="PARTIAL",
        filled="0",
        created_at=now - timedelta(minutes=30),
        limit_price="2992",
        reject_reason="提交投影缺失：委托量未知（成交补记）",
    )
    await _seed_order(
        db,
        account_id=account_id,
        order_id="ctp:1:-334493262:780751196",
        order_ref="780751196",
        front_id=1,
        session_id=-334493262,
        status="FILLED",
        filled="1",
        created_at=now,
        limit_price="3011",
    )
    async with db.session() as session:
        external = (
            await session.execute(
                select(models.Order).where(
                    models.Order.order_id == "ctp:1:-334493262:780751196"
                )
            )
        ).scalars().one()
        external.reject_reason = "legacy_duplicate"

    async with db.session() as session:
        candidates = await find_legacy_duplicates(session, account_id=account_id)
    assert [candidate.action for candidate in candidates] == ["link"]
    async with db.session() as session:
        stats = await apply_legacy_repair(session, candidates)
    assert stats["linked"] == 1

    async with db.session() as session:
        manual = (
            await session.execute(select(models.Order).where(models.Order.id == manual_pk))
        ).scalars().one()
    assert manual.status == "FILLED"
    assert manual.limit_price == Decimal("3011")
    assert manual.reject_reason is None
