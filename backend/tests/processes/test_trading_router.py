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
from futures_trading.trading.application.account import service as account_service_module
from futures_trading.trading.application.execution.projections import trading_day_start
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.router import account_summary as account_summary_module
from futures_trading.trading.router import orders as orders_module
from futures_trading.trading.router import positions as positions_module
from futures_trading.trading.router import reconciliation as reconciliation_module
from futures_trading.trading.router import settlement_imports as imports_module
from futures_trading.trading.router import settlements as settlements_module
from futures_trading.trading.router import stream as stream_module
from futures_trading.trading.router import trades as trades_module
from futures_trading.trading.router import trading_shared

pytestmark = pytest.mark.asyncio


def _admin() -> models.WebUser:
    return models.WebUser(id=1, username="admin", password_hash="x", role="admin")


async def test_business_date_preserves_naive_utc_and_aware_cst() -> None:
    """DB 时间戳取 CST 自然日：naive 按 UTC 兼容历史，aware 按实际时区。"""
    # naive 视为 UTC：UTC 11-02 16:00 = CST 11-03 00:00，不能按 CST naive 取成 11-02。
    assert settlements_module._business_date(datetime(2026, 11, 2, 16, 0)) == date(2026, 11, 3)
    cst = ZoneInfo("Asia/Shanghai")
    assert settlements_module._business_date(datetime(2026, 11, 3, 0, 30, tzinfo=cst)) == date(
        2026, 11, 3
    )
    # UTC 15:59:59 仍是 CST 11-03，16:00 已跨到 CST 11-04。
    assert settlements_module._business_date(
        datetime(2026, 11, 3, 15, 59, 59, tzinfo=UTC)
    ) == date(2026, 11, 3)
    assert settlements_module._business_date(datetime(2026, 11, 3, 16, 0, tzinfo=UTC)) == date(
        2026, 11, 4
    )


async def test_settlement_csv_day_uses_cst_display_without_plus_eight() -> None:
    """CSV 文件名按 CST 展示：naive 兼容历史 UTC，aware 按实际时区，不手算 +8。"""
    assert settlements_module._settlement_csv_day(datetime(2026, 11, 2, 16, 0)) == "20261103"
    assert (
        settlements_module._settlement_csv_day(datetime(2026, 11, 3, 15, 59, 59, tzinfo=UTC))
        == "20261103"
    )
    assert (
        settlements_module._settlement_csv_day(datetime(2026, 11, 3, 16, 0, tzinfo=UTC))
        == "20261104"
    )


async def _seed_account(
    db: Database, account_id: int, *, owner_id: int | None = None
) -> None:
    """落一个交易账号（P2-01：admin 显式 account_id 也会校验账号存在）。"""
    async with db.session() as session:
        if owner_id is not None and await session.get(models.WebUser, owner_id) is None:
            session.add(
                models.WebUser(
                    id=owner_id,
                    username=f"seed-owner-{owner_id}",
                    password_hash="x",
                    role="user",
                )
            )
            await session.flush()
        session.add(
            models.TradeAccount(
                id=account_id,
                owner_id=owner_id,
                name=f"seed-acct-{account_id}",
                broker_id="9999",
                user_id=f"seed-user-{account_id}",
                encrypted_password="x",
                md_front="tcp://md",
                trade_front=f"tcp://td-{account_id}",
            )
        )
        await session.flush()


async def _clear_trade_ledger(db: Database) -> None:
    """清空 orders/trades（部分用例需要脱离 fixture 的默认种子数据）。"""
    from sqlalchemy import text

    async with db.engine.begin() as conn:
        await conn.execute(text("DELETE FROM trades"))
        await conn.execute(text("DELETE FROM orders"))


