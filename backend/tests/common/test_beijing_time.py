"""北京时间 helper 测试：CST/UTC 自然日边界、夜盘、SQL 日期表达式。

不复制交易日规则：夜盘归属断言直接复用 conftest 的临时交易日历，
``trading_day_cst`` 只是 ``trading_calendar.trading_day_of`` 的时区归一入口。
SQL 测试走真实 PostgreSQL（db fixture），验证 timestamptz 边界。
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import DateTime, cast, literal, select

from futures_trading.common import beijing_time as bt
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import Settlement


def test_now_cst_returns_aware_china_time() -> None:
    moment = bt.now_cst()
    assert moment.tzinfo is bt.CST
    assert moment.utcoffset() == timedelta(hours=8)


def test_to_cst_naive_keeps_wall_clock_without_plus_eight() -> None:
    naive = datetime(2026, 12, 4, 21, 0)
    converted = bt.to_cst(naive)
    assert converted.tzinfo is bt.CST
    assert converted.replace(tzinfo=None) == naive
    assert converted.hour == 21
    assert converted.utcoffset() == timedelta(hours=8)


def test_to_cst_aware_utc_crosses_cst_natural_day() -> None:
    # UTC 2026-12-05 16:30 = CST 2026-12-06 00:30（跨 CST 自然日）
    converted = bt.to_cst(datetime(2026, 12, 5, 16, 30, tzinfo=UTC))
    assert converted == datetime(2026, 12, 6, 0, 30, tzinfo=bt.CST)
    assert converted.date() == date(2026, 12, 6)


def test_to_cst_night_session_utc_equivalent() -> None:
    # CST 2026-12-04 21:00（周五夜盘）= UTC 13:00
    converted = bt.to_cst(datetime(2026, 12, 4, 13, 0, tzinfo=UTC))
    assert converted == datetime(2026, 12, 4, 21, 0, tzinfo=bt.CST)


def test_to_cst_rejects_non_datetime() -> None:
    with pytest.raises(TypeError, match="datetime"):
        bt.to_cst("2026-12-06")  # type: ignore[arg-type]  # 测试故意传非法类型，验证运行时校验拒绝


def test_day_bounds_cst_is_half_open_utc_window() -> None:
    start, end = bt.day_bounds_cst(date(2026, 12, 6))
    assert start == datetime(2026, 12, 5, 16, 0, tzinfo=UTC)
    assert end == datetime(2026, 12, 6, 16, 0, tzinfo=UTC)


def test_day_bounds_cst_accepts_datetime_and_uses_cst_date() -> None:
    # UTC 2026-12-05 16:30 → CST 12-06，边界必须按 CST 12-06 而不是 UTC 12-05
    start, end = bt.day_bounds_cst(datetime(2026, 12, 5, 16, 30, tzinfo=UTC))
    assert start == datetime(2026, 12, 5, 16, 0, tzinfo=UTC)
    assert end == datetime(2026, 12, 6, 16, 0, tzinfo=UTC)


def test_trading_day_cst_friday_night_belongs_to_next_trading_day() -> None:
    # 2026-12-04 周五 21:00 夜盘 → 2026-12-07 周一；周六凌晨延续同理
    assert bt.trading_day_cst(datetime(2026, 12, 4, 21, 0)) == date(2026, 12, 7)
    assert bt.trading_day_cst(datetime(2026, 12, 5, 0, 30)) == date(2026, 12, 7)


def test_trading_day_cst_aware_utc_matches_cst_wall_clock() -> None:
    # UTC 2026-12-04 13:00 = CST 21:00 夜盘 → 下一交易日
    assert bt.trading_day_cst(datetime(2026, 12, 4, 13, 0, tzinfo=UTC)) == date(2026, 12, 7)


def test_sql_cst_date_compiles_to_cst_date_expression() -> None:
    compiled = str(bt.sql_cst_date(Settlement.date).compile(compile_kwargs={"literal_binds": True}))
    assert compiled.startswith("date(")
    assert "timezone('Asia/Shanghai'" in compiled


async def test_sql_cst_date_handles_utc_midnight_boundary_on_timestamptz(
    db: Database,
) -> None:
    # UTC 15:59:59 仍是 CST 当日；16:00:00 已跨到 CST 次日
    cases = [
        (datetime(2026, 12, 5, 15, 59, 59, tzinfo=UTC), date(2026, 12, 5)),
        (datetime(2026, 12, 5, 16, 0, 0, tzinfo=UTC), date(2026, 12, 6)),
    ]
    async with db.session() as session:
        for instant, expected in cases:
            column = cast(literal(instant), DateTime(timezone=True))
            value = (await session.execute(select(bt.sql_cst_date(column)))).scalar_one()
            assert value == expected
