"""W12-C1 结算路由：C20 import-auto 识别/错误码、C21 权益曲线鉴权/日期校验。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from futures_trading.processes.api_dashboard import app
from futures_trading.trading.application import equity_curve as equity_module
from futures_trading.trading.application import settlement as settlement_module
from futures_trading.trading.application import (
    strategy_catalog,
    strategy_instance_batch,
    strategy_instance_lifecycle,
    strategy_instance_query,
    strategy_instance_service,
    strategy_runtime_observation,
    strategy_state_payload,
    strategy_state_service,
    strategy_version_service,
)
from futures_trading.trading.application.settlement_sections import MAX_RAW_LINES
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.router import settlement_imports as imports_module
from futures_trading.trading.router import settlements as settlements_module
from futures_trading.trading.router import trading_shared

pytestmark = pytest.mark.asyncio

CTP_TEXT = """日期 Date：20261103
资金状况 Account Summary
客户权益 Client Equity：             1000000.00
可用资金 Fund Avail.：               900000.00
持仓明细 Position Detail
| 合约 | 买/卖 | 手数 | 开仓价 |
| Instrument | B/S | Lots | Open Price |
|rb2701|买|2|3044|
"""

CSV_TEXT = "合约,方向,持仓量,均价,日期\nrb2701,LONG,2,3044,2026-11-03\n"
CSV_WITH_EQUITY = "合约,方向,持仓量,权益,日期\nrb2701,多,2,1000000.00,2026-11-03\n"


def _admin() -> SimpleNamespace:
    return SimpleNamespace(id=9201, username="settle-admin", role="admin", live_enabled=True)


def _user(user_id: int) -> SimpleNamespace:
    return SimpleNamespace(id=user_id, username=f"settle-{user_id}", role="user", live_enabled=False)


def _wire(monkeypatch: pytest.MonkeyPatch, db: Database) -> None:
    monkeypatch.setattr(trading_shared, "database", db)
    monkeypatch.setattr(settlement_module, "database", db)
    monkeypatch.setattr(strategy_catalog, "database", db)
    monkeypatch.setattr(strategy_instance_batch, "database", db)
    monkeypatch.setattr(strategy_instance_query, "database", db)
    monkeypatch.setattr(strategy_instance_lifecycle, "database", db)
    monkeypatch.setattr(strategy_instance_service, "database", db)
    monkeypatch.setattr(strategy_runtime_observation, "database", db)
    monkeypatch.setattr(strategy_state_payload, "database", db)
    monkeypatch.setattr(strategy_state_service, "database", db)
    monkeypatch.setattr(strategy_version_service, "database", db)
    monkeypatch.setattr(equity_module, "database", db)


async def _seed_accounts(db: Database) -> None:
    async with db.session() as session:
        for user_id in (9201, 9202):
            session.add(
                models.WebUser(
                    id=user_id,
                    username=f"settle-owner-{user_id}",
                    password_hash="x",
                    role="admin" if user_id == 9201 else "user",
                )
            )
        await session.flush()
        for account_id, owner_id in ((92001, 9201), (92002, 9202)):
            session.add(
                models.TradeAccount(
                    id=account_id,
                    owner_id=owner_id,
                    name=f"settle-{account_id}",
                    broker_id="9999",
                    user_id=f"agent-{account_id}",
                    encrypted_password="x",
                    md_front="tcp://md",
                    trade_front=f"tcp://td-{account_id}",
                )
            )


class TestImportAuto:
    async def test_recognizes_ctp_and_persists_equity(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await _seed_accounts(db)
        _wire(monkeypatch, db)
        result = await imports_module.import_settlement_auto_api(
            imports_module.SettlementAutoIn(text=CTP_TEXT, account_id=92001),
            _admin(),
        )
        assert result["format"] == "ctp"
        assert result["imported"] == 1
        assert result["results"][0]["equity"] == "1000000.00"

    async def test_recognizes_csv(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await _seed_accounts(db)
        _wire(monkeypatch, db)
        result = await imports_module.import_settlement_auto_api(
            imports_module.SettlementAutoIn(text=CSV_TEXT, account_id=92001),
            _admin(),
        )
        assert result["format"] == "csv"
        assert result["imported"] == 1
        assert result["results"][0]["source"] == "broker"

    async def test_csv_equity_is_imported(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """F-31：CSV 权益列必须传入 import，而不是固定为缺失。"""
        await _seed_accounts(db)
        _wire(monkeypatch, db)
        auto = await imports_module.import_settlement_auto_api(
            imports_module.SettlementAutoIn(text=CSV_WITH_EQUITY, account_id=92001),
            _admin(),
        )
        assert auto["results"][0]["equity"] == "1000000.00"

        direct = await imports_module.import_settlement_csv(
            imports_module.SettlementCsvIn(text=CSV_WITH_EQUITY, account_id=92001),
            _admin(),
        )
        assert direct["results"][0]["equity"] == "1000000.00"

        async with db.session() as session:
            rows = (
                await session.execute(
                    select(models.Settlement).where(
                        models.Settlement.account_id == 92001
                    )
                )
            ).scalars().all()
        # 同 (account_id, date, source) 幂等覆盖：自动/直接导入都写同一行。
        assert [row.diff_summary["equity"] for row in rows] == ["1000000.00"]

    async def test_unrecognized_and_empty_payload(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await _seed_accounts(db)
        _wire(monkeypatch, db)
        with pytest.raises(HTTPException) as exc:
            await imports_module.import_settlement_auto_api(
                imports_module.SettlementAutoIn(text="随便一段不认识的文本", account_id=92001),
                _admin(),
            )
        assert exc.value.status_code == 422
        assert exc.value.detail["code"] == "SETTLEMENT_FORMAT_UNRECOGNIZED"

        with pytest.raises(HTTPException) as empty:
            await imports_module.import_settlement_auto_api(
                imports_module.SettlementAutoIn(text="   ", account_id=92001),
                _admin(),
            )
        assert empty.value.detail["code"] == "SETTLEMENT_EMPTY"

    async def test_non_admin_is_403_and_missing_account_404(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await _seed_accounts(db)
        _wire(monkeypatch, db)
        with pytest.raises(HTTPException) as forbidden:
            await imports_module.import_settlement_auto_api(
                imports_module.SettlementAutoIn(text=CTP_TEXT, account_id=92001),
                _user(9202),
            )
        assert forbidden.value.status_code == 403

        with pytest.raises(HTTPException) as missing:
            await imports_module.import_settlement_auto_api(
                imports_module.SettlementAutoIn(text=CTP_TEXT, account_id=999999),
                _admin(),
            )
        assert missing.value.status_code == 404
        assert missing.value.detail["code"] == "ACCOUNT_NOT_FOUND"

    async def test_too_large_is_422_and_writes_nothing(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """WS2-19：原文超限走 SETTLEMENT_TOO_LARGE，结算行/原文都不落库。"""
        await _seed_accounts(db)
        _wire(monkeypatch, db)
        with pytest.raises(HTTPException) as exc:
            await imports_module.import_settlement_auto_api(
                imports_module.SettlementAutoIn(
                    text="x\n" * (MAX_RAW_LINES + 1), account_id=92001
                ),
                _admin(),
            )
        assert exc.value.status_code == 422
        assert exc.value.detail["code"] == "SETTLEMENT_TOO_LARGE"
        async with db.session() as session:
            settlements = (
                await session.execute(
                    select(models.Settlement).where(
                        models.Settlement.account_id == 92001
                    )
                )
            ).scalars().all()
            documents = (
                await session.execute(select(models.SettlementDocument))
            ).scalars().all()
        assert settlements == []
        assert documents == []


class TestEquityCurve:
    async def test_owner_can_read_and_other_user_gets_404(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await _seed_accounts(db)
        _wire(monkeypatch, db)
        result = await settlements_module.settlement_equity_curve(_user(9202), account_id=92002)
        assert result["account_id"] == 92002
        assert result["points"] == []
        assert result["metrics_source"] == "settlements"

        with pytest.raises(HTTPException) as exc:
            await settlements_module.settlement_equity_curve(_user(9202), account_id=92001)
        assert exc.value.status_code == 404

    async def test_admin_can_read_any_account(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await _seed_accounts(db)
        _wire(monkeypatch, db)
        result = await settlements_module.settlement_equity_curve(_admin(), account_id=92002)
        assert result["account_id"] == 92002

    async def test_date_validation(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await _seed_accounts(db)
        _wire(monkeypatch, db)
        with pytest.raises(HTTPException) as invalid:
            await settlements_module.settlement_equity_curve(
                _admin(), account_id=92001, start="2026/11/01"
            )
        assert invalid.value.status_code == 422
        assert invalid.value.detail["code"] == "SETTLEMENT_DATE_INVALID"

        with pytest.raises(HTTPException) as reversed_range:
            await settlements_module.settlement_equity_curve(
                _admin(), account_id=92001, start="2026-11-10", end="2026-11-01"
            )
        assert reversed_range.value.status_code == 422
        assert reversed_range.value.detail["code"] == "SETTLEMENT_DATE_RANGE"


async def test_detail_route_does_not_shadow_equity_curve() -> None:
    """WS2-16：``/{settlement_id}`` 必须排在 equity-curve 之后，不被路径参数遮蔽。

    FastAPI 的普通路径段正则均为 ``[^/]+``，注册顺序是唯一保护；这里按
    Starlette 顺序匹配语义断言 ``equity-curve`` 命中权益曲线路由。
    """
    # FastAPI 0.165 的 include_router 延迟展开，app/router.routes 顶层只有
    # ``_IncludedRouter`` 包装；用 OpenAPI 的 paths 顺序断言真实注册顺序，
    # 再用子 router 的相对路径路由断言正则匹配语义（G-01-E1-B）。
    paths = list(app.openapi()["paths"])
    equity_index = paths.index("/api/trading/settlements/equity-curve")
    detail_index = paths.index("/api/trading/settlements/{settlement_id}")
    export_index = paths.index(
        "/api/trading/settlements/{settlement_id}/export.csv"
    )
    assert equity_index < detail_index < export_index

    target = "/settlements/equity-curve"
    matched = next(
        route
        for route in settlements_module.router.routes
        if getattr(route, "path_regex", None) is not None
        and route.path_regex.match(target)
    )
    assert matched.path == "/settlements/equity-curve"
