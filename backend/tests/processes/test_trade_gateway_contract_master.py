"""trade_gateway 后台合约主数据刷新入口（调度/取消/失败不阻断；真实 PG 写入）。"""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace
from typing import Any, cast

import pytest

from futures_trading.processes import trade_gateway_contract_master_refresh as tg_contract_refresh
from futures_trading.processes.trade_gateway import TradeGateway
from futures_trading.trading.application.execution.contract_master import get_contract_master
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database

pytestmark = pytest.mark.asyncio


async def _run_scheduled(gateway: TradeGateway, session: Any) -> None:
    task = gateway._schedule_contract_refresh(cast(Any, session))
    assert task is not None
    await task


async def test_refresh_contract_master_upserts_ctp_rows(db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tg_contract_refresh, "database", db)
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
        await _run_scheduled(gateway, session)
    finally:
        gateway._quote_redis.close()
    row = await get_contract_master(db, "ag", "ag2705")
    assert row is not None
    assert row.source == "CTP"
    assert row.expire_date is not None and row.is_trading is True


async def test_refresh_contract_master_failure_keeps_old_data_and_does_not_raise(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tg_contract_refresh, "database", db)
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
        await _run_scheduled(gateway, session)
    finally:
        gateway._quote_redis.close()
    old = await get_contract_master(db, "ag", "ag2706")
    assert old is not None and old.source == "TQ" and old.name == "旧主数据"


async def test_refresh_contract_master_skips_gateway_without_snapshot() -> None:
    session = SimpleNamespace(account_id=1, gateway=SimpleNamespace())
    gateway = TradeGateway([], dry_run=True)
    try:
        assert gateway._schedule_contract_refresh(cast(Any, session)) is None
    finally:
        gateway._quote_redis.close()


async def test_scheduled_contract_refresh_dedups_and_cancels_on_stop() -> None:
    """同会话并发调度复用同一任务；网关关闭取消后台刷新任务并清理引用。"""
    gateway = TradeGateway([], dry_run=True)
    started = threading.Event()
    release = threading.Event()
    calls = 0

    def _blocking() -> list[dict[str, Any]]:
        nonlocal calls
        calls += 1
        started.set()
        release.wait(timeout=5)
        return []

    session = SimpleNamespace(account_id=7, gateway=SimpleNamespace(instrument_snapshot=_blocking))
    try:
        first = gateway._schedule_contract_refresh(cast(Any, session))
        assert first is not None
        for _ in range(500):
            if started.is_set():
                break
            await asyncio.sleep(0.01)
        assert started.is_set()
        assert gateway._schedule_contract_refresh(cast(Any, session)) is first
        assert calls == 1
        await gateway._cancel_resync_tasks()
        assert first.cancelled()
        assert gateway._contract_refresh_tasks == {}
        assert gateway._contract_refresh_owners == {}
    finally:
        release.set()
        await gateway._cancel_resync_tasks()
        gateway._quote_redis.close()
