"""F80-D 账号级 CTP 服务窗口 profile 单测（固定日期，避免随时间过期）。

318（SimNow 7x24 前置）只在 16:00–次日 09:00 服务；331（仿真前置）走
通用交易时段。profile 是账号表的正式字段，未配置/非法值必须回落 STANDARD。
"""

from __future__ import annotations

from datetime import datetime

import pytest

from futures_trading.trading.infrastructure.ctp.ctp_session_profile import (
    DEFAULT_PROFILE,
    CtpSessionProfile,
    ctp_session_profile_or_default,
    in_ctp_service_window,
    in_market_session_window,
    next_ctp_service_open,
    next_trade_connection_open,
    parse_ctp_session_profile,
    trade_connection_allowed,
)

MONDAY = (2026, 11, 2)
SATURDAY = (2026, 11, 14)


def _at(year: int, month: int, day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute)


# ---------------------------------------------------------------- profile 解析


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, CtpSessionProfile.STANDARD),
        ("", CtpSessionProfile.STANDARD),
        ("   ", CtpSessionProfile.STANDARD),
        ("STANDARD", CtpSessionProfile.STANDARD),
        ("simnow_7x24", CtpSessionProfile.SIMNOW_7X24),
        (" SIMNOW_7X24 ", CtpSessionProfile.SIMNOW_7X24),
        ("DAY_ONLY", CtpSessionProfile.DAY_ONLY),
        (" day_only ", CtpSessionProfile.DAY_ONLY),
    ],
)
def test_parse_ctp_session_profile_normalizes_and_defaults(
    raw: object, expected: CtpSessionProfile
) -> None:
    assert parse_ctp_session_profile(raw) is expected


def test_parse_ctp_session_profile_rejects_unknown_value() -> None:
    with pytest.raises(ValueError, match="STANDARD / SIMNOW_7X24 / DAY_ONLY"):
        parse_ctp_session_profile("GUESSED")


def test_ctp_session_profile_or_default_falls_back_to_standard_for_unknown() -> None:
    """历史/脏数据不能让行情/交易进程启动失败，按默认 STANDARD 继续。"""
    assert ctp_session_profile_or_default("GUESSED") == DEFAULT_PROFILE
    assert ctp_session_profile_or_default(None) == DEFAULT_PROFILE
    assert (
        ctp_session_profile_or_default("SIMNOW_7X24")
        == CtpSessionProfile.SIMNOW_7X24
    )


# ---------------------------------------------------------------- SIMNOW_7X24 窗口


@pytest.mark.parametrize(
    ("moment", "expected"),
    [
        (_at(*MONDAY, 8, 59), True),
        (_at(*MONDAY, 9, 1), False),
        (_at(*MONDAY, 15, 59), False),
        (_at(*MONDAY, 16, 1), True),
    ],
)
def test_simnow_7x24_service_window_around_318_boundaries(
    moment: datetime, expected: bool
) -> None:
    """318 需求边界：08:59 在窗、09:01 出窗、15:59 出窗、16:01 入窗。"""
    assert in_ctp_service_window(CtpSessionProfile.SIMNOW_7X24, moment) is expected


def test_simnow_7x24_service_window_is_half_open() -> None:
    """09:00 整已停止服务；16:00 整开始服务（半开区间 [16:00, 次日 09:00)）。"""
    assert in_ctp_service_window(CtpSessionProfile.SIMNOW_7X24, _at(*MONDAY, 9, 0)) is False
    assert in_ctp_service_window(CtpSessionProfile.SIMNOW_7X24, _at(*MONDAY, 16, 0)) is True


def test_simnow_7x24_service_window_ignores_weekend() -> None:
    """7x24 前置服务窗口按自然日固定，不区分周末/节假日。"""
    assert in_ctp_service_window(CtpSessionProfile.SIMNOW_7X24, _at(*SATURDAY, 20, 0)) is True
    assert in_ctp_service_window(CtpSessionProfile.SIMNOW_7X24, _at(*SATURDAY, 10, 0)) is False


def test_next_ctp_service_open_outside_window_is_same_day_16() -> None:
    """窗口外（日盘）下次开启是当天 16:00。"""
    assert next_ctp_service_open(
        CtpSessionProfile.SIMNOW_7X24, _at(*MONDAY, 10, 30)
    ) == _at(*MONDAY, 16, 0)


