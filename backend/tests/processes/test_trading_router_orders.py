"""交易路由：开仓过滤、成交明细与持仓浮盈用例。"""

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
from futures_trading.trading.router import orders as orders_module
from futures_trading.trading.router import positions as positions_module
from futures_trading.trading.router import trades as trades_module
from futures_trading.trading.router import trading_shared

from ._trading_router_support import (
    _admin,
)
from ._trading_router_support import (
    trading_db as trading_db,
)

pytestmark = pytest.mark.asyncio


class TestOpenOrderFilter:
    """open=true 只返回活动未满量订单；open+status → 422。"""

    async def _seed(self, db: Database) -> None:
        rows = [
            ("o-open-pending", "PENDING", "3", "0"),
            ("o-open-submitted", "SUBMITTED", "2", "1"),
            ("o-open-partial-full", "PARTIAL", "3", "3"),
            ("o-filled", "FILLED", "3", "3"),
            ("o-cancelled", "CANCELLED", "1", "0"),
        ]
        async with db.session() as session:
            for index, (order_id, status, quantity, filled) in enumerate(rows):
                session.add(
                    models.Order(
                        order_id=order_id,
                        idempotency_key=f"open-k-{index}",
                        instance_id="i1",
                        contract="rb2701",
                        symbol="rb",
                        direction="LONG",
                        offset="OPEN",
                        quantity=Decimal(quantity),
                        price_type="LIMIT",
                        limit_price=Decimal("3000"),
                        status=status,
                        filled_quantity=Decimal(filled),
                    )
                )

    async def test_open_returns_only_active_unfilled(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await self._seed(trading_db)
        monkeypatch.setattr(trading_shared, "database", trading_db)
        result = await orders_module.list_orders(
            _admin(),
            status=None,
            open=True,
            instance_id=None,
            account_id=None,
            aggregate=True,
            limit=100,
        )
        assert {order["order_id"] for order in result["orders"]} == {
            "o-open-pending",
            "o-open-submitted",
        }
        # 响应结构：orders + 分页 + 筛选上下文（R-26 新增 page/limit/total）
        assert set(result) == {
            "orders",
            "total",
            "page",
            "limit",
            "account_id",
            "owner_id",
            "scope",
            "aggregate",
        }

    async def test_open_with_status_conflict_is_422(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fastapi import HTTPException

        monkeypatch.setattr(trading_shared, "database", trading_db)
        with pytest.raises(HTTPException) as exc:
            await orders_module.list_orders(_admin(), status="PENDING", open=True, instance_id=None, limit=100)
        assert exc.value.status_code == 422
        assert exc.value.detail["code"] == "ORDER_FILTER_CONFLICT"

    async def test_open_rejects_other_users_account_as_404(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fastapi import HTTPException

        async with trading_db.session() as session:
            for user_id in (111, 112):
                session.add(
                    models.WebUser(
                        id=user_id,
                        username=f"u-{user_id}",
                        password_hash="x",
                        role="user",
                    )
                )
            await session.flush()
            for account_id in (311, 312):
                session.add(
                    models.TradeAccount(
                        id=account_id,
                        owner_id=111 if account_id == 311 else 112,
                        name=f"open-acct-{account_id}",
                        broker_id="9999",
                        user_id=f"u-{account_id}",
                        encrypted_password="x",
                        md_front="tcp://md",
                        trade_front="tcp://td",
                    )
                )
        monkeypatch.setattr(trading_shared, "database", trading_db)
        monkeypatch.setattr(account_service_module, "database", trading_db)
        user_a = models.WebUser(id=111, username="u-111", password_hash="x", role="user")
        with pytest.raises(HTTPException) as exc:
            await orders_module.list_orders(user_a, status=None, open=True, instance_id=None, account_id=312, limit=100)
        assert exc.value.status_code == 404


class TestTradeDetail:
    """单笔成交详情（DB 主键定位，owner/admin 鉴权）。"""

    async def _seed(self, db: Database) -> dict[str, int]:
        fill_ts = trading_day_start(datetime.now(UTC)) + timedelta(hours=1)
        async with db.session() as session:
            for user_id in (111, 112):
                session.add(
                    models.WebUser(
                        id=user_id,
                        username=f"detail-{user_id}",
                        password_hash="x",
                        role="user",
                    )
                )
            await session.flush()
            for account_id, owner_id in ((311, 111), (312, 112)):
                session.add(
                    models.TradeAccount(
                        id=account_id,
                        owner_id=owner_id,
                        name=f"detail-acct-{account_id}",
                        broker_id="9999",
                        user_id=f"detail-user-{account_id}",
                        encrypted_password="x",
                        md_front="tcp://md",
                        trade_front=f"tcp://td-{account_id}",
                    )
                )
            await session.flush()

            def _order(order_id: str, account_id: int, **overrides: object) -> models.Order:
                values: dict[str, object] = {
                    "order_id": order_id,
                    "idempotency_key": f"detail-k-{order_id}",
                    "account_id": account_id,
                    "instance_id": "detail-i",
                    "contract": "rb2701",
                    "symbol": "rb",
                    "direction": "LONG",
                    "offset": "OPEN",
                    "quantity": Decimal("2"),
                    "price_type": "LIMIT",
                    "limit_price": Decimal("3000"),
                    "status": "FILLED",
                    "filled_quantity": Decimal("2"),
                    "avg_fill_price": Decimal("3000"),
                }
                values.update(overrides)
                return models.Order(**values)

            open_order = _order("d-open", 311)
            close_order = _order(
                "d-close",
                311,
                direction="SHORT",
                offset="CLOSE",
                quantity=Decimal("1"),
                filled_quantity=Decimal("1"),
            )
            bare_order = _order(
                "d-bare",
                311,
                contract="ag2701",
                symbol="ag",
                quantity=Decimal("1"),
                filled_quantity=Decimal("1"),
            )
            other_order = _order("d-other", 312)
            session.add_all([open_order, close_order, bare_order, other_order])
            await session.flush()

            trade_open = models.Trade(
                order_pk=open_order.id,
                account_id=311,
                quantity=Decimal("2"),
                price=Decimal("3000"),
                trade_id="D-T1",
                trade_date="20261021",
                ts=fill_ts,
            )
            trade_close = models.Trade(
                order_pk=close_order.id,
                account_id=311,
                quantity=Decimal("1"),
                price=Decimal("3010"),
                trade_id="D-T2",
                trade_date="20261021",
                ts=fill_ts + timedelta(hours=1),
            )
            trade_bare = models.Trade(
                order_pk=bare_order.id,
                account_id=311,
                quantity=Decimal("1"),
                price=Decimal("5000"),
                ts=fill_ts,
            )
            trade_other = models.Trade(
                order_pk=other_order.id,
                account_id=312,
                quantity=Decimal("2"),
                price=Decimal("3000"),
                trade_id="D-T9",
                trade_date="20261021",
                ts=fill_ts,
            )
            session.add_all([trade_open, trade_close, trade_bare, trade_other])
            await session.flush()
            return {
                "open": int(trade_open.id),
                "close": int(trade_close.id),
                "bare": int(trade_bare.id),
                "other": int(trade_other.id),
            }

    async def test_close_trade_reports_fifo_pnl_and_fields(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ids = await self._seed(trading_db)
        monkeypatch.setattr(trading_shared, "database", trading_db)
        monkeypatch.setattr(account_service_module, "database", trading_db)
        user_a = models.WebUser(id=111, username="detail-111", password_hash="x", role="user")
        detail = await trades_module.get_trade_detail(ids["close"], user_a)
        assert detail["id"] == ids["close"]
        assert detail["account_id"] == 311
        assert detail["order_id"] == "d-close"
        assert detail["instance_id"] == "detail-i"
        assert detail["symbol"] == "rb"
        assert detail["contract"] == "rb2701"
        assert detail["direction"] == "SHORT"
        assert detail["offset"] == "CLOSE"
        assert detail["quantity"] == "1"
        assert detail["price"] == "3010"
        assert detail["trade_id"] == "D-T2"
        assert detail["trade_date"] == "20261021"
        # 详情同样返回柜台时间与本地接收时间（旧订单无报单时间为 null）。
        assert detail["broker_insert_time"] is None
        assert detail["broker_trading_day"] == "20261021"
        assert detail["local_received_at"] is not None
        # 开仓 2@3000 → 平 1@3010：FIFO 盈亏 = 10（与 project_trades 同口径）
        assert detail["pnl"] == "10"
        assert detail["pnl_source"] == "fifo"
        assert "pnl" not in detail["unknown_fields"]
        # 逐笔手续费不可得（落 0）→ null + unknown_fields
        assert detail["commission"] is None
        assert "commission" in detail["unknown_fields"]

    async def test_open_trade_pnl_is_not_applicable(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ids = await self._seed(trading_db)
        monkeypatch.setattr(trading_shared, "database", trading_db)
        monkeypatch.setattr(account_service_module, "database", trading_db)
        user_a = models.WebUser(id=111, username="detail-111", password_hash="x", role="user")
        detail = await trades_module.get_trade_detail(ids["open"], user_a)
        assert detail["pnl"] is None
        assert detail["pnl_source"] == "not_applicable"
        assert "pnl" not in detail["unknown_fields"]

    async def test_missing_trade_id_and_date_land_in_unknown_fields(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ids = await self._seed(trading_db)
        monkeypatch.setattr(trading_shared, "database", trading_db)
        monkeypatch.setattr(account_service_module, "database", trading_db)
        user_a = models.WebUser(id=111, username="detail-111", password_hash="x", role="user")
        detail = await trades_module.get_trade_detail(ids["bare"], user_a)
        assert detail["trade_id"] is None
        assert detail["trade_date"] is None
        assert {"trade_id", "trade_date", "commission"} <= set(detail["unknown_fields"])

    async def test_other_users_trade_is_404(self, trading_db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
        from fastapi import HTTPException

        ids = await self._seed(trading_db)
        monkeypatch.setattr(trading_shared, "database", trading_db)
        monkeypatch.setattr(account_service_module, "database", trading_db)
        user_a = models.WebUser(id=111, username="detail-111", password_hash="x", role="user")
        with pytest.raises(HTTPException) as exc:
            await trades_module.get_trade_detail(ids["other"], user_a)
        assert exc.value.status_code == 404
        assert exc.value.detail["code"] == "TRADE_NOT_FOUND"

    async def test_missing_trade_is_404(self, trading_db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
        from fastapi import HTTPException

        monkeypatch.setattr(trading_shared, "database", trading_db)
        with pytest.raises(HTTPException) as exc:
            await trades_module.get_trade_detail(999999, _admin())
        assert exc.value.status_code == 404

    async def test_admin_can_read_other_users_trade(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ids = await self._seed(trading_db)
        monkeypatch.setattr(trading_shared, "database", trading_db)
        detail = await trades_module.get_trade_detail(ids["other"], _admin())
        assert detail["account_id"] == 312
        assert detail["order_id"] == "d-other"


class TestBrokerSnapshotCorruption:
    """F-08：快照 JSON 损坏不得伪装成 BROKER 空持仓。"""

    async def test_corrupt_snapshot_is_explicitly_unavailable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        class _FakeRedis:
            async def get(self, key: str) -> str | None:
                return "{not-json"

            async def aclose(self) -> None:
                return None

        import redis.asyncio as redis_async

        monkeypatch.setattr(redis_async, "from_url", lambda *_a, **_k: _FakeRedis())
        positions, checked_at, ok, available, error = await positions_module._broker_position_snapshot([1])
        assert positions == []
        assert checked_at is None
        assert ok is False
        assert available is False
        assert error == "corrupt_snapshot"

    async def test_list_positions_falls_back_with_explicit_error(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def _corrupt(*_args):
            return [], None, False, False, "corrupt_snapshot"

        monkeypatch.setattr(trading_shared, "database", trading_db)
        monkeypatch.setattr(positions_module, "_broker_position_snapshot", _corrupt)
        result = await positions_module.list_positions(_admin(), aggregate=True)
        assert result["source"] == "LOCAL"
        assert result["broker_available"] is False
        assert result["broker_ok"] is False
        assert result["broker_error"] == "corrupt_snapshot"
        # 展示本地投影，绝不返回 BROKER 空持仓
        assert result["positions"] == result["local_positions"]
        assert result["positions"]


class TestPositionFloatPnl:
    """§7.5：浮盈浮亏后端权威（柜台 PositionProfit 优先，缺失 DERIVED/null）。"""

    @pytest.fixture(autouse=True)
    def _quote_environment(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """展示选源按 SIM 读 TQ，避免测试访问真实 DB 导致跨事件循环连接。"""

        async def _sim(_account_id: int | None) -> str:
            return "SIM"

        monkeypatch.setattr(trading_shared, "account_environment", _sim)

    @staticmethod
    def _install_redis(monkeypatch: pytest.MonkeyPatch, *, payload: str, quote: str | None = None) -> None:
        class _FakeRedis:
            def __init__(self, data: dict[str, str]) -> None:
                self.data = data

            async def get(self, key: str) -> str | None:
                return self.data.get(key)

            async def aclose(self) -> None:
                return None

        prefix = settings.redis_key_prefix
        data = {f"{prefix}:trade:broker_positions:1": payload}
        if quote is not None:
            data[f"{prefix}:md:last:rb"] = quote
        fake = _FakeRedis(data)
        import redis.asyncio as redis_async

        monkeypatch.setattr(redis_async, "from_url", lambda *_a, **_k: fake)

    @staticmethod
    def _payload(*rows: dict[str, str]) -> str:
        return json.dumps(
            {
                "account_id": 1,
                "checked_at": "2026-11-12T10:00:00+08:00",
                "ok": True,
                "positions": list(rows),
                "account": {},
            },
            ensure_ascii=False,
        )

    @staticmethod
    def _quote(*, last: str = "3600", contract: str = "SHFE.rb2701") -> str:
        return json.dumps(
            {
                "symbol": "rb",
                "contract": contract,
                "source": "tq",
                "ts": datetime.now().isoformat(),
                "last": last,
            },
            ensure_ascii=False,
        )

    async def test_broker_position_profit_wins_over_derived(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """柜台字段存在即原样输出，即使行情可得也不重算。"""
        self._install_redis(
            monkeypatch,
            payload=self._payload(
                {
                    "InstrumentID": "rb2701",
                    "PosiDirection": "2",
                    "Position": "2",
                    "PositionCost": "70000",
                    "PositionProfit": "-120.5",
                }
            ),
            quote=self._quote(last="9999"),
        )
        positions = (await positions_module._broker_position_snapshot([1]))[0]
        assert positions[0]["float_pnl"] == "-120.5"
        assert positions[0]["float_pnl_source"] == "BROKER"

    async def test_broker_zero_profit_is_not_treated_as_missing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """柜台真实 0 是合法值，不得当作缺失去 DERIVED。"""
        self._install_redis(
            monkeypatch,
            payload=self._payload(
                {
                    "InstrumentID": "rb2701",
                    "PosiDirection": "2",
                    "Position": "1",
                    "PositionCost": "35000",
                    "PositionProfit": "0",
                }
            ),
            quote=self._quote(last="3600"),
        )
        positions = (await positions_module._broker_position_snapshot([1]))[0]
        assert positions[0]["float_pnl"] == "0"
        assert positions[0]["float_pnl_source"] == "BROKER"

    async def test_missing_broker_profit_derives_long_from_avg_and_quote(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """缺失时用快照均价 + 后端 md:last：((3600-3500)*2*10)=2000。"""
        self._install_redis(
            monkeypatch,
            payload=self._payload(
                {
                    "InstrumentID": "rb2701",
                    "PosiDirection": "2",
                    "Position": "2",
                    "PositionCost": "70000",
                }
            ),
            quote=self._quote(),
        )
        positions = (await positions_module._broker_position_snapshot([1]))[0]
        assert positions[0]["avg_price"] == "3500"
        assert positions[0]["float_pnl"] == "2000"
        assert positions[0]["float_pnl_source"] == "DERIVED"

    async def test_missing_broker_profit_derives_short_sign(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """空头方向取反：((3600-3500)*2*10)*-1=-2000。"""
        self._install_redis(
            monkeypatch,
            payload=self._payload(
                {
                    "InstrumentID": "rb2701",
                    "PosiDirection": "3",
                    "Position": "2",
                    "PositionCost": "70000",
                }
            ),
            quote=self._quote(),
        )
        positions = (await positions_module._broker_position_snapshot([1]))[0]
        assert positions[0]["float_pnl"] == "-2000"
        assert positions[0]["float_pnl_source"] == "DERIVED"

    async def test_missing_quote_returns_null_not_zero(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """无后端行情 → null/null，前端显示 --；绝不伪造 0。"""
        self._install_redis(
            monkeypatch,
            payload=self._payload(
                {
                    "InstrumentID": "rb2701",
                    "PosiDirection": "2",
                    "Position": "2",
                    "PositionCost": "70000",
                }
            ),
        )
        positions = (await positions_module._broker_position_snapshot([1]))[0]
        assert positions[0]["float_pnl"] is None
        assert positions[0]["float_pnl_source"] is None

    async def test_stale_or_mismatched_quote_is_unavailable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """行情过期/合约不一致均不可用于 DERIVED（INV-R10-16 同口径）。"""
        payload = self._payload(
            {
                "InstrumentID": "rb2701",
                "PosiDirection": "2",
                "Position": "2",
                "PositionCost": "70000",
            }
        )
        stale = json.dumps(
            {
                "symbol": "rb",
                "contract": "SHFE.rb2701",
                "source": "tq",
                "ts": (datetime.now() - timedelta(seconds=300)).isoformat(),
                "last": "3600",
            },
            ensure_ascii=False,
        )
        self._install_redis(monkeypatch, payload=payload, quote=stale)
        positions = (await positions_module._broker_position_snapshot([1]))[0]
        assert positions[0]["float_pnl"] is None
        assert positions[0]["float_pnl_source"] is None

        self._install_redis(monkeypatch, payload=payload, quote=self._quote(contract="SHFE.rb2705"))
        positions = (await positions_module._broker_position_snapshot([1]))[0]
        assert positions[0]["float_pnl"] is None
        assert positions[0]["float_pnl_source"] is None

    async def test_invalid_broker_profit_falls_back_to_null(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """柜台字段非法且无行情 → null/null，不抛错、不按 0 处理。"""
        self._install_redis(
            monkeypatch,
            payload=self._payload(
                {
                    "InstrumentID": "rb2701",
                    "PosiDirection": "2",
                    "Position": "2",
                    "PositionCost": "70000",
                    "PositionProfit": "not-a-number",
                }
            ),
        )
        positions = (await positions_module._broker_position_snapshot([1]))[0]
        assert positions[0]["float_pnl"] is None
        assert positions[0]["float_pnl_source"] is None
