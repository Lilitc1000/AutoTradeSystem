"""结算单拉取失败重试决策与人工复活（EXHAUSTED / NO_NEW_SETTLEMENT）。

失败 → (新状态, 退避秒) 的有限枚举分类保持在 ``_decide_failure``；人工复活
只允许两类终态，窗口重算沿用 profile 精确窗口与全局信封。
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime, timedelta

from sqlalchemy import and_, or_, update

from ....common.beijing_time import CST
from ....common.settings import settings
from ...infrastructure.ctp.ctp_session_profile import (
    CtpSessionProfile,
    ctp_session_profile_or_default,
)
from ...infrastructure.persistence.database import database
from ...infrastructure.persistence.models import SettlementFetchJob, TradeAccount
from .fetch_types import (
    CANCEL_ERRORS,
    EMPTY_LIKE_ERRORS,
    ERROR_NO_NEW_SETTLEMENT,
    NON_RETRY_ERRORS,
    RETRY_NOT_EXHAUSTED,
    RETRY_NOT_FOUND,
    RETRY_UNSUPPORTED_PROFILE,
    SINGLE_RETRY_ERRORS,
    STATUS_CANCELLED,
    STATUS_EMPTY,
    STATUS_EXHAUSTED,
    STATUS_PENDING,
    TRIGGER_MANUAL,
    FetchJob,
    RetryResult,
    _now,
)
from .fetch_window import _bounds, _next_day_only_window, plan_enqueue, primary_window


def _backoff_seconds(attempts: int) -> int:
    sequence: Sequence[int] = settings.settlement_fetch_retry_backoff_seconds
    if not sequence:
        return 60
    index = max(0, min(int(attempts) - 1, len(sequence) - 1))
    return int(sequence[index])


def _decide_failure(
    job: SettlementFetchJob | FetchJob,
    error_code: str,
    *,
    current: datetime,
) -> tuple[str, int]:
    """失败 → (新状态, 退避秒)。终态不复活；NO_NEW 过窗也先 PENDING 交给扫描。"""
    code = str(error_code).upper()
    attempts = int(job.attempts)
    max_attempts = int(job.max_attempts)
    deadline = job.window_deadline
    if deadline.tzinfo is None:
        deadline = deadline.replace(tzinfo=CST)
    over_window = current >= deadline
    previous_code = str(job.last_error_code or "").upper()
    transition_from_empty = previous_code in EMPTY_LIKE_ERRORS and code not in EMPTY_LIKE_ERRORS
    # 空类 → 普通错误：本轮视为第 1 次尝试，避免历史空类重试推高的 attempts
    # 让普通错误提前触顶；``fail`` 会把同一场景的 attempts 重置为 1。
    effective_attempts = 1 if transition_from_empty else attempts
    if code in CANCEL_ERRORS:
        return STATUS_CANCELLED, 0
    if code == ERROR_NO_NEW_SETTLEMENT:
        # 柜台尚无新结算单不是失败：即使窗口刚过也不能直接 EMPTY。否则 22:59
        # claim、23:00 后 fail 的 STANDARD 作业会绕过窗口关闭扫描的“扩展
        # 到下一交易日补拉”逻辑。这里先回 PENDING，由 close_stale_windows
        # 按 profile 决定扩展（STANDARD）还是收敛 EMPTY（DAY_ONLY 等）。
        # 过窗时 0 退避，下一轮扫描即可处理；claim 因 deadline 已过不会抢占。
        return STATUS_PENDING, 0 if over_window else _backoff_seconds(attempts)
    if code in EMPTY_LIKE_ERRORS:
        # 普通 EMPTY 在窗口内重试，过窗才由收敛扫描落 EMPTY（不因 attempts
        # 达到 max_attempts 提前终态）。
        if over_window:
            return STATUS_EMPTY, 0
        return STATUS_PENDING, _backoff_seconds(attempts)
    if code in NON_RETRY_ERRORS:
        # TOO_LARGE 等不可重试错误即使来自空类过渡也直接终态。
        return STATUS_EXHAUSTED, 0
    if code in SINGLE_RETRY_ERRORS:
        if effective_attempts >= 2:
            return STATUS_EXHAUSTED, 0
        return STATUS_PENDING, _backoff_seconds(effective_attempts)
    if over_window or effective_attempts >= max_attempts:
        return STATUS_EXHAUSTED, 0
    return STATUS_PENDING, _backoff_seconds(effective_attempts)


def _retry_window(
    account_id: int,
    trading_day: date,
    *,
    profile: CtpSessionProfile,
    now: datetime,
) -> tuple[datetime, datetime]:
    """人工复活用的 (next_attempt_at, window_deadline)。

    窗口本身不因人工复活而改变（claim 仍按窗口门控）：

    - ``DAY_ONLY``：使用该 profile 的下一个工作日 09:00–09:30，**不得**回落
      到默认 18:30 主窗口；
    - ``STANDARD``：若该作业的原始“当日主窗口 + 次日补拉窗口”都已关闭
      （例如次日白天人工介入），把 deadline 顺延到**下一个尚未结束的主窗口**
      （沿用既有 18:30–23:00 信封），而不是创建一个永远无法 claim 的死 job。
    """
    plan = plan_enqueue(
        account_id,
        trading_day,
        trigger=TRIGGER_MANUAL,
        now=now,
        profile=profile,
    )
    if plan is not None:
        return plan.next_attempt_at, plan.window_deadline
    if profile is CtpSessionProfile.DAY_ONLY:
        return _next_day_only_window(now)
    spec = primary_window()
    deadline = _bounds(now.date(), spec)[1]
    if deadline <= now:
        deadline = _bounds(now.date() + timedelta(days=1), spec)[1]
    return now, deadline


async def retry_exhausted(
    job_id: int,
    *,
    now: datetime | None = None,
) -> RetryResult:
    """人工复活 EXHAUSTED 或 NO_NEW_SETTLEMENT 的 EMPTY → PENDING（CLI 入口）。

    只允许两类终态复活：``EXHAUSTED``，以及 ``EMPTY`` 且
    ``last_error_code=NO_NEW_SETTLEMENT``（柜台尚未生成新结算单，人工可再试）。
    普通 EMPTY（``last_error_code=EMPTY``）、SUCCESS/CANCELLED 等终态不复活，
    防止误操作把“已成功/账号已删”的作业重新拉取。``SIMNOW_7X24`` 账号不支持
    结算拉取，返回 ``unsupported_profile`` 且不改行；inactive 账号**允许**复活
    （其结算在精确窗口内由 D 通道直连拉取）。复活会重置 ``attempts=0`` 并顺延
    窗口截止（``window_deadline``），否则 ``claim`` 的尝试次数/窗口条件会让作业
    永远无法执行。审计由调用方（CLI）写入，本函数不记录任何敏感信息。
    """
    current = _now(now)
    async with database.session() as session:
        row = await session.get(SettlementFetchJob, job_id)
        if row is None:
            return RetryResult(ok=False, reason=RETRY_NOT_FOUND, job_id=job_id)
        previous_status = str(row.status)
        revivable = previous_status == STATUS_EXHAUSTED or (
            previous_status == STATUS_EMPTY and str(row.last_error_code or "").upper() == ERROR_NO_NEW_SETTLEMENT
        )
        base = RetryResult(
            ok=False,
            job_id=int(row.id),
            account_id=int(row.account_id),
            trading_day=row.trading_day,
            previous_status=previous_status,
        )
        account = await session.get(TradeAccount, int(row.account_id))
        if account is None:
            # job 与账号为 FK CASCADE；走到这里说明数据已不一致，按作业不可
            # 复活处理（不拿默认 profile 复活无主作业）。
            return RetryResult(
                ok=False,
                reason=RETRY_NOT_FOUND,
                job_id=base.job_id,
                account_id=base.account_id,
                trading_day=base.trading_day,
                previous_status=previous_status,
            )
        profile = ctp_session_profile_or_default(account.ctp_session_profile)
        if profile is CtpSessionProfile.SIMNOW_7X24:
            return RetryResult(
                ok=False,
                reason=RETRY_UNSUPPORTED_PROFILE,
                job_id=base.job_id,
                account_id=base.account_id,
                trading_day=base.trading_day,
                previous_status=previous_status,
            )
        if not revivable:
            return RetryResult(
                ok=False,
                reason=RETRY_NOT_EXHAUSTED,
                job_id=base.job_id,
                account_id=base.account_id,
                trading_day=base.trading_day,
                previous_status=previous_status,
            )
        next_attempt_at, window_deadline = _retry_window(
            int(row.account_id),
            row.trading_day,
            profile=profile,
            now=current,
        )
        result = await session.execute(
            update(SettlementFetchJob)
            .where(
                SettlementFetchJob.id == job_id,
                or_(
                    SettlementFetchJob.status == STATUS_EXHAUSTED,
                    and_(
                        SettlementFetchJob.status == STATUS_EMPTY,
                        SettlementFetchJob.last_error_code == ERROR_NO_NEW_SETTLEMENT,
                    ),
                ),
            )
            .values(
                status=STATUS_PENDING,
                attempts=0,
                next_attempt_at=next_attempt_at,
                window_deadline=window_deadline,
                # 人工复活按账号当前 profile 重算窗口，归属列同步更新，
                # 避免后续入队把“已切换窗口”误判为同 profile 而不修正。
                ctp_session_profile=profile.value,
                trigger=TRIGGER_MANUAL,
                lease_owner=None,
                lease_expires_at=None,
                updated_at=current,
            )
        )
        if not bool(getattr(result, "rowcount", 0)):
            # 并发下已被其它进程改变状态（如窗口扫描）；按“不可复活”处理。
            return RetryResult(
                reason=RETRY_NOT_EXHAUSTED,
                ok=False,
                job_id=base.job_id,
                account_id=base.account_id,
                trading_day=base.trading_day,
                previous_status=previous_status,
            )
    return RetryResult(
        ok=True,
        job_id=base.job_id,
        account_id=base.account_id,
        trading_day=base.trading_day,
        previous_status=previous_status,
    )
