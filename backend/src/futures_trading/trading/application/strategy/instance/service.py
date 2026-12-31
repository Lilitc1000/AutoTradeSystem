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

from .....common.errors import ValidationError
from ....domain.universe import (
    auto_universe_policy,
    instance_universe_mode,
)
from ....infrastructure.persistence.database import database
from ....infrastructure.persistence.models import (
    AuditLog,
    StrategyInstance,
    StrategyInstanceUniverse,
    StrategyLog,
    StrategyVersion,
)
from ...account import ensure_instance_create
from ..contract.dto import instance_brief, instance_dict, runtime_config_from_version, strategy_version_run_mode
from ..contract.prepare import parse_subscriptions, plan_subscriptions, subscription_set
from ..contract.schema import StrategyContractError
from ..intent import instance_has_active_execution_in_session, release_instance_reservations_in_session
from ..live.strategy_runtime_state import delete_runtime_state
from ..universe import (
    create_instance_universe_state,
    instance_universe_status,
    load_instance_universe_states,
)
from .query import (
    ONLINE_STATUSES,
    _ensure_access,
    _find_recent_duplicate_instance,
    _get_instance_row,
    _get_strategy_row,
)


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

    只有可运行的 IR/CODE 版本能创建实例；LEGACY/NULL 或快照不完整
    返回 422 ``LEGACY_STRATEGY_RETIRED``，防止旧 worker 写已归档的 pending 表。
    ``subscriptions`` 可省略，由 PLAN universe × (evaluation ∪ execution)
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
        # 硬切换：LEGACY/NULL 或契约快照不完整的版本不可绑定新实例。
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
        auto_policy = auto_universe_policy(strategy_version.plan)
        is_auto = instance_universe_mode(strategy_version.plan, None) == "auto_turnover"
        expected_subs = plan_subscriptions(strategy_version.plan)
        if is_auto:
            # auto 实例的行情需求由实例 universe state（active/exit-only/staged）维护；
            # 客户端不得提交/覆写订阅，否则会绕过名单门禁。空列表/省略按“无”处理。
            if subscriptions:
                raise StrategyContractError(
                    422,
                    "UNIVERSE_SUBSCRIPTIONS_DERIVED",
                    "自动跟踪实例的订阅由跟踪名单派生，不接受客户端 subscriptions",
                    path="/subscriptions",
                    instance_mode="auto_turnover",
                )
            sub_rows: list[dict[str, str]] = []
        else:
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
            sub_rows = subs
        subs = sub_rows
        universe = list(dict.fromkeys(item["symbol"] for item in subs)) if not is_auto else []
        if strategy.owner_id is not None and not is_admin:
            await ensure_instance_create(
                session,
                strategy.owner_id,
                # 配额按去重品种计数：同品种多周期只占一个品种额度。
                # auto 成员动态变化，创建时无法按静态订阅清单校验；实际生效名单在
                # 评估/回测/初始种子时按用户 max_symbols_per_instance 取前 N 名截取，
                # 创建时计 0 个静态订阅，仍照常校验实例数等其他配额。
                symbols=0 if is_auto else len(universe),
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
            data = instance_dict(duplicate, strategy, strategy_version, params)
            if is_auto:
                dup_state = await session.get(StrategyInstanceUniverse, duplicate.instance_id)
                data["universe_status"] = instance_universe_status("auto_turnover", dup_state)
            return data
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
            # 实例 kind 与版本 kind 必须一致；快照冻结，启动时校验。
            runtime_kind=run_mode,
            plan_snapshot=dict(strategy_version.plan or {}),
            plan_hash=strategy_version.plan_hash,
            plan_schema_version=strategy_version.plan_schema_version,
            ir_snapshot=dict(strategy_version.ir) if strategy_version.ir is not None else None,
            ir_schema_version=strategy_version.ir_schema_version,
            compiled_hash=strategy_version.compiled_hash,
            # 从 PLAN 复制的执行调度快照；监控 API 的 universe 以此为准。
            runtime_config=runtime_config_from_version(strategy_version, subs),
            last_event_seq=0,
        )
        session.add(instance)
        await session.flush()
        if is_auto:
            if auto_policy is None:
                raise StrategyContractError(
                    422,
                    "UNIVERSE_POLICY_INVALID",
                    "auto 实例缺少规范化 universe policy，拒绝创建",
                    strategy_id=strategy_id,
                    version=version,
                )
            await create_instance_universe_state(
                session,
                instance_id=instance.instance_id,
                policy=auto_policy,
            )
        data = instance_dict(instance, strategy, strategy_version, params)
        if is_auto:
            state = await session.get(StrategyInstanceUniverse, instance.instance_id)
            data["universe_status"] = instance_universe_status("auto_turnover", state)
        return data


async def list_instances(*, owner_id: int | None = None, is_admin: bool = True) -> list[dict[str, Any]]:
    async with database.session() as session:
        stmt = select(StrategyInstance).order_by(StrategyInstance.created_at.desc())
        if not is_admin:
            stmt = stmt.where(StrategyInstance.owner_id == owner_id)
        rows = list((await session.execute(stmt)).scalars().all())
        states = await load_instance_universe_states(session, [row.instance_id for row in rows])
        result: list[dict[str, Any]] = []
        for row in rows:
            brief = instance_brief(row)
            mode = brief.get("universe_mode")
            brief["universe_status"] = instance_universe_status(mode, states.get(row.instance_id))
            result.append(brief)
        return result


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
        if await instance_has_active_execution_in_session(session, instance_id=instance_id):
            raise StrategyContractError(
                409,
                "INSTANCE_ACTIVE_EXECUTION",
                "实例仍有活动订单、未完成发单或活动开仓意图，请等待成交/撤单收敛后再删除",
                instance_id=instance_id,
            )
        deleted_logs = int(
            (
                await session.execute(select(func.count(StrategyLog.id)).where(StrategyLog.instance_id == instance_id))
            ).scalar_one()
        )
        await session.execute(delete(StrategyLog).where(StrategyLog.instance_id == instance_id))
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
        # 删除已停止且无活动执行的实例时释放纯占位 ownership；release 内部仍
        # 复核活动订单/outbox，存在时保留占位，绝不提前释放。
        await release_instance_reservations_in_session(session, instance_id=instance_id, actor=actor_name)
        await session.delete(instance)
        await session.flush()
    # 删除实例后清理 Redis 当前态/seq，避免残留键。
    await delete_runtime_state(instance_id)
    return {"ok": True}