def test_next_ctp_service_open_inside_window_is_next_day_16() -> None:
    """窗口内（夜盘）下次开启是次日 16:00。"""
    assert next_ctp_service_open(
        CtpSessionProfile.SIMNOW_7X24, _at(*MONDAY, 22, 0)
    ) == _at(2026, 11, 3, 16, 0)


# ---------------------------------------------------------------- DAY_ONLY 窗口


@pytest.mark.parametrize(
    ("moment", "expected"),
    [
        (_at(*MONDAY, 8, 54), False),
        (_at(*MONDAY, 8, 55), True),
        (_at(*MONDAY, 10, 0), True),
        (_at(*MONDAY, 15, 16), True),
        (_at(*MONDAY, 15, 17), False),
        (_at(*MONDAY, 20, 55), False),
        (_at(*MONDAY, 21, 30), False),
        (_at(*SATURDAY, 10, 0), False),
        (_at(2026, 11, 15, 10, 0), False),  # 周日
    ],
)
def test_day_only_service_window_is_weekday_day_session_only(
    moment: datetime, expected: bool
) -> None:
    """DAY_ONLY：工作日 08:55–15:16，无夜盘，周末不服务。"""
    assert in_ctp_service_window(CtpSessionProfile.DAY_ONLY, moment) is expected
    assert trade_connection_allowed(CtpSessionProfile.DAY_ONLY, moment) is expected


def test_day_only_market_window_matches_service_window() -> None:
    """行情与交易同口径：15:05 后延到 15:16，但不含夜盘。"""
    assert in_market_session_window(
        CtpSessionProfile.DAY_ONLY, ["rb2701"], _at(*MONDAY, 15, 10)
    ) is True
    assert in_market_session_window(
        CtpSessionProfile.DAY_ONLY, ["rb2701"], _at(*MONDAY, 21, 30)
    ) is False


def test_day_only_next_open_skips_weekend() -> None:
    """窗口内取下一工作日 08:55；周五收盘后顺延到下周一。"""
    assert next_ctp_service_open(
        CtpSessionProfile.DAY_ONLY, _at(*MONDAY, 10, 0)
    ) == _at(2026, 11, 3, 8, 55)
    assert next_ctp_service_open(
        CtpSessionProfile.DAY_ONLY, _at(2026, 11, 6, 15, 30)
    ) == _at(2026, 11, 9, 8, 55)
    assert next_trade_connection_open(
        CtpSessionProfile.DAY_ONLY, _at(*SATURDAY, 10, 0)
    ) == _at(2026, 11, 16, 8, 55)


# ---------------------------------------------------------------- 行情/交易口径


@pytest.mark.parametrize(
    ("moment", "expected"),
    [
        (_at(*MONDAY, 8, 59), True),  # 日盘集合竞价起 08:55
        (_at(*MONDAY, 9, 1), True),
        (_at(*MONDAY, 15, 59), False),  # 15:05 后已收盘
        (_at(*MONDAY, 16, 1), False),
        (_at(*MONDAY, 21, 30), True),  # rb 夜盘
    ],
)
def test_standard_market_profile_uses_generic_trading_window(
    moment: datetime, expected: bool
) -> None:
    """331 默认 STANDARD，行情沿用通用 in_trading_window。"""
    assert (
        in_market_session_window(CtpSessionProfile.STANDARD, ["rb2701"], moment)
        is expected
    )


