"""结算单拉取作业的抢占、租约、状态收敛与只读汇总。

``PENDING -> CLAIMED -> 终态`` 的状态机、窗口关闭扫描与 STANDARD 补拉窗口
扩展都在本模块；所有写回带 status/lease 条件，终态不被租约/重试覆盖。
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import desc, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ....common.settings import settings
from ....common.trading_calendar import TradingCalendarError, next_trading_day
from ...infrastructure.ctp.ctp_session_profile import CtpSessionProfile
from ...infrastructure.persistence.database import database
from ...infrastructure.persistence.models import (
    SETTLEMENT_FETCH_STATUSES,
    SettlementFetchJob,
)
from .fetch_retry import _decide_failure
from .fetch_types import (
    ALREADY_PRESENT_MSG,
    CANCEL_ERRORS,
    EMPTY_LIKE_ERRORS,
    ERROR_EMPTY,
    ERROR_NO_NEW_SETTLEMENT,
    LEGACY_WINDOW_ELAPSED,
    STATUS_CANCELLED,
    STATUS_CLAIMED,
    STATUS_EMPTY,
    STATUS_EXHAUSTED,
    STATUS_PENDING,
    STATUS_SUCCESS,
    FetchJob,
    _local,
    _now,
    _truncate,
    logger,
)
from .fetch_window import (
    STANDARD_BACKFILL_WINDOW,
    _bounds,
    _staggered_next_attempt,
    in_any_window,
)


async def release_expired_leases(*, now: datetime | None = None) -> int:
    """把租约过期的 CLAIMED 行退回 PENDING（attempts 已计，不重复计）。"""
    current = _now(now)
    async with database.session() as session:
        result = await session.execute(
            update(SettlementFetchJob)
            .where(
                SettlementFetchJob.status == STATUS_CLAIMED,
                SettlementFetchJob.lease_expires_at.is_not(None),
                SettlementFetchJob.lease_expires_at < current,
            )
            .values(
                status=STATUS_PENDING,
                lease_owner=None,
                lease_expires_at=None,
                updated_at=current,
            )
        )
    count = int(getattr(result, "rowcount", 0) or 0)
    if count:
        logger.info("结算单拉取过期 lease 退回 PENDING count=%s", count)
    return count


async def _extend_standard_no_new_windows(
    session: AsyncSession,
    *,
    current: datetime,
) -> list[int]:
    """把 STANDARD 的 ``NO_NEW_SETTLEMENT`` 过窗作业扩展到下一交易日补拉窗口。

    只在主窗口结束（``window_deadline`` 已过）且下一交易日补拉窗口尚未结束时
    扩展：保留原错误码与 attempts，仅改 ``next_attempt_at``/``window_deadline``。
    补拉窗口也已结束则不扩展，交给本轮空类收敛落 ``EMPTY``。

    日历不可用时 fail-closed：不扩展、不伪失败，返回这些作业 id 由调用方从
    本轮空类收敛中排除，留待下一轮扫描（日历恢复后重新判定）。
    """
    candidates = (
        await session.execute(
            select(
                SettlementFetchJob.id,
                SettlementFetchJob.account_id,
                SettlementFetchJob.trading_day,
            ).where(
                SettlementFetchJob.status == STATUS_PENDING,
                SettlementFetchJob.window_deadline <= current,
                SettlementFetchJob.last_error_code == ERROR_NO_NEW_SETTLEMENT,
                SettlementFetchJob.ctp_session_profile == CtpSessionProfile.STANDARD.value,
            )
        )
    ).all()
    if not candidates:
        return []
    preserved: list[int] = []
    extended = 0
    calendar_errors = 0
    for job_id, account_id, trading_day in candidates:
        try:
            backfill_day = next_trading_day(trading_day)
        except TradingCalendarError as exc:
            # 日历不可用是全局性故障：不扩展也不落 EMPTY，下一轮再判定。
            if calendar_errors == 0:
                logger.warning(
                    "结算单拉取窗口扩展跳过：交易日历不可用（fail-closed，下一轮重试）：%s",
                    exc,
                )
            calendar_errors += 1
            preserved.append(int(job_id))
            continue
        start, end = _bounds(backfill_day, STANDARD_BACKFILL_WINDOW)
        if current >= end:
            # 下一交易日补拉窗口也已关闭：不扩展，交由空类收敛落 EMPTY。
            continue
        next_attempt_at = _staggered_next_attempt(
            int(account_id),
            kind="backfill",
            start=start,
            end=end,
            current=current,
        )
        result = await session.execute(
            update(SettlementFetchJob)
            .where(
                SettlementFetchJob.id == job_id,
                # 条件更新防并发：只扩展仍未收敛/未被 claim 的同一类作业。
                SettlementFetchJob.status == STATUS_PENDING,
                SettlementFetchJob.window_deadline <= current,
                SettlementFetchJob.last_error_code == ERROR_NO_NEW_SETTLEMENT,
                SettlementFetchJob.ctp_session_profile == CtpSessionProfile.STANDARD.value,
            )
            .values(
                status=STATUS_PENDING,
                next_attempt_at=next_attempt_at,
                window_deadline=end,
                lease_owner=None,
                lease_expires_at=None,
                updated_at=current,
            )
        )
        extended += int(getattr(result, "rowcount", 0) or 0)
    if calendar_errors:
        logger.warning(
            "结算单拉取窗口扩展因交易日历不可用保留 pending=%s（下一轮重试）",
            calendar_errors,
        )
    if extended:
        logger.info(
            "结算单拉取 STANDARD NO_NEW 窗口扩展至下一交易日补拉 count=%s",
            extended,
        )
    return preserved


async def close_stale_windows(*, now: datetime | None = None) -> dict[str, int]:
    """窗口关闭扫描：PENDING 过窗按 ``EMPTY``/``EXHAUSTED`` 收敛（幂等）。

    调用方应先 ``release_expired_leases``，让过期 CLAIMED 行进入本轮判定。
    STANDARD 的 ``NO_NEW_SETTLEMENT`` 在收敛前先扩展一次到下一交易日补拉窗口；
    日历不可用时该批作业保留 PENDING，不伪失败。
    """
    current = _now(now)
    async with database.session() as session:
        preserved = await _extend_standard_no_new_windows(session, current=current)
        empty_stmt = (
            update(SettlementFetchJob)
            .where(
                SettlementFetchJob.status == STATUS_PENDING,
                SettlementFetchJob.window_deadline <= current,
                SettlementFetchJob.last_error_code.in_(EMPTY_LIKE_ERRORS),
            )
            .values(
                status=STATUS_EMPTY,
                # 保留原错误码（EMPTY/NO_NEW_SETTLEMENT），便于区分“空内容”与
                # “柜台尚无新结算单”，不统一改写成 EMPTY。
                last_error_msg=func.coalesce(SettlementFetchJob.last_error_msg, "窗口结束仍无可用结算单"),
                lease_owner=None,
                lease_expires_at=None,
                updated_at=current,
            )
        )
        if preserved:
            empty_stmt = empty_stmt.where(SettlementFetchJob.id.notin_(preserved))
        empty_result = await session.execute(empty_stmt)
        exhausted_result = await session.execute(
            update(SettlementFetchJob)
            .where(
                SettlementFetchJob.status == STATUS_PENDING,
                SettlementFetchJob.window_deadline <= current,
                or_(
                    SettlementFetchJob.last_error_code.is_(None),
                    SettlementFetchJob.last_error_code.notin_(EMPTY_LIKE_ERRORS),
                ),
            )
            .values(
                status=STATUS_EXHAUSTED,
                last_error_code=func.coalesce(SettlementFetchJob.last_error_code, LEGACY_WINDOW_ELAPSED),
                lease_owner=None,
                lease_expires_at=None,
                updated_at=current,
            )
        )
    result = {
        "empty": int(getattr(empty_result, "rowcount", 0) or 0),
        "exhausted": int(getattr(exhausted_result, "rowcount", 0) or 0),
    }
    if result["empty"] or result["exhausted"]:
        logger.info(
            "结算单拉取窗口关闭扫描 empty=%s exhausted=%s",
            result["empty"],
            result["exhausted"],
        )
    return result


async def claim(
    *,
    lease_owner: str,
    limit: int | None = None,
    lease_seconds: int | None = None,
    now: datetime | None = None,
    respect_window: bool = True,
) -> list[FetchJob]:
    """抢占 PENDING 行（``FOR UPDATE SKIP LOCKED`` + lease）。

    窗口外不 claim（INV-S3-09）；终态不会因租约/重试被覆盖。
    """
    current = _now(now)
    if respect_window and not in_any_window(current):
        return []
    max_rows = limit if limit is not None else settings.settlement_fetch_max_concurrency
    if max_rows <= 0:
        raise ValueError("settlement_fetch max_concurrency 必须为正")
    lease = lease_seconds if lease_seconds is not None else settings.settlement_fetch_lease_seconds
    async with database.session() as session:
        picked = list(
            (
                await session.execute(
                    select(SettlementFetchJob.id)
                    .where(
                        SettlementFetchJob.status == STATUS_PENDING,
                        SettlementFetchJob.next_attempt_at <= current,
                        SettlementFetchJob.window_deadline > current,
                        # 普通错误次数耗尽后不再建立新会话；空类（EMPTY/
                        # NO_NEW_SETTLEMENT）不设次数上限，窗口内持续重试，
                        # 直到 window_deadline 由窗口关闭扫描收敛
                        # （空类转 EMPTY，其余转 EXHAUSTED，INV-S3-03）。
                        or_(
                            SettlementFetchJob.attempts < SettlementFetchJob.max_attempts,
                            SettlementFetchJob.last_error_code.in_(EMPTY_LIKE_ERRORS),
                        ),
                        or_(
                            SettlementFetchJob.lease_expires_at.is_(None),
                            SettlementFetchJob.lease_expires_at < current,
                        ),
                    )
                    # 登录补拉 priority=10 优先；同优先级按错峰的 next_attempt_at。
                    .order_by(
                        desc(SettlementFetchJob.priority),
                        SettlementFetchJob.next_attempt_at,
                        SettlementFetchJob.id,
                    )
                    .limit(max_rows)
                    .with_for_update(skip_locked=True)
                )
            )
            .scalars()
            .all()
        )
        if not picked:
            return []
        updated = (
            (
                await session.execute(
                    update(SettlementFetchJob)
                    .where(
                        SettlementFetchJob.id.in_(picked),
                        SettlementFetchJob.status == STATUS_PENDING,
                        SettlementFetchJob.next_attempt_at <= current,
                        SettlementFetchJob.window_deadline > current,
                    )
                    .values(
                        status=STATUS_CLAIMED,
                        attempts=SettlementFetchJob.attempts + 1,
                        lease_owner=lease_owner,
                        lease_expires_at=current + timedelta(seconds=lease),
                        updated_at=current,
                    )
                    .returning(SettlementFetchJob)
                )
            )
            .scalars()
            .all()
        )
    return [FetchJob.from_row(row) for row in updated]


async def release(
    job_id: int,
    *,
    lease_owner: str,
    now: datetime | None = None,
) -> bool:
    """无条件释放 CLAIMED 行（不增 attempts，不写错误码）。"""
    current = _now(now)
    async with database.session() as session:
        result = await session.execute(
            update(SettlementFetchJob)
            .where(
                SettlementFetchJob.id == job_id,
                SettlementFetchJob.status == STATUS_CLAIMED,
                SettlementFetchJob.lease_owner == lease_owner,
            )
            .values(
                status=STATUS_PENDING,
                lease_owner=None,
                lease_expires_at=None,
                updated_at=current,
            )
        )
    return bool(getattr(result, "rowcount", 0))


async def _finish(
    job_id: int,
    *,
    lease_owner: str,
    values: Mapping[str, Any],
    now: datetime,
) -> str | None:
    """带 lease/状态条件的终态写回；返回新状态（被抢占/终态则不覆盖）。"""
    async with database.session() as session:
        result = await session.execute(
            update(SettlementFetchJob)
            .where(
                SettlementFetchJob.id == job_id,
                SettlementFetchJob.status == STATUS_CLAIMED,
                SettlementFetchJob.lease_owner == lease_owner,
            )
            .values(**dict(values), lease_owner=None, lease_expires_at=None, updated_at=now)
            .returning(SettlementFetchJob.status)
        )
    row = result.scalar_one_or_none()
    return str(row) if row is not None else None


async def mark_success(
    job_id: int,
    *,
    lease_owner: str,
    settlement_id: int | None = None,
    raw_bytes: int | None = None,
    raw_sha256: str | None = None,
    already_present: bool = False,
    now: datetime | None = None,
) -> str | None:
    """导入成功（或已有正式单）→ SUCCESS；不写错误码，只留 already_present 标记。"""
    current = _now(now)
    return await _finish(
        job_id,
        lease_owner=lease_owner,
        values={
            "status": STATUS_SUCCESS,
            "settlement_id": settlement_id,
            "raw_bytes": raw_bytes,
            "raw_sha256": raw_sha256,
            "last_error_code": None,
            "last_error_msg": ALREADY_PRESENT_MSG if already_present else None,
        },
        now=current,
    )


async def mark_empty(
    job_id: int,
    *,
    lease_owner: str,
    message: str | None = None,
    now: datetime | None = None,
) -> str | None:
    """空内容终态：EMPTY（不是失败），窗口耗尽/过窗才落。"""
    current = _now(now)
    return await _finish(
        job_id,
        lease_owner=lease_owner,
        values={
            "status": STATUS_EMPTY,
            "last_error_code": ERROR_EMPTY,
            "last_error_msg": _truncate(message or "柜台结算单内容为空"),
        },
        now=current,
    )


async def mark_cancelled(
    job_id: int,
    *,
    lease_owner: str,
    error_code: str,
    error_msg: str | None = None,
    now: datetime | None = None,
) -> str | None:
    """不可恢复的账号/凭证/归属日失败 → CANCELLED（不重试）。"""
    code = str(error_code).upper()
    if code not in CANCEL_ERRORS:
        raise ValueError(f"{code} 不是 CANCELLED 类失败码")
    current = _now(now)
    return await _finish(
        job_id,
        lease_owner=lease_owner,
        values={
            "status": STATUS_CANCELLED,
            "last_error_code": code,
            "last_error_msg": _truncate(error_msg),
        },
        now=current,
    )


async def fail(
    job_id: int,
    *,
    lease_owner: str,
    error_code: str,
    error_msg: str | None = None,
    now: datetime | None = None,
    delay_seconds: int | None = None,
) -> str | None:
    """可重试失败 → PENDING（退避）或 EXHAUSTED/EMPTY/CANCELLED 终态。

    ``delay_seconds`` 覆盖默认退避（D 通道交易时段被禁止时推迟到下一窗口）。
    """
    current = _now(now)
    async with database.session() as session:
        row = await session.get(SettlementFetchJob, job_id)
        if row is None or row.status != STATUS_CLAIMED or row.lease_owner != lease_owner:
            return None
        status, backoff = _decide_failure(row, error_code, current=current)
        previous_code = str(row.last_error_code or "").upper()
        values: dict[str, Any] = {
            "status": status,
            "last_error_code": str(error_code).upper(),
            "last_error_msg": _truncate(error_msg),
            # PENDING 不再持有租约；否则同一 worker 的失败会把自己的下次
            # claim 阻塞到 lease 过期（attempts 已计，不需要保护）。
            "lease_owner": None,
            "lease_expires_at": None,
        }
        if (
            status == STATUS_PENDING
            and previous_code in EMPTY_LIKE_ERRORS
            and str(error_code).upper() not in EMPTY_LIKE_ERRORS
        ):
            # 空类 → 普通错误：本轮已尝试，重置为 1，避免历史空类重试推高的
            # attempts 让 claim 的 attempts < max_attempts 条件挡住后续重试。
            values["attempts"] = 1
        if status == STATUS_PENDING:
            wait = int(delay_seconds) if delay_seconds is not None else backoff
            values["next_attempt_at"] = current + timedelta(seconds=max(0, wait))
        result = await session.execute(
            update(SettlementFetchJob)
            .where(
                SettlementFetchJob.id == job_id,
                SettlementFetchJob.status == STATUS_CLAIMED,
                SettlementFetchJob.lease_owner == lease_owner,
            )
            .values(**values)
            .returning(SettlementFetchJob.status)
        )
        updated = result.scalar_one_or_none()
    return str(updated) if updated is not None else None


async def summarize(*, now: datetime | None = None) -> dict[str, Any]:
    """只读聚合（观测 API / CLI 消费；响应不含原文/凭证/PII/客户号）。

    ``success_rate`` 口径 = ``SUCCESS / (SUCCESS + EMPTY + EXHAUSTED -
    no_new_settlement)``，“无新结算单”的 EMPTY 不计入分母；``empty`` 仍是全部
    EMPTY，``no_new_settlement`` 只作细分。``oldest_pending_age`` 为最老 PENDING
    作业已等待 **秒数**（无 PENDING 为 None）；``max_attempt`` 为当前全部作业的
    最大 ``attempts``；``last_error_code`` 为最近一次失败的非空类错误码
    （EMPTY/NO_NEW_SETTLEMENT 不算错误；无则 None）。
    """
    current = _now(now)
    async with database.session() as session:
        status_rows = (
            await session.execute(select(SettlementFetchJob.status, func.count()).group_by(SettlementFetchJob.status))
        ).all()
        due_pending = int(
            (
                await session.execute(
                    select(func.count()).where(
                        SettlementFetchJob.status == STATUS_PENDING,
                        SettlementFetchJob.next_attempt_at <= current,
                        SettlementFetchJob.window_deadline > current,
                    )
                )
            ).scalar_one()
        )
        leased = int(
            (
                await session.execute(select(func.count()).where(SettlementFetchJob.status == STATUS_CLAIMED))
            ).scalar_one()
        )
        no_new_settlement = int(
            (
                await session.execute(
                    select(func.count()).where(
                        SettlementFetchJob.status == STATUS_EMPTY,
                        SettlementFetchJob.last_error_code == ERROR_NO_NEW_SETTLEMENT,
                    )
                )
            ).scalar_one()
        )
        recent_errors = (
            await session.execute(
                select(SettlementFetchJob.last_error_code, func.count())
                .where(
                    SettlementFetchJob.last_error_code.is_not(None),
                    SettlementFetchJob.last_error_code.notin_(EMPTY_LIKE_ERRORS),
                )
                .group_by(SettlementFetchJob.last_error_code)
                .order_by(func.count().desc())
                .limit(5)
            )
        ).all()
        oldest_pending = (
            await session.execute(
                select(func.min(SettlementFetchJob.created_at)).where(SettlementFetchJob.status == STATUS_PENDING)
            )
        ).scalar_one_or_none()
        max_attempt = int(
            (await session.execute(select(func.coalesce(func.max(SettlementFetchJob.attempts), 0)))).scalar_one()
        )
        last_error_code = (
            await session.execute(
                select(SettlementFetchJob.last_error_code)
                .where(
                    SettlementFetchJob.last_error_code.is_not(None),
                    SettlementFetchJob.last_error_code.notin_(EMPTY_LIKE_ERRORS),
                )
                .order_by(
                    SettlementFetchJob.updated_at.desc(),
                    SettlementFetchJob.id.desc(),
                )
                .limit(1)
            )
        ).scalar_one_or_none()
    counts = {status: 0 for status in SETTLEMENT_FETCH_STATUSES}
    for status, count in status_rows:
        counts[str(status)] = int(count)
    settled = counts[STATUS_SUCCESS] + counts[STATUS_EMPTY] + counts[STATUS_EXHAUSTED]
    # “无新结算单”是正常结果不是失败，不能拉低成功率。
    settled_denominator = settled - no_new_settlement
    success_rate = round(counts[STATUS_SUCCESS] / settled_denominator, 4) if settled_denominator > 0 else 0.0
    oldest_pending_age = (
        max(0, int((current - _local(oldest_pending)).total_seconds())) if oldest_pending is not None else None
    )
    return {
        "status_counts": counts,
        "total": sum(counts.values()),
        "success": counts[STATUS_SUCCESS],
        "empty": counts[STATUS_EMPTY],
        "no_new_settlement": no_new_settlement,
        "exhausted": counts[STATUS_EXHAUSTED],
        "cancelled": counts[STATUS_CANCELLED],
        "success_rate": success_rate,
        "due_pending": due_pending,
        "leased": leased,
        "oldest_pending_age": oldest_pending_age,
        "max_attempt": max_attempt,
        "last_error_code": str(last_error_code) if last_error_code else None,
        "recent_error_codes": [
            {"code": str(code), "count": int(count)} for code, count in recent_errors if code is not None
        ],
    }
