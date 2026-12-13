"""人工平仓：完成时同 scope 保护单撤销与审计。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select

from futures_trading.common.types import ZERO
from futures_trading.trading.application.execution import manual_close_runner as runner_module
from futures_trading.trading.application.execution import reconciliation_service as reconciliation_service_module
from futures_trading.trading.application.execution.manual_close_runner import (
    ManualCloseRunner,
    RealtimePosition,
)
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import (
    AuditLog,
    Order,
    RiskEvent,
)

from ._manual_close_runner_support import (
    FakeClock,
    FakeExecutor,
    FakeGateway,
    FakeSession,
    _auto_cancel_audits,
    _completed_audit_detail,
    _count,
    _load_legs,
    _load_ownership,
    _load_protective,
    _load_task,
    _make_task,
    _release_audits,
    _runner,
    _seed_account,
    _seed_open_order,
    _seed_owner,
    _seed_ownership,
    _seed_protective,
    _seed_roll_plan,
)
from ._manual_close_runner_support import (
    runner_db as runner_db,
)

pytestmark = pytest.mark.db

TASK_CONTRACT = "rb2701"
POSITION_ROWS = [
    {
        "InstrumentID": TASK_CONTRACT,
        "PosiDirection": "2",
        "Position": "2",
        "TodayPosition": "0",
        "YdPosition": "2",
    }
]


async def test_completed_flat_cancels_same_scope_armed_protectives_with_oco_sibling(
    runner_db: Database,
) -> None:
    """同四元组 ARMED（含 OCO 兄弟）同撤，不调交易所撤单。"""
    db = runner_db
    account_id = await _seed_account(db)
    owner_id = await _seed_owner(db)
    main_id = await _seed_protective(db, account_id, owner_id, oco_group="oco-a")
    sibling_id = await _seed_protective(db, account_id, owner_id, oco_group="oco-a")
    task_pk, task_id, _legs = await _make_task(db, account_id, legs=[("CLOSE_YESTERDAY", "2")])
    gateway = FakeGateway()
    executor = FakeExecutor(db, behavior="fill", gateway=gateway)

    assert await _runner({account_id: FakeSession(executor, gateway)}, FakeClock()).run_once() == 1

    assert (await _load_task(db, task_pk)).status == "COMPLETED"
    assert (await _load_protective(db, main_id)).status == "CANCELLED"
    assert (await _load_protective(db, sibling_id)).status == "CANCELLED"
    audits = await _auto_cancel_audits(db)
    assert {item["protective_id"] for item in audits} == {main_id, sibling_id}
    assert executor.cancel_calls == []
    detail = await _completed_audit_detail(db, task_id)
    assert detail["protective_auto_cancel_count"] == 2
    assert set(detail["protective_auto_cancel_ids"]) == {main_id, sibling_id}
    assert detail["protective_auto_cancel_skipped"] == []
    assert detail["auto_cancel_orders"] is False


async def test_completed_flat_leaves_triggered_protective_untouched(
    runner_db: Database,
) -> None:
    """TRIGGERED 保护单不参与撤销（在途减仓由网关自行收敛）。"""
    db = runner_db
    account_id = await _seed_account(db)
    owner_id = await _seed_owner(db)
    triggered_id = await _seed_protective(db, account_id, owner_id, status="TRIGGERED")
    task_pk, _task_id, _legs = await _make_task(db, account_id, legs=[("CLOSE_YESTERDAY", "2")])
    task = await _load_task(db, task_pk)
    legs = await _load_legs(db, task_pk)
    runner = _runner({}, FakeClock())

    await runner._finish(
        task,
        legs,
        "COMPLETED",
        code="COMPLETED",
        error=None,
        now=datetime.now(UTC),
        position=RealtimePosition(total=ZERO, today=ZERO, yesterday=ZERO),
    )

    assert (await _load_task(db, task_pk)).status == "COMPLETED"
    assert (await _load_protective(db, triggered_id)).status == "TRIGGERED"
    assert await _auto_cancel_audits(db) == []


async def test_completed_flat_does_not_touch_other_scope_protective_orders(
    runner_db: Database,
) -> None:
    """异账号 / 异合约 / 异方向的 ARMED 保护单一律不动。"""
    db = runner_db
    account_id = await _seed_account(db)
    other_account_id = await _seed_account(db)
    owner_id = await _seed_owner(db)
    other_contract = await _seed_protective(db, account_id, owner_id, contract="rb2705")
    other_account = await _seed_protective(db, other_account_id, owner_id)
    other_direction = await _seed_protective(db, account_id, owner_id, position_direction="SHORT")
    task_pk, task_id, _legs = await _make_task(db, account_id, legs=[("CLOSE_YESTERDAY", "2")])
    gateway = FakeGateway()
    executor = FakeExecutor(db, behavior="fill", gateway=gateway)

    assert await _runner({account_id: FakeSession(executor, gateway)}, FakeClock()).run_once() == 1

    assert (await _load_task(db, task_pk)).status == "COMPLETED"
    for protective_id in (other_contract, other_account, other_direction):
        assert (await _load_protective(db, protective_id)).status == "ARMED"
    assert await _auto_cancel_audits(db) == []
    detail = await _completed_audit_detail(db, task_id)
    assert detail["protective_auto_cancel_count"] == 0
    assert detail["protective_auto_cancel_ids"] == []
    assert detail["auto_cancel_orders"] is False


async def test_completed_flat_without_armed_writes_no_auto_cancel_audit(
    runner_db: Database,
) -> None:
    """无 ARMED 单：任务照常 COMPLETED，0 条逐单审计（Q7 不写 noop）。"""
    db = runner_db
    account_id = await _seed_account(db)
    owner_id = await _seed_owner(db)
    cancelled_id = await _seed_protective(db, account_id, owner_id, status="CANCELLED")
    task_pk, task_id, _legs = await _make_task(db, account_id, legs=[("CLOSE_YESTERDAY", "2")])
    gateway = FakeGateway()
    executor = FakeExecutor(db, behavior="fill", gateway=gateway)

    assert await _runner({account_id: FakeSession(executor, gateway)}, FakeClock()).run_once() == 1

    assert (await _load_task(db, task_pk)).status == "COMPLETED"
    assert (await _load_protective(db, cancelled_id)).status == "CANCELLED"
    assert await _auto_cancel_audits(db) == []
    detail = await _completed_audit_detail(db, task_id)
    assert detail["protective_auto_cancel_count"] == 0
    assert detail["protective_auto_cancel_ids"] == []


async def test_repeated_completion_does_not_cancel_protectives_again(
    runner_db: Database,
) -> None:
    """重复完成（任务已 COMPLETED）不产生第二次撤销。"""
    db = runner_db
    account_id = await _seed_account(db)
    owner_id = await _seed_owner(db)
    protective_id = await _seed_protective(db, account_id, owner_id)
    task_pk, _task_id, _legs = await _make_task(db, account_id, legs=[("CLOSE_YESTERDAY", "2")])
    gateway = FakeGateway()
    executor = FakeExecutor(db, behavior="fill", gateway=gateway)
    clock = FakeClock()
    runner = _runner({account_id: FakeSession(executor, gateway)}, clock)

    assert await runner.run_once() == 1
    assert len(await _auto_cancel_audits(db)) == 1
    clock.advance(timedelta(seconds=1))
    assert await runner.run_once() == 0

    task = await _load_task(db, task_pk)
    legs = await _load_legs(db, task_pk)
    await runner._finish(
        task,
        legs,
        "COMPLETED",
        code="COMPLETED",
        error=None,
        now=clock(),
        position=RealtimePosition(total=ZERO, today=ZERO, yesterday=ZERO),
    )

    assert (await _load_protective(db, protective_id)).status == "CANCELLED"
    assert len(await _auto_cancel_audits(db)) == 1


async def test_auto_cancel_audit_detail_contains_scope_and_task_fields(
    runner_db: Database,
) -> None:
    """逐单审计含 reason/manual_close_task_id/oco_group/roll_plan_id/instance_id。"""
    db = runner_db
    account_id = await _seed_account(db)
    owner_id = await _seed_owner(db)
    protective_id = await _seed_protective(
        db,
        account_id,
        owner_id,
        oco_group="oco-detail",
        instance_id="si-protect",
        kind="TAKE_PROFIT",
        quantity="2",
    )
    task_pk, task_id, _legs = await _make_task(db, account_id, legs=[("CLOSE_YESTERDAY", "2")])
    gateway = FakeGateway()
    executor = FakeExecutor(db, behavior="fill", gateway=gateway)

    assert await _runner({account_id: FakeSession(executor, gateway)}, FakeClock()).run_once() == 1

    assert (await _load_task(db, task_pk)).status == "COMPLETED"
    assert await _auto_cancel_audits(db) == [
        {
            "protective_id": protective_id,
            "account_id": account_id,
            "symbol": "rb",
            "contract": TASK_CONTRACT,
            "position_direction": "LONG",
            "before_status": "ARMED",
            "after_status": "CANCELLED",
            "reason": "MANUAL_CLOSE_FLAT",
            "manual_close_task_id": task_id,
            "oco_group": "oco-detail",
            "roll_plan_id": None,
            "instance_id": "si-protect",
            "kind": "TAKE_PROFIT",
            "quantity": "2",
        }
    ]


async def test_completed_flat_skips_scope_with_active_roll_plan(
    runner_db: Database,
) -> None:
    """scope 存在非终态 RollPlan → 整体跳过，保护单保持 ARMED 且留痕。"""
    db = runner_db
    account_id = await _seed_account(db)
    owner_id = await _seed_owner(db)
    plan_id = await _seed_roll_plan(db, account_id, owner_id, status="PROTECTIVE_REBUILDING")
    protective_id = await _seed_protective(db, account_id, owner_id)
    task_pk, task_id, _legs = await _make_task(db, account_id, legs=[("CLOSE_YESTERDAY", "2")])
    gateway = FakeGateway()
    executor = FakeExecutor(db, behavior="fill", gateway=gateway)

    assert await _runner({account_id: FakeSession(executor, gateway)}, FakeClock()).run_once() == 1

    assert (await _load_task(db, task_pk)).status == "COMPLETED"
    assert (await _load_protective(db, protective_id)).status == "ARMED"
    assert await _auto_cancel_audits(db) == []
    detail = await _completed_audit_detail(db, task_id)
    assert detail["protective_auto_cancel_count"] == 0
    assert detail["protective_auto_cancel_skipped"] == [{"reason": "ROLL_IN_PROGRESS", "roll_plan_id": plan_id}]


async def test_completed_flat_skips_roll_linked_row_when_plan_terminal(
    runner_db: Database,
) -> None:
    """计划已终态时：roll_plan_id 非空的行跳过（ROLL_ROW），其它 ARMED 照撤。"""
    db = runner_db
    account_id = await _seed_account(db)
    owner_id = await _seed_owner(db)
    plan_id = await _seed_roll_plan(db, account_id, owner_id, status="COMPLETED")
    linked_id = await _seed_protective(db, account_id, owner_id, roll_plan_id=plan_id)
    plain_id = await _seed_protective(db, account_id, owner_id)
    task_pk, task_id, _legs = await _make_task(db, account_id, legs=[("CLOSE_YESTERDAY", "2")])
    gateway = FakeGateway()
    executor = FakeExecutor(db, behavior="fill", gateway=gateway)

    assert await _runner({account_id: FakeSession(executor, gateway)}, FakeClock()).run_once() == 1

    assert (await _load_task(db, task_pk)).status == "COMPLETED"
    assert (await _load_protective(db, linked_id)).status == "ARMED"
    assert (await _load_protective(db, plain_id)).status == "CANCELLED"
    assert [item["protective_id"] for item in await _auto_cancel_audits(db)] == [plain_id]
    detail = await _completed_audit_detail(db, task_id)
    assert detail["protective_auto_cancel_skipped"] == [{"protective_id": linked_id, "reason": "ROLL_ROW"}]


async def test_completed_flat_records_pending_open_orders_without_auto_cancel(
    runner_db: Database,
) -> None:
    """Q2：同 scope 未成交 OPEN 挂单只留痕 + P1 风险事件，不撤不改状态。"""
    db = runner_db
    account_id = await _seed_account(db)
    open_order_id = await _seed_open_order(db, account_id, status="SUBMITTED")
    task_pk, task_id, _legs = await _make_task(db, account_id, legs=[("CLOSE_YESTERDAY", "2")])
    gateway = FakeGateway()
    executor = FakeExecutor(db, behavior="fill", gateway=gateway)

    assert await _runner({account_id: FakeSession(executor, gateway)}, FakeClock()).run_once() == 1

    assert (await _load_task(db, task_pk)).status == "COMPLETED"
    detail = await _completed_audit_detail(db, task_id)
    assert detail["pending_open_orders"] == [open_order_id]
    assert executor.cancel_calls == []
    async with db.session() as session:
        stored = (await session.execute(select(Order).where(Order.order_id == open_order_id))).scalar_one()
    assert stored.status == "SUBMITTED"
    assert await _count(db, RiskEvent, RiskEvent.rule == runner_module.RISK_PENDING_OPEN) == 1


async def test_auto_cancel_failure_rolls_back_completion_and_keeps_task_active(
    runner_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """撤销 SQL 抛错 → 同事务回滚：任务非终态、保护单仍 ARMED、ownership 未释放。"""
    db = runner_db
    account_id = await _seed_account(db)
    owner_id = await _seed_owner(db)
    protective_id = await _seed_protective(db, account_id, owner_id)
    ownership_pk = await _seed_ownership(db, account_id, remaining="2")
    task_pk, _task_id, _legs = await _make_task(db, account_id, legs=[("CLOSE_YESTERDAY", "2")])

    async def _raise(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("自动撤销保护单失败")

    monkeypatch.setattr(ManualCloseRunner, "_cancel_protectives_in_session", _raise)
    gateway = FakeGateway()
    executor = FakeExecutor(db, behavior="fill", gateway=gateway)

    assert await _runner({account_id: FakeSession(executor, gateway)}, FakeClock()).run_once() == 1

    task = await _load_task(db, task_pk)
    # 异常上抛语义不变（run_once 记日志后仍走原 defer）：活动态而非终态。
    assert task.status == "RETRY_WAIT"
    assert task.status != "COMPLETED"
    assert task.completed_at is None
    assert (await _load_protective(db, protective_id)).status == "ARMED"
    ownership = await _load_ownership(db, ownership_pk)
    assert ownership.remaining_qty == Decimal("2")
    assert ownership.released_at is None
    assert await _release_audits(db) == []
    assert await _auto_cancel_audits(db) == []
    assert await _count(db, AuditLog, AuditLog.action == "manual_close.task.completed") == 0


async def test_deadline_escalates_manual_required_when_completion_keeps_failing(
    runner_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """撤销持续抛错 + next_retry 被截断到 deadline → 到点仍转 MANUAL_REQUIRED。"""
    db = runner_db
    account_id = await _seed_account(db)
    owner_id = await _seed_owner(db)
    protective_id = await _seed_protective(db, account_id, owner_id)
    task_pk, _task_id, _legs = await _make_task(db, account_id, legs=[("CLOSE_YESTERDAY", "2")])

    async def _raise(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("自动撤销保护单失败")

    monkeypatch.setattr(ManualCloseRunner, "_cancel_protectives_in_session", _raise)
    gateway = FakeGateway()
    executor = FakeExecutor(db, behavior="fill", gateway=gateway)
    clock = FakeClock()
    runner = _runner({account_id: FakeSession(executor, gateway)}, clock)

    # 第 1 轮：成交后完成被撤销 SQL 打断 → 原 defer（WAIT）。
    assert await runner.run_once() == 1
    assert (await _load_task(db, task_pk)).status == "RETRY_WAIT"

    # 第 2 轮：临近 deadline 再次抛错 → next_retry 被截断到 deadline（依据）。
    clock.advance(timedelta(minutes=29, seconds=59))
    assert await runner.run_once() == 1
    task = await _load_task(db, task_pk)
    assert task.status == "RETRY_WAIT"
    assert task.next_retry_at == task.deadline_at

    # 第 3 轮：仅过 2 秒（远小于任何退避）即被重领 → 必须转人工而非热重试。
    clock.advance(timedelta(seconds=2))
    assert await runner.run_once() == 1
    task = await _load_task(db, task_pk)
    assert task.status == "MANUAL_REQUIRED"
    assert task.last_error_code == "DEADLINE_EXCEEDED"
    assert (await _load_protective(db, protective_id)).status == "ARMED"
    assert await _auto_cancel_audits(db) == []
    assert await _count(db, RiskEvent, RiskEvent.rule == runner_module.RISK_TIMEOUT) == 1


async def test_auto_cancel_ignores_roll_plan_with_opposite_direction(
    runner_db: Database,
) -> None:
    """同合约反向（SHORT）非终态 RollPlan 不属于本 scope → 照常撤销。"""
    db = runner_db
    account_id = await _seed_account(db)
    owner_id = await _seed_owner(db)
    await _seed_roll_plan(db, account_id, owner_id, direction="SHORT", status="PROTECTIVE_REBUILDING")
    protective_id = await _seed_protective(db, account_id, owner_id)
    task_pk, task_id, _legs = await _make_task(db, account_id, legs=[("CLOSE_YESTERDAY", "2")])
    gateway = FakeGateway()
    executor = FakeExecutor(db, behavior="fill", gateway=gateway)

    assert await _runner({account_id: FakeSession(executor, gateway)}, FakeClock()).run_once() == 1

    assert (await _load_task(db, task_pk)).status == "COMPLETED"
    assert (await _load_protective(db, protective_id)).status == "CANCELLED"
    assert [item["protective_id"] for item in await _auto_cancel_audits(db)] == [protective_id]
    detail = await _completed_audit_detail(db, task_id)
    assert detail["protective_auto_cancel_count"] == 1
    assert detail["protective_auto_cancel_skipped"] == []


async def test_completion_uses_shared_flat_sweep_helper_with_task_scope(
    runner_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """人工完成走共享 helper，并限定 task scope（不撤其它合约/方向）。"""
    db = runner_db
    account_id = await _seed_account(db)
    owner_id = await _seed_owner(db)
    task_scope_id = await _seed_protective(db, account_id, owner_id)
    other_contract_id = await _seed_protective(db, account_id, owner_id, contract="rb2705")
    other_direction_id = await _seed_protective(db, account_id, owner_id, position_direction="SHORT")
    task_pk, task_id, _legs = await _make_task(db, account_id, legs=[("CLOSE_YESTERDAY", "2")])
    calls: list[dict[str, Any]] = []
    original = runner_module.cancel_flat_armed_protectives

    async def spy(*args: Any, **kwargs: Any) -> Any:
        calls.append(dict(kwargs))
        return await original(*args, **kwargs)

    monkeypatch.setattr(runner_module, "cancel_flat_armed_protectives", spy)
    gateway = FakeGateway()
    executor = FakeExecutor(db, behavior="fill", gateway=gateway)

    assert await _runner({account_id: FakeSession(executor, gateway)}, FakeClock()).run_once() == 1

    assert (await _load_task(db, task_pk)).status == "COMPLETED"
    assert len(calls) == 1
    assert set(calls[0]["target_scopes"]) == {(TASK_CONTRACT, "LONG")}
    assert calls[0]["active_scopes"] == ()
    assert calls[0]["reason"] == runner_module.AUTO_CANCEL_REASON_FLAT
    assert calls[0]["min_age_seconds"] == 0.0
    assert calls[0]["skip_all_roll_rows"] is True
    assert calls[0]["write_audit"] is False
    assert calls[0]["source"] is None
    assert calls[0]["audit_extra"] == {"manual_close_task_id": task_id}

    assert (await _load_protective(db, task_scope_id)).status == "CANCELLED"
    assert (await _load_protective(db, other_contract_id)).status == "ARMED"
    assert (await _load_protective(db, other_direction_id)).status == "ARMED"
    audits = await _auto_cancel_audits(db)
    assert [item["protective_id"] for item in audits] == [task_scope_id]
    assert audits[0]["manual_close_task_id"] == task_id
    detail = await _completed_audit_detail(db, task_id)
    assert detail["protective_auto_cancel_count"] == 1
    assert detail["protective_auto_cancel_ids"] == [task_scope_id]
    assert detail["protective_auto_cancel_skipped"] == []


async def test_partial_close_then_snapshot_callback_shrinks_protective(
    runner_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """人工部分平仓 remaining>0：任务完成不撤保护单，快照回调按剩余持仓缩量。"""
    from futures_trading.processes.trade_gateway import TradeGateway
    from futures_trading.trading.application.risk_protection import (
        order_service as po_service,
    )

    db = runner_db
    account_id = await _seed_account(db)
    owner_id = await _seed_owner(db)
    protective_id = await _seed_protective(db, account_id, owner_id, quantity="2")
    task_pk, _task_id, _legs = await _make_task(db, account_id, legs=[("CLOSE_YESTERDAY", "1")])
    gateway_broker = FakeGateway()
    executor = FakeExecutor(db, behavior="fill", gateway=gateway_broker)
    runner_session = FakeSession(executor, gateway_broker)
    monkeypatch.setattr("futures_trading.processes.trade_gateway_fill_snapshot.database", db)

    async def _noop(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(reconciliation_service_module, "write_broker_positions", _noop)
    trade_gateway = TradeGateway([], dry_run=True)
    callback_accounts: list[int] = []

    async def _on_filled(account: int) -> None:
        callback_accounts.append(account)
        await trade_gateway._refresh_position_snapshot(account, {account: runner_session})

    try:
        assert await _runner({account_id: runner_session}, FakeClock(), on_filled=_on_filled).run_once() == 1
    finally:
        trade_gateway._quote_redis.close()

    task = await _load_task(db, task_pk)
    assert task.status == "COMPLETED"
    assert task.result_remaining is not None
    assert Decimal(task.result_remaining) == Decimal("1")
    assert callback_accounts == [account_id]
    row = await _load_protective(db, protective_id)
    assert row.status == "ARMED"
    assert Decimal(row.quantity) == Decimal("1")
    async with db.session() as session:
        audits = (
            await session.execute(
                select(AuditLog)
                .where(AuditLog.action == po_service.AUDIT_PROTECTIVE_QUANTITY_SYNC)
                .order_by(AuditLog.id)
            )
        ).scalars()
        details = [dict(item.detail) for item in audits]
    assert [item["protective_id"] for item in details] == [protective_id]
    assert details[0]["before_quantity"] == "2"
    assert details[0]["after_quantity"] == "1"
