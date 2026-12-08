"""O4-D 硬切后的手动下单 API 边界测试。

手动 OPEN 的 outbox/幂等/审计落地见 ``test_manual_order_outbox.py``（真实 PG）。
本文件只覆盖无需真实下单的边界：参数校验、CLOSE 一律 409、柜台快照新鲜度
门控、反向开仓锁仓守卫与路由契约。
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from futures_trading.trading.application.execution import broker_position_snapshot, lock_guard
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.router import manual_order as manual_module

pytestmark = pytest.mark.asyncio


def _manual_order(**kwargs: Any) -> manual_module.ManualOrderIn:
    """构造手动单；P2-02 起 account_id 必填，默认用测试账号 1。"""
    kwargs.setdefault("account_id", 1)
    return manual_module.ManualOrderIn(**kwargs)


def _fake_account(
    account_id: int, *, environment: str = "SIM", broker_id: str = "9999"
) -> models.TradeAccount:
    return models.TradeAccount(
        id=account_id,
        owner_id=1,
        name=f"acct-{account_id}",
        broker_id=broker_id,
        environment=environment,
        user_id=f"ctp-{account_id}",
        encrypted_password="x",
        app_id="",
        encrypted_auth_code="",
        md_front="tcp://md",
        trade_front="tcp://td",
    )


async def _seed_account(
    db: Database, *, direction: str = "LONG", quantity: str = "2"
) -> tuple[int, models.WebUser]:
    """造一个带 owner 的激活账号 + 期货持仓（锁仓校验用）。"""
    async with db.session() as session:
        owner = models.WebUser(
            username=f"lock-{datetime.now(UTC).timestamp()}", password_hash="x"
        )
        session.add(owner)
        await session.flush()
        account = models.TradeAccount(
            owner_id=owner.id,
            name="lock-account",
            broker_id="9999",
            user_id=f"lock-{owner.id}",
            encrypted_password="x",
            app_id="",
            encrypted_auth_code="",
            md_front="tcp://a",
            trade_front="tcp://a",
            is_active=True,
        )
        session.add(account)
        await session.flush()
        order = models.Order(
            order_id=f"lock-order-{account.id}",
            idempotency_key=f"lock-order-{account.id}",
            account_id=account.id,
            instance_id="manual",
            contract="rb2701",
            symbol="rb",
            direction=direction,
            offset="OPEN",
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
        user = models.WebUser(id=owner.id, username=owner.username, password_hash="x")
        return int(account.id), user


# ------------------------------------------------------------------ 参数校验


async def test_unknown_contract_rejected() -> None:
    with pytest.raises(HTTPException) as exc_info:
        await manual_module.place_manual_order(
            _manual_order(contract="zz9999", direction="LONG", quantity=1),
            models.WebUser(id=1, username="admin", password_hash="x"),
        )
    assert exc_info.value.status_code == 400


async def test_limit_without_price_rejected() -> None:
    with pytest.raises(HTTPException) as exc_info:
        await manual_module.place_manual_order(
            _manual_order(
                contract="rb2701", direction="LONG", quantity=1, price_type="LIMIT"
            ),
            models.WebUser(id=1, username="admin", password_hash="x"),
        )
    assert exc_info.value.status_code == 400


async def test_market_with_price_rejected() -> None:
    with pytest.raises(HTTPException) as exc_info:
        await manual_module.place_manual_order(
            _manual_order(
                contract="rb2701",
                direction="LONG",
                quantity=1,
                price_type="MARKET",
                limit_price=Decimal("3000"),
            ),
            models.WebUser(id=1, username="admin", password_hash="x"),
        )
    assert exc_info.value.status_code == 400


# ------------------------------------------------------------------ CLOSE 硬切


@pytest.mark.parametrize("offset", ["CLOSE", "CLOSE_TODAY", "CLOSE_YESTERDAY"])
async def test_legacy_close_is_409_without_side_effects(
    db: Database, monkeypatch: pytest.MonkeyPatch, offset: str
) -> None:
    """O4-D：CLOSE* 在 audit/outbox/快照之前 409，零副作用。"""
    monkeypatch.setattr(manual_module, "database", db)
    async with db.session() as session:
        session.add(models.WebUser(id=1, username="manual-owner", password_hash="x"))
        await session.flush()
        session.add(_fake_account(1))
        await session.flush()

    with pytest.raises(HTTPException) as exc_info:
        await manual_module.place_manual_order(
            _manual_order(
                contract="rb2701",
                direction="SHORT",
                offset=offset,
                quantity=1,
                limit_price=Decimal("3067"),
            ),
            models.WebUser(id=1, username="manual-owner", password_hash="x"),
        )

    assert exc_info.value.status_code == 409
    detail = str(exc_info.value.detail)
    assert "LEGACY_CLOSE_DISABLED" in detail
    assert "/api/trading/close-tasks" in detail
    async with db.session() as session:
        assert (await session.execute(select(models.AuditLog))).scalars().all() == []
        assert (await session.execute(select(models.OrderOutbox))).scalars().all() == []


# ------------------------------------------------------------------ 快照门控


class TestBrokerSnapshotFreshness:
    """W2-13：快照 ok/checked_at/新鲜度门控（直接测 Redis 读取逻辑）。"""

    class _FakeRedis:
        def __init__(self, values: dict[str, str | None]) -> None:
            self.values = values

        async def get(self, key: str) -> str | None:
            for suffix, value in self.values.items():
                if key.endswith(suffix):
                    return value
            return None

        async def aclose(self) -> None:
            return None

    def _patch_redis(
        self,
        monkeypatch: pytest.MonkeyPatch,
        broker_raw: str | None,
        *,
        reconcile_ok: bool | None = True,
    ) -> None:
        import redis.asyncio as redis_async

        values: dict[str, str | None] = {":trade:broker_positions:1": broker_raw}
        if reconcile_ok is not None:
            values[":trade:reconcile:1"] = json.dumps({"ok": reconcile_ok})
        fake = self._FakeRedis(values)
        monkeypatch.setattr(redis_async, "from_url", lambda *_a, **_k: fake)

    async def test_fresh_ok_snapshot_is_usable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._patch_redis(
            monkeypatch,
            json.dumps(
                {
                    "ok": True,
                    "checked_at": datetime.now(UTC).isoformat(),
                    "positions": [
                        {
                            "InstrumentID": "rb2701",
                            "PosiDirection": "2",
                            "Position": "3",
                            "TodayPosition": "1",
                            "YdPosition": "2",
                        }
                    ],
                }
            ),
        )
        snapshot = await broker_position_snapshot.read_broker_positions(1)
        assert snapshot.state == broker_position_snapshot.SNAPSHOT_OK
        assert snapshot.checked_at is not None
        assert [
            (p.contract, p.today_quantity, p.yesterday_quantity)
            for p in snapshot.positions
        ] == [("rb2701", Decimal("1"), Decimal("2"))]

    async def test_missing_snapshot_is_not_usable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._patch_redis(monkeypatch, None)
        snapshot = await broker_position_snapshot.read_broker_positions(1)
        assert snapshot.state == broker_position_snapshot.SNAPSHOT_MISSING

    async def test_stale_snapshot_is_not_usable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stale = datetime.now(UTC) - timedelta(
            seconds=broker_position_snapshot.BROKER_SNAPSHOT_MAX_AGE_SECONDS + 1
        )
        self._patch_redis(
            monkeypatch,
            json.dumps({"ok": True, "checked_at": stale.isoformat(), "positions": []}),
        )
        snapshot = await broker_position_snapshot.read_broker_positions(1)
        assert snapshot.state == broker_position_snapshot.SNAPSHOT_STALE
        assert "过期" in snapshot.detail

    async def test_not_ok_snapshot_is_not_usable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._patch_redis(
            monkeypatch,
            json.dumps(
                {
                    "ok": False,
                    "checked_at": datetime.now(UTC).isoformat(),
                    "positions": [],
                }
            ),
        )
        snapshot = await broker_position_snapshot.read_broker_positions(1)
        assert snapshot.state == broker_position_snapshot.SNAPSHOT_UNRELIABLE

    async def test_missing_checked_at_is_not_usable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._patch_redis(monkeypatch, json.dumps({"ok": True, "positions": []}))
        snapshot = await broker_position_snapshot.read_broker_positions(1)
        assert snapshot.state == broker_position_snapshot.SNAPSHOT_UNRELIABLE
        assert "checked_at" in snapshot.detail

    async def test_corrupt_snapshot_is_not_usable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._patch_redis(monkeypatch, "{not-json")
        snapshot = await broker_position_snapshot.read_broker_positions(1)
        assert snapshot.state == broker_position_snapshot.SNAPSHOT_UNRELIABLE

    async def test_reconcile_failure_makes_snapshot_unusable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """W2-13：最近一次对账失败时，旧快照不得继续放行平仓。"""
        self._patch_redis(
            monkeypatch,
            json.dumps(
                {
                    "ok": True,
                    "checked_at": datetime.now(UTC).isoformat(),
                    "positions": [],
                }
            ),
            reconcile_ok=False,
        )
        snapshot = await broker_position_snapshot.read_broker_positions(1)
        assert snapshot.state == broker_position_snapshot.SNAPSHOT_UNRELIABLE
        assert "对账未通过" in snapshot.detail

    async def test_missing_reconcile_state_makes_snapshot_unusable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """W2-13：账号级对账状态缺失（同步停止/过期）同样 fail-closed。"""
        self._patch_redis(
            monkeypatch,
            json.dumps(
                {
                    "ok": True,
                    "checked_at": datetime.now(UTC).isoformat(),
                    "positions": [],
                }
            ),
            reconcile_ok=None,
        )
        snapshot = await broker_position_snapshot.read_broker_positions(1)
        assert snapshot.state == broker_position_snapshot.SNAPSHOT_UNRELIABLE
        assert "对账状态不可用" in snapshot.detail


# ------------------------------------------------------------------ 锁仓守卫


class TestManualLockGuard:
    """决策 B：手动入口已有反向持仓时拒绝反向开仓。"""

    async def test_opposite_open_rejected(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(manual_module, "database", db)
        monkeypatch.setattr(lock_guard, "database", db)

        async def no_broker(_account_id: int):
            return [], lock_guard.SNAPSHOT_MISSING

        monkeypatch.setattr(lock_guard, "broker_positions", no_broker)

        account_id, user = await _seed_account(db, direction="LONG", quantity="2")
        with pytest.raises(HTTPException) as exc_info:
            await manual_module.place_manual_order(
                _manual_order(
                    account_id=account_id,
                    contract="rb2701",
                    direction="SHORT",
                    offset="OPEN",
                    quantity=1,
                    limit_price=Decimal("3000"),
                ),
                user,
            )
        assert exc_info.value.status_code == 409
        assert "锁仓" in str(exc_info.value.detail)
        assert "已有反向持仓" in str(exc_info.value.detail)
        async with db.session() as session:
            assert (await session.execute(select(models.OrderOutbox))).scalars().all() == []
