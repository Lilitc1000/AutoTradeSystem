"""成本配置 API（Wave RC-B1，W-RC-C12）：权限/版本/错误体。

直接调用路由函数验证 HTTP 契约（测试环境无 httpx）；真实 PG 落库。断言
``detail.code`` 而不是仅状态码，确保错误码稳定、前端可分支处理。
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy import text

from futures_trading.trading.application.settlement import cost_profile as service
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.router import cost_profiles as api

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def api_db(db: Database, monkeypatch: pytest.MonkeyPatch) -> Database:
    monkeypatch.setattr(service, "database", db)
    async with db.session() as session:
        await session.execute(text("DELETE FROM instrument_cost_profiles"))
    return db


def _user(role: str = "admin", username: str = "cost-admin") -> Any:
    return SimpleNamespace(id=1, username=username, role=role)


def _payload(effective_from: date = date(2026, 1, 1), **overrides: Any) -> api.CostProfileCreate:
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
    return api.CostProfileCreate(**data)


@pytest.mark.usefixtures("api_db")
async def test_get_without_profile_is_404() -> None:
    with pytest.raises(HTTPException) as err:
        await api.get_profile(_user(), symbol="rb", as_of=date(2026, 1, 5))
    assert err.value.status_code == 404
    assert err.value.detail["code"] == service.COST_PROFILE_NOT_FOUND


@pytest.mark.usefixtures("api_db")
async def test_admin_create_then_read() -> None:
    created = await api.create("rb", _payload(), _user())
    assert created["symbol"] == "rb"
    assert created["version"] == 1
    assert created["source"] == "EXCHANGE_DEFAULT"
    assert created["margin_exchange_rate"] == "0.12"
    assert created["created_by"] == "cost-admin"

    got = await api.get_profile(_user(), symbol="rb", as_of=date(2026, 1, 1))
    assert got["profile"]["version"] == 1

    versions = await api.get_versions("rb", _user())
    assert len(versions["versions"]) == 1
    assert (await api.get_versions("cu", _user()))["versions"] == []


@pytest.mark.usefixtures("api_db")
async def test_non_admin_read_is_403() -> None:
    with pytest.raises(HTTPException) as err:
        await api.get_profile(_user("user"), symbol="rb", as_of=date(2026, 1, 1))
    assert err.value.status_code == 403
    assert err.value.detail["code"] == service.COST_PROFILE_FORBIDDEN

    with pytest.raises(HTTPException) as err:
        await api.get_versions("rb", _user("user"))
    assert err.value.status_code == 403
    assert err.value.detail["code"] == service.COST_PROFILE_FORBIDDEN


@pytest.mark.usefixtures("api_db")
async def test_non_admin_write_is_403() -> None:
    with pytest.raises(HTTPException) as err:
        await api.create("rb", _payload(), _user("user"))
    assert err.value.status_code == 403
    assert err.value.detail["code"] == service.COST_PROFILE_FORBIDDEN


@pytest.mark.usefixtures("api_db")
async def test_overlap_is_409() -> None:
    await api.create("rb", _payload(date(2026, 6, 1)), _user())
    with pytest.raises(HTTPException) as err:
        await api.create("rb", _payload(date(2026, 6, 1)), _user())
    assert err.value.status_code == 409
    assert err.value.detail["code"] == service.COST_PROFILE_OVERLAP

    with pytest.raises(HTTPException) as err:
        await api.create("rb", _payload(date(2026, 1, 1)), _user())
    assert err.value.status_code == 409


@pytest.mark.usefixtures("api_db")
async def test_missing_margin_is_422() -> None:
    payload = api.CostProfileCreate(effective_from=date(2026, 1, 1), exchange="SHFE", commission_mode="PER_LOT")
    with pytest.raises(HTTPException) as err:
        await api.create("rb", payload, _user())
    assert err.value.status_code == 422
    assert err.value.detail["code"] == service.COST_PROFILE_INCOMPLETE

    with pytest.raises(HTTPException) as err:
        await api.create("rb", _payload(source="LEGACY"), _user())
    assert err.value.status_code == 422
    assert err.value.detail["code"] == service.COST_PROFILE_INCOMPLETE


@pytest.mark.usefixtures("api_db")
async def test_blank_symbol_is_422() -> None:
    with pytest.raises(HTTPException) as err:
        await api.get_profile(_user(), symbol="", as_of=date(2026, 1, 1))
    assert err.value.status_code == 422
    assert err.value.detail["code"] == service.COST_PROFILE_INCOMPLETE
