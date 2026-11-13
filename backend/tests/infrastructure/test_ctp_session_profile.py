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
    ],
)
def test_parse_ctp_session_profile_normalizes_and_defaults(
    raw: object, expected: CtpSessionProfile
) -> None:
    assert parse_ctp_session_profile(raw) is expected


def test_parse_ctp_session_profile_rejects_unknown_value() -> None:
    with pytest.raises(ValueError, match="STANDARD / SIMNOW_7X24"):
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


@pytest.mark.parametrize("moment", [_at(*MONDAY, 3, 0), _at(*MONDAY, 12, 0), _at(*MONDAY, 22, 0)])
def test_standard_trade_profile_keeps_always_connected(moment: datetime) -> None:
    """交易沿用既有常连行为：STANDARD 不受 CTP 服务窗口限制。"""
    assert trade_connection_allowed(CtpSessionProfile.STANDARD, moment) is True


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
