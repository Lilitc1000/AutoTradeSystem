"""用户配额读取与原子执行（M4-F-1）。

所有写入路径在同一个数据库事务内先获取 per-user PostgreSQL advisory lock，
再计数 + 插入；同用户并发创建会被串行化，避免“先查后写”突破硬配额。
配额按 owner 计；管理员在路由/服务层直接绕过（管理员也需要保留管理能力）。
"""

from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from ...common.errors import ValidationError
from ..infrastructure.persistence.database import database
from ..infrastructure.persistence.models import (
    BacktestRun,
    Strategy,
    StrategyInstance,
    StrategyVersion,
    UserQuota,
)

DEFAULT_QUOTA: dict[str, int] = {
    "max_strategies": 20,
    "max_versions_per_strategy": 50,
    "max_instances": 5,
    "max_live_instances": 1,
    "max_daily_backtests": 20,
    "max_symbols_per_instance": 10,
}

QUOTA_FIELDS = tuple(DEFAULT_QUOTA)

# 任意固定 int4 命名空间；同一用户的所有配额写入共享该锁。
_QUOTA_LOCK_NS = 1_264_846_501


def _quota_dict(row: UserQuota | None) -> dict[str, int]:
    if row is None:
        return dict(DEFAULT_QUOTA)
    return {field: int(getattr(row, field)) for field in QUOTA_FIELDS}


async def get_quota(user_id: int) -> dict[str, int]:
    async with database.session() as session:
        return await _quota_or_default(session, user_id)


async def _quota_or_default(session: AsyncSession, user_id: int) -> dict[str, int]:
    row = (
        await session.execute(select(UserQuota).where(UserQuota.user_id == user_id))
    ).scalar_one_or_none()
    return _quota_dict(row)


async def lock_user_quota(session: AsyncSession, user_id: int) -> None:
    """事务级 advisory lock；同用户配额/重复提交写入串行化，提交/回滚自动释放。

    配额校验与策略创建/新版本/建实例的幂等检查共用同一锁，保证
    “查重 + 插入”在同一事务内串行，避免并发双击突破防护（F-102）。
    """
    await session.execute(
        text("SELECT pg_advisory_xact_lock(:ns, :uid)"),
        {"ns": _QUOTA_LOCK_NS, "uid": int(user_id)},
    )


def _exceeded(resource: str, current: int, limit: int) -> ValidationError:
    return ValidationError(f"配额不足：{resource}已达上限 {limit}（当前 {current}）")


async def ensure_strategy_create(session: AsyncSession, user_id: int) -> None:
    await lock_user_quota(session, user_id)
    quota = await _quota_or_default(session, user_id)
    count = (
        await session.execute(
            select(func.count()).select_from(Strategy).where(Strategy.owner_id == user_id)
        )
    ).scalar_one()
    if count >= quota["max_strategies"]:
        raise _exceeded("策略数量", int(count), quota["max_strategies"])


async def ensure_version_create(
    session: AsyncSession, user_id: int, strategy_pk: int
) -> None:
    await lock_user_quota(session, user_id)
    quota = await _quota_or_default(session, user_id)
    count = (
        await session.execute(
            select(func.count())
            .select_from(StrategyVersion)
            .where(StrategyVersion.strategy_pk == strategy_pk)
        )
    ).scalar_one()
    if count >= quota["max_versions_per_strategy"]:
        raise _exceeded("策略版本数", int(count), quota["max_versions_per_strategy"])


async def ensure_instance_create(
    session: AsyncSession,
    user_id: int,
    *,
    symbols: int,
) -> None:
    """创建实例只校验总数/单实例品种数（B-016/D-16-8）。

    创建时实例尚未绑定账号，无法判定 SIM/LIVE；``max_live_instances`` 移到
    ``ensure_instance_start``，在启动绑定账号后校验。
    """
    await lock_user_quota(session, user_id)
    quota = await _quota_or_default(session, user_id)
    if symbols > quota["max_symbols_per_instance"]:
        raise _exceeded("单实例订阅品种数", symbols, quota["max_symbols_per_instance"])
    total = (
        await session.execute(
            select(func.count())
            .select_from(StrategyInstance)
            .where(StrategyInstance.owner_id == user_id)
        )
    ).scalar_one()
    if total >= quota["max_instances"]:
        raise _exceeded("实例数量", int(total), quota["max_instances"])


async def ensure_instance_start(
    session: AsyncSession, user_id: int, *, environment: str
) -> None:
    """启动绑定账号后的实盘实例配额（B-016 / D-16-8）。

    语义从“LIVE 实例创建数”改为“绑定 LIVE 账号的活动实例数”：只有
    ``environment=LIVE`` 才校验；SIM 不占用实盘配额。F-102=A：调用方不得
    因管理员身份跳过本校验（admin 的配额仍由 ``user_quotas`` 显式配置）。
    """
    env = str(environment or "").strip().upper()
    if env not in {"SIM", "LIVE"}:
        raise ValidationError("执行环境必须是 SIM/LIVE")
    if env != "LIVE":
        return
    await lock_user_quota(session, user_id)
    quota = await _quota_or_default(session, user_id)
    live = (
        await session.execute(
            select(func.count())
            .select_from(StrategyInstance)
            .where(
                StrategyInstance.owner_id == user_id,
                # 与 strategy_service.ACTIVE_STATUSES 一致；此处不 import 以避免循环依赖。
                StrategyInstance.status.in_(("STARTING", "RECOVERING", "RUNNING")),
                StrategyInstance.execution_environment == "LIVE",
            )
        )
    ).scalar_one()
    if live >= quota["max_live_instances"]:
        raise _exceeded("实盘实例数", int(live), quota["max_live_instances"])


async def ensure_backtest_create(session: AsyncSession, user_id: int) -> None:
    """按北京时间自然日统计回测任务创建数。"""
    await lock_user_quota(session, user_id)
    local_now = datetime.now(ZoneInfo("Asia/Shanghai"))
    local_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    start = local_start.astimezone(UTC)
    quota = await _quota_or_default(session, user_id)
    count = (
        await session.execute(
            select(func.count())
            .select_from(BacktestRun)
            .where(BacktestRun.owner_id == user_id, BacktestRun.created_at >= start)
        )
    ).scalar_one()
    if count >= quota["max_daily_backtests"]:
        raise _exceeded("今日回测任务数", int(count), quota["max_daily_backtests"])


__all__ = [
    "DEFAULT_QUOTA",
    "QUOTA_FIELDS",
    "ensure_backtest_create",
    "ensure_instance_create",
    "ensure_instance_start",
    "ensure_strategy_create",
    "lock_user_quota",
    "ensure_version_create",
    "get_quota",
]
