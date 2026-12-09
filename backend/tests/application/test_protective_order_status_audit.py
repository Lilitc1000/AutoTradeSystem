"""F-07：保护单自动状态变更审计（触发/OCO 撤销/结果/rearm）。

状态机变更由 trade_gateway 自动驱动；每次实际迁移必须在同一事务写
``audit_log``，否则触发、OCO 兄弟撤销和重新武装都不可追溯。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, cast

import pytest
from sqlalchemy import event, select, update

from futures_trading.common.security import hash_password
from futures_trading.trading.application.risk_protection import order_service as service
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import (
    AuditLog,
    ProtectiveOrder,
    RollPlan,
    TradeAccount,
    WebUser,
)
from tests.support.protective import patch_protective_database

pytestmark = pytest.mark.asyncio


async def _seed(db: Database) -> tuple[int, int]:
    """两个 ARMED OCO 腿；返回 (stop_id, take_id)。"""
    async with db.session() as session:
        user = WebUser(
            username="status-audit", password_hash=hash_password("password8"), role="user"
        )
        session.add(user)
        await session.flush()
        account = TradeAccount(
            owner_id=user.id,
            name="status-audit-acct",
            broker_id="9999",
            user_id="status-audit",
            encrypted_password="x",
            md_front="tcp://md",
            trade_front="tcp://td",
        )
        session.add(account)
        await session.flush()
        stop = ProtectiveOrder(
            protective_id="audit-stop",
            owner_id=user.id,
            account_id=account.id,
            contract="rb2701",
            symbol="rb",
            position_direction="LONG",
            kind="STOP_LOSS",
            trigger_price=Decimal("3000"),
            trigger_when="LTE",
            quantity=Decimal("2"),
            trailing_mode="NONE",
            oco_group="audit-oco",
            status="ARMED",
        )
        take = ProtectiveOrder(
            protective_id="audit-take",
            owner_id=user.id,
            account_id=account.id,
            contract="rb2701",
            symbol="rb",
            position_direction="LONG",
            kind="TAKE_PROFIT",
            trigger_price=Decimal("3200"),
            trigger_when="GTE",
            quantity=Decimal("2"),
            trailing_mode="NONE",
            oco_group="audit-oco",
            status="ARMED",
        )
        session.add_all([stop, take])
        await session.flush()
        return stop.id, take.id


async def _audits(db: Database) -> list[AuditLog]:
    async with db.session() as session:
        return list(
            (await session.execute(select(AuditLog).order_by(AuditLog.id))).scalars().all()
        )


async def test_trigger_and_oco_cancel_write_audit(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_protective_database(monkeypatch, db)
    stop_id, take_id = await _seed(db)

    assert await service.claim_triggered(stop_id, actor="trade_gateway") is True

    async with db.session() as session:
        take = await session.get(ProtectiveOrder, take_id)
        stop = await session.get(ProtectiveOrder, stop_id)
    assert stop is not None and stop.status == "TRIGGERED"
    assert take is not None and take.status == "CANCELLED"

    rows = await _audits(db)
    actions = [row.action for row in rows]
    assert actions == ["protective.oco.cancel", "protective.trigger"]
    trigger = rows[1].detail
    assert trigger["protective_id"] == "audit-stop"
    assert trigger["before_status"] == "ARMED"
    assert trigger["after_status"] == "TRIGGERED"
    assert trigger["oco_cancelled"] == ["audit-take"]
    oco = rows[0].detail
    assert oco["protective_id"] == "audit-take"
    assert oco["before_status"] == "ARMED"
    assert oco["after_status"] == "CANCELLED"


async def test_result_and_rearm_write_audit_idempotently(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_protective_database(monkeypatch, db)
    stop_id, _ = await _seed(db)
    quote_ts = datetime.now(UTC)
    await service.claim_triggered(
        stop_id, quote_source="tq_fallback", quote_ts=quote_ts, reduce_only=True
    )
    await service.mark_triggered_result(stop_id, status="EXECUTING")
    # 重复写同一状态幂等：不重复审计
    await service.mark_triggered_result(stop_id, status="EXECUTING")
    await service.rearm_protective(stop_id, quantity=Decimal("1"))

    async with db.session() as session:
        stop = await session.get(ProtectiveOrder, stop_id)
    assert stop is not None
    assert stop.status == "ARMED"
    assert stop.quantity == Decimal("1")
    # 回 ARMED 必须清掉上一轮触发行情证据，避免误当成当前触发依据。
    assert stop.trigger_quote_source is None
    assert stop.trigger_quote_ts is None

    actions = [row.action for row in await _audits(db)]
    assert actions == [
        "protective.oco.cancel",
        "protective.trigger",
        "protective.result",
        "protective.rearm",
    ]
    assert actions.count("protective.result") == 1


async def test_rejected_result_is_audited(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_protective_database(monkeypatch, db)
    stop_id, _ = await _seed(db)
    await service.claim_triggered(stop_id)
    await service.mark_triggered_result(stop_id, status="REJECTED", error="无持仓")

    rows = await _audits(db)
    result = next(row for row in rows if row.action == "protective.result")
    assert result.detail["before_status"] == "TRIGGERED"
    assert result.detail["after_status"] == "REJECTED"
    assert result.detail["error"] == "无持仓"


# ---------------------------------------------------------------- 平仓归零 sweep
# 柜台持仓归零统一 sweep：scope = account_id + contract + position_direction，
# 只处理 ARMED、只改 DB（不撤交易所单）、换月 scope 跳过、幂等不重复审计。


async def _seed_sweep_scope(db: Database) -> tuple[int, int]:
    """两个账号 + 一个 owner；返回 (account_id, other_account_id)。"""
    async with db.session() as session:
        user = WebUser(
            username="sweep-owner", password_hash=hash_password("password8"), role="user"
        )
        session.add(user)
        await session.flush()
        account = TradeAccount(
            owner_id=user.id,
            name="sweep-acct",
            broker_id="9999",
            user_id="sweep-user",
            encrypted_password="x",
            md_front="tcp://md",
            trade_front="tcp://td",
        )
        other = TradeAccount(
            owner_id=user.id,
            name="sweep-other",
            broker_id="9999",
            user_id="sweep-other",
            encrypted_password="x",
            md_front="tcp://md",
            trade_front="tcp://td",
        )
        session.add_all([account, other])
        await session.flush()
        return int(account.id), int(other.id)


async def _add_protective(
    db: Database,
    account_id: int,
    protective_id: str,
    *,
    contract: str = "rb2701",
    direction: str = "LONG",
    status: str = "ARMED",
    instance_id: str | None = None,
    roll_plan_id: str | None = None,
    symbol: str | None = None,
    created_at: datetime | None = None,
) -> None:
    async with db.session() as session:
        account = await session.get(TradeAccount, account_id)
        assert account is not None
        session.add(
            ProtectiveOrder(
                protective_id=protective_id,
                owner_id=account.owner_id,
                account_id=account_id,
                instance_id=instance_id,
                contract=contract,
                symbol=symbol or "".join(ch for ch in contract if not ch.isdigit()),
                position_direction=direction,
                kind="STOP_LOSS",
                trigger_price=Decimal("3000"),
                trigger_when="LTE",
                quantity=Decimal("2"),
                trailing_mode="NONE",
                oco_group=f"oco-{protective_id}",
                status=status,
                roll_plan_id=roll_plan_id,
                created_by="manual",
                # 默认早于 flat sweep 新单宽限，保证“已存在的单”参与撤销判定；
                # 专门验证宽限的用例显式传“刚创建”时间。
                created_at=created_at
                or datetime.now(UTC) - timedelta(
                    seconds=service.PROTECTIVE_FLAT_SWEEP_MIN_AGE_SECONDS + 60
                ),
            )
        )


async def _statuses(db: Database) -> dict[str, str]:
    async with db.session() as session:
        rows = (await session.execute(select(ProtectiveOrder))).scalars().all()
        return {str(row.protective_id): str(row.status) for row in rows}


async def _auto_cancel_audits(db: Database) -> list[dict[str, Any]]:
    async with db.session() as session:
        rows = (
            await session.execute(
                select(AuditLog).where(
                    AuditLog.action == service.AUDIT_PROTECTIVE_AUTO_CANCEL
                )
            )
        ).scalars()
        return [dict(row.detail) for row in rows]


async def _sweep(
    db: Database,
    account_id: int,
    active_scopes: set[tuple[str, str]],
    *,
    source: str = service.AUTO_CANCEL_SOURCE_FILL_SNAPSHOT,
) -> dict[str, list[dict[str, Any]]]:
    async with db.session() as session:
        result = await service.cancel_flat_armed_protectives(
            session,
            account_id=account_id,
            active_scopes=active_scopes,
            source=source,
            now=datetime.now(UTC),
            snapshot_at=datetime.now(UTC),
        )
    return cast(dict[str, list[dict[str, Any]]], result)


async def test_flat_snapshot_cancels_scope_armed_with_audit(db: Database) -> None:
    account_id, _ = await _seed_sweep_scope(db)
    await _add_protective(db, account_id, "sweep-flat")

    result = await _sweep(db, account_id, set())

    assert [item["protective_id"] for item in result["cancelled"]] == ["sweep-flat"]
    assert result["skipped"] == []
    assert (await _statuses(db))["sweep-flat"] == "CANCELLED"
    audits = await _auto_cancel_audits(db)
    assert len(audits) == 1
    detail = audits[0]
    assert detail["protective_id"] == "sweep-flat"
    assert detail["account_id"] == account_id
    assert detail["contract"] == "rb2701"
    assert detail["position_direction"] == "LONG"
    assert detail["before_status"] == "ARMED"
    assert detail["after_status"] == "CANCELLED"
    assert detail["reason"] == service.AUTO_CANCEL_REASON_BROKER_FLAT_CONFIRMED
    assert detail["source"] == service.AUTO_CANCEL_SOURCE_FILL_SNAPSHOT
    assert detail["snapshot_at"] is not None
    assert detail["instance_id"] is None
    assert detail["symbol"] == "rb"
    assert detail["kind"] == "STOP_LOSS"
    assert Decimal(detail["quantity"]) == Decimal("2")
    assert detail["oco_group"] == "oco-sweep-flat"
    assert "error" not in detail


async def test_active_scope_keeps_armed_protective(db: Database) -> None:
    account_id, _ = await _seed_sweep_scope(db)
    await _add_protective(db, account_id, "sweep-active")

    result = await _sweep(db, account_id, {("rb2701", "LONG")})

    assert result == {"cancelled": [], "skipped": []}
    assert (await _statuses(db))["sweep-active"] == "ARMED"
    assert await _auto_cancel_audits(db) == []


async def test_reverse_direction_and_other_contract_do_not_block_or_cross_cancel(
    db: Database,
) -> None:
    """合约总持仓>0 不得保住已平方向；反向/它合约/它账号的保护单不受牵连。"""
    account_id, other_account_id = await _seed_sweep_scope(db)
    await _add_protective(db, account_id, "sweep-long", direction="LONG")
    await _add_protective(db, account_id, "sweep-short", direction="SHORT")
    await _add_protective(db, account_id, "sweep-other-contract", contract="rb2705")
    await _add_protective(db, other_account_id, "sweep-other-account")

    # 柜台只剩 rb2701 空头 + rb2705 多头：rb2701 多头 scope 已 flat。
    result = await _sweep(
        db, account_id, {("rb2701", "SHORT"), ("rb2705", "LONG")}
    )

    assert [item["protective_id"] for item in result["cancelled"]] == ["sweep-long"]
    statuses = await _statuses(db)
    assert statuses["sweep-long"] == "CANCELLED"
    assert statuses["sweep-short"] == "ARMED"
    assert statuses["sweep-other-contract"] == "ARMED"
    assert statuses["sweep-other-account"] == "ARMED"


async def test_strategy_and_manual_protectives_both_cancelled(db: Database) -> None:
    """strict 全来源：instance_id 非空（策略维护）与人工单都按 scope 撤。"""
    account_id, _ = await _seed_sweep_scope(db)
    await _add_protective(db, account_id, "sweep-manual")
    await _add_protective(db, account_id, "sweep-strategy", instance_id="inst-1")

    result = await _sweep(db, account_id, set())

    assert {item["protective_id"] for item in result["cancelled"]} == {
        "sweep-manual",
        "sweep-strategy",
    }
    statuses = await _statuses(db)
    assert statuses["sweep-manual"] == "CANCELLED"
    assert statuses["sweep-strategy"] == "CANCELLED"


async def test_non_armed_statuses_untouched(db: Database) -> None:
    account_id, _ = await _seed_sweep_scope(db)
    for status in ("TRIGGERED", "EXECUTING", "FILLED", "CANCELLED"):
        await _add_protective(
            db, account_id, f"sweep-{status.lower()}", status=status
        )

    result = await _sweep(db, account_id, set())

    assert result == {"cancelled": [], "skipped": []}
    statuses = await _statuses(db)
    assert statuses == {
        "sweep-triggered": "TRIGGERED",
        "sweep-executing": "EXECUTING",
        "sweep-filled": "FILLED",
        "sweep-cancelled": "CANCELLED",
    }


async def test_non_terminal_roll_plan_and_roll_rows_are_skipped(db: Database) -> None:
    account_id, _ = await _seed_sweep_scope(db)
    async with db.session() as session:
        account = await session.get(TradeAccount, account_id)
        assert account is not None
        session.add_all(
            [
                RollPlan(
                    plan_id="sweep-plan",
                    owner_id=account.owner_id,
                    account_id=account_id,
                    symbol="rb",
                    old_contract="rb2701",
                    new_contract="rb2705",
                    direction="LONG",
                    trigger_source="manual",
                    status="PROTECTIVE_REBUILDING",
                    ownership_kind="MANUAL",
                    planned_qty=Decimal("0"),
                ),
                # 终态计划的残留 roll_plan_id 不再构成换月保护。
                RollPlan(
                    plan_id="sweep-plan-done",
                    owner_id=account.owner_id,
                    account_id=account_id,
                    symbol="rb",
                    old_contract="rb2703",
                    new_contract="rb2707",
                    direction="LONG",
                    trigger_source="manual",
                    status="COMPLETED",
                    ownership_kind="MANUAL",
                    planned_qty=Decimal("0"),
                ),
            ]
        )
    await _add_protective(db, account_id, "sweep-old")
    await _add_protective(db, account_id, "sweep-new", contract="rb2705")
    # 行仍挂非终态计划 → 跳过（换月重建中）。
    await _add_protective(
        db,
        account_id,
        "sweep-roll-row-active",
        contract="rb2710",
        roll_plan_id="sweep-plan",
    )
    # 行挂终态计划的残留 roll_plan_id → 按 flat scope 正常撤销。
    await _add_protective(
        db,
        account_id,
        "sweep-roll-row-terminal",
        contract="rb2712",
        roll_plan_id="sweep-plan-done",
    )

    result = await _sweep(db, account_id, set())

    assert [item["protective_id"] for item in result["cancelled"]] == [
        "sweep-roll-row-terminal"
    ]
    assert {item["protective_id"] for item in result["skipped"]} == {
        "sweep-old",
        "sweep-new",
        "sweep-roll-row-active",
    }
    reasons = {item["protective_id"]: item["reason"] for item in result["skipped"]}
    assert reasons["sweep-old"] == service.AUTO_CANCEL_SKIP_ROLL_IN_PROGRESS
    assert reasons["sweep-new"] == service.AUTO_CANCEL_SKIP_ROLL_IN_PROGRESS
    assert reasons["sweep-roll-row-active"] == service.AUTO_CANCEL_SKIP_ROLL_ROW
    statuses = await _statuses(db)
    assert statuses["sweep-old"] == "ARMED"
    assert statuses["sweep-new"] == "ARMED"
    assert statuses["sweep-roll-row-active"] == "ARMED"
    assert statuses["sweep-roll-row-terminal"] == "CANCELLED"
    audits = await _auto_cancel_audits(db)
    assert [item["protective_id"] for item in audits] == ["sweep-roll-row-terminal"]


async def test_terminal_roll_plan_does_not_block_sweep(db: Database) -> None:
    account_id, _ = await _seed_sweep_scope(db)
    async with db.session() as session:
        account = await session.get(TradeAccount, account_id)
        assert account is not None
        session.add(
            RollPlan(
                plan_id="sweep-plan-done",
                owner_id=account.owner_id,
                account_id=account_id,
                symbol="rb",
                old_contract="rb2701",
                new_contract="rb2705",
                direction="LONG",
                trigger_source="manual",
                status="COMPLETED",
                ownership_kind="MANUAL",
                planned_qty=Decimal("0"),
            )
        )
    await _add_protective(db, account_id, "sweep-after-roll")

    result = await _sweep(db, account_id, set())

    assert [item["protective_id"] for item in result["cancelled"]] == [
        "sweep-after-roll"
    ]
    assert (await _statuses(db))["sweep-after-roll"] == "CANCELLED"


async def test_repeated_sweep_is_idempotent_and_not_reaudited(db: Database) -> None:
    account_id, _ = await _seed_sweep_scope(db)
    await _add_protective(db, account_id, "sweep-idem")

    first = await _sweep(db, account_id, set())
    second = await _sweep(db, account_id, set())

    assert len(first["cancelled"]) == 1
    assert second == {"cancelled": [], "skipped": []}
    assert len(await _auto_cancel_audits(db)) == 1


async def test_new_protective_kept_within_grace_then_cancelled_after_grace(
    db: Database,
) -> None:
    """旧 flat 快照不得误撤刚创建的保护单；超过 30s 宽限后下一轮再撤。"""
    account_id, _ = await _seed_sweep_scope(db)
    await _add_protective(
        db,
        account_id,
        "sweep-new-manual",
        created_at=datetime.now(UTC),
    )
    await _add_protective(
        db,
        account_id,
        "sweep-new-strategy",
        instance_id="inst-new",
        created_at=datetime.now(UTC),
    )

    first = await _sweep(db, account_id, set())

    assert first == {"cancelled": [], "skipped": []}
    assert (await _statuses(db)) == {
        "sweep-new-manual": "ARMED",
        "sweep-new-strategy": "ARMED",
    }
    assert await _auto_cancel_audits(db) == []

    # 下一轮快照时两单已超过宽限：按同一 scope 撤（人工/策略一致）。
    stale_created_at = datetime.now(UTC) - timedelta(
        seconds=service.PROTECTIVE_FLAT_SWEEP_MIN_AGE_SECONDS + 1
    )
    async with db.session() as session:
        await session.execute(
            update(ProtectiveOrder)
            .where(
                ProtectiveOrder.protective_id.in_(
                    ["sweep-new-manual", "sweep-new-strategy"]
                )
            )
            .values(created_at=stale_created_at)
        )

    second = await _sweep(db, account_id, set())

    assert {item["protective_id"] for item in second["cancelled"]} == {
        "sweep-new-manual",
        "sweep-new-strategy",
    }
    assert set((await _statuses(db)).values()) == {"CANCELLED"}
    assert len(await _auto_cancel_audits(db)) == 2


async def test_target_scopes_narrows_sql_lock_and_only_cancels_target(
    db: Database,
) -> None:
    """target_scopes 在 SELECT 阶段收窄：只锁/只撤目标 scope，其它行保持 ARMED。"""
    account_id, other_account_id = await _seed_sweep_scope(db)
    await _add_protective(
        db, account_id, "target-hit", contract="rb2701", direction="LONG"
    )
    await _add_protective(
        db, account_id, "other-contract", contract="rb2705", direction="LONG"
    )
    await _add_protective(
        db, account_id, "other-direction", contract="rb2701", direction="SHORT"
    )
    await _add_protective(
        db, other_account_id, "other-account", contract="rb2701", direction="LONG"
    )

    locked_sql: list[str] = []

    def _capture(
        _conn: Any,
        _cursor: Any,
        statement: str,
        _parameters: Any,
        _context: Any,
        _executemany: bool,
    ) -> None:
        lowered = statement.lower()
        if "protective_orders" in lowered and "for update" in lowered:
            locked_sql.append(statement)

    event.listen(db.engine.sync_engine, "before_cursor_execute", _capture)
    try:
        async with db.session() as session:
            result = await service.cancel_flat_armed_protectives(
                session,
                account_id=account_id,
                active_scopes=(),
                target_scopes=[("RB2701", "LONG")],
                now=datetime.now(UTC),
                reason="MANUAL_CLOSE_FLAT",
                min_age_seconds=0.0,
                skip_all_roll_rows=True,
                write_audit=False,
                audit_extra={"manual_close_task_id": "task-narrow"},
            )
    finally:
        event.remove(db.engine.sync_engine, "before_cursor_execute", _capture)

    assert [item["protective_id"] for item in result["cancelled"]] == ["target-hit"]
    assert result["skipped"] == []
    detail = result["cancelled"][0]
    assert detail["reason"] == "MANUAL_CLOSE_FLAT"
    assert detail["manual_close_task_id"] == "task-narrow"
    assert detail["contract"] == "rb2701"
    assert detail["position_direction"] == "LONG"

    # SQL 阶段按 scope 收窄：单 scope 只生成一个 lower(trim(...)) 条件 + FOR UPDATE。
    assert len(locked_sql) == 1
    sql = locked_sql[0].lower()
    assert "for update" in sql
    assert sql.count("lower(trim(") == 1

    statuses = await _statuses(db)
    assert statuses["target-hit"] == "CANCELLED"
    assert statuses["other-contract"] == "ARMED"
    assert statuses["other-direction"] == "ARMED"
    assert statuses["other-account"] == "ARMED"
