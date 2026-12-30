"""trade_gateway resync 合约主数据刷新钩子（CTP 源/失败不阻断）。"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest

from futures_trading.processes import trade_gateway_session_resync as tg_resync
from futures_trading.processes.trade_gateway import TradeGateway
from futures_trading.trading.application.execution.contract_master import get_contract_master
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database

pytestmark = pytest.mark.asyncio


async def test_refresh_contract_master_upserts_ctp_rows(db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tg_resync, "database", db)
    rows = [
        {
            "InstrumentID": "ag2705",
            "ExchangeID": "SHFE",
            "ProductID": "ag",
            "ProductClass": "1",
            "InstrumentName": "白银2705",
            "OpenDate": "20250101",
            "ExpireDate": "20261231",
            "InstLifePhase": "1",
            "IsTrading": "1",
            "PriceTick": "1",
            "VolumeMultiple": "15",
            "MaxLimitOrderVolume": "500",
        }
    ]
    session = SimpleNamespace(
        account_id=1,
        gateway=SimpleNamespace(instrument_snapshot=lambda: rows),
    )
    gateway = TradeGateway([], dry_run=True)
    try:
        await gateway._refresh_contract_master(cast(Any, session))
    finally:
        gateway._quote_redis.close()
    row = await get_contract_master(db, "ag", "ag2705")
    assert row is not None
    assert row.source == "CTP"
    assert row.expire_date is not None and row.is_trading is True


async def test_refresh_contract_master_failure_keeps_old_data_and_does_not_raise(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tg_resync, "database", db)
    async with db.session() as session:
        session.add(
            models.ContractMaster(
                exchange="SHFE",
                contract="ag2706",
                symbol="ag",
                name="旧主数据",
                expire_date=None,
                is_trading=True,
                source="TQ",
            )
        )

    def _boom() -> list[dict[str, Any]]:
        raise RuntimeError("柜台 ReqQryInstrument 超时")

    session = SimpleNamespace(
        account_id=1,
        gateway=SimpleNamespace(instrument_snapshot=_boom),
    )
    gateway = TradeGateway([], dry_run=True)
    try:
        await gateway._refresh_contract_master(cast(Any, session))
    finally:
        gateway._quote_redis.close()
    old = await get_contract_master(db, "ag", "ag2706")
    assert old is not None and old.source == "TQ" and old.name == "旧主数据"


async def test_refresh_contract_master_skips_gateway_without_snapshot() -> None:
    session = SimpleNamespace(account_id=1, gateway=SimpleNamespace())
    gateway = TradeGateway([], dry_run=True)
    try:
        await gateway._refresh_contract_master(cast(Any, session))
    finally:
        gateway._quote_redis.close()
