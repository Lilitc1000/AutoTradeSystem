"""交易路由：账户隔离与 scope 默认值用例。"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from futures_trading.common.settings import settings
from futures_trading.trading.application.account import service as account_service_module
from futures_trading.trading.application.execution.projections import trading_day_start
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.router import account_summary as account_summary_module
from futures_trading.trading.router import orders as orders_module
from futures_trading.trading.router import positions as positions_module
from futures_trading.trading.router import reconciliation as reconciliation_module
from futures_trading.trading.router import settlements as settlements_module
from futures_trading.trading.router import trades as trades_module
from futures_trading.trading.router import trading_shared
from tests.support.trades import seed_filled_order

from ._trading_router_support import (
    _admin,
)
from ._trading_router_support import (
    trading_db as trading_db,
)

pytestmark = pytest.mark.asyncio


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
                await seed_filled_order(
                    session,
                    account_id=account_id,
                    instance_id=f"iso-i-{account_id}",
                    order_id=f"iso-o-{account_id}",
                    idempotency_key=f"iso-k-{account_id}",
                    trade_id=f"iso-t-{account_id}",
                    ts=fill_ts,
                    quantity=quantity,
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
        monkeypatch.setattr(trading_shared, "database", trading_db)
        monkeypatch.setattr(account_service_module, "database", trading_db)

        async def _no_broker(*_args):
            return [], None, False, False, None

        def _user(user_id: int) -> models.WebUser:
            return models.WebUser(
                id=user_id,
                username=f"user-{user_id}",
                password_hash="x",
                role="user",
            )

        user_a = _user(101)
        monkeypatch.setattr(positions_module, "_broker_position_snapshot", _no_broker)
        positions_a = await positions_module.list_positions(user_a, account_id=201)
        assert [p["contract"] for p in positions_a["positions"]] == ["rb2701"]
        assert positions_a["positions"][0]["quantity"] == "2"

        orders_a = await orders_module.list_orders(user_a, status=None, instance_id=None, account_id=201, limit=100)
        assert [item["order_id"] for item in orders_a["orders"]] == ["iso-o-201"]

        trades_a = await trades_module.list_trades(user_a, account_id=201, limit=100)
        assert [item["trade_id"] for item in trades_a["trades"]] == ["iso-t-201"]
        assert all(item["account_id"] == 201 for item in trades_a["trades"])

        summary_a = await account_summary_module.account_summary(user_a, account_id=201)
        assert summary_a["equity"] == "111111"
        assert summary_a["pnl_account_id"] == 201

        settlements_a = await settlements_module.list_settlements(user_a, account_id=201, limit=50)
        assert [item["account_id"] for item in settlements_a["settlements"]] == [201]

        # 普通用户跨 owner 查询 → 404（不得返回他人数据）
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as exc:
            await orders_module.list_orders(user_a, status=None, instance_id=None, account_id=202, limit=100)
        assert exc.value.status_code == 404

    async def test_reconciliation_status_per_account(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await self._seed(trading_db)
        monkeypatch.setattr(trading_shared, "database", trading_db)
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
        status_a = await reconciliation_module.reconciliation_status(_admin(), account_id=201)
        status_b = await reconciliation_module.reconciliation_status(_admin(), account_id=202)
        assert status_a["status"] == "error"
        assert status_a["account_id"] == 201
        assert status_b["status"] == "ready"
        assert status_b["account_id"] == 202
        # A 失败不影响 B：两个键独立读取
        assert status_b["ok"] is True

        # 旧 payload 没有新字段 → 字段仍返回默认值
        for key in (
            "error_class",
            "last_sync_at",
            "last_success_at",
            "next_retry_at",
            "external_orders",
            "external_trades",
            "backfill_stats",
        ):
            assert key in status_a
            assert status_a[key] is None
        assert status_a["retry_count"] == 0

        # 新 payload 字段按账号透传（每账号独立）
        payload_b_new = {
            **payload_b,
            "error_class": "EXTERNAL_BACKFILL",
            "last_sync_at": "2026-11-14T02:00:00+00:00",
            "last_success_at": "2026-11-14T02:00:00+00:00",
            "retry_count": 0,
            "next_retry_at": None,
            "external_orders": 1,
            "external_trades": 2,
            "backfill_stats": {
                "orders": 1,
                "external_orders": 1,
                "trades": 2,
                "external_trades": 2,
            },
        }
        fake.data[f"{legacy_key}:202"] = json.dumps(payload_b_new, ensure_ascii=False)
        status_b_new = await reconciliation_module.reconciliation_status(_admin(), account_id=202)
        assert status_b_new["error_class"] == "EXTERNAL_BACKFILL"
        assert status_b_new["last_sync_at"] == "2026-11-14T02:00:00+00:00"
        assert status_b_new["last_success_at"] == "2026-11-14T02:00:00+00:00"
        assert status_b_new["retry_count"] == 0
        assert status_b_new["external_orders"] == 1
        assert status_b_new["external_trades"] == 2
        assert status_b_new["backfill_stats"]["external_trades"] == 2

        # 账号键缺失时才回源读取旧全局键，并标注 source=legacy
        fake.data.pop(f"{legacy_key}:201")
        fake.data[legacy_key] = json.dumps(payload_b, ensure_ascii=False)
        legacy = await reconciliation_module.reconciliation_status(_admin(), account_id=201)
        assert legacy["source"] == "legacy"
        assert legacy["status"] == "ready"
        # 旧全局 payload 同样补齐新字段
        assert legacy["error_class"] is None
        assert legacy["retry_count"] == 0

        # 聚合视图顶层也带新字段，明细仍逐账号独立
        aggregate = await reconciliation_module.reconciliation_status(
            _admin(), account_id=None, owner_id=None, aggregate=True
        )
        assert aggregate["accounts"]["202"]["external_trades"] == 2
        assert aggregate["error_class"] == "EXTERNAL_BACKFILL"
        assert aggregate["external_trades"] == 2
        assert aggregate["retry_count"] == 0
        assert aggregate["backfill_stats"] is None
        assert aggregate["block"] is False

    async def test_reconciliation_degraded_global_overrides_account_ok(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """全局预检 degraded 不能被账号级旧 ok=true 掩盖。"""
        await self._seed(trading_db)
        monkeypatch.setattr(trading_shared, "database", trading_db)
        prefix = settings.redis_key_prefix
        legacy_key = f"{prefix}:trade:reconcile"

        class _FakeRedis:
            def __init__(self, data: dict[str, str]) -> None:
                self.data = data

            async def get(self, key: str) -> str | None:
                return self.data.get(key)

            async def aclose(self) -> None:
                return None

        degraded = {
            "ok": False,
            "status": "degraded",
            "checked_at": "2026-11-14T02:00:00+00:00",
            "error": "DB SELECT 1 失败: connection refused",
            "error_class": "LOCAL_DB",
            "block": True,
            "last_sync_at": "2026-11-14T02:00:00+00:00",
            "last_success_at": None,
            "retry_count": 1,
            "next_retry_at": "2026-11-14T02:00:10+00:00",
            "failures": [{"error_class": "LOCAL_DB", "message": "DB SELECT 1 失败"}],
        }
        account_ok = {
            "ok": True,
            "status": "ready",
            "checked_at": "2026-11-14T01:59:00+00:00",
            "position_diffs": [],
            "order_diffs": [],
            "trade_diffs": [],
            "error_class": "NONE",
            "block": False,
        }
        fake = _FakeRedis(
            {
                f"{legacy_key}:202": json.dumps(account_ok, ensure_ascii=False),
                legacy_key: json.dumps(degraded, ensure_ascii=False),
            }
        )
        import redis.asyncio as redis_async

        monkeypatch.setattr(redis_async, "from_url", lambda *_a, **_k: fake)

        single = await reconciliation_module.reconciliation_status(_admin(), account_id=202)
        assert single["ok"] is False
        assert single["status"] == "degraded"
        assert single["error_class"] == "LOCAL_DB"
        assert single["block"] is True
        assert single["account_id"] == 202
        assert single["source"] == "account"

        aggregated = await reconciliation_module.reconciliation_status(
            _admin(), account_id=None, owner_id=None, aggregate=True
        )
        assert aggregated["ok"] is False
        assert aggregated["status"] == "degraded"
        assert aggregated["error_class"] == "LOCAL_DB"
        assert aggregated["block"] is True
        assert aggregated["retry_count"] == 1
        # 账号明细保留原值（不被改写），但顶层整体已降级
        assert aggregated["accounts"]["202"]["ok"] is True
        assert aggregated["legacy"]["status"] == "degraded"

    @pytest.mark.parametrize("raw", ["[]", '"x"', "123", "null", "not-json", ""])
    async def test_reconciliation_non_dict_payload_returns_unknown(
        self,
        trading_db: Database,
        monkeypatch: pytest.MonkeyPatch,
        raw: str,
    ) -> None:
        """Redis 里非 dict/非法 JSON 按 unknown 返回，不 500。"""
        await self._seed(trading_db)
        monkeypatch.setattr(trading_shared, "database", trading_db)
        prefix = settings.redis_key_prefix
        legacy_key = f"{prefix}:trade:reconcile"

        class _FakeRedis:
            def __init__(self, data: dict[str, str]) -> None:
                self.data = data

            async def get(self, key: str) -> str | None:
                return self.data.get(key)

            async def aclose(self) -> None:
                return None

        fake = _FakeRedis({f"{legacy_key}:202": raw})
        import redis.asyncio as redis_async

        monkeypatch.setattr(redis_async, "from_url", lambda *_a, **_k: fake)

        status = await reconciliation_module.reconciliation_status(_admin(), account_id=202)
        assert status["ok"] is False
        assert status["status"] == "unknown"
        assert status["error_class"] is None
        assert status["block"] is None
        assert status["account_id"] == 202

        # 聚合视图同样不得抛异常/500
        aggregated = await reconciliation_module.reconciliation_status(
            _admin(), account_id=None, owner_id=None, aggregate=True
        )
        assert aggregated["ok"] is False
        assert aggregated["status"] in {"unknown", "error"}


class TestAccountScopeDefaults:
    """列表默认只返回当前用户自有账号，显式筛选才扩到他人/全量。"""

    async def _seed(self, db: Database) -> None:
        async with db.session() as session:
            session.add_all(
                [
                    models.WebUser(id=1, username="admin-scope", password_hash="x", role="admin"),
                    models.WebUser(id=101, username="scope-a", password_hash="x", role="user"),
                    models.WebUser(id=102, username="scope-b", password_hash="x", role="user"),
                ]
            )
            await session.flush()
            for account_id, owner_id in ((211, 1), (212, 101), (213, 102)):
                session.add(
                    models.TradeAccount(
                        id=account_id,
                        owner_id=owner_id,
                        name=f"scope-acct-{account_id}",
                        broker_id="9999",
                        user_id=f"scope-user-{account_id}",
                        encrypted_password="x",
                        md_front="tcp://md",
                        trade_front=f"tcp://td-{account_id}",
                    )
                )
            await session.flush()
            for account_id in (211, 212, 213):
                session.add(
                    models.Order(
                        order_id=f"scope-o-{account_id}",
                        idempotency_key=f"scope-k-{account_id}",
                        account_id=account_id,
                        instance_id=f"scope-i-{account_id}",
                        contract="rb2701",
                        symbol="rb",
                        direction="LONG",
                        offset="OPEN",
                        quantity=Decimal("1"),
                        price_type="LIMIT",
                        limit_price=Decimal("3000"),
                        status="FILLED",
                        filled_quantity=Decimal("1"),
                        avg_fill_price=Decimal("3000"),
                    )
                )

    async def test_admin_defaults_to_own_accounts(self, trading_db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
        await self._seed(trading_db)
        monkeypatch.setattr(trading_shared, "database", trading_db)
        monkeypatch.setattr(account_service_module, "database", trading_db)
        result = await orders_module.list_orders(_admin(), status=None, instance_id=None, limit=100)
        assert [order["order_id"] for order in result["orders"]] == ["scope-o-211"]
        assert result["scope"] == "self"
        assert result["owner_id"] == 1
        assert result["aggregate"] is False

    async def test_admin_explicit_owner_expands_scope(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await self._seed(trading_db)
        monkeypatch.setattr(trading_shared, "database", trading_db)
        monkeypatch.setattr(account_service_module, "database", trading_db)
        result = await orders_module.list_orders(_admin(), status=None, instance_id=None, owner_id=101, limit=100)
        assert [order["order_id"] for order in result["orders"]] == ["scope-o-212"]
        assert result["scope"] == "owner"
        assert result["owner_id"] == 101

    async def test_admin_explicit_other_account_is_allowed(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await self._seed(trading_db)
        monkeypatch.setattr(trading_shared, "database", trading_db)
        monkeypatch.setattr(account_service_module, "database", trading_db)
        result = await orders_module.list_orders(_admin(), status=None, instance_id=None, account_id=212, limit=100)
        assert [order["order_id"] for order in result["orders"]] == ["scope-o-212"]
        assert result["scope"] == "account"
        assert result["owner_id"] == 101

    async def test_admin_aggregate_is_explicit_only(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await self._seed(trading_db)
        monkeypatch.setattr(trading_shared, "database", trading_db)
        monkeypatch.setattr(account_service_module, "database", trading_db)
        result = await orders_module.list_orders(_admin(), status=None, instance_id=None, aggregate=True, limit=100)
        assert result["aggregate"] is True
        assert result["scope"] == "aggregate"
        # trading_db fixture 预置的 o-1（无 account_id）也在全量视图中。
        assert {order["order_id"] for order in result["orders"]} == {
            "o-1",
            "scope-o-211",
            "scope-o-212",
            "scope-o-213",
        }

    async def test_normal_user_owner_filter_is_403(self, trading_db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
        from fastapi import HTTPException

        await self._seed(trading_db)
        monkeypatch.setattr(trading_shared, "database", trading_db)
        monkeypatch.setattr(account_service_module, "database", trading_db)
        user_a = models.WebUser(id=101, username="scope-a", password_hash="x", role="user")
        with pytest.raises(HTTPException) as exc:
            await orders_module.list_orders(user_a, status=None, instance_id=None, owner_id=102, limit=100)
        assert exc.value.status_code == 403

    async def test_normal_user_aggregate_is_403(self, trading_db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
        from fastapi import HTTPException

        await self._seed(trading_db)
        monkeypatch.setattr(trading_shared, "database", trading_db)
        monkeypatch.setattr(account_service_module, "database", trading_db)
        user_a = models.WebUser(id=101, username="scope-a", password_hash="x", role="user")
        with pytest.raises(HTTPException) as exc:
            await orders_module.list_orders(user_a, status=None, instance_id=None, aggregate=True, limit=100)
        assert exc.value.status_code == 403


class TestAccountSummaryAggregation:
    """account_id 明确时按账号下全部实例聚合，禁止单行冒充。"""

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
            for index, (realized, unrealized, equity) in enumerate((("10", "30", "100000"), ("20", "40", "20000"))):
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
        monkeypatch.setattr(trading_shared, "database", trading_db)

        async def _no_broker_account(_account_id: int):
            return None, None

        monkeypatch.setattr(account_summary_module, "_broker_account_snapshot", _no_broker_account)
        result = await account_summary_module.account_summary(_admin(), account_id=501)
        assert result["equity"] == "120000"  # 100000 + 20000，不是任意单行
        assert result["realized"] == "30"  # 10 + 20
        assert result["unrealized"] == "70"  # 30 + 40
        assert result["pnl_instances"] == 2
        assert result["pnl_account_id"] == 501
        assert result["pnl_scope"] == "account"
        assert result["daily_pnl_available"] is True
        assert result["funds_available"] is False
        assert result["funds_unavailable_reason"] == "NO_BROKER_SNAPSHOT"
        assert result["aggregate"] is False

    async def test_balance_missing_does_not_fall_back_to_available(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Balance 缺失时保留本地权益并显式标注，不用 Available 冒充。"""
        await self._seed(trading_db)
        monkeypatch.setattr(trading_shared, "database", trading_db)

        async def _broker_no_balance(_account_id: int):
            return ({"Available": "900000", "CurrMargin": "10000"}, "2026-11-04T10:00:00+08:00")

        monkeypatch.setattr(account_summary_module, "_broker_account_snapshot", _broker_no_balance)
        result = await account_summary_module.account_summary(_admin(), account_id=501)
        assert result["equity"] == "120000"  # 本地日切聚合，不是 Available
        assert result["equity_source"] == "LOCAL"
        assert result["source"] == "BROKER"
        assert result["funds_available"] is False
        assert result["funds_unavailable_reason"] == "BROKER_BALANCE_MISSING"
        assert result["estimated"] is False  # 有可用本地日切，不是盲目估算

    async def test_funds_as_of_uses_cst_natural_day(self) -> None:
        """结算日期展示按 CST 自然日：UTC 前一日 16:00 必须显示为 CST 次日。"""
        # timestamptz 以 CST 当日 00:00 落库 → 对应 UTC 前一日 16:00。
        assert account_summary_module._settlement_date_cst(datetime(2026, 1, 14, 16, 0, tzinfo=UTC)) == "2026-01-15"
        # naive 输入按项目本地时间解释，不得自行 +8。
        assert account_summary_module._settlement_date_cst(datetime(2026, 11, 24)) == "2026-11-24"
        # 同一 CST 自然日内时刻变化不改变日期（CST 00:00 / 23:59）。
        assert account_summary_module._settlement_date_cst(datetime(2026, 11, 23, 16, 0, tzinfo=UTC)) == "2026-11-24"
        assert account_summary_module._settlement_date_cst(datetime(2026, 11, 24, 15, 59, tzinfo=UTC)) == "2026-11-24"

    async def test_settlement_fallback_is_explicit_not_local_estimate(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await self._seed(trading_db)
        async with trading_db.session() as session:
            session.add(
                models.Settlement(
                    account_id=501,
                    # CST 2026-01-15 00:00 = UTC 2026-01-14 16:00。
                    date=datetime(2026, 1, 14, 16, 0, tzinfo=UTC),
                    source="ctp",
                    diff_summary={
                        "equity": "997850.57",
                        "cash": {"balance": "997850.57", "available": "997850.57", "margin": "0"},
                    },
                )
            )
        monkeypatch.setattr(trading_shared, "database", trading_db)

        async def _no_broker_account(_account_id: int):
            return None, None

        monkeypatch.setattr(account_summary_module, "_broker_account_snapshot", _no_broker_account)
        result = await account_summary_module.account_summary(_admin(), account_id=501)
        assert result["equity"] == "997850.57"
        assert result["available"] == "997850.57"
        assert result["source"] == "SETTLEMENT"
        assert result["funds_available"] is True
        assert result["funds_as_of"] == "2026-01-15"
        assert result["field_sources"]["equity"] == "SETTLEMENT"

    async def test_balance_present_marks_broker_equity_source(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await self._seed(trading_db)
        monkeypatch.setattr(trading_shared, "database", trading_db)

        async def _broker_balance(_account_id: int):
            return (
                {"Balance": "130000", "Available": "900000", "CurrMargin": "10000"},
                "2026-11-04T10:00:00+08:00",
            )

        monkeypatch.setattr(account_summary_module, "_broker_account_snapshot", _broker_balance)
        result = await account_summary_module.account_summary(_admin(), account_id=501)
        assert result["equity"] == "130000"
        assert result["equity_source"] == "BROKER"
        assert result["funds_available"] is True
        assert result["available"] == "900000"


class TestTradeAccountAttribution:
    """订单 A + 成交 B 的不一致历史行不得同时出现在 A/B。"""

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
        monkeypatch.setattr(trading_shared, "database", trading_db)

        async def _no_broker(*_args):
            return [], None, False, False, None

        async def _no_broker_account(_account_id: int):
            return None, None

        monkeypatch.setattr(positions_module, "_broker_position_snapshot", _no_broker)
        monkeypatch.setattr(account_summary_module, "_broker_account_snapshot", _no_broker_account)

        trades_a = await trades_module.list_trades(_admin(), account_id=601, limit=100)
        trades_b = await trades_module.list_trades(_admin(), account_id=602, limit=100)
        assert [item["trade_id"] for item in trades_a["trades"]] == []
        assert [item["trade_id"] for item in trades_b["trades"]] == ["attr-t-1"]

        positions_a = await positions_module.list_positions(_admin(), account_id=601)
        positions_b = await positions_module.list_positions(_admin(), account_id=602)
        assert positions_a["positions"] == []
        assert len(positions_b["positions"]) == 1

        # account_summary 的成交投影同样按 coalesce 归属，A 不能看到 B 的成交。
        summary_a = await account_summary_module.account_summary(_admin(), account_id=601)
        summary_b = await account_summary_module.account_summary(_admin(), account_id=602)
        assert summary_a["position_count"] == 0
        assert summary_b["position_count"] == 1
