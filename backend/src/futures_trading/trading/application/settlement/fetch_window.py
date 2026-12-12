"""结算单拉取的交易日解析、窗口计算与入队时刻规划。

``plan_enqueue``/``recent_trading_days`` 是 profile 精确窗口的唯一计算入口；
所有窗口边界均为 CST aware、半开区间，日历不可用由调用方 fail-closed。
"""

from __future__ import annotations

import hashlib
from datetime import date, datetime, time, timedelta

from ....common.beijing_time import CST
from ....common.settings import settings
from ....common.trading_calendar import is_trading_day, next_trading_day
from ...infrastructure.ctp.ctp_session_profile import (
    CtpSessionProfile,
    ctp_session_profile_or_default,
)
from ...infrastructure.persistence.models import SETTLEMENT_FETCH_TRIGGERS
from .fetch_types import (
    TRIGGER_LOGIN,
    TRIGGER_SCHEDULE,
    EnqueuePlan,
    WindowSpec,
    _local,
    _now,
)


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
