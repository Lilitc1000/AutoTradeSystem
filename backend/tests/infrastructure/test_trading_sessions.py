"""交易时段门控单测（固定日期，避免随时间过期）。"""

from __future__ import annotations

from datetime import datetime, time, timedelta, timezone

import pytest

from futures_trading.trading.infrastructure.trading_sessions import (
    TRADABLE_NO_NIGHT,
    has_night,
    in_trading_window,
    is_tradable,
    static_sessions,
)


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


# ---------------------------------------------------------------- is_tradable（精确 session）
# 固定 2026-11-02（周一）避免随时间过期；is_tradable 不做交易日历判定，
# 只回答「该时刻是否落在 session 内」。


def test_commodity_day_session_boundaries() -> None:
    """商品日盘三小节 + 集合竞价起点；收盘/午休边界为半开区间。"""
    monday = (2026, 11, 2)
    assert is_tradable("rb", _at(*monday, 8, 54)) is False
    assert is_tradable("rb", _at(*monday, 8, 55)) is True  # 集合竞价 08:55
    assert is_tradable("rb", _at(*monday, 10, 14)) is True
    assert is_tradable("rb", _at(*monday, 10, 15)) is False  # 10:15 收盘 → 休盘
    assert is_tradable("rb", _at(*monday, 10, 16)) is False
    assert is_tradable("rb", _at(*monday, 10, 29)) is False
    assert is_tradable("rb", _at(*monday, 10, 30)) is True
    assert is_tradable("rb", _at(*monday, 11, 29)) is True
    assert is_tradable("rb", _at(*monday, 11, 30)) is False  # 午休
    assert is_tradable("rb", _at(*monday, 11, 31)) is False
    assert is_tradable("rb", _at(*monday, 13, 29)) is False
    assert is_tradable("rb", _at(*monday, 13, 30)) is True
    assert is_tradable("rb", _at(*monday, 14, 59)) is True
    assert is_tradable("rb", _at(*monday, 15, 0)) is False  # 日盘收盘
    assert is_tradable("rb", _at(*monday, 15, 1)) is False


def test_night_session_crosses_midnight() -> None:
    """夜盘三档收盘：23:00 / 01:00 / 02:30，跨午夜用 start > end 判定。"""
    monday = (2026, 11, 2)
    # rb：20:55-23:00
    assert is_tradable("rb", _at(*monday, 20, 54)) is False
    assert is_tradable("rb", _at(*monday, 20, 55)) is True  # 夜盘集合竞价
    assert is_tradable("rb", _at(*monday, 22, 59)) is True
    assert is_tradable("rb", _at(*monday, 23, 0)) is False
    assert is_tradable("rb", _at(*monday, 23, 1)) is False
    assert is_tradable("rb", _at(*monday, 23, 30)) is False
    # cu：20:55-次日 01:00
    assert is_tradable("cu", _at(2026, 11, 3, 0, 30)) is True
    assert is_tradable("cu", _at(2026, 11, 3, 0, 59)) is True
    assert is_tradable("cu", _at(2026, 11, 3, 1, 0)) is False
    assert is_tradable("cu", _at(2026, 11, 3, 1, 1)) is False
    assert is_tradable("cu", _at(2026, 11, 3, 1, 30)) is False
    # au：20:55-次日 02:30
    assert is_tradable("au", _at(2026, 11, 3, 1, 0)) is True
    assert is_tradable("au", _at(2026, 11, 3, 2, 29)) is True
    assert is_tradable("au", _at(2026, 11, 3, 2, 30)) is False
    assert is_tradable("au", _at(2026, 11, 3, 2, 31)) is False
    assert is_tradable("au", _at(2026, 11, 3, 3, 0)) is False


