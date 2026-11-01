"""交易时段门控单测（固定日期，避免随时间过期）。"""

from __future__ import annotations

from datetime import datetime

from futures_trading.trading.infrastructure.trading_sessions import has_night, in_trading_window


def _at(year: int, month: int, day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute)


def test_has_night_normalizes_case() -> None:
    assert has_night("rb") is True
    assert has_night("IF") is False
    assert has_night("if") is False
    assert has_night("wr") is False


def test_day_window() -> None:
    monday = (2026, 11, 2)
    assert in_trading_window(["rb"], _at(*monday, 9)) is True
    assert in_trading_window(["rb"], _at(*monday, 15, 10)) is False


def test_night_window_default_2300() -> None:
    monday = (2026, 11, 2)
    assert in_trading_window(["rb"], _at(*monday, 21, 30)) is True
    assert in_trading_window(["rb"], _at(*monday, 23, 30)) is False
    # 有色夜盘延到 01:00：23:30 仍在交易
    assert in_trading_window(["cu"], _at(*monday, 23, 30)) is True


def test_night_window_extended() -> None:
    assert in_trading_window(["cu"], _at(2026, 11, 3, 0, 30)) is True
    assert in_trading_window(["rb"], _at(2026, 11, 3, 0, 30)) is False
    assert in_trading_window(["au"], _at(2026, 11, 7, 2, 0)) is True


def test_accepts_contract_codes() -> None:
    """md_gateway 传的是合约代码（rb2701），门控需按品种识别夜盘档位。"""
    assert in_trading_window(["cu2701"], _at(2026, 11, 3, 0, 30)) is True
    assert in_trading_window(["rb2701"], _at(2026, 11, 2, 23, 30)) is False


def test_no_night_products() -> None:
    monday = (2026, 11, 2)
    assert in_trading_window(["IF"], _at(*monday, 10)) is True
    assert in_trading_window(["IF"], _at(*monday, 21, 30)) is False


def test_sunday_night_closed() -> None:
    assert in_trading_window(["rb"], _at(2026, 11, 1, 21, 30)) is False
