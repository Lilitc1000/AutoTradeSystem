"""trade_gateway 重启 resync 与 resync 门控用例。

由 ``test_trade_gateway.py`` 按场景拆出；仅移动定义与 import，
测试函数体/断言/parametrize/fixture 语义不变。
"""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import func, select

from futures_trading.common.market_data_dto import Tick
from futures_trading.common.risk_severity import RiskSeverity
from futures_trading.common.types import Price, Quantity
from futures_trading.processes import trade_gateway as tg_module
from futures_trading.processes import trade_gateway_helpers as tg_helpers
from futures_trading.processes.trade_gateway import GatewaySession, TradeGateway, _AccountRouter
from futures_trading.trading.application.execution import broker_sync as broker_sync_module
from futures_trading.trading.application.execution import reconcile_status_store as reconcile_status_store_module
from futures_trading.trading.application.execution import reconciliation_service as reconciliation_service_module
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database
from tests.support.protective import patch_protective_database

from ._outbox_gateway_support import patch_gateway_db, payload_to_command
from ._trade_gateway_core_support import PAYLOAD, FakeExecutor, _RouterSession
from ._trade_gateway_protective_support import _ProtectiveGateway, _seed_instance_fill, _seed_protective
from ._trade_gateway_resync_support import (
    _broker_snapshot,
    _consistent_snapshot,
    _EpochChangingGateway,
    _FlakyResyncGateway,
    _ResyncGateway,
    _seed_resync_account,
    _silence_redis,
)


