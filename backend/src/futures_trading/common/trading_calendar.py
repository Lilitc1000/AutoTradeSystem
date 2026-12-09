"""交易日历：期货交易日判定的唯一真相源（周末 + 法定节假日）。

数据源：TQSDK 公共节假日 JSON（`https://files.shinnytech.com/shinny_chinese_holiday.json`，
只列法定节假日，周末另行判断；可用环境变量 `TQ_CHINESE_HOLIDAY_URL` 覆盖）。
缓存：`backend/data/trading_calendar.json`（gitignore），记录 source/fetched_at/holidays；
缓存缺失、超过 30 天或未覆盖当前年份时自动刷新，网络失败回退可用缓存。

关键不变量（fail-closed）：
- 无可用缓存且刷新失败 → 抛 `TradingCalendarError`，**绝不**静默退化成“仅周末”判断；
- 日期早于/晚于数据源覆盖年份 → 明确报错，不猜测；
- 缓存以临时文件 + `os.replace` 原子写入，并发刷新不会写出半截 JSON。

调用方一律使用本地时间 `datetime.now()`（容器 TZ=Asia/Shanghai），禁止自行 tz 转换。
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import time
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from datetime import time as dtime
from pathlib import Path

logger = logging.getLogger(__name__)

HOLIDAY_URL_ENV = "TQ_CHINESE_HOLIDAY_URL"
DEFAULT_HOLIDAY_URL = "https://files.shinnytech.com/shinny_chinese_holiday.json"
# backend/src/futures_trading/common/trading_calendar.py → parents[3] = backend
CACHE_PATH = Path(__file__).resolve().parents[3] / "data" / "trading_calendar.json"
REFRESH_INTERVAL_DAYS = 30
# 刷新失败后的冷却窗口：避免数据源故障时每个 bar 都重试一次网络
REFRESH_RETRY_SECONDS = 3600.0
DEFAULT_CLOSE_TIME = dtime(16, 30)
FETCH_TIMEOUT_SECONDS = 20

Fetcher = Callable[[str], object]


class TradingCalendarError(RuntimeError):
    """交易日历不可用：无可用缓存、刷新失败、覆盖不足或日期越界。"""


@dataclass(frozen=True)
class _Calendar:
    """解析后的节假日日历（不可变，可安全跨线程共享）。"""

    holidays: frozenset[date]
    source: str
    fetched_at: datetime
    first_year: int
    last_year: int


# 进程内缓存：命中时避免每个 bar 都读取/解析 JSON
_memory_lock = threading.RLock()
_memory_calendar: _Calendar | None = None
_memory_path: Path | None = None
_memory_mtime: int | None = None
_refresh_cooldown_until = 0.0


def _mtime_ns(path: Path) -> int | None:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return None


def _parse_holidays(payload: object) -> frozenset[date]:
    """校验并解析节假日列表；格式错误直接报错，不做静默容忍。"""
    if not isinstance(payload, list) or not payload:
        raise TradingCalendarError("节假日数据为空或格式不是 JSON 数组")
    holidays: set[date] = set()
    for item in payload:
        if not isinstance(item, str):
            raise TradingCalendarError(f"节假日条目不是日期字符串：{item!r}")
        try:
            holidays.add(date.fromisoformat(item))
        except ValueError as exc:
            raise TradingCalendarError(f"节假日条目不是合法日期：{item!r}") from exc
    return frozenset(holidays)


def _calendar_from_payload(payload: object) -> _Calendar:
    """缓存 JSON → _Calendar；任何字段缺失/损坏都视为不可用。"""
    if not isinstance(payload, dict):
        raise TradingCalendarError("交易日历缓存不是 JSON 对象")
    source = payload.get("source")
    fetched_at = payload.get("fetched_at")
    if not isinstance(source, str) or not isinstance(fetched_at, str):
        raise TradingCalendarError("交易日历缓存缺少 source/fetched_at")
    holidays = _parse_holidays(payload.get("holidays"))
    return _Calendar(
        holidays=holidays,
        source=source,
        fetched_at=datetime.fromisoformat(fetched_at),
        first_year=min(d.year for d in holidays),
        last_year=max(d.year for d in holidays),
    )


def _read_cache(path: Path) -> _Calendar | None:
    """读取缓存；缺失/损坏返回 None（由调用方决定刷新或 fail-closed）。"""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return _calendar_from_payload(raw)
    except FileNotFoundError:
        return None
    except (OSError, ValueError, TypeError, TradingCalendarError) as exc:
        logger.warning("交易日历缓存不可用（%s）：%s", path, exc)
        return None


def _write_cache(path: Path, calendar: _Calendar) -> None:
    """原子写缓存：同目录临时文件 + os.replace，并发刷新不会读到半截文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "source": calendar.source,
        "fetched_at": calendar.fetched_at.isoformat(timespec="seconds"),
        "holidays": sorted(d.isoformat() for d in calendar.holidays),
    }
    fd, tmp_name = tempfile.mkstemp(
        dir=path.parent, prefix=".trading_calendar.", suffix=".tmp"
    )
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, separators=(",", ":"))
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        # 沙箱 worker 以容器 uid 运行、data 只读挂载；缓存必须可跨 uid 读取。
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def ensure_cache_readable() -> None:
    """沙箱启动前确保交易日历缓存可被沙箱 uid 读取（旧缓存是 0600）。"""
    try:
        if CACHE_PATH.exists():
            os.chmod(CACHE_PATH, 0o644)
    except OSError:
        # 权限不足时由调用方 fail-closed（沙箱内日历不可用），不在此吞掉业务错误。
        return


