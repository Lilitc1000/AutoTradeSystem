"""交易域 API 测试（M3-a + P1 投影化）：REST 查询 + SSE 流。

路由即 async 函数——直接调用验证 payload（不绕 HTTP 栈）；
真 PG 由 db fixture 提供（未设置 ATS_TEST_DATABASE_URL 时自动跳过）。

P1 起持仓由 trades 推导——fixture 种子 Order+Trade（而非 Position 表）。
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from futures_trading.common.settings import settings
from futures_trading.trading.application import account_service as account_service_module
from futures_trading.trading.application.projections import trading_day_start
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.router import stream as stream_module
from futures_trading.trading.router import trading as trading_module

pytestmark = pytest.mark.asyncio


def _admin() -> models.WebUser:
    return models.WebUser(id=1, username="admin", password_hash="x", role="admin")


@pytest.fixture
async def trading_db():
    """建表 + 造交易域数据（trades 推导口径）；无 PG 时跳过。"""
    from tests.conftest import resolve_test_db_url

    url = resolve_test_db_url()
    from sqlalchemy import text

    from futures_trading.trading.infrastructure.persistence.base import Base

    db = Database(url)
    async with db.engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    # 今日交易日内的一笔成交（保证落在"今"桶）
    fill_ts = trading_day_start(datetime.now(UTC)) + timedelta(hours=1)
    async with db.session() as session:
        order = models.Order(
            order_id="o-1",
            idempotency_key="k-1",
            instance_id="i1",
            contract="rb2701",
            symbol="rb",
            direction="LONG",
            offset="OPEN",
            quantity=Decimal("3"),
            price_type="LIMIT",
            limit_price=Decimal("3050"),
            status="FILLED",
            filled_quantity=Decimal("3"),
            avg_fill_price=Decimal("3050"),
        )
        session.add(order)
        await session.flush()
        session.add(models.Trade(order_pk=order.id, quantity=Decimal("3"), price=Decimal("3050"), ts=fill_ts))
        session.add(
            models.DailyPnl(
                instance_id="i1",
                date=datetime(2026, 10, 20, tzinfo=UTC),
                realized=Decimal("1200"),
                unrealized=Decimal("-300"),
                equity=Decimal("101900"),
            )
        )
        await session.commit()
    yield db
    async with db.engine.begin() as conn:
        for table in reversed(Base.metadata.sorted_tables):
            await conn.execute(text(f'DELETE FROM "{table.name}"'))
    await db.dispose()


class TestTradingRouter:
    async def test_list_positions(self, trading_db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
        async def _no_broker(*_args):
            return [], None, False, False

        monkeypatch.setattr(trading_module, "database", trading_db)
        monkeypatch.setattr(trading_module, "_broker_position_snapshot", _no_broker)
        result = await trading_module.list_positions(_admin())
        assert len(result["positions"]) == 1
        pos = result["positions"][0]
        assert pos["contract"] == "rb2701"
        assert pos["quantity"] == "3"  # Decimal → str 保精度
        assert pos["direction"] == "LONG"
        assert pos["today_quantity"] == "3"  # P1 今夕拆分（成交落在今桶）
        assert result["source"] == "LOCAL"

    async def test_list_positions_prefers_broker_snapshot(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def _broker(*_args):
            return (
                [{
                    "id": 0, "account_id": 1, "instance_id": "broker",
                    "contract": "IF2612", "symbol": "IF", "direction": "LONG",
                    "quantity": "1", "today_quantity": "1", "yesterday_quantity": "0",
                    "avg_price": "3980", "updated_at": "2026-11-03T17:00:00+08:00",
                    "source": "BROKER",
                }],
                "2026-11-03T17:00:00+08:00", True, True,
            )

        monkeypatch.setattr(trading_module, "database", trading_db)
        monkeypatch.setattr(trading_module, "_broker_position_snapshot", _broker)
        result = await trading_module.list_positions(_admin(), account_id=1)
        assert result["source"] == "BROKER"
        assert result["positions"][0]["contract"] == "IF2612"
        assert result["broker_ok"] is True
        assert result["account_id"] == 1

    async def test_list_orders_filter_by_status(self, trading_db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(trading_module, "database", trading_db)
        result = await trading_module.list_orders(_admin(), status="filled", instance_id=None, limit=100)
        assert len(result["orders"]) == 1
        assert result["orders"][0]["status"] == "FILLED"

    async def test_account_summary_aggregate_does_not_use_single_row(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """P1-6：account_id=None 不得用单行 daily_pnl 冒充账号汇总。"""
        monkeypatch.setattr(trading_module, "database", trading_db)
        result = await trading_module.account_summary(_admin())
        assert result["aggregate"] is True
        assert result["pnl_date"] is None
        assert result["pnl_account_id"] is None
        assert result["daily_pnl_available"] is False
        assert result["pnl_scope"] == "aggregate"
        assert result["estimated"] is True
        assert result["equity"] != "101900"  # 单行快照不再被当作汇总
        assert result["position_count"] == 1

    async def test_account_summary_estimated_without_pnl(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """无日切时走本地估算（初始资金 + 浮动）。"""
        from sqlalchemy import text

        async with trading_db.engine.begin() as conn:
            await conn.execute(text("DELETE FROM daily_pnl"))
        monkeypatch.setattr(trading_module, "database", trading_db)
        result = await trading_module.account_summary(_admin())
        assert result["estimated"] is True
        assert Decimal(result["equity"]) > Decimal("0")


class TestAccountSummaryBalance:
    async def test_equity_uses_balance_not_available(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """W2-05：柜台快照 equity=Balance，available=Available。"""
        monkeypatch.setattr(trading_module, "database", trading_db)

        async def _broker_account(account_id: int):
            assert account_id == 318
            return (
                {
                    "Balance": "100000.00",
                    "Available": "80000.00",
                    "CurrMargin": "10000.00",
                    "CloseProfit": "1200.00",
                    "PositionProfit": "-300.00",
                },
                "2026-11-04T10:00:00+08:00",
            )

        monkeypatch.setattr(trading_module, "_broker_account_snapshot", _broker_account)
        result = await trading_module.account_summary(_admin(), account_id=318)
        assert result["equity"] == "100000"
        assert result["available"] == "80000"
        assert result["equity"] != result["available"]
        assert result["source"] == "BROKER"
        assert result["risk_ratio"] == "0.1"


class TestStreamRouter:
    async def test_rejects_unknown_channel(self) -> None:
        from fastapi import HTTPException

        with pytest.raises(HTTPException, match="不允许订阅"):
            await stream_module.stream(channels="internal.secret")

    async def test_rejects_empty_channels(self) -> None:
        from fastapi import HTTPException

        with pytest.raises(HTTPException, match="不能为空"):
            await stream_module.stream(channels="  ,  ")

    async def test_forwards_redis_message(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """SSE 生成器把 Redis 消息转为 data: JSON 行。"""

        class _FakePubsub:
            def __init__(self) -> None:
                self._sent = False

            async def subscribe(self, *_channels: str) -> None:
                return None

            async def get_message(self, ignore_subscribe_messages: bool = False, timeout: float | None = None):
                import asyncio

                if not self._sent:
                    self._sent = True
                    return {
                        "type": "message",
                        "channel": f"{settings.redis_key_prefix}:signal.outcome",
                        "data": '{"status": "EXECUTED"}',
                    }
                await asyncio.sleep(0.01)
                return None

            async def unsubscribe(self) -> None:
                return None

        class _FakeRedis:
            def pubsub(self) -> _FakePubsub:
                return _FakePubsub()

            async def close(self) -> None:
                return None

        monkeypatch.setattr(stream_module.redis, "from_url", lambda *_a, **_k: _FakeRedis())
        response = await stream_module.stream(channels="signal.outcome,trade.fill")
        line = await response.body_iterator.__anext__()
        payload = json.loads(line.removeprefix("data: ").strip())
        assert payload["channel"] == "signal.outcome"
        assert payload["payload"] == {"status": "EXECUTED"}


class TestAccountIsolation:
    async def _seed(self, db: Database) -> None:
        async with db.session() as session:
            for user_id in (101, 102):
                session.add(
                    models.WebUser(
                        id=user_id,
                        username=f"user-{user_id}",
                        password_hash="x",
                        role="user",
                    )
                )
            await session.flush()
            for account_id, owner_id in ((201, 101), (202, 102)):
                session.add(
                    models.TradeAccount(
                        id=account_id,
                        owner_id=owner_id,
                        name=f"acct-{account_id}",
                        broker_id="9999",
                        user_id=f"u-{account_id}",
                        encrypted_password="x",
                        md_front="tcp://md",
                        trade_front=f"tcp://td-{account_id}",
                    )
                )
            await session.flush()
            fill_ts = trading_day_start(datetime.now(UTC)) + timedelta(hours=1)
            for account_id, quantity in ((201, "2"), (202, "5")):
                order = models.Order(
                    order_id=f"iso-o-{account_id}",
                    idempotency_key=f"iso-k-{account_id}",
                    account_id=account_id,
                    instance_id=f"iso-i-{account_id}",
                    contract="rb2701",
                    symbol="rb",
                    direction="LONG",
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
                        account_id=account_id,
                        quantity=Decimal(quantity),
                        price=Decimal("3000"),
                        trade_id=f"iso-t-{account_id}",
                        ts=fill_ts,
                    )
                )
                session.add(
                    models.DailyPnl(
                        account_id=account_id,
                        instance_id=f"iso-i-{account_id}",
                        date=datetime(2026, 11, 2, tzinfo=UTC),
                        realized=Decimal("1"),
                        unrealized=Decimal("2"),
                        equity=Decimal("111111" if account_id == 201 else "222222"),
                    )
                )
                session.add(
                    models.Settlement(
                        account_id=account_id,
                        date=datetime(2026, 11, 2, tzinfo=UTC),
                        source=f"ctp:{account_id}",
                        diff_summary={"ok": True},
                    )
                )

    async def test_read_endpoints_filter_by_account(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await self._seed(trading_db)
        monkeypatch.setattr(trading_module, "database", trading_db)
        monkeypatch.setattr(account_service_module, "database", trading_db)

        async def _no_broker(*_args):
            return [], None, False, False

        def _user(user_id: int) -> models.WebUser:
            return models.WebUser(
                id=user_id,
                username=f"user-{user_id}",
                password_hash="x",
                role="user",
            )

        user_a = _user(101)
        monkeypatch.setattr(trading_module, "_broker_position_snapshot", _no_broker)
        positions_a = await trading_module.list_positions(user_a, account_id=201)
        assert [p["contract"] for p in positions_a["positions"]] == ["rb2701"]
        assert positions_a["positions"][0]["quantity"] == "2"

        orders_a = await trading_module.list_orders(
            user_a, status=None, instance_id=None, account_id=201, limit=100
        )
        assert [item["order_id"] for item in orders_a["orders"]] == ["iso-o-201"]

        trades_a = await trading_module.list_trades(user_a, account_id=201, limit=100)
        assert [item["trade_id"] for item in trades_a["trades"]] == ["iso-t-201"]
        assert all(item["account_id"] == 201 for item in trades_a["trades"])

        summary_a = await trading_module.account_summary(user_a, account_id=201)
        assert summary_a["equity"] == "111111"
        assert summary_a["pnl_account_id"] == 201

        settlements_a = await trading_module.list_settlements(
            user_a, account_id=201, limit=50
        )
        assert [item["account_id"] for item in settlements_a["settlements"]] == [201]

        # 普通用户跨 owner 查询 → 404（不得返回他人数据）
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as exc:
            await trading_module.list_orders(
                user_a, status=None, instance_id=None, account_id=202, limit=100
            )
        assert exc.value.status_code == 404

    async def test_reconciliation_status_per_account(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await self._seed(trading_db)
        monkeypatch.setattr(trading_module, "database", trading_db)
        prefix = settings.redis_key_prefix
        legacy_key = f"{prefix}:trade:reconcile"

        class _FakeRedis:
            def __init__(self, data: dict[str, str]) -> None:
                self.data = data

            async def get(self, key: str) -> str | None:
                return self.data.get(key)

            async def aclose(self) -> None:
                return None

        payload_a = {
            "ok": False,
            "status": "error",
            "checked_at": "2026-11-04T10:00:00+08:00",
            "position_diffs": ["A 持仓不一致"],
            "order_diffs": [],
            "trade_diffs": [],
        }
        payload_b = {
            "ok": True,
            "status": "ready",
            "checked_at": "2026-11-04T10:01:00+08:00",
            "position_diffs": [],
            "order_diffs": [],
            "trade_diffs": [],
        }
        fake = _FakeRedis(
            {
                f"{legacy_key}:201": json.dumps(payload_a, ensure_ascii=False),
                f"{legacy_key}:202": json.dumps(payload_b, ensure_ascii=False),
            }
        )
        import redis.asyncio as redis_async

        monkeypatch.setattr(redis_async, "from_url", lambda *_a, **_k: fake)
        status_a = await trading_module.reconciliation_status(_admin(), account_id=201)
        status_b = await trading_module.reconciliation_status(_admin(), account_id=202)
        assert status_a["status"] == "error"
        assert status_a["account_id"] == 201
        assert status_b["status"] == "ready"
        assert status_b["account_id"] == 202
        # A 失败不影响 B：两个键独立读取
        assert status_b["ok"] is True

        # 账号键缺失时才兼容读取旧全局键，并标注 source=legacy
        fake.data.pop(f"{legacy_key}:201")
        fake.data[legacy_key] = json.dumps(payload_b, ensure_ascii=False)
        legacy = await trading_module.reconciliation_status(_admin(), account_id=201)
        assert legacy["source"] == "legacy"
        assert legacy["status"] == "ready"


class TestAccountSummaryAggregation:
    """P1-6：account_id 明确时按账号下全部实例聚合，禁止单行冒充。"""

    async def _seed(self, db: Database, account_id: int = 501) -> None:
        async with db.session() as session:
            session.add(
                models.TradeAccount(
                    id=account_id,
                    name=f"agg-acct-{account_id}",
                    broker_id="9999",
                    user_id=f"agg-user-{account_id}",
                    encrypted_password="x",
                    md_front="tcp://md",
                    trade_front=f"tcp://td-{account_id}",
                )
            )
            await session.flush()
            for index, (realized, unrealized, equity) in enumerate(
                (("10", "30", "100000"), ("20", "40", "20000"))
            ):
                session.add(
                    models.DailyPnl(
                        account_id=account_id,
                        instance_id=f"agg-i-{index}",
                        date=datetime(2026, 11, 2, tzinfo=UTC),
                        realized=Decimal(realized),
                        unrealized=Decimal(unrealized),
                        equity=Decimal(equity),
                    )
                )

    async def test_account_summary_aggregates_all_instances(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await self._seed(trading_db)
        monkeypatch.setattr(trading_module, "database", trading_db)

        async def _no_broker_account(_account_id: int):
            return None, None

        monkeypatch.setattr(trading_module, "_broker_account_snapshot", _no_broker_account)
        result = await trading_module.account_summary(_admin(), account_id=501)
        assert result["equity"] == "120000"  # 100000 + 20000，不是任意单行
        assert result["realized"] == "30"  # 10 + 20
        assert result["unrealized"] == "70"  # 30 + 40
        assert result["pnl_instances"] == 2
        assert result["pnl_account_id"] == 501
        assert result["pnl_scope"] == "account"
        assert result["daily_pnl_available"] is True
        assert result["aggregate"] is False


class TestTradeAccountAttribution:
    """P1-2：订单 A + 成交 B 的不一致历史行不得同时出现在 A/B。"""

    @staticmethod
    async def _seed_mismatch(db: Database) -> None:
        async with db.session() as session:
            for account_id in (601, 602):
                session.add(
                    models.TradeAccount(
                        id=account_id,
                        name=f"attr-acct-{account_id}",
                        broker_id="9999",
                        user_id=f"attr-user-{account_id}",
                        encrypted_password="x",
                        md_front="tcp://md",
                        trade_front=f"tcp://td-{account_id}",
                    )
                )
            await session.flush()
            order = models.Order(
                order_id="attr-o-1",
                idempotency_key="attr-k-1",
                account_id=601,  # 订单归属 A
                instance_id="attr-i",
                contract="rb2701",
                symbol="rb",
                direction="LONG",
                offset="OPEN",
                quantity=Decimal("3"),
                price_type="LIMIT",
                limit_price=Decimal("3000"),
                status="FILLED",
                filled_quantity=Decimal("3"),
                avg_fill_price=Decimal("3000"),
            )
            session.add(order)
            await session.flush()
            session.add(
                models.Trade(
                    order_pk=order.id,
                    account_id=602,  # 成交归属 B（历史不一致行）
                    quantity=Decimal("3"),
                    price=Decimal("3000"),
                    trade_id="attr-t-1",
                    ts=trading_day_start(datetime.now(UTC)) + timedelta(hours=1),
                )
            )

    async def test_order_a_fill_b_only_belongs_to_b(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await self._seed_mismatch(trading_db)
        monkeypatch.setattr(trading_module, "database", trading_db)

        async def _no_broker(*_args):
            return [], None, False, False

        async def _no_broker_account(_account_id: int):
            return None, None

        monkeypatch.setattr(trading_module, "_broker_position_snapshot", _no_broker)
        monkeypatch.setattr(trading_module, "_broker_account_snapshot", _no_broker_account)

        trades_a = await trading_module.list_trades(_admin(), account_id=601, limit=100)
        trades_b = await trading_module.list_trades(_admin(), account_id=602, limit=100)
        assert [item["trade_id"] for item in trades_a["trades"]] == []
        assert [item["trade_id"] for item in trades_b["trades"]] == ["attr-t-1"]

        positions_a = await trading_module.list_positions(_admin(), account_id=601)
        positions_b = await trading_module.list_positions(_admin(), account_id=602)
        assert positions_a["positions"] == []
        assert len(positions_b["positions"]) == 1

        # account_summary 的成交投影同样按 coalesce 归属，A 不能看到 B 的成交。
        summary_a = await trading_module.account_summary(_admin(), account_id=601)
        summary_b = await trading_module.account_summary(_admin(), account_id=602)
        assert summary_a["position_count"] == 0
        assert summary_b["position_count"] == 1


class TestSettlementImportContract:
    """P1-4：新导入强制 account_id；历史 NULL 行只兼容读取。"""

    async def test_manual_import_models_require_account_id(self) -> None:
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            trading_module.SettlementImportIn(date=datetime.now(UTC), source="manual")
        with pytest.raises(ValidationError):
            trading_module.SettlementCtpIn(text="anything")
        with pytest.raises(ValidationError):
            trading_module.SettlementCsvIn(text="contract,direction\nrb2701,LONG\n")

    async def test_legacy_null_settlement_only_visible_in_unscoped_read(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async with trading_db.session() as session:
            session.add(
                models.TradeAccount(
                    id=701,
                    name="legacy-account",
                    broker_id="9999",
                    user_id="legacy-701",
                    encrypted_password="x",
                    md_front="tcp://md",
                    trade_front="tcp://td",
                )
            )
            await session.flush()
            session.add(
                models.Settlement(
                    account_id=None,
                    date=datetime(2026, 11, 2, tzinfo=UTC),
                    source="legacy-manual",
                    diff_summary={"legacy_all_accounts": True},
                )
            )
            session.add(
                models.Settlement(
                    account_id=701,
                    date=datetime(2026, 11, 2, tzinfo=UTC),
                    source="ctp:701",
                    diff_summary={"ok": True},
                )
            )
        monkeypatch.setattr(trading_module, "database", trading_db)
        scoped = await trading_module.list_settlements(_admin(), account_id=701, limit=50)
        assert [row["source"] for row in scoped["settlements"]] == ["ctp:701"]
        unscoped = await trading_module.list_settlements(_admin(), account_id=None, limit=50)
        assert {row["source"] for row in unscoped["settlements"]} == {
            "ctp:701",
            "legacy-manual",
        }
