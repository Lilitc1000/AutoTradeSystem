"""成交落库测试（P1）：FillWriter 持久化 trade.fill（upsert orders + append trades）。"""

from __future__ import annotations

import asyncio
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from futures_trading.common.risk_severity import RiskSeverity
from futures_trading.trading.application.execution import fill_writer as fill_writer_module
from futures_trading.trading.application.execution.fill_writer import FillWriter
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database
from tests.support.protective import patch_protective_database

pytestmark = pytest.mark.asyncio


@pytest.fixture
def writer(db: Database, monkeypatch: pytest.MonkeyPatch) -> FillWriter:
    """FillWriter + fixture DB 注入（与 test_trading_router 同款模式）。"""
    monkeypatch.setattr(fill_writer_module, "database", db)
    return FillWriter()


def _fill(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "order_id": "ord-1",
        "instance_id": "manual",
        "symbol": "rb",
        "contract": "rb2701",
        "direction": "LONG",
        "offset": "OPEN",
        "quantity": "2",
        "filled_quantity": "2",
        "avg_fill_price": "3067",
        "price": "3067",
        "commission": "12.5",
        "trade_id": "t-1",
        "status": "FILLED",
        "ts": "14:05:30",
    }
    payload.update(overrides)
    return payload


async def _seed_submit_projection(
    db: Database,
    *,
    order_id: str = "ord-1",
    quantity: str = "3",
    status: str = "SUBMITTED",
    account_id: int | None = None,
) -> None:
    """先落提交投影（orders.quantity 的真实来源）。"""
    async with db.session() as session:
        session.add(
            models.Order(
                order_id=order_id,
                idempotency_key=f"ctp:{order_id}",
                account_id=account_id,
                instance_id="i1",
                contract="rb2701",
                symbol="rb",
                direction="LONG",
                offset="OPEN",
                quantity=Decimal(quantity),
                price_type="LIMIT",
                limit_price=Decimal("3067"),
                status=status,
                filled_quantity=Decimal("0"),
                order_ref="101",
                front_id=1,
                session_id=2,
            )
        )


async def _seed_trade_account(db: Database, *, user_id: str) -> int:
    async with db.session() as session:
        account = models.TradeAccount(
            name=f"account-{user_id}",
            broker_id="9999",
            user_id=user_id,
            encrypted_password="x",
            app_id="",
            encrypted_auth_code="",
            md_front="tcp://md",
            trade_front="tcp://td",
        )
        session.add(account)
        await session.flush()
        return int(account.id)


