"""结算单自动拉取作业队列（Wave S3-B；docs/agents/settlement-fetch-design.md §5）。

职责边界：
- 只维护 ``settlement_fetch_jobs`` 的入队 / 抢占 / 释放 / 收敛 / 汇总；
- **不**建立 CTP 会话、不发布 Redis 请求、不导入结算单（由
  ``processes/settlement_fetcher.py`` 编排双通道）；
- 幂等键 = ``UNIQUE(account_id, trading_day, source)``；终态
  ``SUCCESS/EMPTY/EXHAUSTED/CANCELLED`` 不被租约/重试覆盖；
- 时间一律 aware（DB timestamptz / ``datetime.now(CST)``），不做 +8 平移；
- 作业表只存调度元数据，不得含原文、客户号或凭证（INV-S3-01）。

状态机（设计 §5）：

``PENDING -> CLAIMED -> SUCCESS | EMPTY | EXHAUSTED | CANCELLED``；
``CLAIMED(lease 过期) -> PENDING``（attempts 已计，不重复计）；
可重试失败回 ``PENDING`` + ``last_error_code``，不设 ``FAILED`` 行状态；
``STANDARD`` 的 ``NO_NEW_SETTLEMENT`` 过主窗口后先扩展到下一交易日补拉窗口，
到补拉窗口结束仍无新单才转 ``EMPTY``；其余空类滞留过窗转 ``EMPTY``，非空类
转 ``EXHAUSTED(window_elapsed)``。
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import and_, case, desc, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ...common.settings import settings
from ...common.trading_calendar import (
    TradingCalendarError,
    is_trading_day,
    next_trading_day,
    previous_trading_day,
)
from ..infrastructure.ctp.ctp_session_profile import (
    CtpSessionProfile,
    ctp_session_profile_or_default,
)
from ..infrastructure.persistence.database import database
from ..infrastructure.persistence.models import (
    SETTLEMENT_FETCH_STATUSES,
    SETTLEMENT_FETCH_TRIGGERS,
    SettlementFetchJob,
    TradeAccount,
)

logger = logging.getLogger(__name__)

CST = ZoneInfo("Asia/Shanghai")

STATUS_PENDING = "PENDING"
STATUS_CLAIMED = "CLAIMED"
STATUS_SUCCESS = "SUCCESS"
STATUS_EMPTY = "EMPTY"
STATUS_EXHAUSTED = "EXHAUSTED"
STATUS_CANCELLED = "CANCELLED"
TERMINAL_STATUSES = (STATUS_SUCCESS, STATUS_EMPTY, STATUS_EXHAUSTED, STATUS_CANCELLED)

TRIGGER_SCHEDULE = "schedule"
TRIGGER_RESTART = "restart"
TRIGGER_LOGIN = "login"
TRIGGER_MANUAL = "manual"
PRIORITY_LOGIN = 10

# 有限失败枚举（设计 §7）。可重试失败回 PENDING；终态必须落 code。
ERROR_NETWORK = "NETWORK"
ERROR_AUTH = "AUTH"
ERROR_EMPTY = "EMPTY"
# 目标交易日柜台尚无新结算单（如当日无交易，柜台仍返回上一交易日结算单）。
# 与 EMPTY 同属“空类”：窗口内持续重试，只有过窗才收敛为 EMPTY，不算失败。
ERROR_NO_NEW_SETTLEMENT = "NO_NEW_SETTLEMENT"
ERROR_DATE_MISMATCH = "DATE_MISMATCH"
ERROR_TOO_LARGE = "TOO_LARGE"
ERROR_DECODE_FAILED = "DECODE_FAILED"
ERROR_PARSE_FAILED = "PARSE_FAILED"
ERROR_SESSION_CONFLICT = "SESSION_CONFLICT"
ERROR_GATEWAY_UNAVAILABLE = "GATEWAY_UNAVAILABLE"
ERROR_ACCOUNT_DELETED = "ACCOUNT_DELETED"
ERROR_ACCOUNT_CHANGED = "ACCOUNT_CHANGED"
ERROR_CREDENTIAL_INVALID = "CREDENTIAL_INVALID"
ERROR_DAY_UNKNOWN = "DAY_UNKNOWN"
# 账号 profile 不支持结算拉取（SIMNOW_7X24）。历史遗留 job 被 claim 后直接
# 取消，不发起任何会话；入队/人工 retry 阶段应更早跳过。
ERROR_UNSUPPORTED_PROFILE = "UNSUPPORTED_PROFILE"
# 当前不可直连（D 通道）：不在该 job 的精确结算窗口 / CTP 服务窗口内，或
# 运行态暂不满足。不建会话、回 PENDING 等到下一窗口。不是终态；终态仍由
# 窗口关闭扫描收敛。
ERROR_DEFERRED = "DEFERRED"
# 覆盖不可恢复的人工/账号类失败。
CANCEL_ERRORS = frozenset(
    {
        ERROR_ACCOUNT_DELETED,
        ERROR_ACCOUNT_CHANGED,
        ERROR_CREDENTIAL_INVALID,
        ERROR_DAY_UNKNOWN,
        ERROR_UNSUPPORTED_PROFILE,
    }
)
# 重试会造成重复放大或上游明确要求“最多 1 次”的失败。
SINGLE_RETRY_ERRORS = frozenset(
    {ERROR_DECODE_FAILED, ERROR_PARSE_FAILED}
)
NON_RETRY_ERRORS = frozenset({ERROR_TOO_LARGE})
RETRYABLE_ERRORS = frozenset(
    {
        ERROR_NETWORK,
        ERROR_AUTH,
        ERROR_DATE_MISMATCH,
        ERROR_SESSION_CONFLICT,
        ERROR_GATEWAY_UNAVAILABLE,
        ERROR_DEFERRED,
    }
)
# 空类错误：窗口内不算失败、不因 attempts 提前收敛，只有窗口关闭才落 EMPTY。
EMPTY_LIKE_ERRORS = frozenset({ERROR_EMPTY, ERROR_NO_NEW_SETTLEMENT})

LEGACY_WINDOW_ELAPSED = "WINDOW_ELAPSED"
ALREADY_PRESENT_MSG = "already_present"
_ERROR_MSG_LIMIT = 256

# 人工复活（运维 CLI ``--retry``）拒绝原因：EXHAUSTED，或“无新结算单”的 EMPTY
# 可复活；其余终态一律拒绝。
RETRY_NOT_FOUND = "not_found"
RETRY_NOT_EXHAUSTED = "not_exhausted"
RETRY_WINDOW_CLOSED = "window_closed"
RETRY_UNSUPPORTED_PROFILE = "unsupported_profile"
RETRY_REASON_MESSAGES = {
    RETRY_NOT_FOUND: "作业不存在",
    RETRY_NOT_EXHAUSTED: "仅 EXHAUSTED 或 NO_NEW_SETTLEMENT 的 EMPTY 可人工复活",
    RETRY_WINDOW_CLOSED: "拉取窗口已全部关闭，无法复活",
    RETRY_UNSUPPORTED_PROFILE: "账号 CTP 服务窗口 profile 不支持结算拉取（SIMNOW_7X24）",
}


def _now(now: datetime | None = None) -> datetime:
    return now if now is not None else datetime.now(CST)


def _local(moment: datetime) -> datetime:
    """统一到 CST aware（仅做时区换算，不做 +8 平移）。"""
    return moment.astimezone(CST) if moment.tzinfo is not None else moment.replace(tzinfo=CST)


def _truncate(text: str | None) -> str | None:
    if text is None:
        return None
    return text[:_ERROR_MSG_LIMIT]


# ---------------------------------------------------------------- 交易日 / 窗口


def normalize_trading_day(value: date | datetime | str) -> date:
    """把 job 的 DATE/ISO/CTP 格式统一成 CST 自然日（入口必须先规范再落库）。

    - ``datetime`` 先转 CST 再取日期（禁止按 UTC 日期截断）；
    - 字符串接受 ``YYYY-MM-DD`` / ``YYYYMMDD`` / ISO datetime；
    - 非法值抛 ``ValueError``，由调用方转 ``INVALID_REQUEST``/跳过。
    """
    if isinstance(value, datetime):
        return _local(value).date()
    if isinstance(value, date):
        return value
    text = str(value or "").strip()
    if not text:
        raise ValueError("trading_day 不能为空")
    for fmt in ("%Y-%m-%d", "%Y%m%d"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    try:
        return _local(datetime.fromisoformat(text)).date()
    except ValueError as exc:
        raise ValueError(f"trading_day 非法：{text!r}") from exc


def format_ctp_trading_day(value: date | datetime | str) -> str:
    """CTP ``TradingDay`` 固定 ``YYYYMMDD``（char[9] 不接受 ISO 原样）。"""
    return normalize_trading_day(value).strftime("%Y%m%d")


def parse_ctp_trading_day(value: object) -> date | None:
    """柜台 ``TradingDay`` → date；空/非法返回 None（由调用方 DAY_UNKNOWN）。"""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return normalize_trading_day(text)
    except ValueError:
        return None


@dataclass(frozen=True)
class WindowSpec:
    """``HH:MM-HH:MM`` 的本地时刻窗口（半开区间）。"""

    start: time
    end: time

    def contains(self, local: datetime) -> bool:
        moment = local.time().replace(tzinfo=None)
        return self.start <= moment < self.end


def parse_window_spec(value: str) -> WindowSpec:
    raw = str(value or "").strip()
    parts = raw.split("-")
    if len(parts) != 2:
        raise ValueError(f"窗口格式必须为 HH:MM-HH:MM：{raw!r}")
    try:
        start = time.fromisoformat(parts[0].strip())
        end = time.fromisoformat(parts[1].strip())
    except ValueError as exc:
        raise ValueError(f"窗口时间非法：{raw!r}") from exc
    if start >= end:
        raise ValueError(f"窗口开始必须早于结束：{raw!r}")
    return WindowSpec(start=start, end=end)


# 账号级精确窗口（job 的 next_attempt_at/window_deadline 以此为准）。
# 全局 settings 窗口只是外层信封：主 18:30–23:00 不变，补拉 08:00–09:30。
# - STANDARD：主窗口 20:55–23:00（夜盘集合竞价起）；次日补拉 08:55–09:20。
# - DAY_ONLY：无主窗口；次日工作日 09:00–09:30。
# - SIMNOW_7X24：不支持结算拉取，不建 job（前置只在 16:00–次日 09:00 服务）。
STANDARD_PRIMARY_WINDOW = WindowSpec(time(20, 55), time(23, 0))
STANDARD_BACKFILL_WINDOW = WindowSpec(time(8, 55), time(9, 20))
DAY_ONLY_BACKFILL_WINDOW = WindowSpec(time(9, 0), time(9, 30))


def primary_window() -> WindowSpec:
    return parse_window_spec(settings.settlement_fetch_window)


def backfill_window() -> WindowSpec:
    return parse_window_spec(settings.settlement_fetch_backfill_window)


def _bounds(day: date, spec: WindowSpec) -> tuple[datetime, datetime]:
    return (
        datetime.combine(day, spec.start, tzinfo=CST),
        datetime.combine(day, spec.end, tzinfo=CST),
    )


def active_window(local: datetime) -> str | None:
    """当前时刻落在哪个窗口（``primary`` / ``backfill`` / None）；窗口外不 claim。"""
    moment = _local(local)
    if primary_window().contains(moment):
        return "primary"
    if backfill_window().contains(moment):
        return "backfill"
    return None


def in_any_window(moment: datetime | None = None) -> bool:
    return active_window(_now(moment)) is not None


def _stable_offset(account_id: int, salt: str) -> int:
    digest = hashlib.sha256(f"{salt}:{account_id}".encode()).digest()
    return int.from_bytes(digest[:4], "big")


def _staggered_next_attempt(
    account_id: int,
    *,
    kind: str,
    start: datetime,
    end: datetime,
    current: datetime,
) -> datetime:
    """窗口内稳定错峰的下次尝试时刻（入队与补拉窗口扩展共用）。

    窗口前段按 ``hash(account_id)`` 分散，避免大量账号同时挤在窗口开始；
    结果不晚于 ``end``，且不早于 ``current``。
    """
    span_minutes = max(1, int((end - start).total_seconds() // 60))
    offset_limit = min(60, max(1, span_minutes - 10))
    offset = timedelta(
        minutes=_stable_offset(account_id, kind) % offset_limit,
        seconds=_stable_offset(account_id, f"{kind}-jitter") % 120,
    )
    target = start + offset
    latest = end - timedelta(seconds=1)
    if target > latest:
        target = latest if latest > current else current
    return current if current >= target else target


@dataclass(frozen=True)
class EnqueuePlan:
    next_attempt_at: datetime
    window_deadline: datetime


def _day_only_backfill_bounds(day: date) -> tuple[datetime, datetime]:
    """DAY_ONLY 的补拉窗口：下一交易日 09:00–09:30（跨周末/节假日）。

    与 STANDARD 补拉统一走交易日历；日历不可用抛 ``TradingCalendarError``，
    由调用方 fail-closed（不按 weekday 猜）。
    """
    return _bounds(next_trading_day(day), DAY_ONLY_BACKFILL_WINDOW)


def _next_day_only_window(now: datetime) -> tuple[datetime, datetime]:
    """人工 retry 用：``now`` 之后最近一个交易日的 09:00–09:30（含节假日）。

    当日是交易日且窗口未结束才用当日窗口，否则严格取下一交易日；日历不可用
    抛 ``TradingCalendarError``，由调用方 fail-closed（不猜工作日）。
    """
    local = _local(now)
    day = local.date()
    start, end = _bounds(day, DAY_ONLY_BACKFILL_WINDOW)
    if is_trading_day(day) and end > local:
        return (local if local >= start else start), end
    start, end = _bounds(next_trading_day(day), DAY_ONLY_BACKFILL_WINDOW)
    return start, end


def plan_enqueue(
    account_id: int,
    trading_day: date | datetime | str,
    *,
    trigger: str = TRIGGER_SCHEDULE,
    now: datetime | None = None,
    profile: CtpSessionProfile | str = CtpSessionProfile.STANDARD,
) -> EnqueuePlan | None:
    """按账号 profile 计算入队时刻与窗口截止；无可用窗口返回 None。

    - ``STANDARD``：主窗口 job 当日 20:55–23:00，**下一交易日**补拉
      08:55–09:20（跨周末/节假日，不按自然日 +1）；
    - ``DAY_ONLY``：无主窗口，只排 job 次日（周末顺延）09:00–09:30；
    - ``SIMNOW_7X24``：不支持结算拉取，返回 None（不建死 job）。

    全局 settings 窗口只是外层信封；本函数的 ``window_deadline`` 才是精确
    账号窗口（claim/窗口关闭扫描都以 job 字段为准）。
    """
    if trigger not in SETTLEMENT_FETCH_TRIGGERS:
        raise ValueError(f"未知 trigger：{trigger!r}")
    parsed_profile = ctp_session_profile_or_default(profile)
    if parsed_profile is CtpSessionProfile.SIMNOW_7X24:
        return None
    day = normalize_trading_day(trading_day)
    current = _local(_now(now))
    if parsed_profile is CtpSessionProfile.DAY_ONLY:
        start, end = _day_only_backfill_bounds(day)
        windows: list[tuple[str, datetime, datetime]] = [("backfill", start, end)]
    else:
        windows = [
            ("primary", *_bounds(day, STANDARD_PRIMARY_WINDOW)),
            (
                "backfill",
                # 下一交易日补拉：周五目标日落到周一，节前目标日落到节后，
                # 不得按自然日 +1 排到周末/节假日。
                *_bounds(next_trading_day(day), STANDARD_BACKFILL_WINDOW),
            ),
        ]
    for kind, start, end in windows:
        if current >= end:
            continue
        if trigger == TRIGGER_LOGIN:
            # 登录补拉只做“尽早可执行”的入队；窗口外由 claim 门控。
            next_at = current if current >= start else start
        else:
            # 账号窗口内错峰：STANDARD 主窗口压到前 60 分钟，补拉窗口压到
            # 前 15/20 分钟并留收尾，避免大量账号挤在窗口末尾。
            next_at = _staggered_next_attempt(
                account_id,
                kind=kind,
                start=start,
                end=end,
                current=current,
            )
        latest = end - timedelta(seconds=1)
        if next_at > latest:
            next_at = latest if latest > current else current
        return EnqueuePlan(next_attempt_at=next_at, window_deadline=end)
    return None


def recent_trading_days(*, now: datetime | None = None, count: int | None = None) -> list[date]:
    """最近 N 个交易日（含今天，若今天是交易日）；日历不可用抛原异常。

    调用方必须 fail-closed：``TradingCalendarError`` 不得退化成“仅周末”判断。
    """
    limit = count if count is not None else settings.settlement_fetch_backfill_days
    if limit <= 0:
        return []
    current = _local(_now(now))
    probe = current.date()
    days: list[date] = []
    while len(days) < limit:
        if is_trading_day(probe):
            days.append(probe)
        probe -= timedelta(days=1)
    return days


# ---------------------------------------------------------------- 入队


@dataclass(frozen=True)
class EnqueueResult:
    """一次批量入队的统计（终态行不复活、窗口已关闭/不支持跳过）。"""

    candidates: int
    written: int
    skipped_window: int
    skipped_unsupported: int = 0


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
    same_profile = (
        SettlementFetchJob.ctp_session_profile
        == stmt.excluded.ctp_session_profile
    )
    stmt = stmt.on_conflict_do_update(
        constraint="uq_settlement_fetch_jobs",
        set_={
            "ctp_session_profile": stmt.excluded.ctp_session_profile,
            "priority": case(
                (
                    same_profile,
                    func.greatest(
                        SettlementFetchJob.priority, stmt.excluded.priority
                    ),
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
        return {
            int(account_id): profile for account_id, profile in rows
        }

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
    effective_priority = (
        priority if priority is not None else (PRIORITY_LOGIN if trigger == TRIGGER_LOGIN else 0)
    )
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
            await session.execute(
                select(TradeAccount.id)
                .where(TradeAccount.owner_id == owner_id)
                .order_by(TradeAccount.id)
                .limit(limit)
            )
        ).scalars().all()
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


# ---------------------------------------------------------------- 作业视图 / 状态机


@dataclass(frozen=True)
class FetchJob:
    """claim 返回的作业视图（脱离 session 后可安全传递）。"""

    id: int
    account_id: int
    trading_day: date
    source: str
    status: str
    priority: int
    attempts: int
    max_attempts: int
    next_attempt_at: datetime
    window_deadline: datetime
    lease_owner: str | None
    lease_expires_at: datetime | None
    trigger: str
    last_error_code: str | None
    last_error_msg: str | None

    @classmethod
    def from_row(cls, row: SettlementFetchJob) -> FetchJob:
        return cls(
            id=int(row.id),
            account_id=int(row.account_id),
            trading_day=row.trading_day,
            source=row.source,
            status=row.status,
            priority=int(row.priority),
            attempts=int(row.attempts),
            max_attempts=int(row.max_attempts),
            next_attempt_at=row.next_attempt_at,
            window_deadline=row.window_deadline,
            lease_owner=row.lease_owner,
            lease_expires_at=row.lease_expires_at,
            trigger=row.trigger,
            last_error_code=row.last_error_code,
            last_error_msg=row.last_error_msg,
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
                SettlementFetchJob.ctp_session_profile
                == CtpSessionProfile.STANDARD.value,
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
                    "结算单拉取窗口扩展跳过：交易日历不可用"
                    "（fail-closed，下一轮重试）：%s",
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
                SettlementFetchJob.ctp_session_profile
                == CtpSessionProfile.STANDARD.value,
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
                last_error_msg=func.coalesce(
                    SettlementFetchJob.last_error_msg, "窗口结束仍无可用结算单"
                ),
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
                last_error_code=func.coalesce(
                    SettlementFetchJob.last_error_code, LEGACY_WINDOW_ELAPSED
                ),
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
    lease = (
        lease_seconds
        if lease_seconds is not None
        else settings.settlement_fetch_lease_seconds
    )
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
                            SettlementFetchJob.attempts
                            < SettlementFetchJob.max_attempts,
                            SettlementFetchJob.last_error_code.in_(
                                EMPTY_LIKE_ERRORS
                            ),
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
        ).scalars().all()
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
    transition_from_empty = (
        previous_code in EMPTY_LIKE_ERRORS and code not in EMPTY_LIKE_ERRORS
    )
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
        if (
            row is None
            or row.status != STATUS_CLAIMED
            or row.lease_owner != lease_owner
        ):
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
            await session.execute(
                select(SettlementFetchJob.status, func.count())
                .group_by(SettlementFetchJob.status)
            )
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
                await session.execute(
                    select(func.count()).where(
                        SettlementFetchJob.status == STATUS_CLAIMED
                    )
                )
            ).scalar_one()
        )
        no_new_settlement = int(
            (
                await session.execute(
                    select(func.count()).where(
                        SettlementFetchJob.status == STATUS_EMPTY,
                        SettlementFetchJob.last_error_code
                        == ERROR_NO_NEW_SETTLEMENT,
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
                select(func.min(SettlementFetchJob.created_at)).where(
                    SettlementFetchJob.status == STATUS_PENDING
                )
            )
        ).scalar_one_or_none()
        max_attempt = int(
            (
                await session.execute(
                    select(func.coalesce(func.max(SettlementFetchJob.attempts), 0))
                )
            ).scalar_one()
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
    success_rate = (
        round(counts[STATUS_SUCCESS] / settled_denominator, 4)
        if settled_denominator > 0
        else 0.0
    )
    oldest_pending_age = (
        max(0, int((current - _local(oldest_pending)).total_seconds()))
        if oldest_pending is not None
        else None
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
            {"code": str(code), "count": int(count)}
            for code, count in recent_errors
            if code is not None
        ],
    }


@dataclass(frozen=True)
class RetryResult:
    """人工复活结果（CLI 退出码/审计由调用方映射）。"""

    ok: bool
    reason: str | None = None
    job_id: int | None = None
    account_id: int | None = None
    trading_day: date | None = None
    previous_status: str | None = None

    @property
    def message(self) -> str | None:
        return RETRY_REASON_MESSAGES.get(self.reason) if self.reason else None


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
            previous_status == STATUS_EMPTY
            and str(row.last_error_code or "").upper()
            == ERROR_NO_NEW_SETTLEMENT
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
                        SettlementFetchJob.last_error_code
                        == ERROR_NO_NEW_SETTLEMENT,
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


__all__ = [
    "ALREADY_PRESENT_MSG",
    "CANCEL_ERRORS",
    "CST",
    "EMPTY_LIKE_ERRORS",
    "EnqueuePlan",
    "EnqueueResult",
    "ERROR_ACCOUNT_CHANGED",
    "ERROR_ACCOUNT_DELETED",
    "ERROR_AUTH",
    "ERROR_CREDENTIAL_INVALID",
    "ERROR_DATE_MISMATCH",
    "ERROR_DAY_UNKNOWN",
    "ERROR_DECODE_FAILED",
    "ERROR_DEFERRED",
    "ERROR_EMPTY",
    "ERROR_GATEWAY_UNAVAILABLE",
    "ERROR_NETWORK",
    "ERROR_NO_NEW_SETTLEMENT",
    "ERROR_PARSE_FAILED",
    "ERROR_SESSION_CONFLICT",
    "ERROR_TOO_LARGE",
    "ERROR_UNSUPPORTED_PROFILE",
    "FetchJob",
    "LEGACY_WINDOW_ELAPSED",
    "NON_RETRY_ERRORS",
    "PRIORITY_LOGIN",
    "RETRYABLE_ERRORS",
    "RETRY_NOT_EXHAUSTED",
    "RETRY_NOT_FOUND",
    "RETRY_REASON_MESSAGES",
    "RETRY_UNSUPPORTED_PROFILE",
    "RETRY_WINDOW_CLOSED",
    "RetryResult",
    "SINGLE_RETRY_ERRORS",
    "STANDARD_BACKFILL_WINDOW",
    "STANDARD_PRIMARY_WINDOW",
    "DAY_ONLY_BACKFILL_WINDOW",
    "STATUS_CANCELLED",
    "STATUS_CLAIMED",
    "STATUS_EMPTY",
    "STATUS_EXHAUSTED",
    "STATUS_PENDING",
    "STATUS_SUCCESS",
    "TERMINAL_STATUSES",
    "TRIGGER_LOGIN",
    "TRIGGER_MANUAL",
    "TRIGGER_RESTART",
    "TRIGGER_SCHEDULE",
    "WindowSpec",
    "active_window",
    "claim",
    "close_stale_windows",
    "enqueue",
    "enqueue_login_backfill",
    "enqueue_many",
    "fail",
    "format_ctp_trading_day",
    "in_any_window",
    "mark_cancelled",
    "mark_empty",
    "mark_success",
    "normalize_trading_day",
    "parse_ctp_trading_day",
    "parse_window_spec",
    "plan_enqueue",
    "primary_window",
    "backfill_window",
    "recent_trading_days",
    "release",
    "release_expired_leases",
    "retry_exhausted",
    "summarize",
]
