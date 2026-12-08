"""成本配置服务（Wave RC-B1，W-RC-C07）：版本解析/fail-closed/重叠/坏行。

真实 PG（``db`` fixture）验证落库与按交易日解析；不 seed、不触网、不接回测。
坏行断言同时覆盖 domain 转换与 DB CHECK：非法配置既不能入库，也不能被静默读取。
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from futures_trading.trading.application.settlement import cost_profile as service
from futures_trading.trading.infrastructure.persistence.database import Database

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def cost_db(db: Database, monkeypatch: pytest.MonkeyPatch) -> Database:
    monkeypatch.setattr(service, "database", db)
    async with db.session() as session:
        await session.execute(text("DELETE FROM instrument_cost_profiles"))
    return db


def _payload(effective_from: date, **overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "effective_from": effective_from,
        "exchange": "SHFE",
        "commission_mode": "PER_LOT",
        "open_per_lot": Decimal("1.5"),
        "close_today_per_lot": Decimal("1.5"),
        "close_yesterday_per_lot": Decimal("1.5"),
        "broker_per_lot_fee": Decimal("0.01"),
        "margin_exchange_rate": Decimal("0.12"),
        "source": "EXCHANGE_DEFAULT",
    }
    data.update(overrides)
    return data


async def _count(db: Database) -> int:
    async with db.session() as session:
        return int(
            (
                await session.execute(text("SELECT count(*) FROM instrument_cost_profiles"))
            ).scalar_one()
        )


async def test_no_profile_resolves_fail_closed(cost_db: Database) -> None:
    # fixture 清空表：未 seed 品种（如 zz）与 seed 品种在无适用版本时都必须 fail-closed。
    for symbol in ("zz", "rb"):
        with pytest.raises(service.CostProfileError) as err:
            await service.resolve_profile(symbol, date(2026, 1, 5))
        assert err.value.status_code == 404
        assert err.value.code == service.COST_PROFILE_NOT_FOUND

    with pytest.raises(service.CostProfileError) as err:
        await service.build_cost_model(["rb", "zz"], date(2026, 1, 5))
    assert err.value.code == service.COST_PROFILE_NOT_FOUND
    assert await _count(cost_db) == 0


async def test_resolve_by_trade_date_boundaries(cost_db: Database) -> None:
    await service.create_version("rb", _payload(date(2026, 1, 1)), "admin")
    created_v2 = await service.create_version(
        "rb", _payload(date(2026, 6, 1), margin_exchange_rate=Decimal("0.15")), "admin"
    )
    assert created_v2["version"] == 2
    assert created_v2["created_by"] == "admin"

    with pytest.raises(service.CostProfileError) as err:
        await service.resolve_profile("rb", date(2025, 12, 31))
    assert err.value.code == service.COST_PROFILE_NOT_FOUND

    v1 = await service.resolve_profile("rb", date(2026, 1, 1))
    assert (v1.version, v1.margin_exchange_rate) == (1, Decimal("0.12"))
    assert (await service.resolve_profile("rb", date(2026, 5, 31))).version == 1

    v2 = await service.resolve_profile("rb", date(2026, 6, 1))
    assert (v2.version, v2.margin_exchange_rate) == (2, Decimal("0.15"))
    assert (await service.resolve_profile("rb", date(2026, 12, 31))).version == 2
    # 两个版本都保留，新增版本不覆盖旧行。
    assert await _count(cost_db) == 2


@pytest.mark.usefixtures("cost_db")
async def test_overlap_and_backdated_version_rejected() -> None:
    await service.create_version("rb", _payload(date(2026, 6, 1)), "admin")

    with pytest.raises(service.CostProfileError) as err:
        await service.create_version("rb", _payload(date(2026, 6, 1)), "admin")
    assert err.value.status_code == 409
    assert err.value.code == service.COST_PROFILE_OVERLAP

    with pytest.raises(service.CostProfileError) as err:
        await service.create_version("rb", _payload(date(2026, 1, 1)), "admin")
    assert err.value.code == service.COST_PROFILE_OVERLAP

    versions = await service.list_versions("rb")
    assert [item["version"] for item in versions] == [1]
    assert versions[0]["effective_from"] == "2026-06-01"


@pytest.mark.usefixtures("cost_db")
async def test_list_versions_newest_first() -> None:
    await service.create_version("rb", _payload(date(2026, 1, 1)), "admin")
    await service.create_version("rb", _payload(date(2026, 3, 1)), "ops")

    versions = await service.list_versions("rb")
    assert [item["effective_from"] for item in versions] == ["2026-03-01", "2026-01-01"]
    assert [item["version"] for item in versions] == [2, 1]
    assert {item["created_by"] for item in versions} == {"admin", "ops"}
    assert await service.list_versions("ag") == []


async def test_bad_rows_fail_closed_on_read() -> None:
    base = SimpleNamespace(
        symbol="rb",
        effective_from=date(2026, 1, 1),
        exchange="SHFE",
        commission_mode="PER_LOT",
        open_per_lot=Decimal("1.5"),
        open_rate=Decimal("0"),
        close_per_lot=Decimal("0"),
        close_rate=Decimal("0"),
        close_today_per_lot=Decimal("1.5"),
        close_today_rate=None,
        close_yesterday_per_lot=Decimal("1.5"),
        close_yesterday_rate=None,
        broker_per_lot_fee=Decimal("0.01"),
        broker_rate=None,
        min_commission_per_order=Decimal("0"),
        margin_exchange_rate=Decimal("0.12"),
        margin_broker_rate=None,
        margin_holiday_rate=None,
        margin_holiday_multiplier=Decimal("1"),
        slippage_mode="NONE",
        slippage_value=Decimal("0"),
        source="EXCHANGE_DEFAULT",
        version=1,
        note=None,
    )
    # 合法行可转换
    assert service.row_to_profile(base).version == 1  # type: ignore[arg-type]

    for broken in (
        SimpleNamespace(**{**vars(base), "margin_exchange_rate": Decimal("0")}),
        SimpleNamespace(**{**vars(base), "margin_exchange_rate": Decimal("1.5")}),
        SimpleNamespace(**{**vars(base), "source": "LEGACY"}),
        SimpleNamespace(**{**vars(base), "commission_mode": "LEGACY"}),
        SimpleNamespace(**{**vars(base), "slippage_mode": "NONE", "slippage_value": Decimal("1")}),
        SimpleNamespace(**{**vars(base), "open_per_lot": Decimal("-1")}),
    ):
        with pytest.raises(service.CostProfileError) as err:
            service.row_to_profile(broken)  # type: ignore[arg-type]
        assert err.value.status_code == 422
        assert err.value.code == service.COST_PROFILE_INCOMPLETE


async def test_invalid_payload_rejected(cost_db: Database) -> None:
    missing_margin = _payload(date(2026, 1, 1))
    missing_margin.pop("margin_exchange_rate")
    with pytest.raises(service.CostProfileError) as err:
        await service.create_version("rb", missing_margin, "admin")
    assert err.value.status_code == 422
    assert err.value.code == service.COST_PROFILE_INCOMPLETE

    for overrides in (
        {"source": "LEGACY"},
        {"margin_exchange_rate": Decimal("1.5")},
        {"margin_exchange_rate": Decimal("0")},
        {"broker_per_lot_fee": Decimal("-0.01")},
        {"slippage_mode": "NONE", "slippage_value": Decimal("1")},
        {"margin_broker_rate": Decimal("0.1"), "margin_exchange_rate": Decimal("0.12")},
    ):
        with pytest.raises(service.CostProfileError) as err:
            await service.create_version("rb", _payload(date(2026, 1, 1), **overrides), "admin")
        assert err.value.status_code == 422, overrides
    assert await _count(cost_db) == 0


async def test_db_check_rejects_bad_rows(cost_db: Database) -> None:
    """即使绕过服务层，DB CHECK 也不允许 LEGACY/越界保证金入库。"""
    with pytest.raises(IntegrityError):
        async with cost_db.session() as session:
            await session.execute(
                text(
                    "INSERT INTO instrument_cost_profiles "
                    "(symbol, effective_from, exchange, commission_mode, margin_exchange_rate, source) "
                    "VALUES ('rb', '2026-01-01', 'SHFE', 'PER_LOT', 0.12, 'LEGACY')"
                )
            )
    with pytest.raises(IntegrityError):
        async with cost_db.session() as session:
            await session.execute(
                text(
                    "INSERT INTO instrument_cost_profiles "
                    "(symbol, effective_from, exchange, commission_mode, margin_exchange_rate) "
                    "VALUES ('rb', '2026-01-01', 'SHFE', 'PER_LOT', 1.5)"
                )
            )
    assert await _count(cost_db) == 0


@pytest.mark.usefixtures("cost_db")
async def test_build_cost_model_uses_resolved_versions() -> None:
    await service.create_version("rb", _payload(date(2026, 1, 1)), "admin")
    await service.create_version(
        "ag",
        _payload(date(2026, 1, 1), exchange="SHFE", margin_exchange_rate=Decimal("0.10")),
        "admin",
    )
    model = await service.build_cost_model(["rb", "ag"], date(2026, 6, 1))
    assert {profile.symbol for profile in model.profiles} == {"rb", "ag"}

    with pytest.raises(service.CostProfileError) as err:
        await service.build_cost_model(["rb", "cu"], date(2026, 6, 1))
    assert err.value.code == service.COST_PROFILE_NOT_FOUND


@pytest.mark.usefixtures("cost_db")
async def test_create_requires_effective_from() -> None:
    payload = _payload(date(2026, 1, 1))
    payload.pop("effective_from")
    with pytest.raises(service.CostProfileError) as err:
        await service.create_version("rb", payload, "admin")
    assert err.value.code == service.COST_PROFILE_INCOMPLETE


async def test_build_backtest_cost_model_injects_holiday_predicate(
    cost_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-6：配置了节假日费率的 profile 必须可构造，且按注入的日历谓词生效。"""
    await service.create_version(
        "rb",
        _payload(
            date(2026, 1, 1),
            margin_holiday_rate=Decimal("0.20"),
        ),
        "admin",
    )
    monkeypatch.setattr(
        service,
        "is_holiday_margin_day",
        lambda day: day == date(2026, 9, 30),
    )
    assert await _count(cost_db) == 1
    model = await service.build_backtest_cost_model(["rb"], date(2026, 10, 8))
    normal = model.margin_required(
        Decimal("3500"), Decimal("1"), Decimal("10"), date(2026, 9, 29), symbol="rb"
    )
    holiday = model.margin_required(
        Decimal("3500"), Decimal("1"), Decimal("10"), date(2026, 9, 30), symbol="rb"
    )
    assert Decimal(normal) == Decimal("4200")
    assert Decimal(holiday) == Decimal("7000")