def test_cffex_index_and_treasury_sessions() -> None:
    """CFFEX 集合竞价 09:25；股指 15:00 收盘，国债 15:15 收盘（C-5 修正）。"""
    monday = (2026, 11, 2)
    assert is_tradable("IF", _at(*monday, 9, 24)) is False
    assert is_tradable("IF", _at(*monday, 9, 25)) is True
    assert is_tradable("IF", _at(*monday, 11, 29)) is True
    assert is_tradable("IF", _at(*monday, 11, 30)) is False
    assert is_tradable("IF", _at(*monday, 12, 59)) is False
    assert is_tradable("IF", _at(*monday, 13, 0)) is True
    assert is_tradable("IF", _at(*monday, 14, 59)) is True
    assert is_tradable("IF", _at(*monday, 15, 0)) is False

    for symbol in ("T", "TF", "TS", "TL"):
        assert is_tradable(symbol, _at(*monday, 9, 25)) is True
        assert is_tradable(symbol, _at(*monday, 14, 59)) is True
        assert is_tradable(symbol, _at(*monday, 15, 0)) is True  # 国债 15:00 仍可交易
        assert is_tradable(symbol, _at(*monday, 15, 14)) is True
        assert is_tradable(symbol, _at(*monday, 15, 15)) is False  # 国债 15:15
        assert is_tradable(symbol, _at(*monday, 15, 16)) is False
        assert is_tradable(symbol, _at(*monday, 21, 0)) is False  # 无夜盘


@pytest.mark.parametrize(
    "symbol",
    [
        "jd",
        "fb",
        "bb",
        "lh",
        "lg",  # 大商所
        "UR",
        "PK",
        "CJ",
        "AP",
        "SF",
        "SM",
        "WH",
        "PM",
        "RI",
        "LR",
        "JR",
        "RS",  # 郑商所
        "si",
        "lc",
        "ps",
        "pd",
        "pt",  # 广期所
        "wr",
        "ec",
    ],
)
def test_no_night_products_closed_at_night(symbol: str) -> None:
    """精确表无夜盘品种：日盘可交易，夜盘一律不可交易（独立于 NO_NIGHT）。"""
    monday = (2026, 11, 2)
    assert is_tradable(symbol, _at(*monday, 10, 0)) is True
    assert is_tradable(symbol, _at(*monday, 21, 30)) is False
    assert is_tradable(symbol, _at(*monday, 22, 0)) is False


@pytest.mark.parametrize("symbol", ["si", "lc", "ps", "pd", "pt"])
def test_gfex_products_have_day_sessions_only(symbol: str) -> None:
    """广期所 si/lc/ps/pd/pt 只有日盘三小节，无夜盘（2026-11 核对交易所公告）。

    广期所官网合约页交易时间：09:00-10:15、10:30-11:30、13:30-15:00；
    铂/钯上市通知（广期所发〔2025〕360/362 号）明确暂无夜盘交易时段。
    运行时表现为 TQ 夜盘无 tick、最后成交停在 14:59 → 快照 quality=closed，
    这是预期行为，不是缺行情。若交易所日后开夜盘，本用例会先红。
    """
    sessions = static_sessions(symbol)
    assert [session.start for session in sessions] == [
        time(8, 55),
        time(10, 30),
        time(13, 30),
    ]
    assert all(session.start.hour < 20 for session in sessions)  # 无 20:55 夜盘段

    monday = (2026, 11, 2)
    assert is_tradable(symbol, _at(*monday, 8, 55)) is True  # 集合竞价归入起点
    assert is_tradable(symbol, _at(*monday, 10, 15)) is False  # 小节休息
    assert is_tradable(symbol, _at(*monday, 14, 59)) is True  # TQ 最后一根 tick
    assert is_tradable(symbol, _at(*monday, 15, 0)) is False  # 日盘收盘
    assert is_tradable(symbol, _at(*monday, 20, 55)) is False  # 无夜盘集合竞价
    assert is_tradable(symbol, _at(*monday, 21, 0)) is False
    assert is_tradable(symbol, _at(*monday, 23, 0)) is False
    assert is_tradable(symbol, _at(2026, 11, 3, 0, 30)) is False  # 无跨零点延续


