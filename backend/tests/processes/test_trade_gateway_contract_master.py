"""trade_gateway 后台合约主数据刷新入口（调度/取消/失败不阻断；真实 PG 写入）。"""

from __future__ import annotations

import asyncio
import threading
from datetime import UTC, date, datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest

from futures_trading.processes import trade_gateway_contract_master_refresh as tg_contract_refresh
from futures_trading.processes.trade_gateway import TradeGateway
from futures_trading.trading.application.execution.contract_master import (
    LIFE_EXPIRED,
    LIFE_TRADING,
    SOURCE_TQ,
    ContractMasterInput,
    get_contract_master,
    upsert_contract_masters,
)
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


async def test_tq_sync_visibility_absence_degrade_and_expiry(db: Database) -> None:
    """TQ 缺席只推进观测计数，不降级交易状态；TQ-only/到期日边界不误伤。"""

    def _c(contract: str, **overrides: Any) -> ContractMasterInput:
        values: dict[str, Any] = {
            "exchange": "SHFE",
            "contract": contract,
            "symbol": "rb",
            "name": contract,
            "expire_date": date(2099, 1, 1),
            "life_phase": LIFE_TRADING,
            "is_trading": True,
        }
        values.update(overrides)
        return ContractMasterInput(**values)

    async def _state(contract: str) -> tuple[Any, ...]:
        row = await get_contract_master(db, "rb", contract)
        assert row is not None
        return (
            row.life_phase,
            row.is_trading,
            row.last_seen_ctp_at,
            row.last_seen_tq_at,
            row.tq_absent_count,
        )

    t0 = datetime(2026, 12, 30, 1, 0, tzinfo=UTC)
    t1 = datetime(2026, 12, 30, 2, 0, tzinfo=UTC)
    t2 = datetime(2026, 12, 30, 3, 0, tzinfo=UTC)
    t3 = datetime(2026, 12, 30, 4, 0, tzinfo=UTC)
    t4 = datetime(2026, 12, 30, 5, 0, tzinfo=UTC)
    # 首次同步：CTP 可见行（rb2711/rb2712/rb2714/rb2715）与 TQ-only 行（rb2713）。
    # rb2714 已过到期日（CST 当日=2026-12-30）；rb2715 到期日当天仍可交易。
    await upsert_contract_masters(
        db,
        [
            _c("rb2711", last_seen_ctp_at=t0),
            _c("rb2712", last_seen_ctp_at=t0),
            _c("rb2713"),
            _c("rb2714", last_seen_ctp_at=t0, expire_date=date(2026, 12, 29)),
            _c("rb2715", last_seen_ctp_at=t0, expire_date=date(2026, 12, 30)),
        ],
        source=SOURCE_TQ,
        source_ts=t0,
    )
    assert await _state("rb2714") == (LIFE_EXPIRED, False, t0, t0, 0)
    assert await _state("rb2715") == (LIFE_TRADING, True, t0, t0, 0)
    assert await _state("rb2713") == (LIFE_TRADING, True, None, t0, 0)

    # 第二次成功同步：rb2712 首次缺席（count=1，仍活跃）；TQ-only rb2713 不计数。
    await upsert_contract_masters(
        db,
        [_c("rb2711"), _c("rb2713"), _c("rb2715")],
        source=SOURCE_TQ,
        source_ts=t1,
    )
    assert await _state("rb2711") == (LIFE_TRADING, True, t0, t1, 0)
    assert await _state("rb2712") == (LIFE_TRADING, True, t0, t0, 1)
    assert await _state("rb2713") == (LIFE_TRADING, True, None, t1, 0)
    assert await _state("rb2714") == (LIFE_EXPIRED, False, t0, t0, 0)
    assert await _state("rb2715") == (LIFE_TRADING, True, t0, t1, 0)

    # 第三次成功同步仍缺席：rb2712 计数到 2，但 TQ 名单不是全市场挂牌清单，
    # 不能据此降级；CTP 仍是交易状态权威，仍保持 TRADING/可交易。
    await upsert_contract_masters(db, [_c("rb2711"), _c("rb2715")], source=SOURCE_TQ, source_ts=t2)
    assert await _state("rb2712") == (LIFE_TRADING, True, t0, t0, 2)
    assert await _state("rb2713") == (LIFE_TRADING, True, None, t1, 0)

    # 连续缺席继续累计观测计数，仍不改变交易状态；到期日当天 rb2715 保持可交易。
    await upsert_contract_masters(db, [_c("rb2711"), _c("rb2715")], source=SOURCE_TQ, source_ts=t3)
    assert await _state("rb2712") == (LIFE_TRADING, True, t0, t0, 3)
    assert await _state("rb2713") == (LIFE_TRADING, True, None, t1, 0)
    assert await _state("rb2715") == (LIFE_TRADING, True, t0, t3, 0)

    # TQ 再次返回该合约：last_seen_tq_at 推进、缺席计数清零；全程保持可交易。
    await upsert_contract_masters(db, [_c("rb2711"), _c("rb2712"), _c("rb2715")], source=SOURCE_TQ, source_ts=t4)
    assert await _state("rb2712") == (LIFE_TRADING, True, t0, t4, 0)


async def test_required_schema_includes_visibility_columns() -> None:
    from futures_trading.processes import trade_gateway_helpers as tg_helpers

    required = set(tg_helpers.REQUIRED_SCHEMA_COLUMNS["contract_masters"])
    assert {"last_seen_ctp_at", "last_seen_tq_at", "tq_absent_count"} <= required
