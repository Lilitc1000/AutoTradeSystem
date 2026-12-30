"""交易保护管理面服务：状态查询、配置/确认/控制、批量撤单。

与 ``trade_guard``（真实出口门禁）分离，避免运行时热路径混入 API 管理逻辑。
职责：
- 读取账号配置/全局与账号控制/计数/重复窗口/最近 RiskEvent（+ 对账状态推导的会话就绪度）；
- 配置/程序化实盘确认/控制写入并同事务写 ``audit_log``；
- 批量撤单：先持久化账号控制 ``SUSPEND_OPEN`` 再逐单走既有 ``enqueue_cancel``，
  不新增 job 表；返回 accepted/skipped/current 状态。

边界：不直接调用 CTP、不改订单状态；权限由 router 层校验。
"""

from __future__ import annotations

import contextlib
import json
import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import uuid4

import redis.asyncio as redis
from redis.exceptions import RedisError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ....common.account_environment import ENVIRONMENT_SIM
from ....common.beijing_time import trading_day_cst
from ....common.settings import settings
from ...infrastructure.persistence.database import database as default_database
from ...infrastructure.persistence.models import (
    AccountTradeGuard,
    AuditLog,
    Order,
    RiskEvent,
    TradeAccount,
    TradeControl,
    TradeOrderAttempt,
)
from ..account import effective_environment
from .order_outbox import CancelTargetUnavailableError, enqueue_cancel
from .reconcile_status_store import reconcile_key
from .trade_guard_acks import acknowledge_risk_events, load_acknowledged_ids, recent_guard_events
from .trade_guard_policy import (
    ACTION_CANCEL,
    ACTION_ORDER,
    AUDIT_BATCH_CANCEL,
    AUDIT_CONTROL_SET,
    INCLUDED_ATTEMPT_STATUSES,
    MODE_ACTIVE,
    MODE_SUSPEND_OPEN,
    RISK_RULE_BLOCK,
    RISK_RULE_CANCEL_FAILED,
    VALID_MODES,
    NowProvider,
    TradeGuardConfigError,
    normalize_config,
    strictest_effective_mode,
)

logger = logging.getLogger(__name__)

_ORDER_CANCELLABLE_STATUSES = frozenset({"PENDING", "SUBMITTED", "PARTIAL"})


class TradeGuardSelectionError(ValueError):
    """批量撤单的订单选择非法（空列表/不存在/跨账号/合约不匹配）。"""


async def read_session_readiness(account_id: int) -> dict[str, Any]:
    """从既有账号级对账状态（Redis）推导会话就绪度；读取失败降级 unknown。

    该值不是实时 CTP 连接状态（连接/断开边沿写 audit_log）；对账通过且未阻断
    视为 ready，错误/过期/未知均返回 ready=None 或 False，不伪造就绪。
    """
    result: dict[str, Any] = {
        "source": "reconcile_status",
        "ready": None,
        "status": "unknown",
        "checked_at": None,
        "last_sync_at": None,
        "last_success_at": None,
        "error": None,
        "error_class": None,
        "retry_count": 0,
    }
    client: Any | None = None
    try:
        client = redis.from_url(
            settings.redis_url,
            decode_responses=True,
            socket_timeout=0.3,
            socket_connect_timeout=0.3,
        )
        raw = await client.get(reconcile_key(int(account_id)))
    except (RedisError, OSError, ValueError) as exc:  # 状态查询不得因 Redis 故障 500
        result["error"] = f"对账状态读取失败: {type(exc).__name__}"
        return result
    finally:
        if client is not None:
            with contextlib.suppress(Exception):
                await client.aclose()
    if raw is None:
        return result
    try:
        payload = json.loads(raw) if isinstance(raw, str) else None
    except (TypeError, ValueError):
        return result
    if not isinstance(payload, dict):
        return result
    ok = bool(payload.get("ok"))
    block = bool(payload.get("block")) if payload.get("block") is not None else not ok
    result.update(
        {
            "ready": ok and not block,
            "status": str(payload.get("status") or ("ready" if ok else "error")),
            "checked_at": payload.get("checked_at"),
            "last_sync_at": payload.get("last_sync_at"),
            "last_success_at": payload.get("last_success_at"),
            "error": payload.get("error"),
            "error_class": payload.get("error_class"),
            "retry_count": int(payload.get("retry_count") or 0),
        }
    )
    return result


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _actor(value: str) -> str:
    return (value or "unknown")[:64]


