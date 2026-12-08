"""应用层禁止锁仓测试（Wave 1-A W1-10）：柜台快照优先、本地投影回退。"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy import select

from futures_trading.trading.application.execution import lock_guard
from futures_trading.trading.application.execution.lock_guard import (
    LockedPositionError,
    ensure_no_locked_position,
)
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database

pytestmark = pytest.mark.asyncio


async def _account(db: Database) -> int:
    async with db.session() as session:
        account = models.TradeAccount(
            name="lock-account",
            broker_id="9999",
            user_id=f"lock-{datetime.now(UTC).timestamp()}",
            encrypted_password="x",
            app_id="",
            encrypted_auth_code="",
            md_front="tcp://a",
            trade_front="tcp://a",
        )
        session.add(account)
        await session.flush()
        return int(account.id)


async def _seed_long(db: Database, account_id: int, contract: str = "rb2701") -> None:
    async with db.session() as session:
        order = models.Order(
            order_id=f"lock-{account_id}-{contract}",
            idempotency_key=f"lock-{account_id}-{contract}",
            account_id=account_id,
            instance_id="manual",
            contract=contract,
            symbol="rb",
            direction="LONG",
            offset="OPEN",
            quantity=Decimal("2"),
            price_type="LIMIT",
            limit_price=Decimal("3000"),
            status="FILLED",
            filled_quantity=Decimal("2"),
            avg_fill_price=Decimal("3000"),
        )
        session.add(order)
        await session.flush()
        session.add(
            models.Trade(
                order_pk=order.id, quantity=Decimal("2"), price=Decimal("3000"),
                ts=datetime.now(UTC),
            )
        )


async def test_broker_snapshot_is_preferred(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_broker(_account_id: int):
        return [
            {"InstrumentID": "rb2701", "PosiDirection": "2", "Position": "1"}
        ], lock_guard.SNAPSHOT_OK

    monkeypatch.setattr(lock_guard, "broker_positions", fake_broker)
    with pytest.raises(LockedPositionError, match="锁仓"):
        await ensure_no_locked_position(
            account_id=1, contract="rb2701", direction="SHORT", offset="OPEN"
        )


async def test_local_projection_fallback_rejects_opposite_open(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(lock_guard, "database", db)

    async def no_broker(_account_id: int):
        return [], lock_guard.SNAPSHOT_MISSING

    monkeypatch.setattr(lock_guard, "broker_positions", no_broker)
    account_id = await _account(db)
    await _seed_long(db, account_id)
    with pytest.raises(LockedPositionError, match="已有反向持仓"):
        await ensure_no_locked_position(
            account_id=account_id, contract="rb2701", direction="SHORT", offset="OPEN"
        )
    # 同向加仓允许
    await ensure_no_locked_position(
        account_id=account_id, contract="rb2701", direction="LONG", offset="OPEN"
    )
    # 平仓允许
    await ensure_no_locked_position(
        account_id=account_id, contract="rb2701", direction="SHORT", offset="CLOSE"
    )


async def test_no_position_allows_open(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(lock_guard, "database", db)

    async def no_broker(_account_id: int):
        return [], lock_guard.SNAPSHOT_MISSING

    monkeypatch.setattr(lock_guard, "broker_positions", no_broker)
    account_id = await _account(db)
    await ensure_no_locked_position(
        account_id=account_id, contract="rb2701", direction="SHORT", offset="OPEN"
    )
    async with db.session() as session:
        count = len((await session.execute(select(models.Order))).scalars().all())
    assert count == 0


async def test_unreliable_snapshot_fails_closed(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-8：快照存在但 ok=false 时必须 fail-closed，不得当权威或静默回退。"""
    monkeypatch.setattr(lock_guard, "database", db)

    async def broken_snapshot(_account_id: int):
        return [], lock_guard.SNAPSHOT_UNRELIABLE

    monkeypatch.setattr(lock_guard, "broker_positions", broken_snapshot)
    account_id = await _account(db)
    with pytest.raises(LockedPositionError, match="快照不可靠"):
        await ensure_no_locked_position(
            account_id=account_id, contract="rb2701", direction="SHORT", offset="OPEN"
        )
    # 平仓不受影响
    await ensure_no_locked_position(
        account_id=account_id, contract="rb2701", direction="SHORT", offset="CLOSE"
    )


