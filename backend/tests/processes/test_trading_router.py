"""交易域 API 测试（M3-a + P1 投影化）：REST 查询 + SSE 流。

路由即 async 函数——直接调用验证 payload（不绕 HTTP 栈）；
真 PG 由 db fixture 提供（未设置 ATS_TEST_DATABASE_URL 时自动跳过）。

P1 起持仓由 trades 推导——fixture 种子 Order+Trade（而非 Position 表）。
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from futures_trading.common.settings import settings
from futures_trading.trading.application.execution.projections import trading_day_start
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.router import account_summary as account_summary_module
from futures_trading.trading.router import orders as orders_module
from futures_trading.trading.router import positions as positions_module
from futures_trading.trading.router import settlements as settlements_module
from futures_trading.trading.router import stream as stream_module
from futures_trading.trading.router import trading_shared

from ._trading_router_support import (
    _admin,
    _clear_trade_ledger,
    _seed_account,
    _seed_filled_trade,
)
from ._trading_router_support import (
    trading_db as trading_db,
)

pytestmark = pytest.mark.asyncio


async def test_business_date_uses_cst_without_plus_eight() -> None:
    """DB 时间戳取 CST 自然日：naive 按项目本地时间解释，aware 按实际时区。"""
    # naive 按 CST 解释：不做 +8，11-02 16:00 仍是 11-02。
    assert settlements_module._business_date(datetime(2026, 11, 2, 16, 0)) == date(2026, 11, 2)
    cst = ZoneInfo("Asia/Shanghai")
    assert settlements_module._business_date(datetime(2026, 11, 3, 0, 30, tzinfo=cst)) == date(2026, 11, 3)
    # UTC 15:59:59 仍是 CST 11-03，16:00 已跨到 CST 11-04。
    assert settlements_module._business_date(datetime(2026, 11, 3, 15, 59, 59, tzinfo=UTC)) == date(2026, 11, 3)
    assert settlements_module._business_date(datetime(2026, 11, 3, 16, 0, tzinfo=UTC)) == date(2026, 11, 4)


async def test_settlement_csv_day_uses_cst_display_without_plus_eight() -> None:
    """CSV 文件名按 CST 展示：naive 按历史 UTC 解释，aware 按实际时区，不手算 +8。"""
    assert settlements_module._settlement_csv_day(datetime(2026, 11, 2, 16, 0)) == "20261103"
    assert settlements_module._settlement_csv_day(datetime(2026, 11, 3, 15, 59, 59, tzinfo=UTC)) == "20261103"
    assert settlements_module._settlement_csv_day(datetime(2026, 11, 3, 16, 0, tzinfo=UTC)) == "20261104"


class TestTradingRouter:
    async def test_list_positions(self, trading_db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
        async def _no_broker(*_args):
            return [], None, False, False, None

        monkeypatch.setattr(trading_shared, "database", trading_db)
        monkeypatch.setattr(positions_module, "_broker_position_snapshot", _no_broker)
        result = await positions_module.list_positions(_admin(), aggregate=True)
        assert result["aggregate"] is True
        assert result["scope"] == "aggregate"
        assert len(result["positions"]) == 1
        pos = result["positions"][0]
        assert pos["contract"] == "rb2701"
        assert pos["quantity"] == "3"  # Decimal → str 保精度
        assert pos["direction"] == "LONG"
        assert pos["today_quantity"] == "3"  # P1 今夕拆分（成交落在今桶）
        # §7.5：本地投影不是柜台快照，浮盈不得伪造 → 显式 null。
        assert pos["float_pnl"] is None
        assert pos["float_pnl_source"] is None
        assert result["source"] == "LOCAL"

    async def test_list_positions_local_fallback_is_account_level(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """柜台不可用时 local 兜底用账号级投影：跨实例平仓后不得残留反向腿。"""
        fill_ts = trading_day_start(datetime.now(UTC)) + timedelta(hours=2)
        async with trading_db.session() as session:
            close_order = models.Order(
                order_id="o-manual-close",
                idempotency_key="k-manual-close",
                instance_id="manual",
                contract="rb2701",
                symbol="rb",
                direction="SHORT",
                offset="CLOSE",
                quantity=Decimal("3"),
                price_type="LIMIT",
                limit_price=Decimal("3060"),
                status="FILLED",
                filled_quantity=Decimal("3"),
                avg_fill_price=Decimal("3060"),
            )
            session.add(close_order)
            await session.flush()
            session.add(
                models.Trade(
                    order_pk=close_order.id,
                    quantity=Decimal("3"),
                    price=Decimal("3060"),
                    ts=fill_ts,
                )
            )
            await session.commit()

        async def _no_broker(*_args):
            return [], None, False, False, None

        monkeypatch.setattr(trading_shared, "database", trading_db)
        monkeypatch.setattr(positions_module, "_broker_position_snapshot", _no_broker)
        account_level = await positions_module.list_positions(_admin(), aggregate=True)
        assert account_level["source"] == "LOCAL"
        assert account_level["positions"] == []
        assert account_level["local_positions"] == []

        # 显式 instance_id 保留实例级过滤（供实例详情使用）。
        instance_level = await positions_module.list_positions(_admin(), instance_id="i1", aggregate=True)
        assert [(p["instance_id"], p["quantity"]) for p in instance_level["positions"]] == [("i1", "3")]

    async def test_list_positions_aggregate_keeps_accounts_separate(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """aggregate 跨账号：318/331 同合约同方向各 1 手 → 两条腿，不合并/不互抵。"""
        await _clear_trade_ledger(trading_db)
        await _seed_account(trading_db, 318)
        await _seed_account(trading_db, 331)
        fill_ts = trading_day_start(datetime.now(UTC)) + timedelta(hours=2)
        await _seed_filled_trade(trading_db, account_id=318, instance_id="s318", ts=fill_ts, price="3000")
        await _seed_filled_trade(trading_db, account_id=331, instance_id="s331", ts=fill_ts, price="3010")

        async def _no_broker(*_args):
            return [], None, False, False, None

        monkeypatch.setattr(trading_shared, "database", trading_db)
        monkeypatch.setattr(positions_module, "_broker_position_snapshot", _no_broker)
        result = await positions_module.list_positions(_admin(), aggregate=True)
        assert result["source"] == "LOCAL"
        assert len(result["local_positions"]) == 2
        assert [(p["contract"], p["direction"], p["quantity"]) for p in result["local_positions"]] == [
            ("rb2701", "LONG", "1"),
            ("rb2701", "LONG", "1"),
        ]
        assert [p["avg_price"] for p in result["local_positions"]] == ["3000", "3010"]

        # 单账号视图只回本账号的腿，不与另一账号合并。
        single = await positions_module.list_positions(_admin(), account_id=318)
        assert [(p["contract"], p["quantity"], p["avg_price"]) for p in single["positions"]] == [
            ("rb2701", "1", "3000")
        ]

    async def test_list_positions_single_account_still_nets_across_instances(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """账号级 key 带 account_id 后，单账号跨实例开/平仍净额。"""
        await _clear_trade_ledger(trading_db)
        await _seed_account(trading_db, 318)
        fill_ts = trading_day_start(datetime.now(UTC)) + timedelta(hours=2)
        await _seed_filled_trade(trading_db, account_id=318, instance_id="s318-open", ts=fill_ts)
        await _seed_filled_trade(
            trading_db,
            account_id=318,
            instance_id="s318-close",
            ts=fill_ts + timedelta(minutes=5),
            direction="SHORT",
            offset="CLOSE",
            price="3020",
        )

        async def _no_broker(*_args):
            return [], None, False, False, None

        async def _no_broker_account(_account_id: int) -> tuple[None, None]:
            return None, None

        async def _prices(_account_id: int | None = None) -> dict[str, Decimal]:
            return {"rb": Decimal("3050")}

        monkeypatch.setattr(trading_shared, "database", trading_db)
        monkeypatch.setattr(positions_module, "_broker_position_snapshot", _no_broker)
        monkeypatch.setattr(account_summary_module, "_broker_account_snapshot", _no_broker_account)
        monkeypatch.setattr(account_summary_module, "_last_prices", _prices)
        monkeypatch.setattr(
            account_summary_module,
            "_instrument_params",
            lambda: {"rb": (Decimal("10"), Decimal("0.1"))},
        )
        positions = await positions_module.list_positions(_admin(), account_id=318)
        assert positions["source"] == "LOCAL"
        assert positions["positions"] == []
        assert positions["local_positions"] == []

        summary = await account_summary_module.account_summary(_admin(), account_id=318)
        assert summary["position_count"] == 0
        assert summary["realized"] == "20"  # (3020 - 3000) × 1
        assert summary["unrealized"] == "0"
        assert summary["margin_used"] == "0"

    async def test_account_summary_aggregate_keeps_accounts_separate(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """aggregate 摘要不把 318/331 的同合约同方向持仓合并成一条腿。"""
        await _clear_trade_ledger(trading_db)
        await _seed_account(trading_db, 318)
        await _seed_account(trading_db, 331)
        fill_ts = trading_day_start(datetime.now(UTC)) + timedelta(hours=2)
        await _seed_filled_trade(trading_db, account_id=318, instance_id="s318", ts=fill_ts, price="3000")
        await _seed_filled_trade(trading_db, account_id=331, instance_id="s331", ts=fill_ts, price="3010")

        async def _no_broker_account(_account_id: int) -> tuple[None, None]:
            return None, None

        async def _prices(_account_id: int | None = None) -> dict[str, Decimal]:
            return {"rb": Decimal("3050")}

        monkeypatch.setattr(trading_shared, "database", trading_db)
        monkeypatch.setattr(account_summary_module, "_broker_account_snapshot", _no_broker_account)
        monkeypatch.setattr(account_summary_module, "_last_prices", _prices)
        monkeypatch.setattr(
            account_summary_module,
            "_instrument_params",
            lambda: {"rb": (Decimal("10"), Decimal("0.1"))},
        )
        result = await account_summary_module.account_summary(_admin(), aggregate=True)
        assert result["position_count"] == 2
        assert result["unrealized"] == "900"  # (50 + 40) × 1 手 × 10
        assert result["margin_used"] == "6100"  # 3050 × 10 × 0.1 × 2 手

    async def test_list_positions_prefers_broker_snapshot(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await _seed_account(trading_db, 1, owner_id=1)

        async def _broker(*_args):
            return (
                [
                    {
                        "id": 0,
                        "account_id": 1,
                        "instance_id": "broker",
                        "contract": "IF2612",
                        "symbol": "IF",
                        "direction": "LONG",
                        "quantity": "1",
                        "today_quantity": "1",
                        "yesterday_quantity": "0",
                        "avg_price": "3980",
                        "float_pnl": "-2400.5",
                        "float_pnl_source": "BROKER",
                        "updated_at": "2026-11-03T17:00:00+08:00",
                        "source": "BROKER",
                    }
                ],
                "2026-11-03T17:00:00+08:00",
                True,
                True,
                None,
            )

        monkeypatch.setattr(trading_shared, "database", trading_db)
        monkeypatch.setattr(positions_module, "_broker_position_snapshot", _broker)
        result = await positions_module.list_positions(_admin(), account_id=1)
        assert result["source"] == "BROKER"
        assert result["positions"][0]["contract"] == "IF2612"
        # §7.5：API 原样输出后端权威浮盈来源。
        assert result["positions"][0]["float_pnl"] == "-2400.5"
        assert result["positions"][0]["float_pnl_source"] == "BROKER"
        assert result["broker_ok"] is True
        assert result["account_id"] == 1

    async def test_list_orders_filter_by_status(self, trading_db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(trading_shared, "database", trading_db)
        result = await orders_module.list_orders(_admin(), status="filled", instance_id=None, aggregate=True, limit=100)
        assert len(result["orders"]) == 1
        order = result["orders"][0]
        assert order["status"] == "FILLED"
        # 订单列表同时返回柜台时间与本地接收时间（旧行 null 仍返回）。
        assert order["broker_insert_time"] == "09:01:02"
        assert order["broker_trading_day"] == "20261114"
        assert order["local_received_at"] == order["created_at"]

    async def test_account_summary_aggregate_does_not_use_single_row(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """account_id=None 不得用单行 daily_pnl 冒充账号汇总。"""
        monkeypatch.setattr(trading_shared, "database", trading_db)
        result = await account_summary_module.account_summary(_admin(), aggregate=True)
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
        monkeypatch.setattr(trading_shared, "database", trading_db)
        result = await account_summary_module.account_summary(_admin(), aggregate=True)
        assert result["estimated"] is True
        assert Decimal(result["equity"]) > Decimal("0")

    async def test_account_summary_local_estimate_is_account_level(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """3 实例各开 1 + manual 平 3：本地估算按账号净持仓归零。"""
        from sqlalchemy import text

        async with trading_db.engine.begin() as conn:
            await conn.execute(text("DELETE FROM trades"))
            await conn.execute(text("DELETE FROM orders"))
        fill_ts = trading_day_start(datetime.now(UTC)) + timedelta(hours=2)
        async with trading_db.session() as session:
            for index in range(1, 4):
                order = models.Order(
                    order_id=f"o-open-{index}",
                    idempotency_key=f"k-open-{index}",
                    instance_id=f"i{index}",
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
                session.add(order)
                await session.flush()
                session.add(
                    models.Trade(
                        order_pk=order.id,
                        quantity=Decimal("1"),
                        price=Decimal("3000"),
                        ts=fill_ts,
                    )
                )
            close_order = models.Order(
                order_id="o-manual-close-summary",
                idempotency_key="k-manual-close-summary",
                instance_id="manual",
                contract="rb2701",
                symbol="rb",
                direction="SHORT",
                offset="CLOSE",
                quantity=Decimal("3"),
                price_type="LIMIT",
                limit_price=Decimal("3050"),
                status="FILLED",
                filled_quantity=Decimal("3"),
                avg_fill_price=Decimal("3050"),
            )
            session.add(close_order)
            await session.flush()
            session.add(
                models.Trade(
                    order_pk=close_order.id,
                    quantity=Decimal("3"),
                    price=Decimal("3050"),
                    ts=fill_ts + timedelta(hours=1),
                )
            )
            await session.commit()

        async def _no_broker_account(_account_id: int) -> tuple[None, None]:
            return None, None

        async def _prices(_account_id: int | None = None) -> dict[str, Decimal]:
            return {"rb": Decimal("3050")}

        monkeypatch.setattr(trading_shared, "database", trading_db)
        monkeypatch.setattr(account_summary_module, "_broker_account_snapshot", _no_broker_account)
        monkeypatch.setattr(account_summary_module, "_last_prices", _prices)
        monkeypatch.setattr(
            account_summary_module,
            "_instrument_params",
            lambda: {"rb": (Decimal("10"), Decimal("0.1"))},
        )
        result = await account_summary_module.account_summary(_admin(), aggregate=True)
        assert result["source"] == "LOCAL"
        # 账号级净持仓为 0：不得残留实例级反向腿的浮盈/保证金。
        assert result["position_count"] == 0
        assert result["unrealized"] == "0"
        assert result["margin_used"] == "0"
        assert result["risk_ratio"] == "0"
        assert result["realized"] == "150"  # (3050 - 3000) × 3，账号级 FIFO

        # 实例级接口不变：显式 instance_id 仍返回该实例的本地持仓。
        instance_view = await positions_module.list_positions(_admin(), instance_id="i1", aggregate=True)
        assert [(p["instance_id"], p["quantity"]) for p in instance_view["positions"]] == [("i1", "1")]


class TestAccountSummaryBalance:
    async def test_equity_uses_balance_not_available(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """柜台快照 equity=Balance，available=Available。"""
        await _seed_account(trading_db, 318, owner_id=1)
        monkeypatch.setattr(trading_shared, "database", trading_db)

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

        monkeypatch.setattr(account_summary_module, "_broker_account_snapshot", _broker_account)
        result = await account_summary_module.account_summary(_admin(), account_id=318)
        assert result["equity"] == "100000"
        assert result["available"] == "80000"
        assert result["equity"] != result["available"]
        assert result["source"] == "BROKER"
        assert result["funds_available"] is True
        assert result["funds_unavailable_reason"] is None
        assert result["risk_ratio"] == "0.1"
        # F-97：五项均有柜台字段时逐字段标 BROKER。
        assert result["field_sources"] == {
            "equity": "BROKER",
            "realized": "BROKER",
            "unrealized": "BROKER",
            "margin_used": "BROKER",
            "available": "BROKER",
        }
        assert result["estimated_fields"] == []

    async def test_missing_broker_fields_fall_back_explicitly(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """F-97：柜台缺 CloseProfit/PositionProfit/CurrMargin 时不得静默写 0。"""
        async with trading_db.session() as session:
            session.add(
                models.TradeAccount(
                    id=318,
                    name="summary-acct",
                    broker_id="9999",
                    user_id="summary-user",
                    encrypted_password="x",
                    md_front="tcp://md",
                    trade_front="tcp://td",
                )
            )
            await session.flush()
            session.add(
                models.DailyPnl(
                    account_id=318,
                    instance_id="i1",
                    date=datetime(2026, 10, 21, tzinfo=UTC),
                    realized=Decimal("1200"),
                    unrealized=Decimal("-300"),
                    equity=Decimal("101900"),
                )
            )
        monkeypatch.setattr(trading_shared, "database", trading_db)

        async def _broker_account(_account_id: int):
            # 仅 Balance/Available 可用，其余字段缺失。
            return (
                {"Balance": "100000.00", "Available": "80000.00"},
                "2026-11-04T10:00:00+08:00",
            )

        monkeypatch.setattr(account_summary_module, "_broker_account_snapshot", _broker_account)
        result = await account_summary_module.account_summary(_admin(), account_id=318)
        assert result["equity"] == "100000"
        assert result["realized"] == "1200"  # 日切回退，不是 0
        assert result["unrealized"] == "-300"
        assert result["field_sources"]["realized"] == "DAILY_PNL"
        assert result["field_sources"]["unrealized"] == "DAILY_PNL"
        assert result["field_sources"]["available"] == "BROKER"
        assert result["funds_available"] is True
        assert "margin_used" in result["estimated_fields"]

    async def test_missing_available_is_derived_not_zero(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """F-97：Available 缺失时用 Balance-CurrMargin 派生并标 DERIVED。"""
        await _seed_account(trading_db, 318, owner_id=1)
        monkeypatch.setattr(trading_shared, "database", trading_db)

        async def _broker_account(_account_id: int):
            return (
                {
                    "Balance": "100000.00",
                    "CurrMargin": "10000.00",
                    "CloseProfit": "1200.00",
                    "PositionProfit": "-300.00",
                },
                "2026-11-04T10:00:00+08:00",
            )

        monkeypatch.setattr(account_summary_module, "_broker_account_snapshot", _broker_account)
        result = await account_summary_module.account_summary(_admin(), account_id=318)
        assert result["available"] == "90000"
        assert result["field_sources"]["available"] == "DERIVED"
        assert result["estimated_fields"] == []


class TestStreamRouter:
    async def test_rejects_unknown_channel(self) -> None:
        from fastapi import HTTPException

        with pytest.raises(HTTPException, match="不允许订阅"):
            await stream_module.stream(user=_admin(), channels="internal.secret")

    async def test_rejects_empty_channels(self) -> None:
        from fastapi import HTTPException

        with pytest.raises(HTTPException, match="不能为空"):
            await stream_module.stream(user=_admin(), channels="  ,  ")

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
                        "channel": f"{settings.redis_key_prefix}:md.tick.rb",
                        "data": '{"status": "EXECUTED"}',
                    }
                await asyncio.sleep(0.01)
                return None

            async def unsubscribe(self) -> None:
                return None

            async def aclose(self) -> None:
                return None

        class _FakeRedis:
            def pubsub(self) -> _FakePubsub:
                return _FakePubsub()

            async def ping(self) -> bool:
                return True

            async def close(self) -> None:
                return None

            async def aclose(self) -> None:
                return None

        monkeypatch.setattr(stream_module.redis, "from_url", lambda *_a, **_k: _FakeRedis())
        response = await stream_module.stream(user=_admin(), channels="md.tick.rb")
        line = await response.body_iterator.__anext__()
        payload = json.loads(line.removeprefix("data: ").strip())
        assert payload["channel"] == "md.tick.rb"
        assert payload["payload"] == {"status": "EXECUTED"}
