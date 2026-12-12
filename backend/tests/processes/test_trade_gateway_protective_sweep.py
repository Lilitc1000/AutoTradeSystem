"""trade_gateway 成交/对账快照后的保护单收敛 sweep 用例。

由 ``test_trade_gateway.py`` 按场景拆出；仅移动定义与 import，
测试函数体/断言/parametrize/fixture 语义不变。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import select

from futures_trading.processes import trade_gateway_helpers as tg_helpers
from futures_trading.processes.trade_gateway import GatewaySession, TradeGateway
from futures_trading.trading.application.execution import broker_sync as broker_sync_module
from futures_trading.trading.application.execution import reconciliation_service as reconciliation_service_module
from futures_trading.trading.application.risk_protection import order_service as po_service
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database

from ._outbox_gateway_support import patch_gateway_db
from ._trade_gateway_protective_support import _seed_instance_close_fill, _seed_instance_fill
from ._trade_gateway_resync_support import _silence_redis

# ---- 柜台持仓归零统一 sweep（成交后快照 + 周期对账） ----


async def _seed_sweep_account(db: Database) -> int:
    async with db.session() as session:
        user = models.WebUser(username=f"sweep-{uuid4().hex[:8]}", password_hash="x", role="user")
        session.add(user)
        await session.flush()
        account = models.TradeAccount(
            owner_id=user.id,
            name=f"sweep-acct-{uuid4().hex[:6]}",
            broker_id="9999",
            user_id=f"sweep-{uuid4().hex[:6]}",
            encrypted_password="x",
            md_front="tcp://md",
            trade_front="tcp://td",
        )
        session.add(account)
        await session.flush()
        return int(account.id)


async def _seed_sweep_protective(
    db: Database,
    account_id: int,
    *,
    contract: str = "rb2701",
    direction: str = "LONG",
    instance_id: str | None = None,
    status: str = "ARMED",
    created_at: datetime | None = None,
    updated_at: datetime | None = None,
    quantity: str = "2",
    oco_group: str | None = None,
    kind: str = "STOP_LOSS",
) -> str:
    async with db.session() as session:
        account = await session.get(models.TradeAccount, account_id)
        assert account is not None
        protective_id = f"sweep-{uuid4().hex[:10]}"
        old = datetime.now(UTC) - timedelta(seconds=po_service.PROTECTIVE_FLAT_SWEEP_MIN_AGE_SECONDS + 60)
        created = created_at or old
        session.add(
            models.ProtectiveOrder(
                protective_id=protective_id,
                owner_id=account.owner_id,
                account_id=account_id,
                instance_id=instance_id,
                contract=contract,
                symbol="".join(ch for ch in contract if not ch.isdigit()),
                position_direction=direction,
                kind=kind,
                trigger_price=Decimal("3000" if kind == "STOP_LOSS" else "3200"),
                trigger_when="LTE" if kind == "STOP_LOSS" else "GTE",
                quantity=Decimal(quantity),
                trailing_mode="NONE",
                oco_group=oco_group or f"oco-{protective_id}",
                status=status,
                created_by="manual",
                # 默认早于 flat sweep/数量收敛新单宽限；宽限用例显式传刚创建/更新时间。
                created_at=created,
                updated_at=updated_at or created,
            )
        )
        await session.flush()
        return protective_id


async def _protective_status(db: Database, protective_id: str) -> str:
    async with db.session() as session:
        row = (
            await session.execute(
                select(models.ProtectiveOrder).where(models.ProtectiveOrder.protective_id == protective_id)
            )
        ).scalar_one()
        return str(row.status)


async def _protective_quantity(db: Database, protective_id: str) -> Decimal:
    async with db.session() as session:
        row = (
            await session.execute(
                select(models.ProtectiveOrder).where(models.ProtectiveOrder.protective_id == protective_id)
            )
        ).scalar_one()
        return Decimal(row.quantity)


async def _sweep_audits(db: Database) -> list[dict[str, Any]]:
    async with db.session() as session:
        rows = (
            await session.execute(
                select(models.AuditLog)
                .where(models.AuditLog.action == po_service.AUDIT_PROTECTIVE_AUTO_CANCEL)
                .order_by(models.AuditLog.id)
            )
        ).scalars()
        return [dict(row.detail) for row in rows]


async def _quantity_sync_audits(db: Database) -> list[dict[str, Any]]:
    async with db.session() as session:
        rows = (
            await session.execute(
                select(models.AuditLog)
                .where(models.AuditLog.action == po_service.AUDIT_PROTECTIVE_QUANTITY_SYNC)
                .order_by(models.AuditLog.id)
            )
        ).scalars()
        return [dict(row.detail) for row in rows]


class _SweepGateway:
    """持仓/对账快照替身（不连 CTP）；可注入查询异常。"""

    ready = True
    session_epoch = 1

    def __init__(
        self,
        *,
        positions: list[dict[str, Any]] | None = None,
        positions_error: Exception | None = None,
        positions_invalid: bool = False,
        snapshot: dict[str, Any] | Exception | None = None,
    ) -> None:
        self._positions = positions or []
        self._positions_error = positions_error
        self._positions_invalid = positions_invalid
        self._snapshot = snapshot

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    def position_snapshot(self) -> Any:
        if self._positions_error is not None:
            raise self._positions_error
        if self._positions_invalid:
            return None
        return list(self._positions)

    def account_snapshot(self) -> dict[str, Any]:
        return {"Available": "100000"}

    async def reconciliation_snapshot(self) -> dict[str, Any]:
        if isinstance(self._snapshot, Exception):
            raise self._snapshot
        return self._snapshot or {"positions": [], "orders": [], "trades": []}

    def restore_orders(self, _rows: list[dict[str, Any]]) -> None:
        return None


def _sweep_session(account_id: int, gateway: _SweepGateway, *, resync_complete: bool = True) -> GatewaySession:
    return GatewaySession(
        account_id=account_id,
        owner_id=None,
        user_id="sweep",
        gateway=gateway,
        executor=None,
        reconciled=True,
        epoch=gateway.session_epoch,
        resync_complete=resync_complete,
        active=True,
    )


async def test_fill_snapshot_flat_cancels_armed_protectives(db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    """成交后快照 rows 为空 → 同账号 ARMED 取消，审计 source=FILL_SNAPSHOT。"""
    patch_gateway_db(monkeypatch, db)

    async def noop(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(reconciliation_service_module, "write_broker_positions", noop)
    account_id = await _seed_sweep_account(db)
    protective_id = await _seed_sweep_protective(db, account_id)
    gateway = TradeGateway([], dry_run=True)
    fake = _SweepGateway(positions=[])
    try:
        await gateway._refresh_position_snapshot(account_id, {account_id: _sweep_session(account_id, fake)})
    finally:
        gateway._quote_redis.close()

    assert await _protective_status(db, protective_id) == "CANCELLED"
    audits = await _sweep_audits(db)
    assert [item["protective_id"] for item in audits] == [protective_id]
    assert audits[0]["source"] == po_service.AUTO_CANCEL_SOURCE_FILL_SNAPSHOT
    assert audits[0]["reason"] == po_service.AUTO_CANCEL_REASON_BROKER_FLAT_CONFIRMED


async def test_fill_snapshot_keeps_armed_when_scope_still_held(db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    patch_gateway_db(monkeypatch, db)

    async def noop(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(reconciliation_service_module, "write_broker_positions", noop)
    account_id = await _seed_sweep_account(db)
    protective_id = await _seed_sweep_protective(db, account_id, instance_id="inst-live")
    fake = _SweepGateway(
        positions=[
            {
                "InstrumentID": "rb2701",
                "PosiDirection": "2",
                "Position": "2",
                "TodayPosition": "0",
                "YdPosition": "2",
            }
        ]
    )
    gateway = TradeGateway([], dry_run=True)
    try:
        await gateway._refresh_position_snapshot(account_id, {account_id: _sweep_session(account_id, fake)})
    finally:
        gateway._quote_redis.close()

    assert await _protective_status(db, protective_id) == "ARMED"
    assert await _sweep_audits(db) == []


async def test_fill_snapshot_query_failure_does_not_cancel(db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    """查询失败绝不按 flat 处理：保护单保持 ARMED，不写 sweep 审计。"""
    patch_gateway_db(monkeypatch, db)
    account_id = await _seed_sweep_account(db)
    protective_id = await _seed_sweep_protective(db, account_id)
    fake = _SweepGateway(positions_error=RuntimeError("query timeout"))
    gateway = TradeGateway([], dry_run=True)
    try:
        await gateway._refresh_position_snapshot(account_id, {account_id: _sweep_session(account_id, fake)})
    finally:
        gateway._quote_redis.close()

    assert await _protective_status(db, protective_id) == "ARMED"
    assert await _sweep_audits(db) == []


async def test_fill_snapshot_partial_close_shrinks_manual_protective(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """部分平仓后成功快照 → 同 scope 手工保护单按剩余持仓缩量。"""
    patch_gateway_db(monkeypatch, db)

    async def noop(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(reconciliation_service_module, "write_broker_positions", noop)
    account_id = await _seed_sweep_account(db)
    pid = await _seed_sweep_protective(db, account_id, quantity="2")
    fake = _SweepGateway(
        positions=[
            {
                "InstrumentID": "rb2701",
                "PosiDirection": "2",
                "Position": "1",
                "TodayPosition": "0",
                "YdPosition": "1",
            }
        ]
    )
    gateway = TradeGateway([], dry_run=True)
    try:
        await gateway._refresh_position_snapshot(account_id, {account_id: _sweep_session(account_id, fake)})
    finally:
        gateway._quote_redis.close()

    assert await _protective_status(db, pid) == "ARMED"
    assert await _protective_quantity(db, pid) == Decimal("1")
    audits = await _quantity_sync_audits(db)
    assert [item["protective_id"] for item in audits] == [pid]
    assert audits[0]["before_quantity"] == "2"
    assert audits[0]["after_quantity"] == "1"
    assert audits[0]["source"] == po_service.AUTO_CANCEL_SOURCE_FILL_SNAPSHOT
    assert await _sweep_audits(db) == []


async def test_fill_snapshot_partial_close_keeps_other_contract_and_direction(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """scope 精确：只缩同账号同合约同方向，异合约/反方向不动。"""
    patch_gateway_db(monkeypatch, db)

    async def noop(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(reconciliation_service_module, "write_broker_positions", noop)
    account_id = await _seed_sweep_account(db)
    target = await _seed_sweep_protective(db, account_id, quantity="2")
    other_contract = await _seed_sweep_protective(db, account_id, contract="rb2705", quantity="2")
    other_direction = await _seed_sweep_protective(db, account_id, direction="SHORT", quantity="2")
    fake = _SweepGateway(
        positions=[
            {
                "InstrumentID": "rb2701",
                "PosiDirection": "2",
                "Position": "1",
                "TodayPosition": "0",
                "YdPosition": "1",
            },
            {
                "InstrumentID": "rb2705",
                "PosiDirection": "2",
                "Position": "2",
                "TodayPosition": "0",
                "YdPosition": "2",
            },
            {
                "InstrumentID": "rb2701",
                "PosiDirection": "3",
                "Position": "2",
                "TodayPosition": "0",
                "YdPosition": "2",
            },
        ]
    )
    gateway = TradeGateway([], dry_run=True)
    try:
        await gateway._refresh_position_snapshot(account_id, {account_id: _sweep_session(account_id, fake)})
    finally:
        gateway._quote_redis.close()

    assert await _protective_quantity(db, target) == Decimal("1")
    assert await _protective_quantity(db, other_contract) == Decimal("2")
    assert await _protective_quantity(db, other_direction) == Decimal("2")


async def test_fill_snapshot_partial_close_strategy_uses_instance_quantity(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """策略单按实例持仓缩量：账号持仓 5、实例 1 → 保护单缩到 1 而非 5。"""
    patch_gateway_db(monkeypatch, db)

    async def noop(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(reconciliation_service_module, "write_broker_positions", noop)
    account_id = await _seed_sweep_account(db)
    await _seed_instance_fill(db, instance_id="inst-sync", account_id=account_id, quantity="1")
    pid = await _seed_sweep_protective(db, account_id, instance_id="inst-sync", quantity="2")
    fake = _SweepGateway(
        positions=[
            {
                "InstrumentID": "rb2701",
                "PosiDirection": "2",
                "Position": "5",
                "TodayPosition": "0",
                "YdPosition": "5",
            }
        ]
    )
    gateway = TradeGateway([], dry_run=True)
    try:
        await gateway._refresh_position_snapshot(account_id, {account_id: _sweep_session(account_id, fake)})
    finally:
        gateway._quote_redis.close()

    assert await _protective_quantity(db, pid) == Decimal("1")


async def test_fill_snapshot_strategy_partial_close_shrinks_strategy_protective(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """策略部分平仓成交后快照回调 → 实例持仓减、策略保护单缩。

    实例持仓来自 trades 投影（与 live runtime 的 ownership 同源），
    本路径不改 ownership 表；这里断言成交投影减量后保护单按实例口径缩量。
    """
    patch_gateway_db(monkeypatch, db)

    async def noop(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(reconciliation_service_module, "write_broker_positions", noop)
    account_id = await _seed_sweep_account(db)
    await _seed_instance_fill(db, instance_id="inst-partial", account_id=account_id, quantity="2")
    await _seed_instance_close_fill(db, instance_id="inst-partial", account_id=account_id, quantity="1")
    pid = await _seed_sweep_protective(db, account_id, instance_id="inst-partial", quantity="2")
    fake = _SweepGateway(
        positions=[
            {
                "InstrumentID": "rb2701",
                "PosiDirection": "2",
                "Position": "5",
                "TodayPosition": "0",
                "YdPosition": "5",
            }
        ]
    )
    gateway = TradeGateway([], dry_run=True)
    try:
        await gateway._refresh_position_snapshot(account_id, {account_id: _sweep_session(account_id, fake)})
    finally:
        gateway._quote_redis.close()

    assert await _protective_quantity(db, pid) == Decimal("1")
    audits = await _quantity_sync_audits(db)
    assert [item["protective_id"] for item in audits] == [pid]
    assert audits[0]["before_quantity"] == "2"
    assert audits[0]["after_quantity"] == "1"


async def test_fill_snapshot_partial_close_defers_strategy_without_resync(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """会话未 resync：实例持仓不可信，策略单保持原量（fail-closed）。"""
    patch_gateway_db(monkeypatch, db)

    async def noop(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(reconciliation_service_module, "write_broker_positions", noop)
    account_id = await _seed_sweep_account(db)
    await _seed_instance_fill(db, instance_id="inst-pending", account_id=account_id, quantity="1")
    pid = await _seed_sweep_protective(db, account_id, instance_id="inst-pending", quantity="2")
    fake = _SweepGateway(
        positions=[
            {
                "InstrumentID": "rb2701",
                "PosiDirection": "2",
                "Position": "5",
                "TodayPosition": "0",
                "YdPosition": "5",
            }
        ]
    )
    gateway = TradeGateway([], dry_run=True)
    try:
        await gateway._refresh_position_snapshot(
            account_id,
            {account_id: _sweep_session(account_id, fake, resync_complete=False)},
        )
    finally:
        gateway._quote_redis.close()

    assert await _protective_quantity(db, pid) == Decimal("2")
    assert await _quantity_sync_audits(db) == []


async def test_protective_trigger_then_snapshot_syncs_other_armed(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """保护单触发成交后快照：同 scope 其它 ARMED 单收敛到剩余持仓。"""
    patch_gateway_db(monkeypatch, db)

    async def noop(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(reconciliation_service_module, "write_broker_positions", noop)
    account_id = await _seed_sweep_account(db)
    fired = await _seed_sweep_protective(db, account_id, quantity="2", status="FILLED")
    other = await _seed_sweep_protective(db, account_id, quantity="2")
    fake = _SweepGateway(
        positions=[
            {
                "InstrumentID": "rb2701",
                "PosiDirection": "2",
                "Position": "1",
                "TodayPosition": "0",
                "YdPosition": "1",
            }
        ]
    )
    gateway = TradeGateway([], dry_run=True)
    try:
        await gateway._refresh_position_snapshot(account_id, {account_id: _sweep_session(account_id, fake)})
    finally:
        gateway._quote_redis.close()

    assert await _protective_quantity(db, fired) == Decimal("2")
    assert await _protective_quantity(db, other) == Decimal("1")


async def test_fill_snapshot_failure_does_not_shrink_quantities(db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    """快照查询失败：不缩量、不写数量审计（保留旧数量等下一轮）。"""
    patch_gateway_db(monkeypatch, db)
    account_id = await _seed_sweep_account(db)
    pid = await _seed_sweep_protective(db, account_id, quantity="2")
    fake = _SweepGateway(positions_error=RuntimeError("query timeout"))
    gateway = TradeGateway([], dry_run=True)
    try:
        await gateway._refresh_position_snapshot(account_id, {account_id: _sweep_session(account_id, fake)})
    finally:
        gateway._quote_redis.close()

    assert await _protective_quantity(db, pid) == Decimal("2")
    assert await _quantity_sync_audits(db) == []


async def test_reconcile_snapshot_flat_cancels_armed_protectives(db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    """60s 周期对账成功拿到 flat 快照 → 同 scope ARMED 取消，审计来源对账。"""
    patch_gateway_db(monkeypatch, db)
    monkeypatch.setattr(broker_sync_module, "database", db)
    await _silence_redis(monkeypatch)
    account_id = await _seed_sweep_account(db)
    protective_id = await _seed_sweep_protective(db, account_id)
    fake = _SweepGateway(snapshot={"positions": [], "orders": [], "trades": []})
    session = _sweep_session(account_id, fake)
    gateway = TradeGateway([], dry_run=True)
    try:
        await gateway._reconcile_session(session)
    finally:
        gateway._quote_redis.close()

    assert session.reconciled is True
    assert await _protective_status(db, protective_id) == "CANCELLED"
    audits = await _sweep_audits(db)
    assert [item["protective_id"] for item in audits] == [protective_id]
    assert audits[0]["source"] == po_service.AUTO_CANCEL_SOURCE_RECONCILE_SNAPSHOT


async def test_reconcile_snapshot_failure_does_not_cancel(db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    patch_gateway_db(monkeypatch, db)
    monkeypatch.setattr(broker_sync_module, "database", db)
    await _silence_redis(monkeypatch)
    account_id = await _seed_sweep_account(db)
    protective_id = await _seed_sweep_protective(db, account_id)
    fake = _SweepGateway(snapshot=RuntimeError("session not ready"))
    session = _sweep_session(account_id, fake)
    gateway = TradeGateway([], dry_run=True)
    try:
        await gateway._reconcile_session(session)
    finally:
        gateway._quote_redis.close()

    assert session.reconciled is False
    assert await _protective_status(db, protective_id) == "ARMED"
    assert await _sweep_audits(db) == []


async def test_fill_snapshot_flat_keeps_newly_created_protective_within_grace(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """旧 flat 快照与刚创建保护单并发：宽限内保持，等下一轮快照再判断。"""
    patch_gateway_db(monkeypatch, db)

    async def noop(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(reconciliation_service_module, "write_broker_positions", noop)
    account_id = await _seed_sweep_account(db)
    protective_id = await _seed_sweep_protective(db, account_id, created_at=datetime.now(UTC))
    fake = _SweepGateway(positions=[])
    gateway = TradeGateway([], dry_run=True)
    try:
        await gateway._refresh_position_snapshot(account_id, {account_id: _sweep_session(account_id, fake)})
    finally:
        gateway._quote_redis.close()

    assert await _protective_status(db, protective_id) == "ARMED"
    assert await _sweep_audits(db) == []


async def test_fill_snapshot_none_rows_is_failure_not_flat(db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    """position_snapshot 返回 None 不是空持仓：按失败处理，不 sweep、不撤单。"""
    patch_gateway_db(monkeypatch, db)
    account_id = await _seed_sweep_account(db)
    protective_id = await _seed_sweep_protective(db, account_id)
    fake = _SweepGateway(positions_invalid=True)
    gateway = TradeGateway([], dry_run=True)
    try:
        await gateway._refresh_position_snapshot(account_id, {account_id: _sweep_session(account_id, fake)})
    finally:
        gateway._quote_redis.close()

    assert await _protective_status(db, protective_id) == "ARMED"
    assert await _sweep_audits(db) == []
    async with db.session() as session:
        rules = (
            (
                await session.execute(
                    select(models.RiskEvent.rule).where(models.RiskEvent.rule == tg_helpers.MANUAL_CLOSE_SNAPSHOT_STALE)
                )
            )
            .scalars()
            .all()
        )
    assert rules == [tg_helpers.MANUAL_CLOSE_SNAPSHOT_STALE]
