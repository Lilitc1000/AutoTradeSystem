"""策略实例 CRUD：创建 STOPPED 实例、列表与删除。

实例创建只接受可运行的 IR/CODE 版本，订阅必须与 PLAN 推导结果一致；删除只允许
已停止（含非 DRAINING）实例，并在同一事务内清理 ``strategy_logs``。
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import delete, func, select

from ...common.errors import ValidationError
from ..infrastructure.persistence.database import database
from ..infrastructure.persistence.models import (
    AuditLog,
    StrategyInstance,
    StrategyLog,
    StrategyVersion,
)
from .quota_service import ensure_instance_create
from .strategy_contract_prepare import (
    parse_subscriptions,
    plan_subscriptions,
    subscription_set,
)
from .strategy_contract_schema import StrategyContractError
from .strategy_dto import (
    instance_brief,
    instance_dict,
    runtime_config_from_version,
    strategy_version_run_mode,
)
from .strategy_instance_query import (
    ONLINE_STATUSES,
    _ensure_access,
    _find_recent_duplicate_instance,
    _get_instance_row,
    _get_strategy_row,
)
from .strategy_runtime_state import delete_runtime_state


async def create_instance(
    strategy_id: str,
    *,
    version: int,
    subscriptions: list[Any] | None = None,
    capital_slice: Decimal = Decimal("1000000"),
    params: dict[str, Any] | None = None,
    owner_id: int | None = None,
    is_admin: bool = True,
) -> dict[str, Any]:
    """创建 STOPPED 实例；启动由 start_instance 绑定账号后显式触发。

    B-016/D-16-3=A：创建时不查账号、不选模式，允许先配置后开账号；实例
    ``account_id/execution_environment/bound_at`` 均为 NULL，``mode`` 写 SIM
    legacy 占位（不参与任何判定）。

    B8-A：只有可运行的 IR/CODE 版本能创建实例；LEGACY/NULL 或快照不完整
    返回 422 ``LEGACY_STRATEGY_RETIRED``，防止旧 worker 写已归档的 pending 表。
    B8-D：``subscriptions`` 可省略，由 PLAN universe × (evaluation ∪ execution)
    推导；显式传入则必须与 PLAN 完全一致（否则 422，禁止前端写死 rb@15m）。
    """
    if not capital_slice.is_finite() or capital_slice <= 0:
        # NaN/Infinity 的 <= 0 比较可能为 False（NaN），必须显式 is_finite。
        raise ValidationError("资金切片必须为正且有限")
    async with database.session() as session:
        # F-102：策略行锁串行化实例创建，避免双击在“查重 + 插入”之间各建一条。
        strategy = await _get_strategy_row(session, strategy_id, for_update=True)
        _ensure_access(strategy.owner_id, owner_id, is_admin)
        strategy_version = (
            await session.execute(
                select(StrategyVersion).where(
                    StrategyVersion.strategy_pk == strategy.id,
                    StrategyVersion.version == version,
                )
            )
        ).scalar_one_or_none()
        if strategy_version is None:
            raise ValidationError(f"策略 {strategy_id} 不存在版本 {version}")
        # B8-A 硬切换：LEGACY/NULL 或契约快照不完整的版本不可绑定新实例。
        # 旧 pending 表已归档停写，旧 worker 不再有可执行入口；必须在创建
        # 入口就 fail-closed，而不是等到进程运行时报错。
        run_mode = strategy_version_run_mode(strategy_version)
        if run_mode is None:
            raise StrategyContractError(
                422,
                "LEGACY_STRATEGY_RETIRED",
                "历史策略版本只读，不能创建实例；请迁移为 IR 或 CODE 版本",
                strategy_id=strategy_id,
                version=version,
                kind=str(strategy_version.kind or "LEGACY"),
            )
        expected_subs = plan_subscriptions(strategy_version.plan)
        if not expected_subs:
            raise StrategyContractError(
                422,
                "PLAN_INVALID",
                "策略 PLAN 缺少 universe/timeframes，无法推导实例订阅",
                strategy_id=strategy_id,
                version=version,
            )
        if subscriptions:
            subs = parse_subscriptions(subscriptions)
            if subscription_set(subs) != subscription_set(expected_subs):
                raise StrategyContractError(
                    422,
                    "INSTANCE_SUBSCRIPTIONS_MISMATCH",
                    "实例订阅必须与 PLAN 的 universe × (evaluation ∪ execution) 一致",
                    path="/subscriptions",
                    expected=expected_subs,
                    actual=subs,
                )
        else:
            subs = expected_subs
        universe = list(dict.fromkeys(item["symbol"] for item in subs))
        if strategy.owner_id is not None and not is_admin:
            await ensure_instance_create(
                session,
                strategy.owner_id,
                # 配额按去重品种计数：同品种多周期只占一个品种额度。
                symbols=len(universe),
            )
        duplicate = await _find_recent_duplicate_instance(
            session,
            owner_id=strategy.owner_id,
            strategy_pk=strategy.id,
            version=version,
            subscriptions=subs,
            capital_slice=capital_slice,
            now=datetime.now(UTC),
        )
        if duplicate is not None:
            return instance_dict(duplicate, strategy, strategy_version, params)
        strategy.universe = list(dict.fromkeys([*strategy.universe, *universe]))
        instance = StrategyInstance(
            instance_id=f"si-{uuid.uuid4().hex[:12]}",
            owner_id=strategy.owner_id,
            strategy_pk=strategy.id,
            strategy_version_pk=strategy_version.id,
            param_version=version,
            mode="SIM",  # legacy 占位：执行环境由 start_instance 绑定账号决定。
            status="STOPPED",
            subscriptions=subs,
            state={},
            capital_slice=capital_slice,
            slice_peak=capital_slice,
            daily_pnl=Decimal("0"),
            # B8-A：实例 kind 与版本 kind 必须一致；快照冻结，启动时校验。
            runtime_kind=run_mode,
            plan_snapshot=dict(strategy_version.plan or {}),
            plan_hash=strategy_version.plan_hash,
            plan_schema_version=strategy_version.plan_schema_version,
            ir_snapshot=dict(strategy_version.ir) if strategy_version.ir is not None else None,
            ir_schema_version=strategy_version.ir_schema_version,
            compiled_hash=strategy_version.compiled_hash,
            # B8-D：从 PLAN 复制的执行调度快照；监控 API 的 universe 以此为准。
            runtime_config=runtime_config_from_version(strategy_version, subs),
            last_event_seq=0,
        )
        session.add(instance)
        await session.flush()
        return instance_dict(instance, strategy, strategy_version, params)


async def list_instances(
    *, owner_id: int | None = None, is_admin: bool = True
) -> list[dict[str, Any]]:
    async with database.session() as session:
        stmt = select(StrategyInstance).order_by(StrategyInstance.created_at.desc())
        if not is_admin:
            stmt = stmt.where(StrategyInstance.owner_id == owner_id)
        rows = (await session.execute(stmt)).scalars().all()
        return [instance_brief(row) for row in rows]


async def delete_instance(
    instance_id: str,
    *,
    actor_id: int | None = None,
    actor_name: str = "system",
    is_admin: bool = True,
) -> dict[str, Any]:
    """F-53：删除已停止实例；运行中实例必须先停止。

    ``strategy_logs`` 只有 ``instance_id`` 字符串列、没有外键（见 models），
    因此不能依赖 DB 级联：在同一事务内按 ``instance_id`` 显式删除日志。
    历史订单/成交/信号/风险事件是账本与审计，不随实例删除。
    """
    async with database.session() as session:
        instance = await _get_instance_row(session, instance_id, for_update=True)
        _ensure_access(instance.owner_id, actor_id, is_admin)
        if instance.status in ONLINE_STATUSES:
            raise StrategyContractError(
                409,
                "INSTANCE_RUNNING",
                "实例运行中（含 DRAINING），请先停止再删除",
                instance_id=instance_id,
                status=instance.status,
            )
        deleted_logs = int(
            (
                await session.execute(
                    select(func.count(StrategyLog.id)).where(
                        StrategyLog.instance_id == instance_id
                    )
                )
            ).scalar_one()
        )
        await session.execute(
            delete(StrategyLog).where(StrategyLog.instance_id == instance_id)
        )
        session.add(
            AuditLog(
                action="strategy.instance.delete",
                actor=actor_name,
                detail={
                    "instance_id": instance_id,
                    "owner_id": instance.owner_id,
                    "strategy_pk": instance.strategy_pk,
                    "param_version": instance.param_version,
                    "deleted_logs": deleted_logs,
                },
            )
        )
        await session.delete(instance)
        await session.flush()
    # B8-C3：删除实例后清理 Redis 当前态/seq，避免残留键。
    await delete_runtime_state(instance_id)
    return {"ok": True}