class TestFillWriter:
    async def test_persist_creates_order_and_trade(self, writer: FillWriter, db: Database) -> None:
        await _seed_submit_projection(db, quantity="2", status="PENDING")
        assert await writer.persist(_fill()) is True
        async with db.session() as session:
            orders = (await session.execute(select(models.Order))).scalars().all()
            trades = (await session.execute(select(models.Trade))).scalars().all()
        assert len(orders) == 1
        order = orders[0]
        assert order.order_id == "ord-1"
        # 提交投影的幂等键与数量不被成交覆盖
        assert order.idempotency_key == "ctp:ord-1"
        assert order.instance_id == "i1"
        assert order.symbol == "rb"
        assert order.direction == "LONG"
        assert order.offset == "OPEN"
        assert order.status == "FILLED"
        assert order.quantity == Decimal("2")
        assert order.avg_fill_price == Decimal("3067")
        assert len(trades) == 1
        assert trades[0].price == Decimal("3067")
        assert trades[0].quantity == Decimal("2")
        assert trades[0].commission == Decimal("12.5")
        assert trades[0].ts.tzinfo is not None

    async def test_ctp_commission_persisted_with_source(
        self, writer: FillWriter, db: Database, caplog: pytest.LogCaptureFixture
    ) -> None:
        """ctp 来源手续费原值落库，且不产生手续费告警。"""
        await _seed_submit_projection(db, quantity="2")
        with caplog.at_level("WARNING", logger=fill_writer_module.__name__):
            assert (
                await writer.persist(_fill(commission="12.5", commission_source="ctp"))
                is True
            )
        async with db.session() as session:
            trade = (await session.execute(select(models.Trade))).scalars().one()
        assert trade.commission == Decimal("12.5")
        assert not any("手续费" in record.getMessage() for record in caplog.records)

    async def test_missing_commission_persists_zero_with_warning(
        self, writer: FillWriter, db: Database, caplog: pytest.LogCaptureFixture
    ) -> None:
        """手续费缺失不得静默，落 0 同时带 order/trade 标识告警。"""
        await _seed_submit_projection(db, quantity="2")
        payload = _fill()
        payload.pop("commission")
        with caplog.at_level("WARNING", logger=fill_writer_module.__name__):
            assert await writer.persist(payload) is True
        async with db.session() as session:
            trade = (await session.execute(select(models.Trade))).scalars().one()
        assert trade.commission == Decimal("0")
        messages = [record.getMessage() for record in caplog.records]
        assert any(
            "手续费缺失" in message
            and "order_id=ord-1" in message
            and "trade_id=t-1" in message
            for message in messages
        )

    async def test_zero_commission_persists_zero_with_warning(
        self, writer: FillWriter, db: Database, caplog: pytest.LogCaptureFixture
    ) -> None:
        """柜台明确返回 0 也要可观测，不能当成正常的非零手续费。"""
        await _seed_submit_projection(db, quantity="2")
        with caplog.at_level("WARNING", logger=fill_writer_module.__name__):
            assert (
                await writer.persist(
                    _fill(commission="0", commission_source="ctp_zero")
                )
                is True
            )
        async with db.session() as session:
            trade = (await session.execute(select(models.Trade))).scalars().one()
        assert trade.commission == Decimal("0")
        messages = [record.getMessage() for record in caplog.records]
        assert any(
            "手续费为 0" in message and "来源=ctp_zero" in message
            for message in messages
        )

    async def test_missing_submit_projection_marks_quantity_unknown(
        self, writer: FillWriter, db: Database, caplog: pytest.LogCaptureFixture
    ) -> None:
        """缺提交投影时成交仍落库，但明确标记委托量未知且不显示 FILLED。"""
        with caplog.at_level("WARNING", logger=fill_writer_module.__name__):
            assert await writer.persist(_fill(quantity="2", filled_quantity="2")) is True
        async with db.session() as session:
            order = (await session.execute(select(models.Order))).scalars().one()
            trades = (await session.execute(select(models.Trade))).scalars().all()
        # 成交不能丢
        assert [trade.quantity for trade in trades] == [Decimal("2")]
        # 委托量未知：不是累计成交量语义，且显式标记 + PARTIAL，不冒充正常 FILLED
        assert order.quantity == Decimal("2")  # 本笔成交量仅作占位
        assert order.status == "PARTIAL"
        assert "提交投影缺失" in str(order.reject_reason)
        assert "委托量未知" in str(order.reject_reason)
        assert any("提交投影缺失" in record.getMessage() for record in caplog.records)

    async def test_fill_persists_account_id(self, writer: FillWriter, db: Database) -> None:
        async with db.session() as session:
            account = models.TradeAccount(
                name="fill-account",
                broker_id="9999",
                user_id="fill-user",
                encrypted_password="cipher",
                app_id="simnow_client_test",
                encrypted_auth_code="",
                md_front="tcp://127.0.0.1:1",
                trade_front="tcp://127.0.0.1:1",
            )
            session.add(account)
            await session.flush()
            account_id = account.id
        await writer.persist(_fill(account_id=account_id, trade_id="acct-trade-1"))
        async with db.session() as session:
            order = (await session.execute(select(models.Order))).scalars().one()
            trade = (await session.execute(select(models.Trade))).scalars().one()
        assert order.account_id == account_id
        assert trade.account_id == account_id  # Trade 也落账号归属

    async def test_per_fill_quantity_and_cumulative_order_total(
        self, writer: FillWriter, db: Database
    ) -> None:
        """M1/P0-3：提交投影 quantity=3 + 两笔成交 1/2 → trades 1/2，订单 3/3。"""
        await _seed_submit_projection(db, quantity="3")
        await writer.persist(
            _fill(quantity="1", filled_quantity="1", avg_fill_price="3066", price="3066",
                  trade_id="t-1", status="PARTIAL")
        )
        await writer.persist(
            _fill(quantity="2", filled_quantity="3", avg_fill_price="3068", price="3068",
                  trade_id="t-2", status="FILLED")
        )
        async with db.session() as session:
            order = (await session.execute(select(models.Order))).scalars().one()
            trades = (
                (await session.execute(select(models.Trade).order_by(models.Trade.id))).scalars().all()
            )
            total = (await session.execute(select(func.sum(models.Trade.quantity)))).scalar_one()
        assert [trade.quantity for trade in trades] == [Decimal("1"), Decimal("2")]
        assert order.filled_quantity == Decimal("3")
        assert total == Decimal("3")
        assert order.quantity == Decimal("3")  # 来自提交投影，不被成交累计撑大
        assert order.avg_fill_price == Decimal("3067.33333333")

    async def test_duplicate_trade_id_is_idempotent(
        self, writer: FillWriter, db: Database
    ) -> None:
        """M16：同一 trade_id 投递 3 次只落 1 行，订单成交量不变。"""
        payload = _fill(quantity="2", filled_quantity="2", trade_id="dup-1")
        assert await writer.persist(payload) is True
        assert await writer.persist({**payload, "ts": "14:05:31"}) is False
        assert await writer.persist({**payload, "ts": "14:05:32"}) is False
        async with db.session() as session:
            order = (await session.execute(select(models.Order))).scalars().one()
            count = (
                await session.execute(select(func.count()).select_from(models.Trade))
            ).scalar_one()
            total = (await session.execute(select(func.sum(models.Trade.quantity)))).scalar_one()
        assert count == 1
        assert order.filled_quantity == Decimal("2")
        assert total == Decimal("2")

    async def test_fill_updates_existing_submit_projection_without_overwrite(
        self, writer: FillWriter, db: Database
    ) -> None:
        """trade_gateway 提交时已写订单行（quantity=3/三件套）；FillWriter 只补成交量。"""
        async with db.session() as session:
            session.add(
                models.Order(
                    order_id="ord-1",
                    idempotency_key="ctp:ord-1",
                    instance_id="manual",
                    contract="rb2701",
                    symbol="rb",
                    direction="LONG",
                    offset="OPEN",
                    quantity=Decimal("3"),
                    price_type="LIMIT",
                    limit_price=Decimal("3067"),
                    status="SUBMITTED",
                    filled_quantity=Decimal("0"),
                    order_ref="101",
                    front_id=1,
                    session_id=2,
                )
            )
        await writer.persist(
            _fill(quantity="1", filled_quantity="1", trade_id="t-dw-1", status="PARTIAL")
        )
        await writer.persist(_fill(quantity="2", filled_quantity="3", trade_id="t-dw-2"))
        async with db.session() as session:
            order = (await session.execute(select(models.Order))).scalars().one()
        assert order.order_ref == "101"
        assert order.front_id == 1
        assert order.session_id == 2
        assert order.quantity == Decimal("3")  # 订单原始量不被成交累计覆盖
        assert order.filled_quantity == Decimal("3")
        assert order.status == "FILLED"

    async def test_missing_order_id_skipped(self, writer: FillWriter, db: Database) -> None:
        assert await writer.persist(_fill(order_id="")) is False
        async with db.session() as session:
            count = (await session.execute(select(func.count()).select_from(models.Trade))).scalar_one()
        assert count == 0

    async def test_fill_ts_time_only_anchored_to_today(self, writer: FillWriter, db: Database) -> None:
        await writer.persist(_fill(ts="14:05:30"))
        async with db.session() as session:
            trade = (await session.execute(select(models.Trade))).scalars().one()
        beijing = ZoneInfo("Asia/Shanghai")
        local = trade.ts.astimezone(beijing)
        assert local.date() == datetime.now(beijing).date()
        assert (local.hour, local.minute, local.second) == (14, 5, 30)  # CTP TradeTime 北京时间