def _approval_payload(guard: AccountTradeGuard | None, environment: str) -> dict[str, Any]:
    return {
        "required": environment != ENVIRONMENT_SIM,
        "programmatic_approved": bool(guard.programmatic_approved) if guard is not None else False,
        "reference": guard.approval_reference if guard is not None else None,
        "approved_at": _iso(guard.approved_at) if guard is not None else None,
        "approved_by": guard.approved_by if guard is not None else None,
        "updated_at": _iso(guard.updated_at) if guard is not None else None,
        "updated_by": guard.updated_by if guard is not None else None,
    }


def _risk_event_payload(event: RiskEvent, *, acknowledged: bool = False) -> dict[str, Any]:
    detail = event.detail if isinstance(event.detail, dict) else {}
    if event.rule == RISK_RULE_BLOCK:
        default_type = "ORDER_BLOCKED"
    elif event.rule == RISK_RULE_CANCEL_FAILED:
        default_type = "CANCEL_RECORD_FAILED"
    else:
        default_type = "THRESHOLD_WARNING"
    return {
        "id": int(event.id),
        "ts": _iso(event.created_at),
        "severity": str(event.severity),
        "event_type": detail.get("event_type") or default_type,
        "code": detail.get("code"),
        "message": detail.get("message") or "",
        "rule": event.rule,
        "detail": detail,
        "acknowledged": bool(acknowledged),
    }