def _fetch_holidays(url: str) -> object:
    """默认 fetcher：拉取 TQSDK 公共节假日 JSON（测试通过 monkeypatch 替换）。"""
    request = urllib.request.Request(
        url, headers={"User-Agent": "AutoTradeSystem/trading-calendar"}
    )
    with urllib.request.urlopen(request, timeout=FETCH_TIMEOUT_SECONDS) as response:
        return json.loads(response.read().decode("utf-8"))


def _refresh(path: Path, url: str, fetcher: Fetcher, moment: datetime) -> _Calendar:
    """拉取并校验数据源；覆盖不足当前年份时明确报错且不写缓存。"""
    payload = fetcher(url)
    holidays = _parse_holidays(payload)
    calendar = _Calendar(
        holidays=holidays,
        source=url,
        fetched_at=moment,
        first_year=min(d.year for d in holidays),
        last_year=max(d.year for d in holidays),
    )
    if not (calendar.first_year <= moment.year <= calendar.last_year):
        raise TradingCalendarError(
            f"节假日数据只覆盖 {calendar.first_year}-{calendar.last_year} 年，"
            f"不覆盖当前年份 {moment.year}"
        )
    _write_cache(path, calendar)
    return calendar


def _covers_year(calendar: _Calendar, year: int) -> bool:
    return calendar.first_year <= year <= calendar.last_year


def _is_fresh(calendar: _Calendar, moment: datetime, url: str) -> bool:
    """缓存可用 = 未超过 30 天 + 覆盖当前年份 + 数据源 URL 未变。"""
    age = moment - calendar.fetched_at
    return (
        timedelta(0) <= age <= timedelta(days=REFRESH_INTERVAL_DAYS)
        and _covers_year(calendar, moment.year)
        and calendar.source == url
    )