@pytest.mark.parametrize(
    ("moment", "expected"),
    [
        (_at(*MONDAY, 8, 54), False),
        (_at(*MONDAY, 8, 55), True),  # 日盘宽窗口起点
        (_at(*MONDAY, 9, 0), True),
        (_at(*MONDAY, 15, 5), True),  # 日盘宽窗口收盘后回报
        (_at(*MONDAY, 15, 10), True),  # 交易窗口延到 15:16（国债收盘前）
        (_at(*MONDAY, 15, 15), True),  # 国债 15:15 收盘仍在窗内
        (_at(*MONDAY, 15, 16), True),  # 交易窗口日盘上限
        (_at(*MONDAY, 15, 17), False),  # 超过日盘上限
        (_at(*MONDAY, 16, 52), False),  # 收盘后~夜盘前
        (_at(*MONDAY, 20, 54), False),
        (_at(*MONDAY, 20, 55), True),  # 夜盘宽窗口起点
        (_at(*MONDAY, 22, 0), True),
        (_at(2026, 11, 3, 2, 35), True),  # 周二凌晨（周一贵金属夜盘延续）
        (_at(2026, 11, 3, 2, 36), False),
        (_at(*SATURDAY, 12, 0), False),
        (_at(*SATURDAY, 15, 10), False),  # 周末日盘尾盘不放行
        (_at(2026, 11, 15, 22, 0), False),  # 周日无夜盘
    ],
)
def test_standard_trade_profile_uses_generic_trading_window(
    moment: datetime, expected: bool
) -> None:
    """331 默认 STANDARD：交易连接走通用宽窗口，日盘延到 15:16。

    15:05 后仍放行到 15:16（覆盖国债 15:15 收盘与回报），15:17 起关闭；
    周六凌晨属周五夜盘延续（in_trading_window 既有语义，仍为 True），
    本组「周末 false」取周六日盘尾盘/周日夜盘起点。
    """
    assert trade_connection_allowed(CtpSessionProfile.STANDARD, moment) is expected


@pytest.mark.parametrize(
    ("moment", "expected"),
    [
        (_at(*MONDAY, 8, 59), True),
        (_at(*MONDAY, 9, 0), False),
        (_at(*MONDAY, 15, 30), False),
        (_at(*MONDAY, 16, 0), True),
    ],
)
def test_simnow_7x24_trade_profile_follows_service_window(
    moment: datetime, expected: bool
) -> None:
    """SIMNOW_7X24：窗口内建连，窗口外不启动/不重连交易 worker。"""
    assert (
        trade_connection_allowed(CtpSessionProfile.SIMNOW_7X24, moment) is expected
    )


# ---------------------------------------------------------------- 下一次交易连接窗口


@pytest.mark.parametrize(
    ("moment", "expected"),
    [
        # 2026-11-25 事故：18:30 结算窗口开始，但夜盘 20:55 才允许交易连接。
        (_at(*MONDAY, 18, 30), _at(*MONDAY, 20, 55)),
        # 日盘收盘后（15:20 已过 15:16 上限）同样等到夜盘。
        (_at(*MONDAY, 15, 20), _at(*MONDAY, 20, 55)),
        # 20:54 还差一分钟：下一次就是 20:55（不跳过窗口）。
        (_at(*MONDAY, 20, 54), _at(*MONDAY, 20, 55)),
        # 凌晨夜盘 02:36 结束，下一次是当日日盘 08:55。
        (_at(2026, 11, 3, 2, 36), _at(2026, 11, 3, 8, 55)),
        # 周六日盘不在窗口：顺延到下周一 08:55。
        (_at(*SATURDAY, 10, 0), _at(2026, 11, 16, 8, 55)),
        # 周日无夜盘：顺延到下周一 08:55。
        (_at(2026, 11, 15, 22, 0), _at(2026, 11, 16, 8, 55)),
    ],
)
def test_standard_next_trade_connection_open(
    moment: datetime, expected: datetime
) -> None:
    """STANDARD：日盘 08:55、夜盘 20:55、周末顺延到下一工作日。"""
    assert (
        next_trade_connection_open(CtpSessionProfile.STANDARD, moment) == expected
    )


@pytest.mark.parametrize(
    "moment",
    [
        _at(*MONDAY, 8, 55),
        _at(*MONDAY, 10, 30),
        _at(*MONDAY, 15, 16),
        _at(*MONDAY, 21, 30),
        _at(2026, 11, 3, 1, 0),
    ],
)
def test_next_trade_connection_open_inside_window_is_not_delayed(
    moment: datetime,
) -> None:
    """窗口内直接返回当前时刻，结算作业不应被无故推迟到下一窗口。"""
    assert (
        next_trade_connection_open(CtpSessionProfile.STANDARD, moment) == moment
    )


def test_next_trade_connection_open_simnow_follows_service_window() -> None:
    """SIMNOW_7X24 与 ``trade_connection_allowed`` 同口径（窗口内返回当前）。"""
    assert next_trade_connection_open(
        CtpSessionProfile.SIMNOW_7X24, _at(*MONDAY, 19, 0)
    ) == _at(*MONDAY, 19, 0)
    assert next_trade_connection_open(
        CtpSessionProfile.SIMNOW_7X24, _at(*MONDAY, 10, 30)
    ) == _at(*MONDAY, 16, 0)