class TradeGuardAdminService:
    """交易保护 API 管理逻辑（状态/配置/确认/控制/批量撤单）。"""

    def __init__(
        self,
        db: Any | None = None,
        now_provider: NowProvider | None = None,
        session_reader: Callable[[int], Any] | None = None,
    ) -> None:
        self._db = db or default_database
        self._now: NowProvider = now_provider or (lambda: datetime.now(UTC))
        self._session_reader = session_reader

    # ---- 状态 ----

    async def get_status(self, account_id: int, viewer_user_id: int | None = None) -> dict[str, Any]:
        """账号交易保护状态（缺行默认值；最近风险事件按账号过滤并带当前用户已读态）。"""
        now = self._now()
        async with self._db.session() as session:
            account = await session.get(TradeAccount, int(account_id))
            if account is None:
                raise LookupError(f"交易账号 {account_id} 不存在")
            guard_row = await session.get(AccountTradeGuard, int(account_id))
            global_row = await session.get(TradeControl, "GLOBAL")
            account_row = await session.get(TradeControl, f"ACCOUNT:{int(account_id)}")
            environment = effective_environment(account.environment)
            config = normalize_config(guard_row.config if guard_row is not None else None)
            global_mode = global_row.mode if global_row is not None else MODE_ACTIVE
            account_mode = account_row.mode if account_row is not None else MODE_ACTIVE
            modes = {
                "effective": strictest_effective_mode(global_mode, account_mode),
                "global": global_mode,
                "account": account_mode,
            }
            trading_day = trading_day_cst(now)
            included = INCLUDED_ATTEMPT_STATUSES
            today_counts = await self._counts_by_action(
                session,
                account_id=account_id,
                conditions=[
                    TradeOrderAttempt.trading_day == trading_day,
                ],
            )
            minute_counts = await self._counts_by_action(
                session,
                account_id=account_id,
                conditions=[
                    TradeOrderAttempt.submitted_at >= now - timedelta(seconds=60),
                ],
            )
            window = int(config["duplicate_window_seconds"])
            since_window = now - timedelta(seconds=window)
            dup_base = [
                TradeOrderAttempt.account_id == int(account_id),
                TradeOrderAttempt.action == ACTION_ORDER,
                TradeOrderAttempt.status.in_(included),
                TradeOrderAttempt.submitted_at >= since_window,
            ]
            window_orders = int(
                (
                    await session.execute(select(func.count()).select_from(TradeOrderAttempt).where(*dup_base))
                ).scalar_one()
            )
            signature_subq = (
                select(
                    TradeOrderAttempt.contract.label("contract"),
                    TradeOrderAttempt.direction.label("direction"),
                    TradeOrderAttempt.quantity.label("quantity"),
                    TradeOrderAttempt.price_type.label("price_type"),
                    TradeOrderAttempt.price.label("price"),
                    func.count().label("signature_count"),
                )
                .where(*dup_base)
                .group_by(
                    TradeOrderAttempt.contract,
                    TradeOrderAttempt.direction,
                    TradeOrderAttempt.quantity,
                    TradeOrderAttempt.price_type,
                    TradeOrderAttempt.price,
                )
                .subquery()
            )
            max_signature_count = int(
                (
                    await session.execute(select(func.coalesce(func.max(signature_subq.c.signature_count), 0)))
                ).scalar_one()
            )
            risk_rows = await recent_guard_events(session, account_id)
            acknowledged_ids: set[int] = set()
            if viewer_user_id is not None:
                acknowledged_ids = await load_acknowledged_ids(
                    session,
                    user_id=int(viewer_user_id),
                    account_id=int(account_id),
                    risk_ids=[int(row.id) for row in risk_rows],
                )
            approval = _approval_payload(guard_row, environment)
            events = [_risk_event_payload(row, acknowledged=int(row.id) in acknowledged_ids) for row in risk_rows]
        reader = self._session_reader or read_session_readiness
        session_info = await reader(int(account_id))
        return {
            "account_id": int(account_id),
            "environment": environment,
            "modes": modes,
            "approval": approval,
            "config": config,
            "counts": {
                "trading_day": trading_day.isoformat(),
                "today": {
                    "orders": today_counts.get(ACTION_ORDER, 0),
                    "cancels": today_counts.get(ACTION_CANCEL, 0),
                },
                "last_minute": {
                    "orders": minute_counts.get(ACTION_ORDER, 0),
                    "cancels": minute_counts.get(ACTION_CANCEL, 0),
                },
                "duplicate_window": {
                    "window_seconds": window,
                    "orders": window_orders,
                    "max_signature_count": max_signature_count,
                    "warn": config["duplicate_warn"],
                    "block": config["duplicate_block"],
                },
            },
            "recent_risk_events": events,
            "session": session_info,
        }

    async def _counts_by_action(
        self,
        session: AsyncSession,
        *,
        account_id: int,
        conditions: list[Any],
    ) -> dict[str, int]:
        rows = (
            await session.execute(
                select(TradeOrderAttempt.action, func.count())
                .where(
                    TradeOrderAttempt.account_id == int(account_id),
                    TradeOrderAttempt.status.in_(INCLUDED_ATTEMPT_STATUSES),
                    *conditions,
                )
                .group_by(TradeOrderAttempt.action)
            )
        ).all()
        return {str(action): int(count) for action, count in rows}

    # ---- 配置 / 程序化确认 / 控制 ----

    async def update_config(self, account_id: int, raw_config: Any, actor: str) -> dict[str, Any]:
        """部分或完整配置更新（与现有值合并后校验）；写审计。"""
        now = self._now()
        who = _actor(actor)
        async with self._db.session() as session:
            account = await session.get(TradeAccount, int(account_id))
            if account is None:
                raise LookupError(f"交易账号 {account_id} 不存在")
            guard = await session.get(AccountTradeGuard, int(account_id), with_for_update=True)
            old_raw = guard.config if guard is not None else None
            old_config = normalize_config(old_raw)
            if not isinstance(raw_config, dict):
                raise TradeGuardConfigError("config 必须为 JSON 对象")
            config = normalize_config({**old_config, **raw_config})
            if guard is None:
                guard = AccountTradeGuard(account_id=int(account_id), config=config)
                session.add(guard)
            else:
                guard.config = config
            guard.updated_at = now
            guard.updated_by = who
            session.add(
                AuditLog(
                    action="trade_guard.config.update",
                    actor=who,
                    detail={
                        "account_id": int(account_id),
                        "before": old_config,
                        "after": config,
                    },
                )
            )
        return {"account_id": int(account_id), "config": config}

    async def update_approval(
        self,
        account_id: int,
        approved: bool,
        reference: str | None,
        actor: str,
    ) -> dict[str, Any]:
        """程序化实盘确认（仅管理员，router 校验）：批准必须给依据；撤销清空。"""
        now = self._now()
        who = _actor(actor)
        ref = (reference or "").strip()
        if approved and not ref:
            raise ValueError("批准程序化实盘时必须填写确认依据/文号")
        if len(ref) > 255:
            raise ValueError("确认依据/文号不能超过 255 个字符")
        async with self._db.session() as session:
            account = await session.get(TradeAccount, int(account_id))
            if account is None:
                raise LookupError(f"交易账号 {account_id} 不存在")
            guard = await session.get(AccountTradeGuard, int(account_id), with_for_update=True)
            if guard is None:
                guard = AccountTradeGuard(account_id=int(account_id), config={})
                session.add(guard)
            before = {
                "programmatic_approved": bool(guard.programmatic_approved),
                "reference": guard.approval_reference,
                "approved_at": _iso(guard.approved_at),
                "approved_by": guard.approved_by,
            }
            if approved:
                guard.programmatic_approved = True
                guard.approval_reference = ref
                guard.approved_at = now
                guard.approved_by = who
            else:
                guard.programmatic_approved = False
                guard.approval_reference = None
                guard.approved_at = None
                guard.approved_by = None
            guard.updated_at = now
            guard.updated_by = who
            environment = effective_environment(account.environment)
            after = _approval_payload(guard, environment)
            session.add(
                AuditLog(
                    action="trade_guard.approval.update",
                    actor=who,
                    detail={
                        "account_id": int(account_id),
                        "before": before,
                        "after": {
                            "programmatic_approved": after["programmatic_approved"],
                            "reference": after["reference"],
                            "approved_at": after["approved_at"],
                            "approved_by": after["approved_by"],
                        },
                    },
                )
            )
        return {"approval": after}

    async def set_control(
        self,
        scope: str,
        account_id: int | None,
        mode: str,
        reason: str,
        actor: str,
    ) -> dict[str, Any]:
        """设置全局/账号控制（持久化 + 版本递增 + 审计）；返回最新模式。"""
        if scope not in ("account", "global"):
            raise ValueError("scope 仅支持 account 或 global")
        if mode not in VALID_MODES:
            raise ValueError(f"mode 仅支持 {'/'.join(VALID_MODES)}")
        clean_reason = (reason or "").strip()
        if not clean_reason:
            raise ValueError("必须填写原因")
        if scope == "account" and account_id is None:
            raise ValueError("scope=account 时必须指定 account_id")
        if scope == "global" and account_id is not None:
            raise ValueError("scope=global 时不能指定 account_id")
        now = self._now()
        who = _actor(actor)
        key = "GLOBAL" if scope == "global" else f"ACCOUNT:{int(account_id or 0)}"
        async with self._db.session() as session:
            if scope == "account":
                account = await session.get(TradeAccount, int(account_id or 0))
                if account is None:
                    raise LookupError(f"交易账号 {account_id} 不存在")
            row = await session.get(TradeControl, key, with_for_update=True)
            before = row.mode if row is not None else MODE_ACTIVE
            if row is None:
                row = TradeControl(
                    scope_key=key,
                    mode=mode,
                    reason=clean_reason,
                    updated_by=who,
                    updated_at=now,
                    version=1,
                )
                session.add(row)
            else:
                row.mode = mode
                row.reason = clean_reason
                row.updated_by = who
                row.updated_at = now
                row.version = int(row.version) + 1
            session.add(
                AuditLog(
                    action=AUDIT_CONTROL_SET,
                    actor=who,
                    detail={
                        "scope": scope,
                        "scope_key": key,
                        "account_id": account_id,
                        "before": before,
                        "after": mode,
                        "reason": clean_reason,
                    },
                )
            )
            if scope == "account":
                global_row = await session.get(TradeControl, "GLOBAL")
                global_mode = global_row.mode if global_row is not None else MODE_ACTIVE
                modes: dict[str, str | None] = {
                    "effective": strictest_effective_mode(global_mode, mode),
                    "global": global_mode,
                    "account": mode,
                }
            else:
                modes = {"global": mode}
            version = int(row.version)
        return {
            "scope": scope,
            "account_id": account_id,
            "mode": mode,
            "reason": clean_reason,
            "version": version,
            "modes": modes,
        }

    # ---- 批量撤单 ----

    async def batch_cancel(
        self,
        account_id: int,
        order_ids: list[str] | None,
        contract: str | None,
        actor: str,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """批量撤单：先持久化 SUSPEND_OPEN，再逐单走既有 cancel outbox 路径。

        - order_ids=None + contract=None → 该账号全部活动挂单；
        - order_ids 显式给出（[] 非法）→ 仅这些单，且必须全部属于该账号；
        - contract 非空 → 只处理该合约。
        """
        if order_ids is not None and len(order_ids) == 0:
            raise TradeGuardSelectionError("order_ids 不能为空列表；撤全部请省略 order_ids")
        unique_ids: list[str] | None = None
        if order_ids is not None:
            if any(not str(item).strip() for item in order_ids):
                raise TradeGuardSelectionError("order_ids 包含空订单号")
            unique_ids = list(dict.fromkeys(str(item).strip() for item in order_ids))
        clean_contract = (contract or "").strip() or None
        now = self._now()
        who = _actor(actor)
        # 1) 先校验存在/归属，避免非法选择产生任何副作用（包括暂停开仓）。
        async with self._db.session() as session:
            account = await session.get(TradeAccount, int(account_id))
            if account is None:
                raise LookupError(f"交易账号 {account_id} 不存在")
            if unique_ids is not None:
                invalid: list[str] = []
                for order_id in unique_ids:
                    row = (
                        await session.execute(
                            select(Order.order_id, Order.account_id).where(Order.order_id == order_id)
                        )
                    ).first()
                    if row is None or row.account_id is None or int(row.account_id) != int(account_id):
                        invalid.append(order_id)
                if invalid:
                    raise TradeGuardSelectionError("以下订单不存在或不属于该账号：" + "、".join(invalid))
        # 2) 先持久化账号控制 SUSPEND_OPEN（原 ACTIVE 时；独立提交后再入队撤单）。
        key = f"ACCOUNT:{int(account_id)}"
        mode_reason = "批量撤单自动暂停新开仓" + (f"：{reason.strip()}" if reason and reason.strip() else "")
        async with self._db.session() as session:
            control = await session.get(TradeControl, key, with_for_update=True)
            before_mode = control.mode if control is not None else MODE_ACTIVE
            mode_changed = False
            if before_mode == MODE_ACTIVE:
                if control is None:
                    control = TradeControl(
                        scope_key=key,
                        mode=MODE_SUSPEND_OPEN,
                        reason=mode_reason,
                        updated_by=who,
                        updated_at=now,
                        version=1,
                    )
                    session.add(control)
                else:
                    control.mode = MODE_SUSPEND_OPEN
                    control.reason = mode_reason
                    control.updated_by = who
                    control.updated_at = now
                    control.version = int(control.version) + 1
                session.add(
                    AuditLog(
                        action=AUDIT_CONTROL_SET,
                        actor=who,
                        detail={
                            "scope": "account",
                            "scope_key": key,
                            "account_id": int(account_id),
                            "before": before_mode,
                            "after": MODE_SUSPEND_OPEN,
                            "reason": mode_reason,
                            "source": "batch_cancel",
                        },
                    )
                )
                mode_changed = True
            account_mode = MODE_SUSPEND_OPEN if mode_changed else before_mode
        # 3) 逐单入 CANCEL outbox（既有路径；不再改模式）。
        accepted: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        async with self._db.session() as session:
            rows: list[Order] = []
            if unique_ids is not None:
                for order_id in unique_ids:
                    row = (await session.execute(select(Order).where(Order.order_id == order_id))).scalar_one_or_none()
                    if row is None or row.account_id is None or int(row.account_id) != int(account_id):
                        skipped.append(
                            {
                                "order_id": order_id,
                                "status": "UNKNOWN",
                                "reason": "订单不存在或不属于该账号",
                            }
                        )
                        continue
                    rows.append(row)
            else:
                # “撤全部/按合约撤全部”只选当前可撤（PENDING/SUBMITTED/PARTIAL）且仍有剩余量
                # 的订单；历史终态单不进入候选，也不进入 skipped（避免响应/审计噪声）。
                stmt = select(Order).where(
                    Order.account_id == int(account_id),
                    Order.status.in_(tuple(sorted(_ORDER_CANCELLABLE_STATUSES))),
                    Order.filled_quantity < Order.quantity,
                )
                if clean_contract is not None:
                    stmt = stmt.where(Order.contract == clean_contract)
                rows = list((await session.execute(stmt.order_by(Order.id.asc()))).scalars().all())
            for row in rows:
                status = str(row.status).upper()
                if unique_ids is not None and clean_contract is not None and str(row.contract) != clean_contract:
                    skipped.append(
                        {
                            "order_id": row.order_id,
                            "status": status,
                            "reason": "不符合合约筛选条件",
                        }
                    )
                    continue
                remaining = Decimal(row.quantity) - Decimal(row.filled_quantity)
                if status not in _ORDER_CANCELLABLE_STATUSES or remaining <= 0:
                    # 显式 order_ids：保留“已终态/无可撤量”跳过语义与原因；
                    # order_ids=None 的候选已在 SQL 过滤，此分支只可能是并发竞态，静默跳过。
                    if unique_ids is not None:
                        skipped.append(
                            {
                                "order_id": row.order_id,
                                "status": status,
                                "reason": f"订单已终态或无可撤数量（{status}）",
                            }
                        )
                    continue
                try:
                    outbox_row, created = await enqueue_cancel(
                        session,
                        outbox_id=str(uuid4()),
                        target_order_id=row.order_id,
                        account_id=int(account_id),
                        actor=who,
                        reason=reason,
                        now=now,
                    )
                except CancelTargetUnavailableError as exc:
                    skipped.append({"order_id": row.order_id, "status": status, "reason": str(exc)})
                    continue
                if created:
                    accepted.append(
                        {
                            "order_id": row.order_id,
                            "status": "CANCEL_REQUESTED",
                            "outbox_id": outbox_row.outbox_id,
                        }
                    )
                else:
                    skipped.append(
                        {
                            "order_id": row.order_id,
                            "status": status,
                            "reason": "已有在途撤单",
                        }
                    )
            global_row = await session.get(TradeControl, "GLOBAL")
            global_mode = global_row.mode if global_row is not None else MODE_ACTIVE
            modes = {
                "effective": strictest_effective_mode(global_mode, account_mode),
                "global": global_mode,
                "account": account_mode,
            }
            session.add(
                AuditLog(
                    action=AUDIT_BATCH_CANCEL,
                    actor=who,
                    detail={
                        "account_id": int(account_id),
                        "order_ids": unique_ids,
                        "contract": clean_contract,
                        "reason": reason,
                        "mode_before": before_mode,
                        "mode_after": account_mode,
                        "accepted": accepted,
                        "skipped": skipped,
                    },
                )
            )
        return {
            "account_id": int(account_id),
            "modes": modes,
            "accepted": accepted,
            "skipped": skipped,
        }

    # ---- 风险事件已读状态（按登录用户持久化，不改 risk_events） ----

    async def ack_risk_events(
        self,
        account_id: int,
        event_ids: list[int],
        *,
        viewer_user_id: int,
        actor: str,
    ) -> dict[str, Any]:
        """把指定风险事件标为当前用户已读（幂等；仅该账号 TRADE_GUARD_* 事件）。

        返回 ``{"acknowledged_ids": [...], "unread_count": N}``；``unread_count``
        为最近风险事件（与 status 相同窗口）中该用户尚未确认的数量。审计写
        ``trade_guard.risk.ack``；失败不修改 risk_events 行。
        """
        return await acknowledge_risk_events(
            self._db,
            account_id,
            event_ids,
            viewer_user_id=viewer_user_id,
            actor=actor,
            now=self._now(),
        )


__all__ = [
    "TradeGuardAdminService",
    "TradeGuardSelectionError",
    "read_session_readiness",
]
