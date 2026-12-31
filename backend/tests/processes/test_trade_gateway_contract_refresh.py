"""trade_gateway resync 后后台合约主数据刷新用例。

从 ``test_trade_gateway_resync.py`` 拆出：快照挂起不阻塞 resync/保护单恢复、
epoch/session 变化不写库、失败仅告警、单飞/重连/关闭取消安全。
"""

from __future__ import annotations

import asyncio
import threading
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import delete

from futures_trading.common.beijing_time import now_cst
from futures_trading.processes import trade_gateway_contract_master_refresh as tg_contract_refresh
from futures_trading.processes.trade_gateway import GatewaySession, TradeGateway
from futures_trading.trading.application.execution import broker_sync as broker_sync_module
from futures_trading.trading.application.execution.contract_master import (
    LIFE_EXPIRED,
    LIFE_TRADING,
    get_contract_master,
)
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database

from ._outbox_gateway_support import patch_gateway_db
from ._trade_gateway_resync_support import (
    _broker_snapshot,
    _ResyncGateway,
    _seed_resync_account,
    _silence_redis,
    _wait_until,
)

pytestmark = pytest.mark.asyncio


class _RecordingLogger:
    def __init__(self) -> None:
        self.infos: list[str] = []
        self.errors: list[str] = []
        self.warnings: list[str] = []

    def info(self, message: str, *args: Any) -> None:
        self.infos.append(message % args if args else message)

    def warning(self, message: str, *args: Any) -> None:
        self.warnings.append(message % args if args else message)

    def error(self, message: str, *args: Any) -> None:
        self.errors.append(message % args if args else message)

    def exception(self, message: str, *args: Any) -> None:
        self.errors.append(message % args if args else message)

    def log(self, _level: int, message: str, *args: Any) -> None:
        self.infos.append(message % args if args else message)


class _ContractRefreshGateway(_ResyncGateway):
    """带 instrument_snapshot 的重启同步替身（可阻塞/失败/按 epoch 返回合约）。"""

    def __init__(
        self,
        *,
        epoch: int = 2,
        blocking: bool = False,
        fail: Exception | None = None,
        old_contract: str = "ag2705",
        new_contract: str = "ag2706",
    ) -> None:
        super().__init__(_broker_snapshot(), epoch=epoch)
        self.started = threading.Event()
        self.release = threading.Event()
        if not blocking:
            self.release.set()
        self.fail = fail
        self.old_contract = old_contract
        self.new_contract = new_contract
        self.snapshot_calls = 0
        self.snapshot_epochs: list[int] = []

    def instrument_snapshot(self) -> list[dict[str, Any]]:
        self.snapshot_calls += 1
        self.snapshot_epochs.append(int(self.session_epoch))
        self.started.set()
        self.release.wait(timeout=10)
        if self.fail is not None:
            raise self.fail
        contract = self.old_contract if int(self.session_epoch) <= 2 else self.new_contract
        return [_ctp_master_row(contract)]


def _ctp_master_row(contract: str) -> dict[str, Any]:
    return {
        "InstrumentID": contract,
        "ExchangeID": "SHFE",
        "ProductID": "ag",
        "ProductClass": "1",
        "InstrumentName": contract,
        "OpenDate": "20250101",
        "ExpireDate": "20261231",
        "InstLifePhase": "1",
        "IsTrading": "1",
        "PriceTick": "1",
        "VolumeMultiple": "15",
        "MaxLimitOrderVolume": "500",
    }


async def _seed_refresh_session(
    db: Database,
    monkeypatch: pytest.MonkeyPatch,
    *,
    fake: _ContractRefreshGateway,
) -> tuple[TradeGateway, GatewaySession, dict[int, GatewaySession]]:
    patch_gateway_db(monkeypatch, db)
    monkeypatch.setattr(broker_sync_module, "database", db)
    monkeypatch.setattr(tg_contract_refresh, "database", db)
    await _silence_redis(monkeypatch)
    account_id = await _seed_resync_account(db)
    # 清理本用例的合约行，避免历史用例残留导致“未写入”断言误判。
    async with db.session() as db_session:
        await db_session.execute(
            delete(models.ContractMaster).where(
                models.ContractMaster.contract.in_([fake.old_contract, fake.new_contract])
            )
        )
    gateway = TradeGateway([], dry_run=True)
    session = GatewaySession(
        account_id=account_id,
        owner_id=None,
        user_id="u",
        gateway=fake,
        executor=None,
        reconciled=False,
        epoch=1,
    )
    return gateway, session, {account_id: session}