def test_cy_has_night_until_2300() -> None:
    """郑商所 CY 棉纱有夜盘 21:00-23:00（reviewer 严重级修复）。"""
    monday = (2026, 11, 2)
    assert has_night("CY") is True
    assert in_trading_window(["CY"], _at(*monday, 21, 30)) is True
    assert is_tradable("CY", _at(*monday, 10, 0)) is True
    assert is_tradable("CY", _at(*monday, 21, 30)) is True
    assert is_tradable("CY", _at(*monday, 22, 59)) is True
    assert is_tradable("CY", _at(*monday, 23, 0)) is False


def test_unknown_or_empty_symbol_fail_closed() -> None:
    """未知品种/空代码默认不可交易（fail-closed，交由上层 PENDING）。"""
    monday = (2026, 11, 2)
    assert is_tradable("xyz", _at(*monday, 10, 0)) is False
    assert is_tradable("xyz", _at(*monday, 21, 0)) is False
    assert is_tradable("", _at(*monday, 10, 0)) is False


def test_rr_has_night_until_2300() -> None:
    """大商所 rr 粳米有夜盘 21:00-23:00（复审第 2 轮修复）。"""
    monday = (2026, 11, 2)
    assert "rr" not in TRADABLE_NO_NIGHT
    assert has_night("rr") is True
    assert is_tradable("rr", _at(*monday, 10, 0)) is True
    assert is_tradable("rr", _at(*monday, 21, 30)) is True
    assert is_tradable("rr", _at(*monday, 22, 59)) is True
    assert is_tradable("rr", _at(*monday, 23, 0)) is False


@pytest.mark.parametrize("symbol", ["PL", "bz", "op"])
def test_pl_bz_op_have_night_2300(symbol: str) -> None:
    """PL 丙烯 / bz 纯苯 / op 胶版印刷纸：23:00 夜盘。"""
    monday = (2026, 11, 2)
    assert is_tradable(symbol, _at(*monday, 10, 0)) is True
    assert is_tradable(symbol, _at(*monday, 21, 30)) is True
    assert is_tradable(symbol, _at(*monday, 22, 59)) is True
    assert is_tradable(symbol, _at(*monday, 23, 0)) is False


def test_tz_aware_moment_raises() -> None:
    """带 tzinfo 的 moment 显式拒绝，禁止静默剥离时区。"""
    aware = datetime(2026, 11, 2, 10, 0, tzinfo=timezone(timedelta(hours=8)))
    with pytest.raises(ValueError, match="naive"):
        is_tradable("rb", aware)


def test_is_tradable_accepts_contract_codes() -> None:
    """接受合约代码（rb2701）与大小写（IF2612），按品种代码查表。"""
    monday = (2026, 11, 2)
    assert is_tradable("rb2701", _at(*monday, 22, 0)) is True
    assert is_tradable("rb2701", _at(*monday, 23, 0)) is False
    assert is_tradable("cu2701", _at(2026, 11, 3, 0, 30)) is True
    assert is_tradable("IF2612", _at(*monday, 9, 25)) is True
    assert is_tradable("IF2612", _at(*monday, 15, 0)) is False
    assert is_tradable("T2612", _at(*monday, 15, 14)) is True
    assert is_tradable("T2612", _at(*monday, 15, 15)) is False


def test_weekend_holiday_static_behavior() -> None:
    """静态表不判断周末/节假日（设计 §1A.5）。

    节假日没有 final bar → 不会产生信号；PENDING 的下一可交易小节由下一根
    final bar 数据驱动。此处只固化「纯时刻判定」的静态行为，避免误加日历。
    """
    saturday = (2026, 11, 7)
    assert is_tradable("rb", _at(*saturday, 10, 0)) is True
    assert is_tradable("rb", _at(*saturday, 22, 0)) is True
    assert is_tradable("rb", _at(*saturday, 23, 0)) is False
    # 周五夜盘延续到周六凌晨 02:30 之前的品种仍可交易
    assert is_tradable("au", _at(*saturday, 2, 0)) is True
    assert is_tradable("au", _at(*saturday, 2, 30)) is False
