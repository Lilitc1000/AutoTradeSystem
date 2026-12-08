"""策略实例只读查询、去重/权限与归属用户解析。

本模块只做只读查询与行加载，供 catalog/version/instance/lifecycle/batch 复用；
不写库、不做状态迁移。权限校验统一 404，不泄露资源存在性。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, cast

from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ...common.account_ports import (
    ACTIVE_INSTANCE_STATUSES,
    ONLINE_INSTANCE_STATUSES,
)
from ...common.errors import ValidationError
from ...strategy_sdk import code_hash
from ..infrastructure.persistence.database import database
from ..infrastructure.persistence.models import (
    Strategy,
    StrategyInstance,
    StrategyVersion,
    WebUser,
)
from .strategy_contract_prepare import PreparedContract
from .strategy_contract_schema import StrategyContractError

# G-08-C：状态集合下沉 kernel，account 运行态判定与 strategy 共用单一来源。
ACTIVE_STATUSES = ACTIVE_INSTANCE_STATUSES
# W-MA-A/B：账号切换后旧实例转 DRAINING（不再产生新 OPEN，但继续消费已落库
# 减仓/保护）。DRAINING 仍属“在线实例”，其减仓 intent 不得被巡检取消；
# 本批不把它并入 ACTIVE_STATUSES（配额口径属 W-MA-D）。
# W-MA-D：在线实例集合 = 正常活动 + 账号切换后的 DRAINING（仍消费减仓/保护）。
# 配额/“运行中”统计仍只用 ACTIVE_STATUSES（DRAINING 不占新 live 配额，Q3）。
ONLINE_STATUSES = ONLINE_INSTANCE_STATUSES
# F-102：双击/网络重试的重复提交窗口。窗口内同内容的创建请求返回已有
# 结果，不产生第二条策略/版本/实例；超过窗口仍允许用户有意创建同配置对象。
DUPLICATE_SUBMIT_WINDOW_SECONDS = 10


async def _find_recent_contract_strategy(
    session: AsyncSession,
    *,
    owner_id: int | None,
    name: str,
    contract: PreparedContract,
    now: datetime,
) -> Strategy | None:
    """B8-D：窗口内同 owner + 同名 + 同 kind/PLAN hash（CODE 再比源码）即重复。

    只看 ``current_version``：新创建策略的 current_version 必为首版；双击的第二
    次请求在窗口内能看到已提交的首版，直接返回既有策略，不新增行。
    """
    cutoff = now - timedelta(seconds=DUPLICATE_SUBMIT_WINDOW_SECONDS)
    stmt = (
        select(Strategy)
        .join(
            StrategyVersion,
            and_(
                StrategyVersion.strategy_pk == Strategy.id,
                StrategyVersion.version == Strategy.current_version,
            ),
        )
        .where(
            Strategy.name == name,
            Strategy.created_at >= cutoff,
            StrategyVersion.kind == contract.kind,
            StrategyVersion.plan_hash == contract.plan_hash,
        )
    )
    if contract.code_hash is not None:
        stmt = stmt.where(StrategyVersion.code_hash == contract.code_hash)
    if contract.code_entrypoints is not None:
        stmt = stmt.where(
            StrategyVersion.code_entrypoints == contract.code_entrypoints
        )
    stmt = (
        stmt.where(Strategy.owner_id.is_(None))
        if owner_id is None
        else stmt.where(Strategy.owner_id == owner_id)
    )
    row = (
        await session.execute(stmt.order_by(Strategy.created_at.desc()).limit(1))
    ).scalars().first()
    return cast(Strategy | None, row)


async def _find_recent_duplicate_strategy(
    session: AsyncSession,
    *,
    owner_id: int | None,
    name: str,
    code: str,
    now: datetime,
) -> Strategy | None:
    """F-102：窗口内同 owner + 同名 + 同代码的策略视为重复提交。"""
    cutoff = now - timedelta(seconds=DUPLICATE_SUBMIT_WINDOW_SECONDS)
    stmt = select(Strategy).where(
        Strategy.name == name,
        Strategy.code == code,
        Strategy.created_at >= cutoff,
    )
    stmt = (
        stmt.where(Strategy.owner_id.is_(None))
        if owner_id is None
        else stmt.where(Strategy.owner_id == owner_id)
    )
    row = (
        await session.execute(stmt.order_by(Strategy.created_at.desc()).limit(1))
    ).scalars().first()
    return cast(Strategy | None, row)


def _is_duplicate_contract_version(
    latest: StrategyVersion | None,
    *,
    contract: PreparedContract,
    params: dict[str, Any],
    schema: dict[str, Any],
    changelog: str,
) -> bool:
    """B8-D：窗口内最新版本与本次契约完全一致 → 双击/重试，不新增版本。

    PLAN hash 是版本身份；IR 再比 compiled_hash，CODE 再比 code_hash，
    params/schema/changelog 沿用旧规则，避免把用户有意追加的版本吞掉。
    """
    if latest is None:
        return False
    cutoff = datetime.now(UTC) - timedelta(seconds=DUPLICATE_SUBMIT_WINDOW_SECONDS)
    created_at = latest.created_at
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=UTC)
    return (
        created_at >= cutoff
        and str(latest.kind or "") == contract.kind
        and latest.plan_hash == contract.plan_hash
        and (latest.code_hash or None) == contract.code_hash
        and (latest.compiled_hash or None) == contract.compiled_hash
        and (latest.code_entrypoints or None) == contract.code_entrypoints
        and latest.params == params
        and (latest.params_schema or {}) == schema
        and (latest.changelog or "") == changelog
    )


def _is_duplicate_version(
    latest: StrategyVersion | None,
    *,
    code: str,
    params: dict[str, Any],
    schema: dict[str, Any],
    changelog: str,
) -> bool:
    """F-102：窗口内最新版本内容完全一致 → 双击/重试，不新增版本。

    changelog 也必须一致：同代码不同说明是用户有意追加的版本，不属于重复提交。
    """
    if latest is None:
        return False
    cutoff = datetime.now(UTC) - timedelta(seconds=DUPLICATE_SUBMIT_WINDOW_SECONDS)
    created_at = latest.created_at
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=UTC)
    return (
        created_at >= cutoff
        and latest.code_hash == code_hash(code)
        and latest.params == params
        and (latest.params_schema or {}) == schema
        and (latest.changelog or "") == changelog
    )


async def _find_recent_duplicate_instance(
    session: AsyncSession,
    *,
    owner_id: int | None,
    strategy_pk: int,
    version: int,
    subscriptions: list[dict[str, str]],
    capital_slice: Decimal,
    now: datetime,
) -> StrategyInstance | None:
    """F-102：窗口内同 owner/策略/版本/订阅/资金切片的 STOPPED 实例即重复。"""
    cutoff = now - timedelta(seconds=DUPLICATE_SUBMIT_WINDOW_SECONDS)
    stmt = select(StrategyInstance).where(
        StrategyInstance.strategy_pk == strategy_pk,
        StrategyInstance.param_version == version,
        StrategyInstance.subscriptions == subscriptions,
        StrategyInstance.capital_slice == capital_slice,
        StrategyInstance.status == "STOPPED",
        StrategyInstance.created_at >= cutoff,
    )
    stmt = (
        stmt.where(StrategyInstance.owner_id.is_(None))
        if owner_id is None
        else stmt.where(StrategyInstance.owner_id == owner_id)
    )
    row = (
        await session.execute(
            stmt.order_by(StrategyInstance.created_at.desc()).limit(1)
        )
    ).scalars().first()
    return cast(StrategyInstance | None, row)


async def _get_strategy_row(
    session: Any, strategy_id: str, *, for_update: bool = False
) -> Strategy:
    stmt = select(Strategy).where(Strategy.strategy_id == strategy_id)
    if for_update:
        stmt = stmt.with_for_update()
    row = (await session.execute(stmt)).scalar_one_or_none()
    if row is None:
        raise ValidationError(f"策略 {strategy_id} 不存在")
    return cast(Strategy, row)


async def _get_instance_row(
    session: Any, instance_id: str, *, for_update: bool = False
) -> StrategyInstance:
    stmt = select(StrategyInstance).where(
        StrategyInstance.instance_id == instance_id
    )
    if for_update:
        stmt = stmt.with_for_update()
    row = (await session.execute(stmt)).scalar_one_or_none()
    if row is None:
        raise ValidationError(f"策略实例 {instance_id} 不存在")
    return cast(StrategyInstance, row)


async def load_version_snapshot_for_dry_run(
    strategy_id: str,
    version: int,
    *,
    owner_id: int | None = None,
    is_admin: bool = True,
) -> dict[str, Any]:
    """显式 ``/dry-run`` 读取已保存版本快照（鉴权在 API 侧，worker 不读 DB）。

    不存在与越权统一抛 ``ValidationError``，路由按 404 处理，不泄露存在性。
    """
    async with database.session() as session:
        strategy = await _get_strategy_row(session, strategy_id)
        _ensure_access(strategy.owner_id, owner_id, is_admin)
        row = (
            await session.execute(
                select(StrategyVersion).where(
                    StrategyVersion.strategy_pk == strategy.id,
                    StrategyVersion.version == version,
                )
            )
        ).scalar_one_or_none()
        if row is None:
            raise ValidationError(f"策略 {strategy_id} 不存在版本 {version}")
        return {
            "kind": row.kind,
            "plan": row.plan,
            "ir": row.ir,
            "source_code": row.code,
            "code_entrypoints": row.code_entrypoints,
            "params_schema": row.params_schema,
            "params": row.params,
            "plan_hash": row.plan_hash,
            "compiled_hash": row.compiled_hash,
            "code_hash": row.code_hash,
        }


def _ensure_access(owner_id: int | None, user_id: int | None, is_admin: bool) -> None:
    """B8-D：不存在与越权统一 404，不泄露资源存在性（设计 §10.4）。"""
    if is_admin:
        return
    if owner_id is None or owner_id != user_id:
        raise StrategyContractError(
            404, "STRATEGY_NOT_FOUND", "策略不存在或无权访问"
        )


async def _has_active_instances(session: AsyncSession, strategy_pk: int) -> bool:
    """C11：任一实例活动 → 风控配置只读（risk_editable=false）。"""
    row = (
        await session.execute(
            select(StrategyInstance.id)
            .where(
                StrategyInstance.strategy_pk == strategy_pk,
                StrategyInstance.status.in_(ACTIVE_STATUSES),
            )
            .limit(1)
        )
    ).first()
    return row is not None


def _instance_summary(statuses: list[str]) -> dict[str, Any]:
    """C10/C15：实例聚合状态（任一 ACTIVE=running；全 STOPPED=stopped；否则 mixed）。"""
    total = len(statuses)
    running = sum(1 for status in statuses if status in ACTIVE_STATUSES)
    if running:
        state = "running"
    elif total == 0 or all(status == "STOPPED" for status in statuses):
        state = "stopped"
    else:
        state = "mixed"
    return {
        "total": total,
        "running": running,
        "mixed": 0 < running < total,
        "status": state,
    }


async def _owner_username(
    session: AsyncSession, owner_id: int | None
) -> str | None:
    """C10/C11：策略归属用户名；owner 为空/用户不存在返回 None（不崩）。"""
    if owner_id is None:
        return None
    username = (
        await session.execute(
            select(WebUser.username).where(WebUser.id == owner_id)
        )
    ).scalar_one_or_none()
    return str(username) if username is not None else None


async def _owner_usernames(
    session: AsyncSession, owner_ids: list[int | None]
) -> dict[int, str]:
    """批量取归属用户名，避免列表 N+1；查不到的用户不在结果中。"""
    ids = {int(owner_id) for owner_id in owner_ids if owner_id is not None}
    if not ids:
        return {}
    rows = (
        await session.execute(
            select(WebUser.id, WebUser.username).where(WebUser.id.in_(ids))
        )
    ).all()
    return {int(user_id): str(username) for user_id, username in rows}


async def _instance_summaries(
    session: AsyncSession, strategy_pks: list[int]
) -> dict[int, dict[str, Any]]:
    if not strategy_pks:
        return {}
    rows = (
        await session.execute(
            select(StrategyInstance.strategy_pk, StrategyInstance.status).where(
                StrategyInstance.strategy_pk.in_(strategy_pks)
            )
        )
    ).all()
    grouped: dict[int, list[str]] = {}
    for strategy_pk, status in rows:
        grouped.setdefault(int(strategy_pk), []).append(str(status))
    return {
        strategy_pk: _instance_summary(statuses)
        for strategy_pk, statuses in grouped.items()
    }


async def _strategy_updated_at(
    session: AsyncSession, strategy_pks: list[int]
) -> dict[int, datetime]:
    """C10 ``updated_at``：以最新版本创建时间派生（Strategy 无该列，不新增 migration）。"""
    if not strategy_pks:
        return {}
    rows = (
        await session.execute(
            select(
                StrategyVersion.strategy_pk,
                func.max(StrategyVersion.created_at),
            )
            .where(StrategyVersion.strategy_pk.in_(strategy_pks))
            .group_by(StrategyVersion.strategy_pk)
        )
    ).all()
    return {
        int(strategy_pk): updated_at
        for strategy_pk, updated_at in rows
        if updated_at is not None
    }