async def test_missing_snapshot_falls_back_and_logs_unreliable_source(
    db: Database, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """P1-8：完全缺失快照才回退本地，并记录来源不可靠。"""
    monkeypatch.setattr(lock_guard, "database", db)

    async def no_broker(_account_id: int):
        return [], lock_guard.SNAPSHOT_MISSING

    monkeypatch.setattr(lock_guard, "broker_positions", no_broker)
    account_id = await _account(db)
    await _seed_long(db, account_id)
    with (
        caplog.at_level("WARNING", logger=lock_guard.__name__),
        pytest.raises(LockedPositionError, match="来源不可靠"),
    ):
        await ensure_no_locked_position(
            account_id=account_id, contract="rb2701", direction="SHORT", offset="OPEN"
        )
    assert any("来源不可靠" in record.getMessage() for record in caplog.records)


async def test_broker_snapshot_ok_false_is_unreliable(monkeypatch: pytest.MonkeyPatch) -> None:
    """P1-8：Redis 快照 payload ok=false 解析为 unreliable（不是 available）。"""
    import redis.asyncio as redis_async

    class _FakeClient:
        async def get(self, _key: str) -> str:
            return '{"ok": false, "positions": []}'

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr(redis_async, "from_url", lambda *_a, **_kw: _FakeClient())
    rows, state = await lock_guard.broker_positions(1)
    assert rows == []
    assert state == lock_guard.SNAPSHOT_UNRELIABLE


async def test_bucket_warning_reconcile_allows_locked_position_detection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B8：今昨仓 warning 不阻断对账（ok=true），锁仓检查仍能命中柜台反向持仓。

    retest4 现场：本地 today/yesterday=0/1、柜台=1/0 被当成阻断差异，导致
    ``broker_ok=false``，反向开仓报“快照不可靠”而不是“已有反向持仓”。
    """
    from futures_trading.trading.application.execution.reconciliation import (
        BrokerPosition,
        reconcile,
    )

    report = reconcile(
        local_positions=[
            {
                "contract": "rb2701",
                "direction": "LONG",
                "quantity": "1",
                "today_quantity": "0",
                "yesterday_quantity": "1",
            }
        ],
        broker_positions=[
            BrokerPosition("rb2701", "LONG", Decimal("1"), Decimal("1"), Decimal("0"))
        ],
        local_orders=[],
        broker_orders=[],
        local_trades=[],
        broker_trades=[],
    )
    assert report.ok
    assert report.position_warnings
    assert not report.position_diffs

    async def broker_snapshot_ok(_account_id: int):
        return [
            {
                "InstrumentID": "rb2701",
                "PosiDirection": "2",
                "Position": "1",
                "TodayPosition": "1",
                "YdPosition": "0",
            }
        ], lock_guard.SNAPSHOT_OK

    monkeypatch.setattr(lock_guard, "broker_positions", broker_snapshot_ok)
    with pytest.raises(LockedPositionError, match="已有反向持仓"):
        await ensure_no_locked_position(
            account_id=1, contract="rb2701", direction="SHORT", offset="OPEN"
        )


async def _seed_fill(
    db: Database,
    account_id: int,
    *,
    instance_id: str,
    direction: str,
    offset: str,
    quantity: str,
    tag: str,
) -> None:
    """追加一笔指定实例/方向的成交（订单号按 tag 唯一）。"""
    async with db.session() as session:
        order = models.Order(
            order_id=f"lock-{tag}",
            idempotency_key=f"lock-{tag}",
            account_id=account_id,
            instance_id=instance_id,
            contract="rb2701",
            symbol="rb",
            direction=direction,
            offset=offset,
            quantity=Decimal(quantity),
            price_type="LIMIT",
            limit_price=Decimal("3000"),
            status="FILLED",
            filled_quantity=Decimal(quantity),
            avg_fill_price=Decimal("3000"),
        )
        session.add(order)
        await session.flush()
        session.add(
            models.Trade(
                order_pk=order.id,
                quantity=Decimal(quantity),
                price=Decimal("3000"),
                ts=datetime.now(UTC),
            )
        )


async def test_local_positions_nets_cross_instance_for_lock_check(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """柜台缺失时反锁检查用账号级投影：保护单实例平仓后不得残留反向腿。"""
    monkeypatch.setattr(lock_guard, "database", db)

    async def no_broker(_account_id: int):
        return [], lock_guard.SNAPSHOT_MISSING

    monkeypatch.setattr(lock_guard, "broker_positions", no_broker)
    account_id = await _account(db)
    await _seed_fill(
        db, account_id, instance_id="strategy-a",
        direction="LONG", offset="OPEN", quantity="2", tag="a-open",
    )
    await _seed_fill(
        db, account_id, instance_id="protective",
        direction="SHORT", offset="CLOSE", quantity="2", tag="p-close",
    )
    assert await lock_guard.local_positions(account_id) == []
    # 账户已平仓：反向开仓不应被本地投影误判为锁仓。
    await ensure_no_locked_position(
        account_id=account_id, contract="rb2701", direction="SHORT", offset="OPEN"
    )


async def test_local_positions_uses_coalesce_owner_for_mismatched_trade(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """锁仓检查账号过滤用 coalesce(Trade.account_id, Order.account_id)。"""
    monkeypatch.setattr(lock_guard, "database", db)
    async with db.session() as session:
        accounts = []
        for suffix in ("a", "b"):
            account = models.TradeAccount(
                name=f"lock-coalesce-{suffix}",
                broker_id="9999",
                user_id=f"lkc-{suffix}-{int(datetime.now(UTC).timestamp())}",
                encrypted_password="x",
                app_id="",
                encrypted_auth_code="",
                md_front="tcp://a",
                trade_front="tcp://a",
            )
            session.add(account)
            accounts.append(account)
        await session.flush()
        order_owner, trade_owner = (int(account.id) for account in accounts)
        order = models.Order(
            order_id="lock-mismatch",
            idempotency_key="lock-mismatch",
            account_id=order_owner,
            instance_id="manual",
            contract="rb2701",
            symbol="rb",
            direction="LONG",
            offset="OPEN",
            quantity=Decimal("2"),
            price_type="LIMIT",
            limit_price=Decimal("3000"),
            status="FILLED",
            filled_quantity=Decimal("2"),
            avg_fill_price=Decimal("3000"),
        )
        session.add(order)
        await session.flush()
        session.add(
            models.Trade(
                order_pk=order.id,
                account_id=trade_owner,
                quantity=Decimal("2"),
                price=Decimal("3000"),
                ts=datetime.now(UTC),
            )
        )
        await session.flush()

    assert await lock_guard.local_positions(order_owner) == []
    positions = await lock_guard.local_positions(trade_owner)
    assert [(p.contract, p.direction, p.quantity) for p in positions] == [
        ("rb2701", "LONG", Decimal("2"))
    ]

    async def no_broker(_account_id: int):
        return [], lock_guard.SNAPSHOT_MISSING

    monkeypatch.setattr(lock_guard, "broker_positions", no_broker)
    # 订单账号无持仓 → 反向开仓放行；成交账号持多 2 手 → 反向开仓被拒。
    await ensure_no_locked_position(
        account_id=order_owner, contract="rb2701", direction="SHORT", offset="OPEN"
    )
    with pytest.raises(LockedPositionError):
        await ensure_no_locked_position(
            account_id=trade_owner, contract="rb2701", direction="SHORT", offset="OPEN"
        )