def _load_calendar(
    *,
    cache_path: Path | None = None,
    fetcher: Fetcher | None = None,
    now: datetime | None = None,
) -> _Calendar:
    """获取可用日历；按需刷新，失败时回退可用缓存，否则 fail-closed。"""
    global _memory_calendar, _memory_path, _memory_mtime, _refresh_cooldown_until

    path = Path(cache_path) if cache_path is not None else CACHE_PATH
    moment = now or datetime.now()
    url = (os.getenv(HOLIDAY_URL_ENV, "").strip() or DEFAULT_HOLIDAY_URL)
    fetch = fetcher or _fetch_holidays

    with _memory_lock:
        cached = _memory_calendar if _memory_path == path else None
        if cached is not None and _is_fresh(cached, moment, url):
            return cached

        # 内存未命中/已过期：重读文件（可能被其他进程刷新过）
        mtime = _mtime_ns(path)
        if cached is None or mtime != _memory_mtime:
            cached = _read_cache(path)
            _memory_calendar = cached
            _memory_path = path
            _memory_mtime = mtime
        if cached is not None and _is_fresh(cached, moment, url):
            return cached

        # 需要刷新；失败冷却期内不再重试网络
        if time.monotonic() < _refresh_cooldown_until:
            if cached is not None and _covers_year(cached, moment.year):
                logger.warning(
                    "交易日历刷新冷却中，使用缓存（fetched_at=%s）",
                    cached.fetched_at.isoformat(timespec="seconds"),
                )
                return cached
            raise TradingCalendarError("交易日历刷新冷却中且无可用缓存")

        try:
            refreshed = _refresh(path, url, fetch, moment)
        except Exception as exc:  # noqa: BLE001 - 网络/解析失败统一回退或 fail-closed
            _refresh_cooldown_until = time.monotonic() + REFRESH_RETRY_SECONDS
            if cached is not None and _covers_year(cached, moment.year):
                logger.warning(
                    "交易日历刷新失败，回退缓存（fetched_at=%s）：%s",
                    cached.fetched_at.isoformat(timespec="seconds"),
                    exc,
                )
                return cached
            raise TradingCalendarError(
                f"交易日历不可用（缓存缺失/不覆盖当前年份，刷新失败）：{exc}"
            ) from exc

        _memory_calendar = refreshed
        _memory_path = path
        _memory_mtime = _mtime_ns(path)
        _refresh_cooldown_until = 0.0
        logger.info(
            "交易日历已刷新（覆盖 %d-%d，节假日 %d 个）",
            refreshed.first_year,
            refreshed.last_year,
            len(refreshed.holidays),
        )
        return refreshed


def reset_cache() -> None:
    """清空进程内缓存与刷新冷却（测试隔离用；长驻进程无需主动调用）。"""
    global _memory_calendar, _memory_path, _memory_mtime, _refresh_cooldown_until
    with _memory_lock:
        _memory_calendar = None
        _memory_path = None
        _memory_mtime = None
        _refresh_cooldown_until = 0.0


def _as_date(value: date | datetime) -> date:
    return value.date() if isinstance(value, datetime) else value


def _ensure_covered(calendar: _Calendar, day: date) -> None:
    """日期越界明确报错，不猜测（缓存覆盖年份按年份粒度）。"""
    if not _covers_year(calendar, day.year):
        raise TradingCalendarError(
            f"交易日历不覆盖 {day}（数据源覆盖 {calendar.first_year}-{calendar.last_year} 年）"
        )


def _is_open(calendar: _Calendar, day: date) -> bool:
    """交易日 = 工作日且非法定节假日；周六调休上班仍不是期货交易日。"""
    return day.weekday() < 5 and day not in calendar.holidays


def is_trading_day(
    day: date | datetime,
    *,
    cache_path: Path | None = None,
    fetcher: Fetcher | None = None,
    now: datetime | None = None,
) -> bool:
    """判断自然日是否为期货交易日（周末与法定节假日均休市）。"""
    d = _as_date(day)
    calendar = _load_calendar(cache_path=cache_path, fetcher=fetcher, now=now)
    _ensure_covered(calendar, d)
    return _is_open(calendar, d)