async def test_resync_does_not_wait_for_contract_snapshot_and_background_upserts(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """instrument_snapshot 挂起时 resync_complete 与保护单恢复立即完成；后台完成再 upsert。"""
    fake = _ContractRefreshGateway(epoch=2, blocking=True)
    gateway, session, sessions = await _seed_refresh_session(db, monkeypatch, fake=fake)
    recovered: list[int] = []

    async def _recover(target: GatewaySession) -> None:
        recovered.append(target.account_id)

    monkeypatch.setattr(gateway, "_recover_protective_orders", _recover)
    try:
        ok = await asyncio.wait_for(gateway._resync_session(session, sessions=sessions), timeout=2.0)
        assert ok is True
        assert session.resync_complete is True
        assert session.reconciled is True
        assert recovered == [session.account_id]
        # 后台刷新已启动但被 instrument_snapshot 挂起：保护单恢复没有等待它。
        await _wait_until(fake.started.is_set)
        task = gateway._contract_refresh_tasks[session.account_id]
        assert not task.done()
        fake.release.set()
        await _wait_until(lambda: session.account_id not in gateway._contract_refresh_tasks)
        assert task.done() and not task.cancelled()
        assert task.exception() is None
    finally:
        fake.release.set()
        await gateway._cancel_resync_tasks()
        gateway._quote_redis.close()

    row = await get_contract_master(db, "ag", "ag2705")
    assert row is not None
    assert row.source == "CTP"


async def test_background_contract_refresh_skips_upsert_when_epoch_changes(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """后台刷新期间 epoch 变化 → 写前复核跳过 upsert，不覆盖新会话数据。"""
    fake = _ContractRefreshGateway(epoch=2, blocking=True)
    gateway, session, sessions = await _seed_refresh_session(db, monkeypatch, fake=fake)
    try:
        assert await gateway._resync_session(session, sessions=sessions) is True
        await _wait_until(fake.started.is_set)
        task = gateway._contract_refresh_tasks[session.account_id]
        fake.session_epoch = 3
        fake.release.set()
        await _wait_until(lambda: session.account_id not in gateway._contract_refresh_tasks)
        assert task.done() and not task.cancelled()
        assert task.exception() is None
    finally:
        fake.release.set()
        await gateway._cancel_resync_tasks()
        gateway._quote_redis.close()

    assert await get_contract_master(db, "ag", "ag2705") is None


async def test_background_contract_refresh_skips_upsert_when_session_replaced(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """后台刷新期间会话被替换（epoch 不变）→ 写前复核跳过 upsert。"""
    fake = _ContractRefreshGateway(epoch=2, blocking=True)
    gateway, session, sessions = await _seed_refresh_session(db, monkeypatch, fake=fake)
    try:
        assert await gateway._resync_session(session, sessions=sessions) is True
        await _wait_until(fake.started.is_set)
        task = gateway._contract_refresh_tasks[session.account_id]
        sessions[session.account_id] = GatewaySession(
            account_id=session.account_id,
            owner_id=None,
            user_id="u",
            gateway=object(),
            executor=None,
            reconciled=False,
            epoch=session.epoch,
        )
        fake.release.set()
        await _wait_until(lambda: session.account_id not in gateway._contract_refresh_tasks)
        assert task.done() and not task.cancelled()
        assert task.exception() is None
    finally:
        fake.release.set()
        await gateway._cancel_resync_tasks()
        gateway._quote_redis.close()

    assert await get_contract_master(db, "ag", "ag2705") is None


async def test_background_contract_refresh_failure_only_warns_and_resync_stays_ready(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """刷新失败只告警、不阻断 resync/保护单恢复；后台任务无未处理异常。"""
    fake = _ContractRefreshGateway(epoch=2, fail=RuntimeError("柜台 ReqQryInstrument 超时"))
    gateway, session, sessions = await _seed_refresh_session(db, monkeypatch, fake=fake)
    recorder = _RecordingLogger()
    monkeypatch.setattr(gateway, "logger", recorder)
    recovered: list[int] = []

    async def _recover(target: GatewaySession) -> None:
        recovered.append(target.account_id)

    monkeypatch.setattr(gateway, "_recover_protective_orders", _recover)
    try:
        ok = await gateway._resync_session(session, sessions=sessions)
        assert ok is True
        assert session.resync_complete is True
        assert recovered == [session.account_id]
        task = gateway._contract_refresh_tasks.get(session.account_id)
        await _wait_until(lambda: session.account_id not in gateway._contract_refresh_tasks)
        assert task is not None and task.done() and not task.cancelled()
        assert task.exception() is None
        assert any("合约主数据刷新失败" in message for message in recorder.warnings)
    finally:
        fake.release.set()
        await gateway._cancel_resync_tasks()
        gateway._quote_redis.close()

    assert await get_contract_master(db, "ag", "ag2705") is None


async def test_contract_refresh_single_flight_and_cancel_on_gateway_close(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同账号/同会话并发调度不重复查询；网关关闭统一取消且不写库。"""
    fake = _ContractRefreshGateway(epoch=2, blocking=True)
    gateway, session, sessions = await _seed_refresh_session(db, monkeypatch, fake=fake)
    try:
        first = gateway._schedule_contract_refresh(session, sessions=sessions)
        assert first is not None
        await _wait_until(fake.started.is_set)
        assert gateway._schedule_contract_refresh(session, sessions=sessions) is first
        assert fake.snapshot_calls == 1
        assert gateway._contract_refresh_owners[session.account_id] == (session, 2)
        await gateway._cancel_resync_tasks()
        assert first.cancelled()
        assert gateway._contract_refresh_tasks == {}
        assert gateway._contract_refresh_owners == {}
    finally:
        fake.release.set()
        await gateway._cancel_resync_tasks()
        gateway._quote_redis.close()
    await asyncio.sleep(0.05)
    assert await get_contract_master(db, "ag", "ag2705") is None


async def test_background_contract_refresh_skips_upsert_when_epoch_changes_at_write_entry(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """写库前复核通过后、事务内再次变化 → 写内复核放弃 upsert（不回写旧快照）。"""
    fake = _ContractRefreshGateway(epoch=2)
    gateway, session, sessions = await _seed_refresh_session(db, monkeypatch, fake=fake)
    real_upsert = tg_contract_refresh.upsert_contract_masters

    async def _flip_epoch_then_upsert(
        target_db: Any,
        records: Any,
        *,
        source: str,
    ) -> int:
        # 模拟写前复核之后、真正进入 upsert 事务之前发生重连。
        fake.session_epoch = 3
        return await real_upsert(target_db, records, source=source)

    monkeypatch.setattr(tg_contract_refresh, "upsert_contract_masters", _flip_epoch_then_upsert)
    try:
        assert await gateway._resync_session(session, sessions=sessions) is True
        await _wait_until(lambda: session.account_id not in gateway._contract_refresh_tasks)
        assert fake.snapshot_calls == 1
    finally:
        fake.release.set()
        await gateway._cancel_resync_tasks()
        gateway._quote_redis.close()

    assert await get_contract_master(db, "ag", "ag2705") is None


async def test_reconnect_cancels_inflight_refresh_and_writes_only_latest_epoch(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """重连期间旧刷新被取消/作废，不并发重入；仅新 epoch 快照落库。"""
    fake = _ContractRefreshGateway(epoch=2, blocking=True)
    gateway, session, sessions = await _seed_refresh_session(db, monkeypatch, fake=fake)
    try:
        assert await gateway._resync_session(session, sessions=sessions) is True
        old_task = gateway._contract_refresh_tasks[session.account_id]
        await _wait_until(fake.started.is_set)
        # READY 重连（epoch 推进）→ 取消旧刷新并重新调度 resync。
        fake.session_epoch = 3
        gateway._schedule_resync(session.account_id, sessions, delay=0)
        await _wait_until(old_task.cancelled)
        fake.release.set()
        await _wait_until(
            lambda: (
                session.resync_complete
                and session.account_id not in gateway._resync_tasks
                and session.account_id not in gateway._contract_refresh_tasks
            )
        )
        assert session.epoch == 3
        assert fake.snapshot_calls == 2
        assert fake.snapshot_epochs == [2, 3]
    finally:
        fake.release.set()
        await gateway._cancel_resync_tasks()
        gateway._quote_redis.close()

    assert await get_contract_master(db, "ag", "ag2705") is None
    latest = await get_contract_master(db, "ag", "ag2706")
    assert latest is not None and latest.source == "CTP"


async def test_background_contract_refresh_marks_ctp_seen_expires_and_never_degrades_absent(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CTP 成功刷新只记录 last_seen_ctp_at + 日期到期；单账号快照缺席不降级其他合约。"""
    fake = _ContractRefreshGateway(epoch=2)
    gateway, session, sessions = await _seed_refresh_session(db, monkeypatch, fake=fake)
    today = now_cst().date()
    seen_before = datetime(2026, 12, 29, 2, 0, tzinfo=UTC)
    async with db.session() as db_session:
        db_session.add_all(
            [
                models.ContractMaster(
                    exchange="SHFE",
                    contract="ag2709",
                    symbol="ag",
                    name="缺席但活跃",
                    expire_date=today + timedelta(days=30),
                    life_phase=LIFE_TRADING,
                    is_trading=True,
                    source="CTP+TQ",
                    last_seen_ctp_at=seen_before,
                    last_seen_tq_at=seen_before,
                    tq_absent_count=1,
                ),
                models.ContractMaster(
                    exchange="SHFE",
                    contract="ag2710",
                    symbol="ag",
                    name="TQ-only 活跃",
                    expire_date=today + timedelta(days=30),
                    life_phase=LIFE_TRADING,
                    is_trading=True,
                    source="TQ",
                ),
                models.ContractMaster(
                    exchange="SHFE",
                    contract="ag2711",
                    symbol="ag",
                    name="已过到期日",
                    expire_date=today - timedelta(days=1),
                    life_phase=LIFE_TRADING,
                    is_trading=True,
                    source="CTP+TQ",
                    last_seen_ctp_at=seen_before,
                    last_seen_tq_at=seen_before,
                ),
                models.ContractMaster(
                    exchange="SHFE",
                    contract="ag2712",
                    symbol="ag",
                    name="到期日当天",
                    expire_date=today,
                    life_phase=LIFE_TRADING,
                    is_trading=True,
                    source="CTP+TQ",
                    last_seen_ctp_at=seen_before,
                    last_seen_tq_at=seen_before,
                ),
            ]
        )
    try:
        task = gateway._schedule_contract_refresh(session, sessions=sessions)
        assert task is not None
        await task
    finally:
        await gateway._cancel_resync_tasks()
        gateway._quote_redis.close()

    refreshed = await get_contract_master(db, "ag", "ag2705")
    assert refreshed is not None
    assert refreshed.source == "CTP"
    assert refreshed.last_seen_ctp_at is not None and refreshed.last_seen_tq_at is None

    missing = await get_contract_master(db, "ag", "ag2709")
    assert missing is not None
    assert (missing.life_phase, missing.is_trading, missing.tq_absent_count) == (LIFE_TRADING, True, 1)
    assert missing.last_seen_ctp_at == seen_before and missing.last_seen_tq_at == seen_before

    tq_only = await get_contract_master(db, "ag", "ag2710")
    assert tq_only is not None
    assert (tq_only.life_phase, tq_only.is_trading) == (LIFE_TRADING, True)
    assert tq_only.last_seen_ctp_at is None and tq_only.tq_absent_count == 0

    expired = await get_contract_master(db, "ag", "ag2711")
    assert expired is not None
    assert (expired.life_phase, expired.is_trading) == (LIFE_EXPIRED, False)
    assert expired.last_seen_ctp_at == seen_before

    boundary = await get_contract_master(db, "ag", "ag2712")
    assert boundary is not None
    assert (boundary.life_phase, boundary.is_trading) == (LIFE_TRADING, True)
    assert boundary.last_seen_ctp_at == seen_before and boundary.tq_absent_count == 0
