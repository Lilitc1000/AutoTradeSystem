"""策略实例批量启停与按 owner 停止（权限撤销唯一写点）。

批量启停复用单实例 start/stop；按 owner 停止在调用方事务内保持原审计/风险
事件语义，单实例 intent 取消/审计失败不覆盖“已停止”的安全结果。
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ...common.account_ports import (
    PERMISSION_LIVE_DISABLED,
    PERMISSION_OWNER_MISSING,
    PERMISSION_REVOKED_RULE,
    PERMISSION_USER_DISABLED,
)
from ...common.errors import ValidationError
from ..infrastructure.persistence.database import database
from ..infrastructure.persistence.models import (
    AuditLog,
    RiskEvent,
    StrategyInstance,
    TradeAccount,
    WebUser,
)
from .account import effective_environment
from .strategy_contract_schema import StrategyContractError
from .strategy_instance_lifecycle import (
    start_instance,
    stop_instance,
)
from .strategy_instance_query import (
    ONLINE_STATUSES,
    _ensure_access,
    _get_strategy_row,
)
from .strategy_intent_service import cancel_intents_for_instance_in_session
from .strategy_runtime_observation import record_audit

# 保持与原 strategy_service 相同的 logger 名，避免拆分改变日志路由。
logger = logging.getLogger("futures_trading.trading.application.strategy_service")


async def _run_strategy_instances(
    strategy_id: str,
    *,
    start: bool,
    actor_id: int | None,
    actor_name: str,
    is_admin: bool,
) -> dict[str, Any]:
    """C15：对该策略全部实例复用实例级 start/stop，返回成功/失败明细。"""
    async with database.session() as session:
        strategy = await _get_strategy_row(session, strategy_id)
        _ensure_access(strategy.owner_id, actor_id, is_admin)
        instance_ids = list(
            (
                await session.execute(
                    select(StrategyInstance.instance_id)
                    .where(StrategyInstance.strategy_pk == strategy.id)
                    .order_by(StrategyInstance.created_at)
                )
            )
            .scalars()
            .all()
        )
    if not instance_ids:
        raise StrategyContractError(
            409, "NO_INSTANCE", "该策略没有实例", strategy_id=strategy_id
        )
    results: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    for instance_id in instance_ids:
        try:
            brief = (
                await start_instance(
                    instance_id,
                    actor_id=actor_id,
                    actor_name=actor_name,
                    is_admin=is_admin,
                )
                if start
                else await stop_instance(
                    instance_id,
                    actor_id=actor_id,
                    actor_name=actor_name,
                    is_admin=is_admin,
                )
            )
            results.append(
                {"instance_id": instance_id, "status": brief["status"]}
            )
        except ValidationError as exc:
            failed.append(
                {
                    "instance_id": instance_id,
                    "code": (
                        getattr(exc, "code", None)
                        or (
                            "INSTANCE_START_FAILED"
                            if start
                            else "INSTANCE_STOP_FAILED"
                        )
                    ),
                    "message": str(exc),
                }
            )
    await record_audit(
        "strategy.start_all" if start else "strategy.stop_all",
        actor_name,
        {
            "strategy_id": strategy_id,
            "requested": len(instance_ids),
            "ok": len(results),
            "failed": [item["instance_id"] for item in failed],
        },
    )
    return {"results": results, "failed": failed}


async def start_strategy_instances(
    strategy_id: str,
    *,
    actor_id: int | None = None,
    actor_name: str = "system",
    is_admin: bool = True,
) -> dict[str, Any]:
    return await _run_strategy_instances(
        strategy_id,
        start=True,
        actor_id=actor_id,
        actor_name=actor_name,
        is_admin=is_admin,
    )


async def stop_strategy_instances(
    strategy_id: str,
    *,
    actor_id: int | None = None,
    actor_name: str = "system",
    is_admin: bool = True,
) -> dict[str, Any]:
    return await _run_strategy_instances(
        strategy_id,
        start=False,
        actor_id=actor_id,
        actor_name=actor_name,
        is_admin=is_admin,
    )


async def stop_instances_by_owner(
    owner_id: int | None,
    *,
    reason: str,
    last_error: str,
    live_only: bool = False,
    actor: str = "system",
    session: AsyncSession | None = None,
) -> list[str]:
    """F-87 权限撤销的唯一写点：按 owner 批量停止活动实例。

    - ``owner_id=None`` 只停 owner 缺失的实例（INV-87-7 fail-closed）；
    - ``live_only=True`` 只停 LIVE（关闭 live_enabled，D-87-2）；
    - 幂等：只处理在线实例（STARTING/RECOVERING/RUNNING/DRAINING），已 STOPPED
      不重复写审计；DRAINING 同样必须在权限撤销时停止并取消 PENDING；
    - ``session`` 传入时复用调用方事务（用户更新与停实例原子提交）；
    - 审计/风险事件写入失败不回滚停止结果（INV-87-5），只告警。
    """
    if session is not None:
        return await _stop_instances_by_owner(
            session,
            owner_id,
            reason=reason,
            last_error=last_error,
            live_only=live_only,
            actor=actor,
        )
    async with database.session() as own_session:
        return await _stop_instances_by_owner(
            own_session,
            owner_id,
            reason=reason,
            last_error=last_error,
            live_only=live_only,
            actor=actor,
        )


async def _stop_instances_by_owner(
    session: AsyncSession,
    owner_id: int | None,
    *,
    reason: str,
    last_error: str,
    live_only: bool,
    actor: str,
) -> list[str]:
    owner_filter = (
        StrategyInstance.owner_id.is_(None)
        if owner_id is None
        else StrategyInstance.owner_id == owner_id
    )
    stmt = select(StrategyInstance).where(
        owner_filter, StrategyInstance.status.in_(ONLINE_STATUSES)
    )
    rows = list((await session.execute(stmt.with_for_update())).scalars().all())
    if live_only:
        # B-016：按绑定账号 effective_environment 判定；无绑定/账号缺失按
        # LIVE fail-closed。行锁已覆盖同 owner 全部活动实例，避免 join 锁歧义。
        envs: dict[int, str | None] = {}
        account_ids = {int(row.account_id) for row in rows if row.account_id is not None}
        if account_ids:
            env_rows = (
                await session.execute(
                    select(TradeAccount.id, TradeAccount.environment).where(
                        TradeAccount.id.in_(account_ids)
                    )
                )
            ).all()
            envs = {int(account_id): environment for account_id, environment in env_rows}
        rows = [
            row
            for row in rows
            if effective_environment(envs.get(int(row.account_id)) if row.account_id else None)
            == "LIVE"
        ]
    if not rows:
        return []

    now = datetime.now(UTC)
    instance_ids = [row.instance_id for row in rows]
    for row in rows:
        row.status = "STOPPED"
        row.last_error = last_error
        row.updated_at = now
    await session.flush()

    # INV-16-9：停止必须取消活动 intent。单实例失败用 savepoint 隔离，
    # 不得回滚“已停止”这一安全结果（INV-87-5）。
    for instance_id in instance_ids:
        try:
            async with session.begin_nested():
                await cancel_intents_for_instance_in_session(
                    session,
                    instance_id,
                    reason=reason,
                    actor=actor,
                )
        except Exception as exc:  # noqa: BLE001 - 停止已生效，intent 交巡检兜底
            logger.error("停止实例 %s 后取消 intent 失败（巡检兜底）：%s", instance_id, exc)

    detail = {
        "target_user_id": owner_id,
        "instance_ids": instance_ids,
        "reason": reason,
        "actor": actor,
    }
    # 审计失败不得回滚“已停止”这一安全结果：放进 savepoint 单独提交。
    try:
        async with session.begin_nested():
            session.add(
                AuditLog(
                    action="strategy.permission_revoked",
                    actor=actor,
                    detail=dict(detail),
                )
            )
            for instance_id in instance_ids:
                session.add(
                    RiskEvent(
                        rule=PERMISSION_REVOKED_RULE,
                        severity="P0",
                        instance_id=instance_id,
                        detail=dict(detail),
                    )
                )
    except Exception as exc:  # noqa: BLE001 - INV-87-5：审计失败不回滚停止
        logger.error(
            "权限撤销审计写入失败（实例已停止）owner=%s instances=%s: %s",
            owner_id,
            instance_ids,
            exc,
        )
    return instance_ids


async def list_permission_revoked_owners() -> list[dict[str, Any]]:
    """F-87 supervisor 巡检：单条 JOIN 查出权限已不合规的活动实例。

    返回按 owner 去重的 ``{owner_id, reason, live_only}``：
    - owner 缺失/用户不存在 → 全停；
    - 用户 disabled → 全停（含 SIM/LIVE，D-87-1）；
    - 用户 active 但绑定 LIVE（或无绑定/账号缺失，fail-closed）
      ``live_enabled=false`` → 只停 LIVE（D-87-2 / INV-16-5）。
    """
    async with database.session() as session:
        rows = (
            await session.execute(
                select(
                    StrategyInstance.owner_id,
                    TradeAccount.environment.label("account_environment"),
                    WebUser.status.label("user_status"),
                    WebUser.live_enabled.label("live_enabled"),
                )
                .outerjoin(WebUser, WebUser.id == StrategyInstance.owner_id)
                .outerjoin(
                    TradeAccount, TradeAccount.id == StrategyInstance.account_id
                )
                .where(StrategyInstance.status.in_(ONLINE_STATUSES))
            )
        ).all()

    grouped: dict[int | None, dict[str, Any]] = {}
    for row in rows:
        owner_id = row.owner_id
        if owner_id is None or row.user_status is None:
            grouped[owner_id] = {
                "owner_id": owner_id,
                "reason": PERMISSION_OWNER_MISSING,
                "live_only": False,
            }
            continue
        if str(row.user_status) != "active":
            grouped[owner_id] = {
                "owner_id": owner_id,
                "reason": PERMISSION_USER_DISABLED,
                "live_only": False,
            }
            continue
        if (
            effective_environment(row.account_environment) == "LIVE"
            and not bool(row.live_enabled)
        ):
            grouped.setdefault(
                owner_id,
                {
                    "owner_id": owner_id,
                    "reason": PERMISSION_LIVE_DISABLED,
                    "live_only": True,
                },
            )
    return list(grouped.values())
