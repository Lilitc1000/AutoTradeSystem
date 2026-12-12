"""结算单拉取作业的幂等入队（批量/单账号/登录补拉）。

``INSERT ... ON CONFLICT`` 只提前 PENDING 行；终态不复活。profile 由调用方
传入或一次查询读取，避免逐账号 N+1；SIMNOW_7X24 不建 job。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from datetime import date, datetime
from typing import Any

from sqlalchemy import case, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ....common.settings import settings
from ....common.trading_calendar import (
    TradingCalendarError,
    is_trading_day,
    previous_trading_day,
)
from ...infrastructure.ctp.ctp_session_profile import (
    CtpSessionProfile,
    ctp_session_profile_or_default,
)
from ...infrastructure.persistence.database import database
from ...infrastructure.persistence.models import SettlementFetchJob, TradeAccount
from .fetch_types import (
    PRIORITY_LOGIN,
    STATUS_PENDING,
    TRIGGER_LOGIN,
    TRIGGER_SCHEDULE,
    EnqueuePlan,
    EnqueueResult,
    _local,
    _now,
    logger,
)
from .fetch_window import normalize_trading_day, plan_enqueue


def _job_values(
    account_id: int,
    day: date,
    plan: EnqueuePlan,
    *,
    trigger: str,
    priority: int,
    now: datetime,
    profile: CtpSessionProfile,
) -> dict[str, Any]:
    return {
        "account_id": account_id,
        "trading_day": day,
        "source": "ctp",
        "status": STATUS_PENDING,
        "priority": priority,
        "attempts": 0,
        "max_attempts": settings.settlement_fetch_max_attempts,
        "next_attempt_at": plan.next_attempt_at,
        "window_deadline": plan.window_deadline,
        # 窗口归属快照：profile 切换后再次入队据此判断是否重写窗口。
        "ctp_session_profile": profile.value,
        "trigger": trigger,
        "created_at": now,
        "updated_at": now,
    }


async def _write_values(
    values: Sequence[Mapping[str, Any]],
    *,
    now: datetime,
    session: AsyncSession | None = None,
) -> int:
    if not values:
        return 0
    stmt: Any = pg_insert(SettlementFetchJob).values(list(values))
    # 同 profile：只提升优先级/提前执行，不延长窗口截止（设计 §5）。
    # profile 切换（STANDARD ⇄ DAY_ONLY）：旧窗口已不适用，采用新 plan 的
    # next_attempt_at/window_deadline，并把作业视为新窗口（重置 attempts、
    # 清空错误码）；仍只作用于 PENDING，绝不复活终态。
    same_profile = SettlementFetchJob.ctp_session_profile == stmt.excluded.ctp_session_profile
    stmt = stmt.on_conflict_do_update(
        constraint="uq_settlement_fetch_jobs",
        set_={
            "ctp_session_profile": stmt.excluded.ctp_session_profile,
            "priority": case(
                (
                    same_profile,
                    func.greatest(SettlementFetchJob.priority, stmt.excluded.priority),
                ),
                else_=stmt.excluded.priority,
            ),
            "next_attempt_at": case(
                (
                    same_profile,
                    func.least(
                        SettlementFetchJob.next_attempt_at,
                        stmt.excluded.next_attempt_at,
                    ),
                ),
                else_=stmt.excluded.next_attempt_at,
            ),
            "window_deadline": case(
                (same_profile, SettlementFetchJob.window_deadline),
                else_=stmt.excluded.window_deadline,
            ),
            "attempts": case(
                (same_profile, SettlementFetchJob.attempts),
                else_=0,
            ),
            "last_error_code": case(
                (same_profile, SettlementFetchJob.last_error_code),
                else_=None,
            ),
            "last_error_msg": case(
                (same_profile, SettlementFetchJob.last_error_msg),
                else_=None,
            ),
            "updated_at": now,
        },
        where=SettlementFetchJob.status == STATUS_PENDING,
    ).returning(SettlementFetchJob.id)

    async def _run(target: AsyncSession) -> int:
        return len((await target.execute(stmt)).scalars().all())

    if session is not None:
        return await _run(session)
    async with database.session() as own:
        return await _run(own)


async def _load_account_profiles(
    account_ids: Sequence[int],
    *,
    session: AsyncSession | None = None,
) -> dict[int, object]:
    """一次查询读取账号 profile（避免逐账号 N+1）。

    返回 ``{account_id: ctp_session_profile}``；缺失账号不补默认，由
    ``enqueue_many`` 计入 skipped。是否 active 不参与过滤：inactive 账号也需要
    由服务端在其精确结算窗口内直连（D）拉取。
    """
    if not account_ids:
        return {}

    async def _run(target: AsyncSession) -> dict[int, object]:
        rows = (
            await target.execute(
                select(
                    TradeAccount.id,
                    TradeAccount.ctp_session_profile,
                ).where(TradeAccount.id.in_(account_ids))
            )
        ).all()
        return {int(account_id): profile for account_id, profile in rows}

    if session is not None:
        return await _run(session)
    async with database.session() as own:
        return await _run(own)


async def enqueue_many(
    account_ids: Iterable[int],
    trading_day: date | datetime | str,
    *,
    trigger: str = TRIGGER_SCHEDULE,
    priority: int | None = None,
    now: datetime | None = None,
    session: AsyncSession | None = None,
    profiles: Mapping[int, object] | None = None,
) -> EnqueueResult:
    """幂等批量入队（``INSERT ... ON CONFLICT``；仅 PENDING 行提前）。

    ``profiles`` 可由调用方传入已知映射复用；未传时一次 ``SELECT`` 读取
    全部账号 profile。所有有凭证的 ``STANDARD``/``DAY_ONLY`` 账号都会建 job
    （是否 active 不参与过滤：inactive 账号在精确窗口内由 D 通道直连）。
    ``SIMNOW_7X24`` 不支持结算拉取，计入 ``skipped_unsupported`` 且不创建 job。
    """
    current = _now(now)
    day = normalize_trading_day(trading_day)
    effective_priority = priority if priority is not None else (PRIORITY_LOGIN if trigger == TRIGGER_LOGIN else 0)
    valid_ids: list[int] = []
    candidates = 0
    skipped = 0
    for account_id in account_ids:
        candidates += 1
        try:
            valid_ids.append(int(account_id))
        except (TypeError, ValueError):
            skipped += 1
    profile_map: Mapping[int, object]
    if profiles is None:
        profile_map = await _load_account_profiles(valid_ids, session=session)
    else:
        # 调用方已筛选（测试/内部复用），不再回查 DB。
        normalized: dict[int, object] = {}
        for key, value in profiles.items():
            try:
                normalized[int(key)] = value
            except (TypeError, ValueError):
                continue
        profile_map = normalized
    values: list[dict[str, Any]] = []
    skipped_unsupported = 0
    calendar_errors = 0
    for account in valid_ids:
        # 账号不存在（DB 查询未返回 / 传入 profiles 映射缺该 id）时不建 job：
        # 否则会拿默认 STANDARD 去 plan，最终触发 FK violation 或给不存在的
        # 账号建作业。沿用 skipped_window 统计，不新增语义。
        if account not in profile_map:
            skipped += 1
            continue
        profile = ctp_session_profile_or_default(profile_map[account])
        try:
            plan = plan_enqueue(
                account,
                day,
                trigger=trigger,
                now=current,
                profile=profile,
            )
        except TradingCalendarError as exc:
            # STANDARD/DAY_ONLY 补拉现依赖交易日历；日历不可用时 fail-closed
            # 跳过该账号，绝不让异常冒泡到启动/登录补拉的调用方。
            calendar_errors += 1
            skipped += 1
            if calendar_errors == 1:
                logger.warning(
                    "结算单入队跳过：交易日历不可用（fail-closed）day=%s：%s",
                    day,
                    exc,
                )
            continue
        if plan is None:
            if profile is CtpSessionProfile.SIMNOW_7X24:
                skipped_unsupported += 1
            else:
                skipped += 1
            continue
        values.append(
            _job_values(
                account,
                day,
                plan,
                trigger=trigger,
                priority=effective_priority,
                now=current,
                profile=profile,
            )
        )
    if calendar_errors:
        logger.warning(
            "结算单入队因交易日历不可用跳过 accounts=%s day=%s",
            calendar_errors,
            day,
        )
    written = await _write_values(values, now=current, session=session)
    return EnqueueResult(
        candidates=candidates,
        written=written,
        skipped_window=skipped,
        skipped_unsupported=skipped_unsupported,
    )


async def enqueue(
    account_id: int,
    trading_day: date | datetime | str,
    *,
    trigger: str = TRIGGER_SCHEDULE,
    priority: int | None = None,
    now: datetime | None = None,
    session: AsyncSession | None = None,
) -> bool:
    """单账号幂等入队；返回是否写入/提前了 PENDING 行。"""
    result = await enqueue_many(
        [account_id],
        trading_day,
        trigger=trigger,
        priority=priority,
        now=now,
        session=session,
    )
    return result.written > 0


async def _owner_account_ids(owner_id: int, *, limit: int) -> list[int]:
    async with database.session() as session:
        rows = (
            (
                await session.execute(
                    select(TradeAccount.id)
                    .where(TradeAccount.owner_id == owner_id)
                    .order_by(TradeAccount.id)
                    .limit(limit)
                )
            )
            .scalars()
            .all()
        )
    return [int(value) for value in rows if value is not None]


def _login_backfill_days(now: datetime) -> list[date]:
    """登录补拉候选日：今天（若交易日）+ 前一交易日（补拉窗口有意义）。"""
    local = _local(now)
    today = local.date()
    days: list[date] = []
    if is_trading_day(today):
        days.append(today)
    try:
        days.append(previous_trading_day(today))
    except TradingCalendarError:
        if not days:
            raise
    # 去重保序（节假日时今天不走前一日逻辑）。
    seen: set[date] = set()
    unique: list[date] = []
    for day in days:
        if day not in seen:
            seen.add(day)
            unique.append(day)
    return unique


async def enqueue_login_backfill(
    owner_id: int,
    *,
    now: datetime | None = None,
    limit: int | None = None,
) -> int:
    """登录成功后的幂等补拉入队（INV-S3-12）。

    只处理本人账号、最多 K 个；不 spawn 进程、不等待 CTP、不改登录响应。
    日历不可用 fail-closed 跳过（不猜交易日）；异常由调用方 try/except 兜底。
    """
    current = _now(now)
    max_accounts = limit if limit is not None else settings.settlement_fetch_login_max_accounts
    if max_accounts <= 0:
        return 0
    try:
        days = _login_backfill_days(current)
    except TradingCalendarError as exc:
        logger.warning("登录补拉跳过：交易日历不可用（fail-closed）：%s", exc)
        return 0
    if not days:
        return 0
    account_ids = await _owner_account_ids(owner_id, limit=max_accounts)
    if not account_ids:
        return 0
    written = 0
    for day in days:
        result = await enqueue_many(
            account_ids,
            day,
            trigger=TRIGGER_LOGIN,
            priority=PRIORITY_LOGIN,
            now=current,
        )
        written += result.written
    return written
