"""F-10-P1（W-P1-6）E2E 夹具：人工平仓归零 → 同 scope ARMED 保护单自动撤销。

**仅测试基建，不改业务代码**。给 `frontend/tests/e2e/manual_close_auto_cancel.spec.ts`
提供「真实后端 + 真实 DB」的最小现场：

- owner：`<E2E_USERNAME>_mc`（独立 e2e_ 用户，普通角色、随机不可用口令；spec 以
  admin 身份用 owner 作用域**只读**查看，不登录该用户）；
- 账号：`E2E-F10P1-MC`（假前置 tcp://127.0.0.1:1，不连柜台）；
- 现场：1 手 rb2701 LONG + 目标 ARMED 止损（rb2701）+ 对照 ARMED 止损（hc2701）
  + 一条「leg 已成交、待完成」的平仓任务；
- 推进：直接调用生产 `ManualCloseRunner.run_once()`（与 trade_gateway 内同一入口），
  只把「柜台实时持仓快照」换成空列表 —— 这是真 CTP 才有的**外部边界**，不是给业务
  逻辑打桩。runner 走真实 `_maybe_complete → _finish → _cancel_protectives_in_session`，
  真实事务提交、真实 `protective.auto_cancel` 审计、真实 ownership 释放（无行=no-op）。

为什么不用真实 CTP：`scripts/test/run_e2e.sh` 按设计**不启动 trade_gateway**，且 E2E
假账号的 trade_front 指向 127.0.0.1:1，任务永远停在 PENDING（runner 只在
`processes/trade_gateway.py:_manual_close_loop` 里）。本夹具只补「触发进程」这一环，
不伪造业务结果。**这不是 T3**：不得冒充真实 CTP 验收（W-P1-7 另排期）。

幂等：每次运行先按固定 id 删除本夹具行再重建，重复执行不产生第二份数据；
`E2E_DELETE=1` 清理 task/legs/attempts/orders/positions/protective/审计/账号/owner，
不留测试账号与持仓。

用法（api_e2e 容器内，run_e2e.sh 自动调用）：
    PYTHONPATH=src E2E_USERNAME=e2e_... E2E_ALLOW_DB=autotrade_test \
        python3 scripts/seed/seed_e2e_manual_close.py
    PYTHONPATH=src E2E_USERNAME=e2e_... E2E_DELETE=1 E2E_ALLOW_DB=autotrade_test \
        python3 scripts/seed/seed_e2e_manual_close.py
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

from sqlalchemy import delete, select

from futures_trading.common.crypto import encrypt
from futures_trading.common.security import hash_password
from futures_trading.common.settings import settings
from futures_trading.trading.application.execution.manual_close_runner import ManualCloseRunner
from futures_trading.trading.application.execution.manual_close_service import leg_signal_id
from futures_trading.trading.infrastructure.persistence.database import database
from futures_trading.trading.infrastructure.persistence.models import (
    AuditLog,
    ManualCloseLeg,
    ManualCloseTask,
    Order,
    Position,
    ProtectiveOrder,
    TradeAccount,
    WebUser,
)

_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from scripts.seed.seed_e2e_user import (  # noqa: E402
    SeedGuardError,
    read_e2e_username,
    validate_database_allowed,
    validate_e2e_username,
)

# ---- 夹具标识（固定值 ⇒ 幂等与 spec 断言都不依赖运行期随机数） ----
OWNER_SUFFIX = "_mc"
ACCOUNT_NAME = "E2E-F10P1-MC"
INSTANCE_ID = "e2e-f10p1-mc"
CONTRACT_TARGET = "rb2701"
CONTRACT_CONTROL = "hc2701"
TASK_ID = "e2e-f10p1-mc-task"
CLIENT_REQUEST_ID = "e2e-f10p1-mc-close"
LEG_ORDER_ID = "e2e-f10p1-mc-fill"
LEG_IDEMPOTENCY_KEY = "e2e-f10p1-mc-fill-key"
PO_TARGET = "e2e-f10p1-mc-po-target"
PO_CONTROL = "e2e-f10p1-mc-po-control"
FAKE_FRONT = "tcp://127.0.0.1:1"
SEED_ACTOR = "seed_e2e_manual_close"


class _FakeGateway:
    """只实现 runner 需要的「柜台实时持仓」外部边界；返回空列表 = 柜台已 flat。"""

    ready = True

    @staticmethod
    def position_snapshot() -> list[dict[str, object]]:
        return []


class _FakeSession:
    """runner 的最小会话形态（见 ManualCloseRunner docstring：测试可传同形 fake）。"""

    active = True
    retained = False

    def __init__(self) -> None:
        self.gateway = _FakeGateway()

    class _NoExecutor:
        @staticmethod
        def execute(*_args: object, **_kwargs: object) -> None:
            raise AssertionError("本夹具的 leg 已成交，runner 不应提交报单")

        @staticmethod
        def has_submitted(*_args: object, **_kwargs: object) -> bool:
            return False

    executor = _NoExecutor()


async def _owner(session, username: str) -> WebUser | None:
    return (
        await session.execute(select(WebUser).where(WebUser.username == username))
    ).scalars().one_or_none()


async def _ensure_owner(session, username: str) -> WebUser:
    validate_e2e_username(username)
    user = await _owner(session, username)
    if user is None:
        # 从不用于登录：随机口令（与 W-MA-E 的 `_other` 同款做法）。
        user = WebUser(
            username=username,
            password_hash=hash_password(f"e2e-mc-{uuid4().hex}"),
            role="user",
            live_enabled=False,
        )
        session.add(user)
        await session.flush()
    return user


async def _account(session, owner: WebUser) -> TradeAccount:
    row = (
        await session.execute(
            select(TradeAccount).where(
                TradeAccount.owner_id == owner.id, TradeAccount.name == ACCOUNT_NAME
            )
        )
    ).scalars().first()
    if row is not None:
        return row
    # 直接建行、**不走 AccountService.create_account**：该服务会给 owner 首个账号
    # 自动激活并做行情会话容量预检（W-MA-E 容量夹具在场时会 409/异常），而本夹具
    # 只被 admin 以 owner 作用域只读查看，从不需要激活，也不需要连柜台。
    row = TradeAccount(
        owner_id=int(owner.id),
        name=ACCOUNT_NAME,
        broker_id="9999",
        environment="SIM",
        ctp_session_profile="STANDARD",
        # CTP user_id ≤ 12 字节。
        user_id="f10p1mc",
        encrypted_password=encrypt("e2e-not-a-real-ctp-password"),
        app_id="simnow_client_test",
        encrypted_auth_code=encrypt("0000000000000000"),
        auth_required=True,
        md_front=FAKE_FRONT,
        trade_front=FAKE_FRONT,
        is_active=False,
    )
    session.add(row)
    await session.flush()
    return row


def _protective(*, owner_id: int, account_id: int, contract: str, protective_id: str) -> ProtectiveOrder:
    return ProtectiveOrder(
        protective_id=protective_id,
        owner_id=owner_id,
        account_id=account_id,
        instance_id=None,
        contract=contract,
        symbol="".join(ch for ch in contract if not ch.isdigit()),
        position_direction="LONG",
        kind="STOP_LOSS",
        # 远离现价，trade_gateway 即使存在也不会触发（隔离栈本就没有）。
        trigger_price=Decimal("1"),
        trigger_when="LTE",
        quantity=Decimal("1"),
        trailing_mode="NONE",
        status="ARMED",
        created_by=SEED_ACTOR,
    )


async def _purge(session, *, owner_id: int | None = None) -> None:
    """删除本夹具的全部行（幂等；不触碰其他账号的数据）。"""
    account_ids: list[int] = []
    if owner_id is not None:
        account_ids = [
            int(value)
            for value in (
                await session.execute(
                    select(TradeAccount.id).where(TradeAccount.owner_id == owner_id)
                )
            ).scalars()
        ]
    if account_ids:
        task_pks = (
            await session.execute(
                select(ManualCloseTask.id).where(
                    ManualCloseTask.account_id.in_(account_ids)
                )
            )
        ).scalars().all()
        if task_pks:
            await session.execute(
                delete(ManualCloseLeg).where(ManualCloseLeg.task_id.in_(task_pks))
            )
        await session.execute(
            delete(ManualCloseTask).where(ManualCloseTask.account_id.in_(account_ids))
        )
        await session.execute(
            delete(AuditLog).where(
                AuditLog.action == "protective.auto_cancel",
                AuditLog.detail["manual_close_task_id"].astext == TASK_ID,
            )
        )
        await session.execute(delete(Order).where(Order.account_id.in_(account_ids)))
        await session.execute(
            delete(ProtectiveOrder).where(ProtectiveOrder.account_id.in_(account_ids))
        )
        await session.execute(
            delete(Position).where(Position.instance_id == INSTANCE_ID)
        )
        await session.execute(delete(TradeAccount).where(TradeAccount.id.in_(account_ids)))
    else:
        # owner 行已被删/尚未建：按固定 id 兜底清理，避免孤儿行。
        await session.execute(delete(ManualCloseTask).where(ManualCloseTask.task_id == TASK_ID))
        await session.execute(delete(Order).where(Order.order_id == LEG_ORDER_ID))
        await session.execute(
            delete(ProtectiveOrder).where(
                ProtectiveOrder.protective_id.in_([PO_TARGET, PO_CONTROL])
            )
        )
        await session.execute(delete(Position).where(Position.instance_id == INSTANCE_ID))


async def _seed_scene(session, *, owner: WebUser, account: TradeAccount) -> None:
    now = datetime.now(UTC)
    account_id = int(account.id)
    owner_id = int(owner.id)
    signal_id = leg_signal_id(TASK_ID, 1)

    # 平仓前现场：本地持仓投影 1 手（平仓成交后由本脚本按券商回报语义清零）。
    session.add(
        Position(
            instance_id=INSTANCE_ID,
            contract=CONTRACT_TARGET,
            direction="LONG",
            quantity=Decimal("1"),
            avg_price=Decimal("3000"),
        )
    )
    # 目标保护单（应被撤销）与对照保护单（不应被撤销：异合约 ⇒ 作用域不外扩）。
    session.add(
        _protective(
            owner_id=owner_id,
            account_id=account_id,
            contract=CONTRACT_TARGET,
            protective_id=PO_TARGET,
        )
    )
    session.add(
        _protective(
            owner_id=owner_id,
            account_id=account_id,
            contract=CONTRACT_CONTROL,
            protective_id=PO_CONTROL,
        )
    )
    # 已受理的平仓任务：leg 已全部成交，等执行器确认柜台 flat 后完成。
    task = ManualCloseTask(
        task_id=TASK_ID,
        client_request_id=CLIENT_REQUEST_ID,
        account_id=account_id,
        owner_id=owner_id,
        actor=SEED_ACTOR,
        contract=CONTRACT_TARGET,
        symbol="rb",
        close_direction="SHORT",
        position_direction="LONG",
        requested_offset="CLOSE",
        requested_quantity=Decimal("1"),
        price_type="MARKET",
        limit_price=None,
        status="RUNNING",
        plan_state="PLANNED",
        total_planned=Decimal("1"),
        total_filled=Decimal("1"),
        attempt_count=1,
        retryable_failure_count=0,
        wait_round_count=0,
        deadline_at=now + timedelta(minutes=settings.manual_close_deadline_minutes),
        version=0,
    )
    session.add(task)
    await session.flush()
    session.add(
        ManualCloseLeg(
            task_id=task.id,
            leg_no=1,
            offset="CLOSE",
            planned_quantity=Decimal("1"),
            filled_quantity=Decimal("1"),
            status="FILLED",
            current_attempt_no=1,
            last_order_id=LEG_ORDER_ID,
            last_signal_id=signal_id,
        )
    )
    # 平仓成交委托（runner 的 _refresh_fills 按 signal_id 汇总成交量）。
    session.add(
        Order(
            order_id=LEG_ORDER_ID,
            idempotency_key=LEG_IDEMPOTENCY_KEY,
            account_id=account_id,
            instance_id=INSTANCE_ID,
            signal_id=signal_id,
            contract=CONTRACT_TARGET,
            symbol="rb",
            direction="SHORT",
            offset="CLOSE",
            quantity=Decimal("1"),
            price_type="MARKET",
            limit_price=None,
            status="FILLED",
            filled_quantity=Decimal("1"),
            avg_fill_price=Decimal("3000"),
        )
    )
    await session.flush()


async def _drive(account_id: int) -> int:
    """跑真实 runner（仅柜台持仓快照为空的外部边界）。"""
    runner = ManualCloseRunner(
        {account_id: _FakeSession()},
        tick_provider=lambda _contract, _account_id=None: None,
        lease_owner="e2e-manual-close-seed",
    )
    for _ in range(5):
        await runner.run_once()
        async with database.session() as session:
            status = (
                await session.execute(
                    select(ManualCloseTask.status).where(ManualCloseTask.task_id == TASK_ID)
                )
            ).scalar_one_or_none()
        if status == "COMPLETED":
            return 1
    return 0


async def _report(account_id: int) -> dict[str, object]:
    async with database.session() as session:
        task = (
            await session.execute(
                select(ManualCloseTask).where(ManualCloseTask.task_id == TASK_ID)
            )
        ).scalars().one_or_none()
        rows = (
            await session.execute(
                select(ProtectiveOrder).where(
                    ProtectiveOrder.protective_id.in_([PO_TARGET, PO_CONTROL])
                )
            )
        ).scalars().all()
        audits = (
            await session.execute(
                select(AuditLog).where(
                    AuditLog.action == "protective.auto_cancel",
                    AuditLog.detail["manual_close_task_id"].astext == TASK_ID,
                )
            )
        ).scalars().all()
    statuses = {row.protective_id: row.status for row in rows}
    return {
        "account_id": account_id,
        "task_id": TASK_ID,
        "task_status": task.status if task is not None else None,
        "task_result_remaining": (str(task.result_remaining) if task is not None else None),
        "protective_target": statuses.get(PO_TARGET),
        "protective_control": statuses.get(PO_CONTROL),
        "auto_cancel_audits": len(audits),
    }


async def main() -> None:
    username = read_e2e_username(os.environ)
    validate_database_allowed(settings.database_url, os.environ.get("E2E_ALLOW_DB"))
    owner_name = f"{username}{OWNER_SUFFIX}"
    delete_mode = os.environ.get("E2E_DELETE") == "1"

    async with database.session() as session:
        owner = await _owner(session, owner_name)
        if delete_mode:
            await _purge(session, owner_id=int(owner.id) if owner is not None else None)
            if owner is not None:
                await session.execute(delete(WebUser).where(WebUser.id == owner.id))
            await session.commit()
            print(f"E2E F-10-P1 夹具已清理: owner={owner_name}")
            return

        owner = await _ensure_owner(session, owner_name)
        await session.commit()
        owner = await _owner(session, owner_name)
        if owner is None:  # pragma: no cover - 刚提交
            raise SystemExit("owner 创建后消失")

        account = await _account(session, owner)
        await session.flush()
        await _purge(session, owner_id=int(owner.id))
        await session.commit()

        owner = await _owner(session, owner_name)
        if owner is None:  # pragma: no cover - 刚提交
            raise SystemExit("owner 在重建前消失")
        account = await _account(session, owner)
        await session.flush()
        await _seed_scene(session, owner=owner, account=account)
        await session.commit()
        account_id = int(account.id)

    completed = await _drive(account_id)
    report = await _report(account_id)
    if not completed or report["task_status"] != "COMPLETED":
        raise SystemExit(f"平仓任务未完成（runner 未推进到 COMPLETED）: {json.dumps(report, ensure_ascii=False)}")
    if report["protective_target"] != "CANCELLED":
        raise SystemExit(f"目标保护单未自动撤销: {json.dumps(report, ensure_ascii=False)}")
    if report["protective_control"] != "ARMED":
        raise SystemExit(f"对照保护单被误撤（作用域外扩）: {json.dumps(report, ensure_ascii=False)}")
    if int(report["auto_cancel_audits"] or 0) != 1:
        raise SystemExit(f"protective.auto_cancel 审计条数异常: {json.dumps(report, ensure_ascii=False)}")

    # 平仓成交后本地持仓投影归 0（柜台侧由 fake snapshot 表示；真 CTP 由柜台回报驱动）。
    async with database.session() as session:
        await session.execute(delete(Position).where(Position.instance_id == INSTANCE_ID))
        await session.commit()

    print(json.dumps({**report, "owner": owner_name, "active_task_left": False}, ensure_ascii=False))


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except SeedGuardError as exc:
        print(f"seed_e2e_manual_close 拒绝执行：{exc}", file=sys.stderr)
        raise SystemExit(2) from exc
