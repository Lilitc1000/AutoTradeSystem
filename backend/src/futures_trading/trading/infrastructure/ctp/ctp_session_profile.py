"""CTP 账号级服务窗口 profile（F80-D）。

SimNow 7x24 前置只在 **16:00–次日 09:00** 提供服务。使用该前置的账号必须
按「CTP 服务窗口」门控：行情（md_gateway）与交易（trade_gateway）在窗口外
都不建连/不重连，否则会持续得到 CTP 4097，且窗口恢复后也可能不自愈。

profile 是 ``trade_accounts.ctp_session_profile`` 的正式账号配置（STANDARD /
SIMNOW_7X24 / DAY_ONLY），由账号 CRUD API 维护，md_gateway 与 trade_gateway
共用。未配置/空值/历史非法值一律回落 ``STANDARD``（现网行为），不得按账号名
或前置地址在运行时猜测。

三类调用方的窗口语义不同，刻意分成多个函数：

- 行情：``STANDARD`` 使用通用宽窗口 ``in_trading_window``（避免休市 4097），
  ``SIMNOW_7X24`` 用固定前置服务窗口，``DAY_ONLY`` 只允许工作日日盘；
- 交易：``STANDARD`` 使用通用交易宽窗口（日盘尾盘延到 15:16，不依赖账号
  symbols），``SIMNOW_7X24`` 用固定前置服务窗口，``DAY_ONLY`` 只允许工作日
  日盘（无夜盘）。
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from datetime import datetime, timedelta
from enum import StrEnum

from ..trading_sessions import in_trading_window

logger = logging.getLogger(__name__)

# SimNow 7x24 前置服务窗口：16:00 起，次日 09:00 止（半开区间）。
SIMNOW_7X24_OPEN_MINUTES = 16 * 60
SIMNOW_7X24_CLOSE_MINUTES = 9 * 60

# 交易连接宽窗口的探针品种：覆盖全部夜盘档位（rb 23:00 / cu 01:00 / au 02:30），
# 使 STANDARD 的窗口判定不依赖账号实际 symbols（账号 rows 不带 symbols）。
TRADE_WINDOW_PROBE_SYMBOLS: tuple[str, ...] = ("rb", "cu", "au")

# 交易专用日盘收盘截止（分钟数）：在 in_trading_window 的 15:05 之后继续放行到
# 15:16，覆盖 CFFEX 国债 15:15 收盘、收盘集合竞价与成交/结算回报。
# 只扩交易口径，不改行情公共函数 ``in_trading_window``（行情仍 08:55–15:05）。
TRADE_WINDOW_DAY_CLOSE_MINUTES = 15 * 60 + 16

# DAY_ONLY：仅工作日日盘提供服务，窗口与交易口径一致（08:55–15:16，含
# 15:16 整），无夜盘；周末/节假日不提供服务（节假日由柜台登录失败兜底，
# profile 只按周末判定，与 SIMNOW_7X24 的自然日语义不同）。
DAY_ONLY_OPEN_MINUTES = 8 * 60 + 55
DAY_ONLY_CLOSE_MINUTES = TRADE_WINDOW_DAY_CLOSE_MINUTES


class CtpSessionProfile(StrEnum):
    """账号级 CTP 服务窗口类型。"""

    STANDARD = "STANDARD"
    SIMNOW_7X24 = "SIMNOW_7X24"
    DAY_ONLY = "DAY_ONLY"


DEFAULT_PROFILE = CtpSessionProfile.STANDARD


def parse_ctp_session_profile(value: object) -> CtpSessionProfile:
    """严格解析账号 profile（API/service 校验口径）。

    ``None``/空白视为未配置 → STANDARD；其他非法值抛 ``ValueError``，由
    调用方映射成 422。大小写与首尾空白归一化，例如 ``" simnow_7x24 "``。
    """
    if value is None:
        return DEFAULT_PROFILE
    text = str(value).strip()
    if not text:
        return DEFAULT_PROFILE
    try:
        return CtpSessionProfile(text.upper())
    except ValueError as exc:
        raise ValueError(
            "CTP 服务窗口 profile 仅支持 STANDARD / SIMNOW_7X24 / DAY_ONLY"
        ) from exc


def ctp_session_profile_or_default(value: object) -> CtpSessionProfile:
    """宽松读取（DB 行/旧配置）：未知值回落 STANDARD 并记录告警。"""
    try:
        return parse_ctp_session_profile(value)
    except ValueError:
        logger.warning("未知 CTP 服务窗口 profile=%r，按默认 STANDARD 处理", value)
        return DEFAULT_PROFILE


def _in_day_only_window(moment: datetime) -> bool:
    """工作日日盘服务窗口 ``[08:55, 15:16]``（含 15:16 整分钟）。

    周末（周六/周日）一律 False；法定节假日不在这里判断，由柜台登录失败
    兜底——profile 只描述前置/柜台的常规服务时段，不承担交易日历职责。
    """
    if moment.weekday() >= 5:
        return False
    minutes = moment.hour * 60 + moment.minute
    return DAY_ONLY_OPEN_MINUTES <= minutes <= DAY_ONLY_CLOSE_MINUTES


def in_ctp_service_window(
    profile: CtpSessionProfile, now: datetime | None = None
) -> bool:
    """是否处于 CTP 前置服务窗口（naive 北京本地时间，禁止 +8/tz 转换）。

    - ``SIMNOW_7X24``：每天 ``[16:00, 次日 09:00)``，不区分周末/节假日；
    - ``DAY_ONLY``：工作日 ``[08:55, 15:16]``，无夜盘；
    - ``STANDARD``：无固定前置窗口，返回 True（由调用方决定行情/交易口径）。
    """
    if profile is CtpSessionProfile.DAY_ONLY:
        return _in_day_only_window(now or datetime.now())
    if profile is not CtpSessionProfile.SIMNOW_7X24:
        return True
    moment = now or datetime.now()
    minutes = moment.hour * 60 + moment.minute
    return minutes >= SIMNOW_7X24_OPEN_MINUTES or minutes < SIMNOW_7X24_CLOSE_MINUTES


def in_market_session_window(
    profile: CtpSessionProfile,
    symbols: Iterable[str],
    now: datetime | None = None,
) -> bool:
    """行情连接窗口（md_gateway 用）。

    ``SIMNOW_7X24`` / ``DAY_ONLY`` 用固定服务窗口；``STANDARD`` 沿用通用宽窗口
    ``in_trading_window``（既有行为，不误伤现有账号）。
    """
    if profile in (CtpSessionProfile.SIMNOW_7X24, CtpSessionProfile.DAY_ONLY):
        return in_ctp_service_window(profile, now)
    return in_trading_window(symbols, now)


def trade_connection_allowed(
    profile: CtpSessionProfile, now: datetime | None = None
) -> bool:
    """交易 worker 是否允许建连（trade_gateway 用）。

    ``STANDARD`` 使用通用交易宽窗口，用覆盖全部夜盘档位的探针品种，不依赖账号
    symbols：工作日 ``08:55–15:16``（15:05 后延到 15:16，覆盖国债 15:15 收盘与
    收盘后回报）、夜盘 ``20:55–次日 02:35``；``SIMNOW_7X24`` 在固定前置服务窗口
    ``[16:00, 次日 09:00)`` 外禁止启动/重连；``DAY_ONLY`` 仅工作日
    ``[08:55, 15:16]``，无夜盘。
    """
    if profile in (CtpSessionProfile.SIMNOW_7X24, CtpSessionProfile.DAY_ONLY):
        return in_ctp_service_window(profile, now)
    moment = now or datetime.now()
    if in_trading_window(TRADE_WINDOW_PROBE_SYMBOLS, moment):
        return True
    minutes = moment.hour * 60 + moment.minute
    return (
        moment.weekday() < 5
        and 15 * 60 + 5 < minutes <= TRADE_WINDOW_DAY_CLOSE_MINUTES
    )


def _next_day_only_open(moment: datetime) -> datetime:
    """DAY_ONLY 下一次工作日日盘开启时刻（当天 08:55 之后取下一工作日）。"""
    for offset in range(0, 15):
        day = moment.date() + timedelta(days=offset)
        if day.weekday() >= 5:
            continue
        candidate = datetime.combine(day, datetime.min.time()).replace(
            hour=DAY_ONLY_OPEN_MINUTES // 60,
            minute=DAY_ONLY_OPEN_MINUTES % 60,
        )
        if candidate > moment:
            return candidate
    # 14 天足以跨过任意周末；保留兜底避免异常输入死循环。
    return moment + timedelta(days=1)


def next_ctp_service_open(
    profile: CtpSessionProfile, now: datetime | None = None
) -> datetime:
    """下一次 CTP 服务窗口开启时刻（用于窗口外日志）。

    ``SIMNOW_7X24``：窗口内返回次日 16:00，窗口外返回当天 16:00；
    ``DAY_ONLY``：返回下一次工作日 08:55（窗口内取下一工作日）；
    ``STANDARD`` 无固定窗口，直接返回当前时刻。

    **不要**用它做结算拉取的调度延迟：``STANDARD`` 的“下一次可交易连接”
    要看 ``next_trade_connection_open``（日盘 08:55 / 夜盘 20:55 / 周末顺延）。
    """
    moment = now or datetime.now()
    if profile is CtpSessionProfile.DAY_ONLY:
        return _next_day_only_open(moment)
    if profile is not CtpSessionProfile.SIMNOW_7X24:
        return moment
    minutes = moment.hour * 60 + moment.minute
    opens_today = minutes >= SIMNOW_7X24_CLOSE_MINUTES and (
        minutes < SIMNOW_7X24_OPEN_MINUTES
    )
    anchor = moment if opens_today else moment + timedelta(days=1)
    return anchor.replace(hour=16, minute=0, second=0, microsecond=0)


# 逐分钟搜索上限：交易日判定不处理法定节假日，但周一到周五必有窗口，
# 14 天足以覆盖周末与任意连休，避免异常输入下死循环。
_NEXT_TRADE_CONNECTION_SEARCH_DAYS = 14


def next_trade_connection_open(
    profile: CtpSessionProfile, now: datetime | None = None
) -> datetime:
    """下一次交易连接窗口开启时刻（结算拉取等调度方使用）。

    与 ``trade_connection_allowed`` **同口径**：窗口内直接返回 ``now``（不误
    延迟），窗口外从下一分钟起逐分钟向前找最近的允许分钟——因此自然覆盖
    日盘 08:55、夜盘 20:55、周末顺延到下一个工作日。``next_ctp_service_open``
    的 ``SIMNOW_7X24`` 7x24 语义保持不变，本函数不替代它。
    """
    moment = now or datetime.now()
    if trade_connection_allowed(profile, moment):
        return moment
    cursor = moment.replace(second=0, microsecond=0) + timedelta(minutes=1)
    limit = cursor + timedelta(days=_NEXT_TRADE_CONNECTION_SEARCH_DAYS)
    while cursor <= limit:
        if trade_connection_allowed(profile, cursor):
            return cursor
        cursor += timedelta(minutes=1)
    return cursor