def trading_day_of(
    moment: datetime,
    *,
    cache_path: Path | None = None,
    fetcher: Fetcher | None = None,
    now: datetime | None = None,
) -> date:
    """自然时间 → 所属期货交易日（**全项目唯一口径**）。

    - 21:00（含）后开始的夜盘归下一交易日；凌晨延续的夜盘同理；
    - 归属用 ``is_trading_day`` / ``next_trading_day`` 判定，周五夜盘归
      下周一、节前夜盘归节后首个交易日，不硬编码星期/自然日 +1；
    - 日历不可用或日期越界抛 ``TradingCalendarError``，调用方必须
      fail-closed，不得退化成“仅周末”判断。

    ``moment`` 必须是项目本地时间（容器 TZ=Asia/Shanghai），本函数不做
    tz 转换——自行 +8 会重复偏移。
    """
    day = moment.date()
    if moment.hour >= 21 or not is_trading_day(
        day, cache_path=cache_path, fetcher=fetcher, now=now
    ):
        return next_trading_day(day, cache_path=cache_path, fetcher=fetcher, now=now)
    return day


def is_holiday_margin_day(
    day: date | datetime,
    *,
    cache_path: Path | None = None,
    fetcher: Fetcher | None = None,
    now: datetime | None = None,
) -> bool:
    """是否为“节前最后交易日”（次日休市 → 适用交易所节假日保证金规则）。

    判定完全走同一交易日历：当日是交易日且下一自然日不是交易日即为真
    （含周五、长假前最后交易日）。非交易日返回 False；日历不可用/越界
    抛 ``TradingCalendarError``，由调用方 fail-closed，不猜测。
    """
    d = _as_date(day)
    calendar = _load_calendar(cache_path=cache_path, fetcher=fetcher, now=now)
    _ensure_covered(calendar, d)
    if not _is_open(calendar, d):
        return False
    next_day = d + timedelta(days=1)
    _ensure_covered(calendar, next_day)
    return not _is_open(calendar, next_day)


def previous_trading_day(
    day: date | datetime,
    *,
    cache_path: Path | None = None,
    fetcher: Fetcher | None = None,
    now: datetime | None = None,
) -> date:
    """严格早于 day 的最近交易日（跨周末/长假自动回退）。"""
    calendar = _load_calendar(cache_path=cache_path, fetcher=fetcher, now=now)
    current = _as_date(day) - timedelta(days=1)
    while True:
        _ensure_covered(calendar, current)
        if _is_open(calendar, current):
            return current
        current -= timedelta(days=1)


def next_trading_day(
    day: date | datetime,
    *,
    cache_path: Path | None = None,
    fetcher: Fetcher | None = None,
    now: datetime | None = None,
) -> date:
    """严格晚于 day 的最近交易日（跨周末/长假自动推进）。"""
    calendar = _load_calendar(cache_path=cache_path, fetcher=fetcher, now=now)
    current = _as_date(day) + timedelta(days=1)
    while True:
        _ensure_covered(calendar, current)
        if _is_open(calendar, current):
            return current
        current += timedelta(days=1)


def latest_completed_trading_day(
    now: datetime | None = None,
    close_time: dtime = DEFAULT_CLOSE_TIME,
    *,
    cache_path: Path | None = None,
    fetcher: Fetcher | None = None,
) -> date:
    """最近一个已收盘的交易日（默认收盘 16:30）。

    - 交易日且已过 close_time → 当天；
    - 其余（凌晨/盘前/周末/节假日）→ 上一个交易日。
    """
    moment = now or datetime.now()
    today = moment.date()
    calendar = _load_calendar(cache_path=cache_path, fetcher=fetcher, now=moment)
    _ensure_covered(calendar, today)
    if moment.time() >= close_time and _is_open(calendar, today):
        return today
    current = today - timedelta(days=1)
    while True:
        _ensure_covered(calendar, current)
        if _is_open(calendar, current):
            return current
        current -= timedelta(days=1)
