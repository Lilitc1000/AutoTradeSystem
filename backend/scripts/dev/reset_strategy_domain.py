"""开发期策略域重置脚本（dev-only）：清空策略/回测历史并按当前默认模板重新 seed。

删除范围（全部行，不做 owner/时间过滤）：
``strategies`` / ``strategy_versions`` / ``strategy_instances`` /
``strategy_order_intents`` / ``strategy_state_events`` / ``strategy_logs`` /
``strategy_position_ownership`` / ``strategy_symbol_states`` /
``backtest_runs`` / ``backtest_trades``。

保留范围：``web_users`` / ``trade_accounts`` / 结算 / 成本配置等非策略域数据。

重置后：
- 清空全部 ``web_users.default_strategy_seeded_at``；
- 对每个 ``status=active`` 用户调用真实 ``seed_default_strategy``，按当前默认
  模板重新生成普通 CODE 策略（不复制旧模板字段、不复活历史 LEGACY 版本）。

安全边界：
- 默认 dry-run，只打印计数；``--apply`` 才写库；
- ``--apply`` 在单事务内执行，任一异常整体回滚；
- 只使用 ``DATABASE_URL``（``common.settings`` / database 单例），不读取其它
  数据库地址、不打印任何凭证；
- 存在在线策略实例（STARTING/RECOVERING/RUNNING/DRAINING）时默认拒绝，需
  显式 ``--force``；存在绑定待删实例的活动保护单（ARMED/TRIGGERED/EXECUTING）
  时默认拒绝，需显式 ``--allow-orphan-protectives``（保护单不在本脚本删除范围，
  需 ops 处置）；
- 存在 PENDING/RUNNING 回测任务时默认拒绝（需 ``--force``），避免 worker 完成时
  run 行已被删除而写回失败；
- ``strategy_pending_signals_archive`` 是只读归档、**不删除**；删除 strategy
  版本会经 ``ON DELETE SET NULL`` 把归档行的 ``strategy_version_pk`` 置空，
  受影响行数记录在 ``audit_log.detail``。

用法（backend 目录）：
    PYTHONPATH=src python3 scripts/dev/reset_strategy_domain.py
    PYTHONPATH=src python3 scripts/dev/reset_strategy_domain.py --apply
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import delete, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from futures_trading.common.account_ports import ONLINE_INSTANCE_STATUSES
from futures_trading.trading.application.risk_protection import (
    ACTIVE_STATUSES as PROTECTIVE_ACTIVE_STATUSES,
)
from futures_trading.trading.application.strategy import seed_default_strategy
from futures_trading.trading.infrastructure.persistence.database import Database, database
from futures_trading.trading.infrastructure.persistence.models import (
    AuditLog,
    BacktestRun,
    BacktestTrade,
    ProtectiveOrder,
    Strategy,
    StrategyInstance,
    StrategyLog,
    StrategyOrderIntent,
    StrategyPositionOwnership,
    StrategyStateEvent,
    StrategySymbolState,
    StrategyVersion,
    WebUser,
)

ACTOR = "dev-reset"
AUDIT_ACTION = "strategy.domain_reset"
# 回测任务在 worker 完成时会写回 run 行；删除 PENDING/RUNNING 单会让写回失败。
ACTIVE_BACKTEST_STATUSES = ("PENDING", "RUNNING")

# 删除顺序必须满足 FK：先子表后父表（strategy_instances → strategy_versions → strategies）。
STRATEGY_DOMAIN_TABLES = (
    StrategyStateEvent,
    StrategyLog,
    StrategySymbolState,
    StrategyPositionOwnership,
    StrategyOrderIntent,
    BacktestTrade,
    BacktestRun,
    StrategyInstance,
    StrategyVersion,
    Strategy,
)


class ResetRefused(RuntimeError):
    """存在运行中实例/活动保护单等风险，拒绝执行 apply。"""


@dataclass(frozen=True)
class ResetReport:
    """一次 dry-run/apply 的可审计结果。"""

    applied: bool
    counts_before: dict[str, int]
    counts_after: dict[str, int]
    deleted: dict[str, int]
    active_usernames: tuple[str, ...]
    seeded_strategy_ids: tuple[str, ...]
    running_instances: int
    active_strategy_protectives: int
    pending_backtests: int
    archive_rows_affected: int


async def _table_counts(session: AsyncSession) -> dict[str, int]:
    """按稳定顺序统计策略域 10 张表的行数。"""
    counts: dict[str, int] = {}
    for model in STRATEGY_DOMAIN_TABLES:
        value = (
            await session.execute(select(func.count()).select_from(model))
        ).scalar_one()
        counts[model.__tablename__] = int(value)
    return counts


async def _active_usernames(session: AsyncSession) -> tuple[str, ...]:
    """active web_users 的用户名（仅用户名，不含任何凭证）。"""
    rows = (
        await session.execute(
            select(WebUser.username)
            .where(WebUser.status == "active")
            .order_by(WebUser.id)
        )
    ).scalars()
    return tuple(str(name) for name in rows)


async def _online_instance_count(session: AsyncSession) -> int:
    """在线策略实例数（含 DRAINING，删除实例会破坏其减仓路径）。"""
    value = (
        await session.execute(
            select(func.count())
            .select_from(StrategyInstance)
            .where(StrategyInstance.status.in_(ONLINE_INSTANCE_STATUSES))
        )
    ).scalar_one()
    return int(value)


async def _active_strategy_protective_count(session: AsyncSession) -> int:
    """绑定到待删策略实例的活动保护单数（不在本脚本删除范围）。

    口径与 ``risk_protection.ACTIVE_STATUSES`` 一致：ARMED/TRIGGERED/EXECUTING
    都会占用 CTP 会话或正在执行平仓，删除实例会留下无主活动单。
    """
    value = (
        await session.execute(
            select(func.count())
            .select_from(ProtectiveOrder)
            .where(
                ProtectiveOrder.status.in_(PROTECTIVE_ACTIVE_STATUSES),
                ProtectiveOrder.instance_id.in_(
                    select(StrategyInstance.instance_id)
                ),
            )
        )
    ).scalar_one()
    return int(value)


async def _pending_backtest_count(session: AsyncSession) -> int:
    """PENDING/RUNNING 回测任务数（worker 完成时仍需写回 run 行）。"""
    value = (
        await session.execute(
            select(func.count())
            .select_from(BacktestRun)
            .where(BacktestRun.status.in_(ACTIVE_BACKTEST_STATUSES))
        )
    ).scalar_one()
    return int(value)


async def _pending_signals_archive_affected(session: AsyncSession) -> int:
    """删除 strategy 版本会经 ``ON DELETE SET NULL`` 置空归档行的数量。

    ``strategy_pending_signals_archive`` 是只读归档（无 ORM 模型），不被
    本脚本删除；这里只统计会受影响的 ``strategy_version_pk`` 非空行数。
    """
    exists = (
        await session.execute(
            text("SELECT to_regclass('public.strategy_pending_signals_archive')")
        )
    ).scalar()
    if exists is None:
        return 0
    value = (
        await session.execute(
            text(
                """
                SELECT count(*)
                FROM strategy_pending_signals_archive
                WHERE strategy_version_pk IS NOT NULL
                  AND strategy_version_pk IN (SELECT id FROM strategy_versions)
                """
            )
        )
    ).scalar_one()
    return int(value)


def _format_counts(counts: dict[str, int]) -> str:
    return ", ".join(f"{name}={value}" for name, value in counts.items())


async def reset_strategy_domain(
    *,
    apply: bool,
    allow_orphan_protectives: bool = False,
    force: bool = False,
    db: Database | None = None,
) -> ResetReport:
    """执行 dry-run 或单事务 apply，返回可审计计数。

    ``db`` 仅供测试注入；生产路径使用模块级 ``database``（DATABASE_URL）。
    """
    target = db or database
    try:
        async with target.session() as session:
            counts_before = await _table_counts(session)
            active_usernames = await _active_usernames(session)
            running_instances = await _online_instance_count(session)
            active_protectives = await _active_strategy_protective_count(session)
            pending_backtests = await _pending_backtest_count(session)
            archive_rows_affected = await _pending_signals_archive_affected(session)
            print(f"策略域重置 {'apply' if apply else 'dry-run'}")
            print(f"  策略域表计数（前）：{_format_counts(counts_before)}")
            print(
                f"  active 用户（将重新 seed）：{len(active_usernames)} 个 "
                f"{list(active_usernames)}"
            )
            print(f"  在线策略实例：{running_instances}")
            print(
                "  绑定待删实例的活动保护单"
                f"（{'/'.join(PROTECTIVE_ACTIVE_STATUSES)}）：{active_protectives}"
            )
            print(f"  PENDING/RUNNING 回测任务：{pending_backtests}")
            print(
                "  strategy_pending_signals_archive 将被 ON DELETE SET NULL"
                f" 影响的行数：{archive_rows_affected}（归档不删除）"
            )

            if not apply:
                print("  dry-run：未修改任何数据；确认后使用 --apply")
                return ResetReport(
                    applied=False,
                    counts_before=counts_before,
                    counts_after=counts_before,
                    deleted={},
                    active_usernames=active_usernames,
                    seeded_strategy_ids=(),
                    running_instances=running_instances,
                    active_strategy_protectives=active_protectives,
                    pending_backtests=pending_backtests,
                    archive_rows_affected=archive_rows_affected,
                )

            if running_instances and not force:
                raise ResetRefused(
                    f"存在 {running_instances} 个在线策略实例；请先停止策略，"
                    "或显式 --force 承担删除运行中实例的风险"
                )
            if pending_backtests and not force:
                raise ResetRefused(
                    f"存在 {pending_backtests} 个 PENDING/RUNNING 回测任务；"
                    "请先等待完成或取消，或显式 --force 承担 worker 写回失败的风险"
                )
            if active_protectives and not allow_orphan_protectives:
                raise ResetRefused(
                    f"存在 {active_protectives} 张绑定待删实例的活动保护单"
                    "（ARMED/TRIGGERED/EXECUTING）；请先由 ops 处置，或显式 "
                    "--allow-orphan-protectives 承担孤儿保护单风险"
                )

            deleted: dict[str, int] = {}
            for model in STRATEGY_DOMAIN_TABLES:
                result = await session.execute(delete(model))
                deleted[model.__tablename__] = int(result.rowcount or 0)

            # 全部用户重置标记；只对 active 用户 seed。inactive 用户后续激活/
            # 登录时由既有 seed 路径按“未 seed”处理。
            await session.execute(
                update(WebUser).values(default_strategy_seeded_at=None)
            )
            active_users = list(
                (
                    await session.execute(
                        select(WebUser)
                        .where(WebUser.status == "active")
                        .order_by(WebUser.id)
                    )
                )
                .scalars()
                .all()
            )

            seeded_ids: list[str] = []
            for user in active_users:
                seeded = await seed_default_strategy(session, user, actor_name=ACTOR)
                if seeded is None:
                    raise RuntimeError(
                        "seed_default_strategy 未创建默认策略"
                        f"（user={user.username!r}），apply 已回滚"
                    )
                seeded_ids.append(str(seeded["strategy_id"]))

            session.add(
                AuditLog(
                    action=AUDIT_ACTION,
                    actor=ACTOR,
                    detail={
                        "deleted": deleted,
                        "active_users": len(active_usernames),
                        "seeded": len(seeded_ids),
                        "reset_default_strategy_seeded_at_all_users": True,
                        # 只读归档不删除；记录删除 strategy 版本后 SET NULL 的行数。
                        "strategy_pending_signals_archive_affected": archive_rows_affected,
                    },
                )
            )
            await session.flush()
            counts_after = await _table_counts(session)

            print(f"  已删除：{_format_counts(deleted)}")
            for username, strategy_id in zip(
                active_usernames, seeded_ids, strict=True
            ):
                print(f"  seed：{username} -> {strategy_id}")
            print(f"  策略域表计数（后）：{_format_counts(counts_after)}")
            print(f"  audit_log(action={AUDIT_ACTION}) 已写入")

            return ResetReport(
                applied=True,
                counts_before=counts_before,
                counts_after=counts_after,
                deleted=deleted,
                active_usernames=active_usernames,
                seeded_strategy_ids=tuple(seeded_ids),
                running_instances=running_instances,
                active_strategy_protectives=active_protectives,
                pending_backtests=pending_backtests,
                archive_rows_affected=archive_rows_affected,
            )
    finally:
        if db is None:
            await target.dispose()


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="清空策略域历史并按当前默认模板重新 seed active 用户"
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="执行删除与重新 seed（默认只 dry-run 打印计数）",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="允许在存在在线策略实例或 PENDING/RUNNING 回测任务时执行 apply",
    )
    parser.add_argument(
        "--allow-orphan-protectives",
        action="store_true",
        help="允许在存在活动保护单（ARMED/TRIGGERED/EXECUTING）时执行 apply",
    )
    return parser.parse_args(argv)


async def _run(args: argparse.Namespace) -> int:
    await reset_strategy_domain(
        apply=bool(args.apply),
        allow_orphan_protectives=bool(args.allow_orphan_protectives),
        force=bool(args.force),
    )
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        return asyncio.run(_run(args))
    except ResetRefused as exc:
        print(f"拒绝执行：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