async def test_restart_resync_applies_snapshot_then_reconciles(db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    """先 fail-closed → 应用 ORDER/TRADE 快照 → 对账通过后恢复 true。"""
    patch_gateway_db(monkeypatch, db)
    monkeypatch.setattr(broker_sync_module, "database", db)
    await _silence_redis(monkeypatch)
    account_id = await _seed_resync_account(db)
    gateway = TradeGateway([], dry_run=True)
    fake = _ResyncGateway(_broker_snapshot())
    session = GatewaySession(
        account_id=account_id,
        owner_id=None,
        user_id="u",
        gateway=fake,
        executor=None,
        reconciled=True,  # 旧会话的结论：重启后不得沿用
        epoch=1,
    )
    try:
        await gateway._resync_session(session)
    finally:
        gateway._quote_redis.close()

    assert session.reconciled is True
    assert session.resync_complete is True
    assert session.epoch == 2
    async with db.session() as db_session:
        orders = (await db_session.execute(select(models.Order))).scalars().all()
        trades = (await db_session.execute(select(models.Trade))).scalars().all()
    assert len(orders) == 1
    order = orders[0]
    assert order.order_id == "ctp:1:2:101"  # 外部终端订单也能在本地出现
    assert order.account_id == account_id
    assert order.quantity == Decimal("2")
    assert order.filled_quantity == Decimal("2")
    assert order.status == "FILLED"
    assert len(trades) == 1
    assert trades[0].trade_id == "TR-1"
    assert trades[0].quantity == Decimal("2")

    # 再同步一次：trade_id 幂等，不新增行、状态不回退
    await gateway._resync_session(session)
    async with db.session() as db_session:
        trade_count = (await db_session.execute(select(func.count()).select_from(models.Trade))).scalar_one()
        order = (await db_session.execute(select(models.Order))).scalars().one()
    assert trade_count == 1
    assert order.filled_quantity == Decimal("2")
    assert order.status == "FILLED"

    # 更旧的柜台快照（SUBMITTED/成交量 1）不能让本地状态/累计量回退
    stale = _broker_snapshot()
    stale["orders"][0].update({"OrderStatus": "2", "VolumeTraded": "1"})
    await broker_sync_module.apply_broker_snapshot(stale, account_id=account_id)
    async with db.session() as db_session:
        order = (await db_session.execute(select(models.Order))).scalars().one()
    assert order.status == "FILLED"
    assert order.filled_quantity == Decimal("2")

    # 停机期间柜台撤单也能补齐（挂单 → 撤单）
    placeholder = {
        "positions": [],
        "orders": [
            {
                "OrderRef": "102",
                "InstrumentID": "rb2701",
                "OrderStatus": "2",
                "OrderSubmitStatus": "0",
                "StatusMsg": "",
                "VolumeTotalOriginal": "1",
                "VolumeTraded": "0",
                "Direction": "0",
                "CombOffsetFlag": "0",
                "LimitPrice": "3100",
                "FrontID": "1",
                "SessionID": "2",
            }
        ],
        "trades": [],
    }
    await broker_sync_module.apply_broker_snapshot(placeholder, account_id=account_id)
    placeholder["orders"][0].update({"OrderStatus": "4", "OrderSubmitStatus": "1"})
    await broker_sync_module.apply_broker_snapshot(placeholder, account_id=account_id)
    async with db.session() as db_session:
        cancelled = (
            (await db_session.execute(select(models.Order).where(models.Order.order_id == "ctp:1:2:102")))
            .scalars()
            .one()
        )
    assert cancelled.status == "CANCELLED"
    assert cancelled.filled_quantity == Decimal("0")


async def test_restart_resync_passes_backfill_stats_to_reconcile_status(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """外部补账统计（订单/成交）必须进入对账 payload，供 EXTERNAL_BACKFILL 分类。"""
    patch_gateway_db(monkeypatch, db)
    monkeypatch.setattr(broker_sync_module, "database", db)

    async def _noop(*_args: Any, **_kwargs: Any) -> None:
        return None

    captured: list[dict[str, Any]] = []

    async def _capture(
        report: object,  # noqa: ARG001 - 只采集 backfill_stats
        error: str | None = None,  # noqa: ARG001 - 回调只采集 backfill_stats，error 参数需对齐真实签名
        *,
        account_id: int | None = None,  # noqa: ARG001 - 回调只采集 backfill_stats，account_id 参数需对齐真实签名
        **kwargs: Any,
    ) -> None:
        captured.append(kwargs)

    monkeypatch.setattr(reconciliation_service_module, "write_broker_positions", _noop)
    monkeypatch.setattr(reconcile_status_store_module, "write_reconcile_status", _capture)
    account_id = await _seed_resync_account(db)
    gateway = TradeGateway([], dry_run=True)
    session = GatewaySession(
        account_id=account_id,
        owner_id=None,
        user_id="u",
        gateway=_ResyncGateway(_broker_snapshot()),
        executor=None,
        reconciled=False,
        epoch=1,
    )
    try:
        await gateway._resync_session(session)
    finally:
        gateway._quote_redis.close()
    assert captured
    stats = captured[-1]["backfill_stats"]
    assert stats["external_orders"] == 1
    assert stats["external_trades"] == 1
    assert stats["trades"] == 1


@pytest.mark.parametrize(("retry_count", "expected"), [(1, 2.0), (2, 4.0), (3, 8.0), (4, 16.0), (5, 30.0), (9, 30.0)])
def test_resync_retry_delay_matches_actual_schedule(retry_count: int, expected: float) -> None:
    """resync 退避 2/4/8/16/30s 与实际调度同源。"""
    assert tg_helpers._resync_retry_delay(retry_count) == expected


async def test_restart_resync_failure_next_retry_matches_backoff(db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    """resync 失败写入的 next_retry_at 必须按真实退避（此例第 4 次 → 16s）。"""
    patch_gateway_db(monkeypatch, db)
    monkeypatch.setattr(broker_sync_module, "database", db)
    reconcile_status_store_module.reset_reconcile_status_state()

    async def _noop(*_args: Any, **_kwargs: Any) -> None:
        return None

    captured: list[dict[str, Any]] = []

    async def _capture(
        report: object,  # noqa: ARG001 - 只采集退避/分类 kwargs
        error: str | None = None,  # noqa: ARG001 - 回调只采集退避分类，error 参数需对齐真实签名
        *,
        account_id: int | None = None,  # noqa: ARG001 - 回调只采集退避分类，account_id 参数需对齐真实签名
        **kwargs: Any,
    ) -> None:
        captured.append(kwargs)

    monkeypatch.setattr(reconciliation_service_module, "write_broker_positions", _noop)
    monkeypatch.setattr(reconcile_status_store_module, "write_reconcile_status", _capture)
    account_id = await _seed_resync_account(db)
    gateway = TradeGateway([], dry_run=True)
    gateway._resync_retries[account_id] = 3
    session = GatewaySession(
        account_id=account_id,
        owner_id=None,
        user_id="u",
        gateway=_ResyncGateway(TimeoutError("柜台查询超时")),
        executor=None,
        reconciled=False,
        epoch=1,
    )
    try:
        assert await gateway._resync_session(session) is False
    finally:
        gateway._quote_redis.close()
    assert captured[-1]["retry_delay_seconds"] == 16
    assert captured[-1]["error_class"] is tg_module.ReconcileFailureClass.QUERY_UNAVAILABLE


async def test_restart_resync_query_timeout_keeps_fail_closed(db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    """查询超时不能当“柜台无数据”：保持 reconciled=False，不写脏数据。"""
    patch_gateway_db(monkeypatch, db)
    monkeypatch.setattr(broker_sync_module, "database", db)
    await _silence_redis(monkeypatch)
    account_id = await _seed_resync_account(db)
    gateway = TradeGateway([], dry_run=True)
    fake = _ResyncGateway(TimeoutError("柜台查询超时"))
    session = GatewaySession(
        account_id=account_id,
        owner_id=None,
        user_id="u",
        gateway=fake,
        executor=None,
        reconciled=True,
        epoch=1,
    )
    try:
        await gateway._resync_session(session)
    finally:
        gateway._quote_redis.close()
    assert session.reconciled is False
    assert session.resync_complete is False
    async with db.session() as db_session:
        count = (await db_session.execute(select(func.count()).select_from(models.Order))).scalar_one()
    assert count == 0


async def test_reconcile_query_error_fail_closed_then_recovers(db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    """查询 ErrorID!=0 时保持阻断；下一次成功才恢复 reconciled。"""
    patch_gateway_db(monkeypatch, db)
    await _silence_redis(monkeypatch)
    account_id = await _seed_resync_account(db)
    captured: list[tuple[object, str | None, int | None, dict[str, Any]]] = []

    async def _capture(
        report: object,
        error: str | None = None,
        *,
        account_id: int | None = None,
        **kwargs: Any,
    ) -> None:
        captured.append((report, error, account_id, kwargs))

    monkeypatch.setattr(reconcile_status_store_module, "write_reconcile_status", _capture)

    class _FlakyGateway:
        session_epoch = 5

        def __init__(self) -> None:
            self.calls = 0

        async def reconciliation_snapshot(self) -> dict[str, Any]:
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("柜台查询失败 query_order ErrorID=7 查询权限不足")
            return {"positions": [], "orders": [], "trades": []}

        def account_snapshot(self) -> dict[str, Any]:
            return {"Balance": "100000", "Available": "90000"}

    fake = _FlakyGateway()
    gateway = TradeGateway([], dry_run=True)
    session = GatewaySession(
        account_id=account_id,
        owner_id=None,
        user_id="u",
        gateway=fake,
        executor=None,
        reconciled=False,
        epoch=5,
        resync_complete=True,
    )
    try:
        await gateway._reconcile_session(session)
        assert session.reconciled is False
        assert captured[-1][2] == account_id
        assert "ErrorID=7" in str(captured[-1][1])
        assert captured[-1][0] is None
        assert captured[-1][3]["error_class"] is tg_module.ReconcileFailureClass.QUERY_UNAVAILABLE
        await gateway._reconcile_session(session)
        assert session.reconciled is True
        assert captured[-1][0] is not None
        assert captured[-1][0].ok is True
    finally:
        gateway._quote_redis.close()
    async with db.session() as db_session:
        assert (await db_session.execute(select(func.count()).select_from(models.Order))).scalar_one() == 0
        assert (await db_session.execute(select(func.count()).select_from(models.Trade))).scalar_one() == 0


async def test_router_rejects_old_reconciled_after_session_restart() -> None:
    """worker 重启后（epoch 变化）旧 reconciled=true 不得放行新单。"""
    session = _RouterSession(7)
    session.gateway = type("_EpochGateway", (), {"session_epoch": 2})()
    session.epoch = 1
    router = _AccountRouter({7: session}, lambda _s, _a=None: asyncio.sleep(0))
    with pytest.raises(RuntimeError, match="会话已重建"):
        await router.execute(payload_to_command({**PAYLOAD, "account_id": 7}))
    assert session.executed == []
    assert session.reconciled is False  # 旧结论被撤销
    assert session.resync_complete is False  # 保护单不得再用旧投影


async def test_failed_resync_blocks_periodic_reconcile_and_protective_stays_armed(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0：resync 失败后即使周期对账本可成功，也不得放行新开仓；
    策略保护单必须保持 ARMED（延后而非 REJECTED），等待 resync 重试。"""
    patch_gateway_db(monkeypatch, db)
    monkeypatch.setattr(broker_sync_module, "database", db)
    patch_protective_database(monkeypatch, db)
    await _silence_redis(monkeypatch)
    owner_id, account_id = await _seed_protective(db, instance_id="inst-p0-1", quantity="2")
    await _seed_instance_fill(db, instance_id="inst-p0-1", quantity="2", account_id=account_id)
    fake = _FlakyResyncGateway([TimeoutError("柜台查询超时"), _consistent_snapshot()], epoch=2)
    executor = FakeExecutor()
    session = GatewaySession(
        account_id=account_id,
        owner_id=owner_id,
        user_id="u",
        gateway=fake,
        executor=executor,
        reconciled=False,
        epoch=2,
        resync_complete=False,
        active=True,
    )
    gateway = TradeGateway([], dry_run=True)
    gateway._account_environments[account_id] = "SIM"  # CTP-D 旧用例保持 SIM 行情原路径
    monkeypatch.setattr(
        gateway,
        "_protective_tick",
        lambda _contract: Tick(
            symbol="rb",
            ts=datetime.now(UTC),
            last_price=Price(Decimal("2990")),
            volume=Quantity(Decimal("1")),
        ),
    )
    try:
        assert await gateway._resync_session(session) is False
        assert session.resync_complete is False
        calls_before = fake.snapshot_calls
        # 周期对账（60s）不得查询/放行：resync_complete=False 时直接 fail-closed
        await gateway._reconcile_session(session)
        assert fake.snapshot_calls == calls_before
        assert session.reconciled is False
        assert session.resync_complete is False
        # 保护单：同步未完成时延后，保持 ARMED（不得 REJECTED）
        await gateway._check_protectives({account_id: session})
    finally:
        gateway._quote_redis.close()

    assert executor.calls == []
    async with db.session() as db_session:
        row = (await db_session.execute(select(models.ProtectiveOrder))).scalars().one()
    assert row.status == "ARMED"
    assert row.error is None

    # 普通新开仓仍被拒绝
    router = _AccountRouter({account_id: session}, lambda _s, _a=None: asyncio.sleep(0))
    with pytest.raises(RuntimeError, match="对账未通过"):
        await router.execute(
            payload_to_command({**PAYLOAD, "account_id": account_id, "direction": "LONG", "offset": "OPEN"})
        )
    assert executor.calls == []


async def test_failed_resync_retries_until_success_and_router_allows(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0：resync 失败后按退避自动重试；重试成功恢复放行。"""
    patch_gateway_db(monkeypatch, db)
    monkeypatch.setattr(broker_sync_module, "database", db)
    await _silence_redis(monkeypatch)
    monkeypatch.setattr(tg_helpers, "RESYNC_BACKOFF_SECONDS", 0.01)
    account_id = await _seed_resync_account(db)
    fake = _FlakyResyncGateway(
        [TimeoutError("柜台查询超时"), {"positions": [], "orders": [], "trades": []}],
        epoch=2,
    )
    executor = FakeExecutor()
    session = GatewaySession(
        account_id=account_id,
        owner_id=None,
        user_id="u",
        gateway=fake,
        executor=executor,
        reconciled=False,
        epoch=2,
        resync_complete=False,
        active=True,
    )
    gateway = TradeGateway([], dry_run=True)
    sessions = {account_id: session}
    try:
        gateway._schedule_resync(account_id, sessions, delay=0)
        for _ in range(300):
            if session.resync_complete:
                break
            await asyncio.sleep(0.01)
        assert session.resync_complete is True
        assert session.reconciled is True
        router = _AccountRouter(sessions, lambda _s, _a=None: asyncio.sleep(0))
        await router.execute(payload_to_command({**PAYLOAD, "account_id": account_id}))
        assert len(executor.calls) == 1
    finally:
        for task in list(gateway._resync_tasks.values()):
            task.cancel()
        await asyncio.gather(*gateway._resync_tasks.values(), return_exceptions=True)
        gateway._quote_redis.close()


async def test_resync_epoch_change_with_pending_ready_reschedules(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0：旧任务因 epoch 变化作废时，合并等待的 READY 必须重新调度。"""
    patch_gateway_db(monkeypatch, db)
    monkeypatch.setattr(broker_sync_module, "database", db)
    await _silence_redis(monkeypatch)
    account_id = await _seed_resync_account(db)
    fake = _EpochChangingGateway()
    session = GatewaySession(
        account_id=account_id,
        owner_id=None,
        user_id="u",
        gateway=fake,
        executor=FakeExecutor(),
        reconciled=False,
        epoch=2,
        resync_complete=False,
        active=True,
    )
    gateway = TradeGateway([], dry_run=True)
    sessions = {account_id: session}
    try:
        gateway._schedule_resync(account_id, sessions, delay=0)
        await asyncio.wait_for(fake.started.wait(), timeout=2)
        # 同步中又收到 READY（epoch 变化）→ 合并等待，旧任务应作废并重跑
        fake.session_epoch = 3
        gateway._schedule_resync(account_id, sessions, delay=0)
        assert account_id in gateway._resync_pending
        fake.release.set()
        for _ in range(300):
            if session.resync_complete:
                break
            await asyncio.sleep(0.01)
        assert session.resync_complete is True
        assert session.epoch == 3
        assert fake.calls >= 3  # 首次快照 + 作废 + 重试快照/对账
    finally:
        for task in list(gateway._resync_tasks.values()):
            task.cancel()
        await asyncio.gather(*gateway._resync_tasks.values(), return_exceptions=True)
        gateway._quote_redis.close()


async def test_periodic_reconcile_never_advances_epoch_without_resync() -> None:
    """P0：周期对账不得自行推进 epoch（绕过多账号/多会话重连同步）。"""
    fake = _FlakyResyncGateway([{"positions": [], "orders": [], "trades": []}], epoch=2)
    session = GatewaySession(
        account_id=7,
        owner_id=None,
        user_id="u",
        gateway=fake,
        executor=FakeExecutor(),
        reconciled=False,
        epoch=1,
        resync_complete=False,
        active=True,
    )
    gateway = TradeGateway([], dry_run=True)
    try:
        await gateway._reconcile_session(session)
    finally:
        gateway._quote_redis.close()
    assert session.epoch == 1
    assert session.reconciled is False
    assert session.resync_complete is False
    assert fake.snapshot_calls == 0


async def test_account_router_missing_resync_flag_fails_closed() -> None:
    """P2：resync_complete 字段缺失时按 False fail-closed，不得默认放行。"""
    session = _RouterSession(7)
    del session.resync_complete
    router = _AccountRouter({7: session}, lambda _s, _a=None: asyncio.sleep(0))
    with pytest.raises(RuntimeError, match="重启同步未完成"):
        await router.execute(payload_to_command({**PAYLOAD, "account_id": 7}))
    assert session.executed == []


class _RecordingLogger:
    def __init__(self) -> None:
        self.infos: list[str] = []
        self.errors: list[str] = []

    def info(self, message: str, *args: Any) -> None:
        self.infos.append(message % args if args else message)

    def warning(self, _message: str, *_args: Any) -> None:
        return None

    def error(self, message: str, *args: Any) -> None:
        self.errors.append(message % args if args else message)

    def exception(self, message: str, *args: Any) -> None:
        self.errors.append(message % args if args else message)

    def log(self, _level: int, message: str, *args: Any) -> None:
        self.infos.append(message % args if args else message)


async def test_resync_stall_alert_is_written_once_and_logs_are_throttled(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """resync 持续失败超过阈值写 P0 风险事件；等待日志限频。"""
    patch_gateway_db(monkeypatch, db)
    patch_protective_database(monkeypatch, db)
    owner_id, account_id = await _seed_protective(db, instance_id="inst-stall", quantity="2")
    session = GatewaySession(
        account_id=account_id,
        owner_id=owner_id,
        user_id="u",
        gateway=_ProtectiveGateway(),
        executor=FakeExecutor(),
        reconciled=False,
        resync_complete=False,
        active=True,
    )
    session.resync_failed_since = time.monotonic() - tg_helpers.RESYNC_STALL_ALERT_SECONDS - 1
    gateway = TradeGateway([], dry_run=True)
    gateway._account_environments[account_id] = "SIM"  # CTP-D 旧用例保持 SIM 行情原路径
    recorder = _RecordingLogger()
    monkeypatch.setattr(gateway, "logger", recorder)
    monkeypatch.setattr(
        gateway,
        "_protective_tick",
        lambda _contract: Tick(
            symbol="rb",
            ts=datetime.now(),
            last_price=Price(Decimal("2990")),
            volume=Quantity(Decimal("1")),
        ),
    )
    try:
        await gateway._check_protectives({account_id: session})
        await gateway._check_protectives({account_id: session})
        await gateway._check_protectives({account_id: session})
    finally:
        gateway._quote_redis.close()

    waits = [message for message in recorder.infos if "等待会话同步完成" in message]
    assert len(waits) == 1  # 60s 内不重复刷日志
    async with db.session() as db_session:
        events = (
            (await db_session.execute(select(models.RiskEvent).where(models.RiskEvent.rule == "RESYNC_STALLED")))
            .scalars()
            .all()
        )
    assert len(events) == 1
    assert events[0].severity == RiskSeverity.CRITICAL
    assert str(account_id) in str(events[0].detail.get("account_id"))


async def test_three_consecutive_restarts_keep_trades_idempotent(db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    """连续 3 次重启（epoch 递增）补拉同一快照，行数/trade_id 不重复。"""
    patch_gateway_db(monkeypatch, db)
    monkeypatch.setattr(broker_sync_module, "database", db)
    await _silence_redis(monkeypatch)
    account_id = await _seed_resync_account(db)
    gateway = TradeGateway([], dry_run=True)
    fake = _ResyncGateway(_broker_snapshot(), epoch=1)
    session = GatewaySession(
        account_id=account_id,
        owner_id=None,
        user_id="u",
        gateway=fake,
        executor=None,
        reconciled=True,
        epoch=1,
    )
    try:
        for epoch in (2, 3, 4):
            fake.session_epoch = epoch
            assert await gateway._resync_session(session) is True
            assert session.resync_complete is True
            assert session.reconciled is True
            assert session.epoch == epoch
            async with db.session() as db_session:
                trade_count = (await db_session.execute(select(func.count()).select_from(models.Trade))).scalar_one()
                order_count = (await db_session.execute(select(func.count()).select_from(models.Order))).scalar_one()
            assert trade_count == 1
            assert order_count == 1
        async with db.session() as db_session:
            trade_ids = (await db_session.execute(select(models.Trade.trade_id))).scalars().all()
        assert trade_ids == ["TR-1"]
    finally:
        gateway._quote_redis.close()


async def _run_resync_with_refresh_hook(
    db: Database,
    monkeypatch: pytest.MonkeyPatch,
    *,
    mutate: Any,
) -> tuple[bool, GatewaySession, list[str]]:
    """执行 _resync_session，并在合约主数据刷新钩子中执行 mutate(session, fake, sessions)。"""
    patch_gateway_db(monkeypatch, db)
    monkeypatch.setattr(broker_sync_module, "database", db)
    await _silence_redis(monkeypatch)
    account_id = await _seed_resync_account(db)
    gateway = TradeGateway([], dry_run=True)
    fake = _ResyncGateway(_broker_snapshot(), epoch=2)
    session = GatewaySession(
        account_id=account_id,
        owner_id=None,
        user_id="u",
        gateway=fake,
        executor=None,
        reconciled=False,
        epoch=1,
    )
    sessions = {account_id: session}
    calls: list[str] = []

    async def _refresh(target: GatewaySession) -> None:
        calls.append("refresh")
        mutate(target, fake, sessions)

    async def _recover(_target: GatewaySession) -> None:
        calls.append("recover")

    monkeypatch.setattr(gateway, "_refresh_contract_master", _refresh)
    monkeypatch.setattr(gateway, "_recover_protective_orders", _recover)
    try:
        ok = await gateway._resync_session(session, sessions=sessions)
    finally:
        gateway._quote_redis.close()
    return ok, session, calls


async def test_contract_refresh_epoch_change_aborts_before_recover(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1：合约刷新期间断线/重连（epoch 变化）→ 旧 resync 不得置 True/恢复保护单。"""

    def _mutate(_target: GatewaySession, fake: _ResyncGateway, _sessions: dict[int, GatewaySession]) -> None:
        fake.session_epoch = 3

    ok, session, calls = await _run_resync_with_refresh_hook(db, monkeypatch, mutate=_mutate)
    assert ok is False
    assert session.resync_complete is False
    assert session.reconciled is False
    assert calls == ["refresh"]
    assert session.resync_complete is not True
    assert session.resync_complete is False


async def test_contract_refresh_session_replaced_aborts_before_recover(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1：合约刷新期间会话被替换（即使 epoch 未变）→ 旧 resync 不得恢复保护单。"""

    def _mutate(target: GatewaySession, _fake: _ResyncGateway, sessions: dict[int, GatewaySession]) -> None:
        replacement = GatewaySession(
            account_id=target.account_id,
            owner_id=None,
            user_id="u",
            gateway=object(),
            executor=None,
            reconciled=False,
            epoch=target.epoch,
        )
        sessions[target.account_id] = replacement

    ok, session, calls = await _run_resync_with_refresh_hook(db, monkeypatch, mutate=_mutate)
    assert ok is False
    assert session.resync_complete is False
    assert calls == ["refresh"]


async def test_contract_refresh_normal_path_sets_complete_and_recovers(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """正常路径：刷新期间会话未变 → resync_complete=True 且恢复保护单。"""

    def _mutate(_target: GatewaySession, _fake: _ResyncGateway, _sessions: dict[int, GatewaySession]) -> None:
        return None

    ok, session, calls = await _run_resync_with_refresh_hook(db, monkeypatch, mutate=_mutate)
    assert ok is True
    assert session.resync_complete is True
    assert session.reconciled is True
    assert session.epoch == 2
    assert calls == ["refresh", "recover"]