async def _seed_filled_trade(
    db: Database,
    *,
    account_id: int | None,
    instance_id: str,
    ts: datetime,
    contract: str = "rb2701",
    symbol: str = "rb",
    direction: str = "LONG",
    offset: str = "OPEN",
    quantity: str = "1",
    price: str = "3000",
) -> None:
    """落一条已成交订单 + 成交（P1 投影口径；account_id 同时写订单与成交）。"""
    from uuid import uuid4

    suffix = uuid4().hex[:12]
    async with db.session() as session:
        order = models.Order(
            order_id=f"o-{suffix}",
            idempotency_key=f"k-{suffix}",
            account_id=account_id,
            instance_id=instance_id,
            contract=contract,
            symbol=symbol,
            direction=direction,
            offset=offset,
            quantity=Decimal(quantity),
            price_type="LIMIT",
            limit_price=Decimal(price),
            status="FILLED",
            filled_quantity=Decimal(quantity),
            avg_fill_price=Decimal(price),
        )
        session.add(order)
        await session.flush()
        session.add(
            models.Trade(
                order_pk=order.id,
                account_id=account_id,
                quantity=Decimal(quantity),
                price=Decimal(price),
                ts=ts,
            )
        )
        await session.commit()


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
            broker_insert_time="09:01:02",
            broker_trading_day="20261114",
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
        # F10 §7.5：本地投影不是柜台快照，浮盈不得伪造 → 显式 null。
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

        # 显式 instance_id 保留实例级过滤（兼容实例详情）。
        instance_level = await positions_module.list_positions(
            _admin(), instance_id="i1", aggregate=True
        )
        assert [(p["instance_id"], p["quantity"]) for p in instance_level["positions"]] == [
            ("i1", "3")
        ]

    async def test_list_positions_aggregate_keeps_accounts_separate(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """aggregate 跨账号：318/331 同合约同方向各 1 手 → 两条腿，不合并/不互抵。"""
        await _clear_trade_ledger(trading_db)
        await _seed_account(trading_db, 318)
        await _seed_account(trading_db, 331)
        fill_ts = trading_day_start(datetime.now(UTC)) + timedelta(hours=2)
        await _seed_filled_trade(
            trading_db, account_id=318, instance_id="s318", ts=fill_ts, price="3000"
        )
        await _seed_filled_trade(
            trading_db, account_id=331, instance_id="s331", ts=fill_ts, price="3010"
        )

        async def _no_broker(*_args):
            return [], None, False, False, None

        monkeypatch.setattr(trading_shared, "database", trading_db)
        monkeypatch.setattr(positions_module, "_broker_position_snapshot", _no_broker)
        result = await positions_module.list_positions(_admin(), aggregate=True)
        assert result["source"] == "LOCAL"
        assert len(result["local_positions"]) == 2
        assert [
            (p["contract"], p["direction"], p["quantity"])
            for p in result["local_positions"]
        ] == [("rb2701", "LONG", "1"), ("rb2701", "LONG", "1")]
        assert [p["avg_price"] for p in result["local_positions"]] == ["3000", "3010"]

        # 单账号视图只回本账号的腿，不与另一账号合并。
        single = await positions_module.list_positions(_admin(), account_id=318)
        assert [
            (p["contract"], p["quantity"], p["avg_price"]) for p in single["positions"]
        ] == [("rb2701", "1", "3000")]

    async def test_list_positions_single_account_still_nets_across_instances(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """账号级 key 带 account_id 后，单账号跨实例开/平仍净额。"""
        await _clear_trade_ledger(trading_db)
        await _seed_account(trading_db, 318)
        fill_ts = trading_day_start(datetime.now(UTC)) + timedelta(hours=2)
        await _seed_filled_trade(
            trading_db, account_id=318, instance_id="s318-open", ts=fill_ts
        )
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
        monkeypatch.setattr(
            account_summary_module, "_broker_account_snapshot", _no_broker_account
        )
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
        await _seed_filled_trade(
            trading_db, account_id=318, instance_id="s318", ts=fill_ts, price="3000"
        )
        await _seed_filled_trade(
            trading_db, account_id=331, instance_id="s331", ts=fill_ts, price="3010"
        )

        async def _no_broker_account(_account_id: int) -> tuple[None, None]:
            return None, None

        async def _prices(_account_id: int | None = None) -> dict[str, Decimal]:
            return {"rb": Decimal("3050")}

        monkeypatch.setattr(trading_shared, "database", trading_db)
        monkeypatch.setattr(
            account_summary_module, "_broker_account_snapshot", _no_broker_account
        )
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
                [{
                    "id": 0, "account_id": 1, "instance_id": "broker",
                    "contract": "IF2612", "symbol": "IF", "direction": "LONG",
                    "quantity": "1", "today_quantity": "1", "yesterday_quantity": "0",
                    "avg_price": "3980", "float_pnl": "-2400.5",
                    "float_pnl_source": "BROKER",
                    "updated_at": "2026-11-03T17:00:00+08:00",
                    "source": "BROKER",
                }],
                "2026-11-03T17:00:00+08:00", True, True, None,
            )

        monkeypatch.setattr(trading_shared, "database", trading_db)
        monkeypatch.setattr(positions_module, "_broker_position_snapshot", _broker)
        result = await positions_module.list_positions(_admin(), account_id=1)
        assert result["source"] == "BROKER"
        assert result["positions"][0]["contract"] == "IF2612"
        # F10 §7.5：API 原样输出后端权威浮盈来源。
        assert result["positions"][0]["float_pnl"] == "-2400.5"
        assert result["positions"][0]["float_pnl_source"] == "BROKER"
        assert result["broker_ok"] is True
        assert result["account_id"] == 1

    async def test_list_orders_filter_by_status(self, trading_db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(trading_shared, "database", trading_db)
        result = await orders_module.list_orders(
            _admin(), status="filled", instance_id=None, aggregate=True, limit=100
        )
        assert len(result["orders"]) == 1
        order = result["orders"][0]
        assert order["status"] == "FILLED"
        # P2-05：订单列表同时返回柜台时间与本地接收时间（旧行 null 兼容）。
        assert order["broker_insert_time"] == "09:01:02"
        assert order["broker_trading_day"] == "20261114"
        assert order["local_received_at"] == order["created_at"]

    async def test_account_summary_aggregate_does_not_use_single_row(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """P1-6：account_id=None 不得用单行 daily_pnl 冒充账号汇总。"""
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
        monkeypatch.setattr(
            account_summary_module, "_broker_account_snapshot", _no_broker_account
        )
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
        instance_view = await positions_module.list_positions(
            _admin(), instance_id="i1", aggregate=True
        )
        assert [
            (p["instance_id"], p["quantity"]) for p in instance_view["positions"]
        ] == [("i1", "1")]


class TestAccountSummaryBalance:
    async def test_equity_uses_balance_not_available(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """W2-05：柜台快照 equity=Balance，available=Available。"""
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

        orders_a = await orders_module.list_orders(
            user_a, status=None, instance_id=None, account_id=201, limit=100
        )
        assert [item["order_id"] for item in orders_a["orders"]] == ["iso-o-201"]

        trades_a = await trades_module.list_trades(user_a, account_id=201, limit=100)
        assert [item["trade_id"] for item in trades_a["trades"]] == ["iso-t-201"]
        assert all(item["account_id"] == 201 for item in trades_a["trades"])

        summary_a = await account_summary_module.account_summary(user_a, account_id=201)
        assert summary_a["equity"] == "111111"
        assert summary_a["pnl_account_id"] == 201

        settlements_a = await settlements_module.list_settlements(
            user_a, account_id=201, limit=50
        )
        assert [item["account_id"] for item in settlements_a["settlements"]] == [201]

        # 普通用户跨 owner 查询 → 404（不得返回他人数据）
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as exc:
            await orders_module.list_orders(
                user_a, status=None, instance_id=None, account_id=202, limit=100
            )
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

        # 旧 payload 没有新字段 → 字段仍返回默认值（向后兼容）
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
        status_b_new = await reconciliation_module.reconciliation_status(
            _admin(), account_id=202
        )
        assert status_b_new["error_class"] == "EXTERNAL_BACKFILL"
        assert status_b_new["last_sync_at"] == "2026-11-14T02:00:00+00:00"
        assert status_b_new["last_success_at"] == "2026-11-14T02:00:00+00:00"
        assert status_b_new["retry_count"] == 0
        assert status_b_new["external_orders"] == 1
        assert status_b_new["external_trades"] == 2
        assert status_b_new["backfill_stats"]["external_trades"] == 2

        # 账号键缺失时才兼容读取旧全局键，并标注 source=legacy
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
        """P2-13：全局预检 degraded 不能被账号级旧 ok=true 掩盖。"""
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
            "failures": [
                {"error_class": "LOCAL_DB", "message": "DB SELECT 1 失败"}
            ],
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
        """P2-13：Redis 里非 dict/非法 JSON 按 unknown 返回，不 500。"""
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
    """P2-01：列表默认只返回当前用户自有账号，显式筛选才扩到他人/全量。"""

    async def _seed(self, db: Database) -> None:
        async with db.session() as session:
            session.add_all(
                [
                    models.WebUser(
                        id=1, username="admin-scope", password_hash="x", role="admin"
                    ),
                    models.WebUser(
                        id=101, username="scope-a", password_hash="x", role="user"
                    ),
                    models.WebUser(
                        id=102, username="scope-b", password_hash="x", role="user"
                    ),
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

    async def test_admin_defaults_to_own_accounts(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await self._seed(trading_db)
        monkeypatch.setattr(trading_shared, "database", trading_db)
        monkeypatch.setattr(account_service_module, "database", trading_db)
        result = await orders_module.list_orders(
            _admin(), status=None, instance_id=None, limit=100
        )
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
        result = await orders_module.list_orders(
            _admin(), status=None, instance_id=None, owner_id=101, limit=100
        )
        assert [order["order_id"] for order in result["orders"]] == ["scope-o-212"]
        assert result["scope"] == "owner"
        assert result["owner_id"] == 101

    async def test_admin_explicit_other_account_is_allowed(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await self._seed(trading_db)
        monkeypatch.setattr(trading_shared, "database", trading_db)
        monkeypatch.setattr(account_service_module, "database", trading_db)
        result = await orders_module.list_orders(
            _admin(), status=None, instance_id=None, account_id=212, limit=100
        )
        assert [order["order_id"] for order in result["orders"]] == ["scope-o-212"]
        assert result["scope"] == "account"
        assert result["owner_id"] == 101

    async def test_admin_aggregate_is_explicit_only(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await self._seed(trading_db)
        monkeypatch.setattr(trading_shared, "database", trading_db)
        monkeypatch.setattr(account_service_module, "database", trading_db)
        result = await orders_module.list_orders(
            _admin(), status=None, instance_id=None, aggregate=True, limit=100
        )
        assert result["aggregate"] is True
        assert result["scope"] == "aggregate"
        # trading_db fixture 预置的 o-1（无 account_id）也在全量视图中。
        assert {order["order_id"] for order in result["orders"]} == {
            "o-1",
            "scope-o-211",
            "scope-o-212",
            "scope-o-213",
        }

    async def test_normal_user_owner_filter_is_403(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fastapi import HTTPException

        await self._seed(trading_db)
        monkeypatch.setattr(trading_shared, "database", trading_db)
        monkeypatch.setattr(account_service_module, "database", trading_db)
        user_a = models.WebUser(
            id=101, username="scope-a", password_hash="x", role="user"
        )
        with pytest.raises(HTTPException) as exc:
            await orders_module.list_orders(
                user_a, status=None, instance_id=None, owner_id=102, limit=100
            )
        assert exc.value.status_code == 403

    async def test_normal_user_aggregate_is_403(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fastapi import HTTPException

        await self._seed(trading_db)
        monkeypatch.setattr(trading_shared, "database", trading_db)
        monkeypatch.setattr(account_service_module, "database", trading_db)
        user_a = models.WebUser(
            id=101, username="scope-a", password_hash="x", role="user"
        )
        with pytest.raises(HTTPException) as exc:
            await orders_module.list_orders(
                user_a, status=None, instance_id=None, aggregate=True, limit=100
            )
        assert exc.value.status_code == 403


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
        assert result["aggregate"] is False

    async def test_balance_missing_does_not_fall_back_to_available(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """P2-08：Balance 缺失时保留本地权益并显式标注，不用 Available 冒充。"""
        await self._seed(trading_db)
        monkeypatch.setattr(trading_shared, "database", trading_db)

        async def _broker_no_balance(_account_id: int):
            return ({"Available": "900000", "CurrMargin": "10000"}, "2026-11-04T10:00:00+08:00")

        monkeypatch.setattr(
            account_summary_module, "_broker_account_snapshot", _broker_no_balance
        )
        result = await account_summary_module.account_summary(_admin(), account_id=501)
        assert result["equity"] == "120000"  # 本地日切聚合，不是 Available
        assert result["equity_source"] == "LOCAL"
        assert result["source"] == "BROKER"
        assert result["estimated"] is False  # 有可用本地日切，不是盲目估算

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
        assert result["available"] == "900000"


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


class TestSettlementAggregateScope:
    """R-17.3：本人 aggregate 总视图；admin 全量仍显式；不泄露他人。"""

    async def _seed(self, db: Database) -> None:
        async with db.session() as session:
            for user_id in (9101, 9102):
                session.add(
                    models.WebUser(
                        id=user_id,
                        username=f"settle-user-{user_id}",
                        password_hash="x",
                        role="user",
                    )
                )
            await session.flush()
            session.add_all(
                [
                    models.TradeAccount(
                        id=910,
                        owner_id=9101,
                        name="acct-910",
                        broker_id="9999",
                        user_id="u-910",
                        encrypted_password="x",
                        md_front="tcp://md",
                        trade_front="tcp://td-910",
                        is_active=True,
                    ),
                    # 停用/历史账号：本人总视图必须仍能列出其结算记录。
                    models.TradeAccount(
                        id=911,
                        owner_id=9101,
                        name="acct-911",
                        broker_id="9999",
                        user_id="u-911",
                        encrypted_password="x",
                        md_front="tcp://md",
                        trade_front="tcp://td-911",
                        is_active=False,
                    ),
                    models.TradeAccount(
                        id=912,
                        owner_id=9102,
                        name="acct-912",
                        broker_id="9999",
                        user_id="u-912",
                        encrypted_password="x",
                        md_front="tcp://md",
                        trade_front="tcp://td-912",
                        is_active=True,
                    ),
                ]
            )
            await session.flush()
            session.add_all(
                [
                    models.Settlement(
                        account_id=910,
                        date=datetime(2026, 11, 2, tzinfo=UTC),
                        source="ctp:910",
                        diff_summary={"ok": True},
                    ),
                    models.Settlement(
                        account_id=911,
                        date=datetime(2026, 11, 2, tzinfo=UTC),
                        source="ctp:911",
                        diff_summary={"ok": True},
                    ),
                    models.Settlement(
                        account_id=912,
                        date=datetime(2026, 11, 2, tzinfo=UTC),
                        source="ctp:912",
                        diff_summary={"ok": True},
                    ),
                    # 账号已删/无法归属的历史行（FK SET NULL 后的形态）。
                    models.Settlement(
                        account_id=None,
                        date=datetime(2026, 11, 2, tzinfo=UTC),
                        source="legacy",
                        diff_summary={"legacy_all_accounts": True},
                    ),
                ]
            )

    async def test_normal_user_aggregate_covers_all_own_accounts(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await self._seed(trading_db)
        monkeypatch.setattr(trading_shared, "database", trading_db)
        monkeypatch.setattr(account_service_module, "database", trading_db)
        user_a = models.WebUser(
            id=9101, username="settle-user-9101", password_hash="x", role="user"
        )

        result = await settlements_module.list_settlements(
            user_a, aggregate=True, limit=50
        )

        assert result["aggregate"] is True
        assert result["scope"] == "self"
        assert result["account_id"] is None
        assert result["owner_id"] == 9101
        by_source = {row["source"]: row for row in result["settlements"]}
        # 本人两个账号（含停用历史账号）；不含他人与 NULL 归属历史行。
        assert set(by_source) == {"ctp:910", "ctp:911"}
        assert by_source["ctp:910"]["account_id"] == 910
        assert by_source["ctp:910"]["account_name"] == "acct-910"
        assert by_source["ctp:911"]["account_name"] == "acct-911"

    async def test_normal_user_aggregate_rejects_other_scope(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fastapi import HTTPException

        await self._seed(trading_db)
        monkeypatch.setattr(trading_shared, "database", trading_db)
        monkeypatch.setattr(account_service_module, "database", trading_db)
        user_a = models.WebUser(
            id=9101, username="settle-user-9101", password_hash="x", role="user"
        )

        with pytest.raises(HTTPException) as exc:
            await settlements_module.list_settlements(
                user_a, aggregate=True, account_id=910, limit=50
            )
        assert exc.value.status_code == 422

        with pytest.raises(HTTPException) as exc:
            await settlements_module.list_settlements(
                user_a, aggregate=True, owner_id=9102, limit=50
            )
        assert exc.value.status_code == 403

    async def test_admin_aggregate_includes_legacy_null_row(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await self._seed(trading_db)
        monkeypatch.setattr(trading_shared, "database", trading_db)

        result = await settlements_module.list_settlements(
            _admin(), aggregate=True, limit=50
        )
        assert result["scope"] == "aggregate"
        by_source = {row["source"]: row for row in result["settlements"]}
        assert set(by_source) == {"ctp:910", "ctp:911", "ctp:912", "legacy"}
        assert by_source["ctp:912"]["account_name"] == "acct-912"
        # 历史已删账号：account_name 为 null（前端显示“已删除”），不报错。
        assert by_source["legacy"]["account_id"] is None
        assert by_source["legacy"]["account_name"] is None

    async def test_admin_owner_filter_unchanged(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await self._seed(trading_db)
        monkeypatch.setattr(trading_shared, "database", trading_db)
        monkeypatch.setattr(account_service_module, "database", trading_db)

        result = await settlements_module.list_settlements(
            _admin(), owner_id=9102, limit=50
        )
        assert [row["source"] for row in result["settlements"]] == ["ctp:912"]


class TestSettlementListFilters:
    """结算列表：日期过滤、分页、正式单优先（同账号同日隐藏自动快照）。"""

    async def _seed(self, db: Database) -> None:
        cst = ZoneInfo("Asia/Shanghai")

        def day(month: int, day_of_month: int) -> datetime:
            return datetime(2026, month, day_of_month, tzinfo=cst)

        async with db.session() as session:
            session.add_all(
                [
                    models.WebUser(
                        id=9201, username="settle-owner-9201", password_hash="x", role="user"
                    ),
                    models.WebUser(
                        id=9202, username="settle-owner-9202", password_hash="x", role="user"
                    ),
                ]
            )
            await session.flush()
            session.add_all(
                [
                    models.TradeAccount(
                        id=920,
                        owner_id=9201,
                        name="acct-920",
                        broker_id="9999",
                        user_id="u-920",
                        encrypted_password="x",
                        md_front="tcp://md",
                        trade_front="tcp://td-920",
                    ),
                    # 同一 owner 的第二个账号：用于验证不同账号同日互不隐藏。
                    models.TradeAccount(
                        id=921,
                        owner_id=9201,
                        name="acct-921",
                        broker_id="9999",
                        user_id="u-921",
                        encrypted_password="x",
                        md_front="tcp://md",
                        trade_front="tcp://td-921",
                    ),
                    # 他人账号：普通用户 aggregate 不得越权看到。
                    models.TradeAccount(
                        id=922,
                        owner_id=9202,
                        name="acct-922",
                        broker_id="9999",
                        user_id="u-922",
                        encrypted_password="x",
                        md_front="tcp://md",
                        trade_front="tcp://td-922",
                    ),
                ]
            )
            await session.flush()
            session.add_all(
                [
                    # 920：11-02 同时有正式单与自动快照 → 快照必须隐藏。
                    models.Settlement(
                        account_id=920,
                        date=day(11, 2),
                        source="simnow",
                        diff_summary={"ok": True},
                    ),
                    models.Settlement(
                        account_id=920,
                        date=day(11, 2),
                        source="ctp:920",
                        diff_summary={"snapshot": True},
                    ),
                    # 920：其他日仅快照（无正式单）→ 可见。
                    models.Settlement(
                        account_id=920,
                        date=day(11, 3),
                        source="ctp:920",
                        diff_summary={"snapshot": True},
                    ),
                    models.Settlement(
                        account_id=920,
                        date=day(11, 1),
                        source="ctp:920",
                        diff_summary={"snapshot": True},
                    ),
                    # 921：与 920 同一天只有快照 → 不因 920 的正式单被隐藏。
                    models.Settlement(
                        account_id=921,
                        date=day(11, 2),
                        source="ctp:921",
                        diff_summary={"snapshot": True},
                    ),
                    models.Settlement(
                        account_id=921,
                        date=day(11, 3),
                        source="broker",
                        diff_summary={"ok": True},
                    ),
                    # 他人账号记录。
                    models.Settlement(
                        account_id=922,
                        date=day(11, 2),
                        source="ctp:922",
                        diff_summary={"snapshot": True},
                    ),
                ]
            )

    async def test_formal_settlement_hides_same_account_snapshot(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await self._seed(trading_db)
        monkeypatch.setattr(trading_shared, "database", trading_db)

        result = await settlements_module.list_settlements(
            _admin(), account_id=920, limit=50
        )
        # 11-02 只保留正式单；同日快照被隐藏（11-01/11-03 无正式单仍可见）。
        assert [row["source"] for row in result["settlements"]] == [
            "ctp:920",
            "simnow",
            "ctp:920",
        ]
        assert result["total"] == 3
        async with trading_db.session() as session:
            from sqlalchemy import func, select

            count = (
                await session.execute(
                    select(func.count())
                    .select_from(models.Settlement)
                    .where(models.Settlement.account_id == 920)
                )
            ).scalar_one()
        assert count == 4  # 快照行未被删除

    async def test_snapshot_visible_without_formal_and_cross_account(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await self._seed(trading_db)
        monkeypatch.setattr(trading_shared, "database", trading_db)

        result = await settlements_module.list_settlements(
            _admin(), account_id=921, limit=50
        )
        sources = {row["source"] for row in result["settlements"]}
        # 921 同日无正式单 → 快照可见；920 的正式单不影响它。
        assert sources == {"ctp:921", "broker"}

    async def test_pagination_total_page_limit(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await self._seed(trading_db)
        monkeypatch.setattr(trading_shared, "database", trading_db)

        first = await settlements_module.list_settlements(
            _admin(), account_id=920, page=1, limit=2
        )
        assert first["total"] == 3
        assert first["page"] == 1
        assert first["limit"] == 2
        assert [row["source"] for row in first["settlements"]] == ["ctp:920", "simnow"]

        second = await settlements_module.list_settlements(
            _admin(), account_id=920, page=2, limit=2
        )
        assert second["total"] == 3
        assert [row["source"] for row in second["settlements"]] == ["ctp:920"]

    async def test_date_filter_inclusive_cst(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await self._seed(trading_db)
        monkeypatch.setattr(trading_shared, "database", trading_db)

        single = await settlements_module.list_settlements(
            _admin(),
            account_id=921,
            start_date=date(2026, 11, 2),
            end_date=date(2026, 11, 2),
        )
        assert [row["source"] for row in single["settlements"]] == ["ctp:921"]
        assert single["total"] == 1

        open_end = await settlements_module.list_settlements(
            _admin(), account_id=921, start_date=date(2026, 11, 3)
        )
        assert [row["source"] for row in open_end["settlements"]] == ["broker"]

    async def test_start_after_end_returns_422(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fastapi import HTTPException

        await self._seed(trading_db)
        monkeypatch.setattr(trading_shared, "database", trading_db)

        with pytest.raises(HTTPException) as exc:
            await settlements_module.list_settlements(
                _admin(),
                account_id=920,
                start_date=date(2026, 11, 3),
                end_date=date(2026, 11, 2),
            )
        assert exc.value.status_code == 422
        assert "起始日期不能晚于结束日期" in str(exc.value.detail)

    async def test_normal_user_aggregate_scope_unchanged_and_filtered(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await self._seed(trading_db)
        monkeypatch.setattr(trading_shared, "database", trading_db)
        monkeypatch.setattr(account_service_module, "database", trading_db)
        user = models.WebUser(
            id=9201, username="settle-owner-9201", password_hash="x", role="user"
        )

        result = await settlements_module.list_settlements(
            user, aggregate=True, page=1, limit=50
        )
        assert result["aggregate"] is True
        assert result["scope"] == "self"
        assert result["owner_id"] == 9201
        # 本人两账号（920/921），不含他人 922；同日快照按正式单过滤仍生效。
        assert result["total"] == 5
        assert {row["account_id"] for row in result["settlements"]} == {920, 921}
        assert "ctp:922" not in {row["source"] for row in result["settlements"]}


class TestSettlementImportContract:
    """P1-4：新导入强制 account_id；历史 NULL 行只兼容读取。"""

    async def test_manual_import_models_require_account_id(self) -> None:
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            imports_module.SettlementImportIn(date=datetime.now(UTC), source="manual")
        with pytest.raises(ValidationError):
            imports_module.SettlementCtpIn(text="anything")
        with pytest.raises(ValidationError):
            imports_module.SettlementCsvIn(text="contract,direction\nrb2701,LONG\n")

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
        monkeypatch.setattr(trading_shared, "database", trading_db)
        scoped = await settlements_module.list_settlements(_admin(), account_id=701, limit=50)
        assert [row["source"] for row in scoped["settlements"]] == ["ctp:701"]
        unscoped = await settlements_module.list_settlements(
            _admin(), account_id=None, aggregate=True, limit=50
        )
        assert {row["source"] for row in unscoped["settlements"]} == {
            "ctp:701",
            "legacy-manual",
        }


class TestOpenOrderFilter:
    """W12-B1-C03：open=true 只返回活动未满量订单；open+status → 422。"""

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
            await orders_module.list_orders(
                _admin(), status="PENDING", open=True, instance_id=None, limit=100
            )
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
            await orders_module.list_orders(
                user_a, status=None, open=True, instance_id=None, account_id=312, limit=100
            )
        assert exc.value.status_code == 404


class TestTradeDetail:
    """W12-B1-C06b：单笔成交详情（DB 主键定位，owner/admin 鉴权）。"""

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
        user_a = models.WebUser(
            id=111, username="detail-111", password_hash="x", role="user"
        )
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
        # P2-05：详情同样返回柜台时间与本地接收时间（旧订单无报单时间为 null）。
        assert detail["broker_insert_time"] is None
        assert detail["broker_trading_day"] == "20261021"
        assert detail["local_received_at"] is not None
        # 开仓 2@3000 → 平 1@3010：FIFO 盈亏 = 10（与 project_trades 同口径）
        assert detail["pnl"] == "10"
        assert detail["pnl_source"] == "fifo"
        assert "pnl" not in detail["unknown_fields"]
        # W2-07：逐笔手续费不可得（落 0）→ null + unknown_fields
        assert detail["commission"] is None
        assert "commission" in detail["unknown_fields"]

    async def test_open_trade_pnl_is_not_applicable(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ids = await self._seed(trading_db)
        monkeypatch.setattr(trading_shared, "database", trading_db)
        monkeypatch.setattr(account_service_module, "database", trading_db)
        user_a = models.WebUser(
            id=111, username="detail-111", password_hash="x", role="user"
        )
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
        user_a = models.WebUser(
            id=111, username="detail-111", password_hash="x", role="user"
        )
        detail = await trades_module.get_trade_detail(ids["bare"], user_a)
        assert detail["trade_id"] is None
        assert detail["trade_date"] is None
        assert {"trade_id", "trade_date", "commission"} <= set(detail["unknown_fields"])

    async def test_other_users_trade_is_404(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fastapi import HTTPException

        ids = await self._seed(trading_db)
        monkeypatch.setattr(trading_shared, "database", trading_db)
        monkeypatch.setattr(account_service_module, "database", trading_db)
        user_a = models.WebUser(
            id=111, username="detail-111", password_hash="x", role="user"
        )
        with pytest.raises(HTTPException) as exc:
            await trades_module.get_trade_detail(ids["other"], user_a)
        assert exc.value.status_code == 404
        assert exc.value.detail["code"] == "TRADE_NOT_FOUND"

    async def test_missing_trade_is_404(
        self, trading_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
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

    async def test_corrupt_snapshot_is_explicitly_unavailable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class _FakeRedis:
            async def get(self, key: str) -> str | None:
                return "{not-json"

            async def aclose(self) -> None:
                return None

        import redis.asyncio as redis_async

        monkeypatch.setattr(redis_async, "from_url", lambda *_a, **_k: _FakeRedis())
        positions, checked_at, ok, available, error = (
            await positions_module._broker_position_snapshot([1])
        )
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
    """F10 §7.5：浮盈浮亏后端权威（柜台 PositionProfit 优先，缺失 DERIVED/null）。"""

    @pytest.fixture(autouse=True)
    def _quote_environment(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """F80-B：展示选源按 SIM 读 TQ，避免测试访问真实 DB 导致跨事件循环连接。"""

        async def _sim(_account_id: int | None) -> str:
            return "SIM"

        monkeypatch.setattr(trading_shared, "_account_environment", _sim)

    @staticmethod
    def _install_redis(
        monkeypatch: pytest.MonkeyPatch, *, payload: str, quote: str | None = None
    ) -> None:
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

    async def test_broker_position_profit_wins_over_derived(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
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

    async def test_broker_zero_profit_is_not_treated_as_missing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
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

    async def test_missing_broker_profit_derives_long_from_avg_and_quote(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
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

    async def test_missing_broker_profit_derives_short_sign(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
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

    async def test_missing_quote_returns_null_not_zero(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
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

    async def test_stale_or_mismatched_quote_is_unavailable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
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

        self._install_redis(
            monkeypatch, payload=payload, quote=self._quote(contract="SHFE.rb2705")
        )
        positions = (await positions_module._broker_position_snapshot([1]))[0]
        assert positions[0]["float_pnl"] is None
        assert positions[0]["float_pnl_source"] is None

    async def test_invalid_broker_profit_falls_back_to_null(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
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