async def test_bracket_failure_rolls_back_fill(
    writer: FillWriter, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """保护单创建失败必须回滚成交，不能出现“成交成功但保护单丢失”。"""
    async with db.session() as session:
        owner = models.WebUser(username="bracket-fail-owner", password_hash="x", role="user")
        session.add(owner)
        await session.flush()
        account = models.TradeAccount(
            owner_id=owner.id,
            name="bracket-fail-account", broker_id="9999", user_id="bracket-fail-user",
            encrypted_password="x", app_id="", encrypted_auth_code="",
            md_front="tcp://a", trade_front="tcp://a",
        )
        session.add(account)
        await session.flush()
        account_id = account.id

    async def boom(**_kwargs: object) -> None:
        raise RuntimeError("bracket insert failed")

    monkeypatch.setattr(fill_writer_module, "upsert_bracket_from_fill", boom)
    with pytest.raises(RuntimeError, match="bracket insert failed"):
        await writer.persist(
            _fill(account_id=account_id, stop_loss_price="2950", trade_id="p1-10-t1")
        )
    async with db.session() as session:
        order_count = (
            await session.execute(select(func.count()).select_from(models.Order))
        ).scalar_one()
        trade_count = (
            await session.execute(select(func.count()).select_from(models.Trade))
        ).scalar_one()
        bracket_count = (
            await session.execute(select(func.count()).select_from(models.ProtectiveOrder))
        ).scalar_one()
    assert (order_count, trade_count, bracket_count) == (0, 0, 0)


async def test_fill_with_stop_loss_creates_oco_bracket(
    writer: FillWriter, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_protective_database(monkeypatch, db)
    async with db.session() as session:
        owner = models.WebUser(username="bracket-owner", password_hash="x", role="user")
        session.add(owner)
        await session.flush()
        account = models.TradeAccount(
            owner_id=owner.id,
            name="bracket-account", broker_id="9999", user_id="bracket-user",
            encrypted_password="x", app_id="", encrypted_auth_code="",
            md_front="tcp://a", trade_front="tcp://a",
        )
        session.add(account)
        await session.flush()
        account_id = account.id
    await writer.persist(
        _fill(
            account_id=account_id,
            stop_loss_price="2950",
            take_profit_price="3150",
        )
    )
    async with db.session() as session:
        rows = (
            await session.execute(
                select(models.ProtectiveOrder).where(models.ProtectiveOrder.account_id == account_id)
            )
        ).scalars().all()
    assert {row.kind for row in rows} == {"STOP_LOSS", "TAKE_PROFIT"}
    assert {row.oco_group for row in rows} == {"ord-1"}
    assert {row.parent_order_id for row in rows} == {"ord-1"}
    assert {row.status for row in rows} == {"ARMED"}


async def test_parse_fill_ts_beijing_to_utc() -> None:
    """CTP TradeTime 按北京时间解释后再转 UTC（勿直接贴 UTC 标签）。"""
    ts = fill_writer_module._parse_fill_ts("00:30:00")
    local = ts.astimezone(ZoneInfo("Asia/Shanghai"))
    assert (local.hour, local.minute) == (0, 30)
    assert ts.utcoffset() is not None and ts.utcoffset().total_seconds() == 0


async def test_parse_fill_ts_uses_trade_date_across_midnight() -> None:
    """CTP TradeDate + TradeTime 组合：00:30 属于成交日，不是“收到当天”。"""
    ts = fill_writer_module._parse_fill_ts("00:30:00", "20261103")
    local = ts.astimezone(ZoneInfo("Asia/Shanghai"))
    assert local.date().isoformat() == "2026-11-03"
    assert (local.hour, local.minute) == (0, 30)
    assert ts.utcoffset() is not None and ts.utcoffset().total_seconds() == 0


async def test_persist_saves_trade_date_and_uses_it_for_ts(
    writer: FillWriter, db: Database
) -> None:
    await writer.persist(_fill(trade_date="20261103", ts="00:30:00"))
    async with db.session() as session:
        trade = (await session.execute(select(models.Trade))).scalars().one()
    assert trade.trade_date == "20261103"
    local = trade.ts.astimezone(ZoneInfo("Asia/Shanghai"))
    assert local.date().isoformat() == "2026-11-03"
    assert (local.hour, local.minute) == (0, 30)


async def test_fill_writes_broker_trading_day_without_clearing_insert_time(
    writer: FillWriter, db: Database
) -> None:
    """成交回报补订单柜台交易日，但不覆盖已有报单时间。"""
    await _seed_submit_projection(db)
    async with db.session() as session:
        order = (await session.execute(select(models.Order))).scalars().one()
        order.broker_insert_time = "09:01:02"
    await writer.persist(_fill(trade_date="20261103", ts="00:30:00"))
    async with db.session() as session:
        order = (await session.execute(select(models.Order))).scalars().one()
    assert order.broker_trading_day == "20261103"
    assert order.broker_insert_time == "09:01:02"


class TestTradeIdempotencyAcrossAccounts:
    """NULL 账号部分唯一索引 + 跨账号同 trade_id 隔离。"""

    async def test_duplicate_null_account_trade_id_only_once(
        self, writer: FillWriter, db: Database
    ) -> None:
        payload = _fill(account_id=None, trade_id="dup-null-1")
        assert await writer.persist(payload) is True
        assert await writer.persist({**payload, "ts": "14:05:31"}) is False
        async with db.session() as session:
            trades = (await session.execute(select(models.Trade))).scalars().all()
        assert len(trades) == 1
        assert trades[0].trade_id == "dup-null-1"
        assert trades[0].account_id is None

    async def test_same_trade_id_across_accounts_kept(
        self, writer: FillWriter, db: Database
    ) -> None:
        account_a = await _seed_trade_account(db, user_id="idt-a")
        account_b = await _seed_trade_account(db, user_id="idt-b")
        assert (
            await writer.persist(
                _fill(order_id="idt-o-a", account_id=account_a, trade_id="same-trade-id")
            )
            is True
        )
        assert (
            await writer.persist(
                _fill(order_id="idt-o-b", account_id=account_b, trade_id="same-trade-id")
            )
            is True
        )
        async with db.session() as session:
            rows = (
                await session.execute(select(models.Trade).order_by(models.Trade.id))
            ).scalars().all()
        assert [(row.account_id, row.trade_id) for row in rows] == [
            (account_a, "same-trade-id"),
            (account_b, "same-trade-id"),
        ]

    async def test_concurrent_null_account_trade_id_only_once(
        self, writer: FillWriter, db: Database
    ) -> None:
        payload = _fill(account_id=None, trade_id="concurrent-null-1")
        results = await asyncio.gather(
            writer.persist(payload),
            writer.persist({**payload, "ts": "14:05:31"}),
        )
        assert sorted(results) == [False, True]
        async with db.session() as session:
            count = (
                await session.execute(
                    select(func.count()).select_from(models.Trade).where(
                        models.Trade.trade_id == "concurrent-null-1"
                    )
                )
            ).scalar_one()
        assert count == 1

    async def test_integrity_error_is_contained(
        self, writer: FillWriter, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def boom(*_args: object, **_kwargs: object) -> bool:
            raise IntegrityError("INSERT trades", {}, Exception("duplicate"))

        monkeypatch.setattr(fill_writer_module, "insert_trade_if_new", boom)
        assert await writer.persist(_fill(trade_id="integrity-1")) is False
        async with db.session() as session:
            trade_count = (
                await session.execute(select(func.count()).select_from(models.Trade))
            ).scalar_one()
            order_count = (
                await session.execute(select(func.count()).select_from(models.Order))
            ).scalar_one()
        assert (trade_count, order_count) == (0, 0)  # 失败事务整体回滚


class TestFillAccountMismatch:
    """成交账号与订单归属不一致 → fail-closed，绝不写跨账号行。"""

    async def test_fill_account_mismatch_rejected(
        self,
        writer: FillWriter,
        db: Database,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        account_a = await _seed_trade_account(db, user_id="mismatch-a")
        account_b = await _seed_trade_account(db, user_id="mismatch-b")
        await _seed_submit_projection(db, order_id="ord-mismatch", account_id=account_a)
        with caplog.at_level("ERROR", logger=fill_writer_module.__name__):
            assert (
                await writer.persist(
                    _fill(
                        order_id="ord-mismatch",
                        account_id=account_b,
                        trade_id="mismatch-t-1",
                    )
                )
                is False
            )
        async with db.session() as session:
            order = (
                await session.execute(
                    select(models.Order).where(models.Order.order_id == "ord-mismatch")
                )
            ).scalars().one()
            trade_count = (
                await session.execute(select(func.count()).select_from(models.Trade))
            ).scalar_one()
            events = (
                await session.execute(
                    select(models.RiskEvent).where(
                        models.RiskEvent.rule == fill_writer_module.FILL_ACCOUNT_MISMATCH_RULE
                    )
                )
            ).scalars().all()
        assert trade_count == 0  # 不写跨账号成交行
        assert order.account_id == account_a
        assert order.filled_quantity == Decimal("0")
        assert len(events) == 1
        assert events[0].severity == RiskSeverity.CRITICAL
        assert events[0].detail["order_account_id"] == str(account_a)
        assert events[0].detail["fill_account_id"] == str(account_b)
        assert any("账号与订单归属不一致" in record.getMessage() for record in caplog.records)
