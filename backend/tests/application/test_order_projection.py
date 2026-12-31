"""订单生命周期投影测试。

覆盖：挂单阶段订单行存在、0/1/2/3/5 状态过渡、撤单、拒单；订单投影与
FillWriter 双写时按 order_id 幂等合并，互不覆盖。
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy import select

from futures_trading.common.risk_severity import RiskSeverity
from futures_trading.trading.application.execution import order_projection as projection_module
from futures_trading.trading.application.execution.order_projection import (
    RESERVATION_REASON,
    claim_order_idempotency,
    persist_order_record,
    refresh_order_fill,
    reject_order_reservation,
    upsert_order,
)
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database

pytestmark = pytest.mark.asyncio


def _record(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "order_id": "ord-proj-1",
        "order_ref": "101",
        "front_id": 1,
        "session_id": 2,
        "instance_id": "manual",
        "contract": "rb2701",
        "symbol": "rb",
        "direction": "LONG",
        "offset": "OPEN",
        "quantity": "3",
        "price_type": "LIMIT",
        "limit_price": "3000",
        "status": "PENDING",
        "filled_quantity": "0",
    }
    payload.update(overrides)
    return payload


@pytest.fixture(autouse=True)
def _patch_db(db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(projection_module, "database", db)


class TestOrderProjection:
    async def test_overlong_signal_id_is_truncated_not_dropped(self, db: Database) -> None:
        """任何入口传入超长 signal_id 都不得让整行投影 INSERT 失败。"""
        await persist_order_record(_record(signal_id="manual-" + "a" * 32))
        async with db.session() as session:
            row = (await session.execute(select(models.Order))).scalars().one()
        assert row.signal_id is not None
        assert len(row.signal_id) == 32
        assert row.order_id == "ord-proj-1"

    async def test_pending_order_row_exists_before_fill(self, db: Database) -> None:
        await persist_order_record(_record())
        async with db.session() as session:
            row = (await session.execute(select(models.Order))).scalars().one()
        assert row.status == "PENDING"
        assert row.filled_quantity == Decimal("0")
        assert row.order_ref == "101"
        assert row.front_id == 1
        assert row.session_id == 2

    async def test_status_sequence_transitions_without_regression(self, db: Database) -> None:
        # 未成交 → 部分成交 → 已成交（0/1/2 由成交/委托回报驱动）
        await persist_order_record(_record(status="PENDING"))
        await persist_order_record(_record(status="SUBMITTED"))
        await persist_order_record(_record(status="PARTIAL", filled_quantity="1"))
        # 3/5 过渡回报按当前状态落投影，不得置 CANCELLED
        await persist_order_record(_record(status="SUBMITTED", filled_quantity="1"))
        await persist_order_record(_record(status="FILLED", filled_quantity="3"))
        async with db.session() as session:
            row = (await session.execute(select(models.Order))).scalars().one()
        assert row.status == "FILLED"
        assert row.filled_quantity == Decimal("3")

    async def test_late_transition_does_not_downgrade_filled(self, db: Database) -> None:
        await persist_order_record(_record(status="FILLED", filled_quantity="3"))
        await persist_order_record(_record(status="SUBMITTED", filled_quantity="1"))
        async with db.session() as session:
            row = (await session.execute(select(models.Order))).scalars().one()
        assert row.status == "FILLED"
        assert row.filled_quantity == Decimal("3")

    async def test_cancel_sets_cancelled(self, db: Database) -> None:
        await persist_order_record(_record(status="SUBMITTED"))
        await persist_order_record(_record(status="CANCELLED"))
        async with db.session() as session:
            row = (await session.execute(select(models.Order))).scalars().one()
        assert row.status == "CANCELLED"

    async def test_reject_sets_reason(self, db: Database) -> None:
        await persist_order_record(_record(status="PENDING"))
        await persist_order_record(_record(status="REJECTED", reject_reason="CTP: 持仓不足"))
        async with db.session() as session:
            row = (await session.execute(select(models.Order))).scalars().one()
        assert row.status == "REJECTED"
        assert row.reject_reason == "CTP: 持仓不足"

    async def test_placeholder_reject_reason_can_be_upgraded(self, db: Database) -> None:
        """真实错误回报必须能覆盖先前的占位拒单原因。"""
        await persist_order_record(
            _record(
                status="REJECTED",
                reject_reason="CTP 拒单（柜台未提供原因；OrderSubmitStatus=4）",
            )
        )
        await persist_order_record(_record(status="REJECTED", reject_reason="CTP 报单错误 31: 资金不足"))
        async with db.session() as session:
            row = (await session.execute(select(models.Order))).scalars().one()
        assert row.status == "REJECTED"
        assert row.reject_reason == "CTP 报单错误 31: 资金不足"

    async def test_triple_tuple_is_filled_when_missing(self, db: Database) -> None:
        await persist_order_record(_record(order_ref=None, front_id=None, session_id=None, status="PENDING"))
        await persist_order_record(_record(status="SUBMITTED"))
        async with db.session() as session:
            row = (await session.execute(select(models.Order))).scalars().one()
        assert (row.order_ref, row.front_id, row.session_id) == ("101", 1, 2)

    async def test_quantity_never_grows_from_filled_quantity(self, db: Database) -> None:
        """更新已有订单不得用成交累计量撑大 quantity。"""
        await persist_order_record(_record(quantity="2", filled_quantity="0", status="SUBMITTED"))
        # 后续回报带错量/累计量也不得改委托量
        await persist_order_record(_record(quantity="5", filled_quantity="3", status="PARTIAL"))
        async with db.session() as session:
            row = (await session.execute(select(models.Order))).scalars().one()
        assert row.quantity == Decimal("2")

    async def test_overfill_is_reported_and_quantity_unchanged(
        self, db: Database, caplog: pytest.LogCaptureFixture
    ) -> None:
        """quantity=2、trades 累计 3 → P0 风险事件 + PARTIAL，quantity 仍 2。"""
        await persist_order_record(_record(quantity="2", filled_quantity="0", status="SUBMITTED"))
        async with db.session() as session:
            order = (await session.execute(select(models.Order))).scalars().one()
            session.add_all(
                [
                    models.Trade(
                        order_pk=order.id,
                        quantity=Decimal("2"),
                        price=Decimal("3000"),
                        trade_id="overfill-1",
                        ts=datetime.now(UTC),
                    ),
                    models.Trade(
                        order_pk=order.id,
                        quantity=Decimal("1"),
                        price=Decimal("3010"),
                        trade_id="overfill-2",
                        ts=datetime.now(UTC),
                    ),
                ]
            )
            await session.flush()
            with caplog.at_level("ERROR", logger=projection_module.__name__):
                total = await refresh_order_fill(session, order.id, status="FILLED")
        assert total == Decimal("3")
        async with db.session() as session:
            order = (await session.execute(select(models.Order))).scalars().one()
            events = (await session.execute(select(models.RiskEvent))).scalars().all()
        assert order.quantity == Decimal("2")  # 委托量不变
        assert order.filled_quantity == Decimal("2")  # DB 约束内，超量部分不掩盖
        assert order.status == "PARTIAL"  # 不得显示为正常 FILLED
        assert len(events) == 1
        assert events[0].rule == "ORDER_OVERFILL"
        assert events[0].severity == RiskSeverity.CRITICAL
        assert Decimal(str(events[0].detail["filled_total"])) == Decimal("3")
        assert any("超量成交" in record.getMessage() for record in caplog.records)

    async def test_instance_id_placeholder_can_be_corrected_but_real_not_overwritten(self, db: Database) -> None:
        """manual → 真实实例可纠正；已有真实实例不被覆盖。"""
        await persist_order_record(_record(instance_id="manual", status="PENDING"))
        await persist_order_record(_record(instance_id="strategy-real", status="SUBMITTED"))
        async with db.session() as session:
            row = (await session.execute(select(models.Order))).scalars().one()
        assert row.instance_id == "strategy-real"

        # 真实实例已落库：后续投影（含回退为 manual）不得覆盖
        await persist_order_record(_record(instance_id="another-real", status="SUBMITTED"))
        await persist_order_record(_record(instance_id="manual", status="SUBMITTED"))
        async with db.session() as session:
            row = (await session.execute(select(models.Order))).scalars().one()
        assert row.instance_id == "strategy-real"

    async def test_insert_uses_passed_quantity_without_filled_max(self, db: Database) -> None:
        """插入时 quantity 使用传入值，不再取 max(quantity, filled)。"""
        async with db.session() as session:
            await upsert_order(
                session,
                _record(quantity="2", filled_quantity="3", status="PARTIAL"),
            )
        async with db.session() as session:
            row = (await session.execute(select(models.Order))).scalars().one()
        assert row.quantity == Decimal("2")
        assert row.filled_quantity == Decimal("2")  # 插入值受 DB 约束限制


async def test_persist_order_record_contains_integrity_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """订单投影 IntegrityError 不得打断订单消费者。"""
    from sqlalchemy.exc import IntegrityError

    async def boom(*_args: object, **_kwargs: object) -> int:
        raise IntegrityError("INSERT orders", {}, Exception("duplicate"))

    monkeypatch.setattr(projection_module, "upsert_order", boom)
    assert await persist_order_record(_record()) == 0


async def test_idempotency_reservation_merges_with_submit_projection(
    db: Database,
) -> None:
    """F-82 A1-4：占位行与后续提交投影（同 order_id）合并为同一行。"""
    record = _record(order_ref=None, front_id=None, session_id=None)
    assert await claim_order_idempotency(record) is True

    # 提交投影沿用 adapters.submit 的 order_id（= instance-key）→ upsert 占位行。
    await persist_order_record({**record, "order_ref": "101", "status": "SUBMITTED"})
    async with db.session() as session:
        rows = (await session.execute(select(models.Order))).scalars().all()
        assert len(rows) == 1
        assert rows[0].order_id == "ord-proj-1"
        assert rows[0].idempotency_key == "ctp:ord-proj-1"
        assert rows[0].order_ref == "101"
        assert rows[0].status == "SUBMITTED"


async def test_reservation_placeholder_reason_clears_when_order_progresses(
    db: Database,
) -> None:
    """占位 reject_reason 在订单推进到非 REJECTED 状态后清除，真实拒单原因保留。"""
    record = _record(
        order_id="ord-res-progress",
        idempotency_key="key-res-progress",
        order_ref=None,
        front_id=None,
        session_id=None,
        status="PENDING",
        reject_reason=RESERVATION_REASON,
    )
    assert await claim_order_idempotency(record) is True
    await persist_order_record({**record, "order_ref": "101", "status": "SUBMITTED"})
    await persist_order_record(
        {
            **record,
            "order_ref": "101",
            "status": "FILLED",
            "filled_quantity": "3",
        }
    )
    async with db.session() as session:
        row = (await session.execute(select(models.Order))).scalars().one()
    assert row.status == "FILLED"
    assert row.reject_reason is None

    await persist_order_record(
        {
            **record,
            "order_id": "ord-real-reject",
            "idempotency_key": "key-real-reject",
            "order_ref": "102",
            "status": "REJECTED",
            "reject_reason": "CTP 拒单（资金不足）",
        }
    )
    async with db.session() as session:
        rejected = (
            await session.execute(select(models.Order).where(models.Order.order_id == "ord-real-reject"))
        ).scalar_one()
    assert rejected.status == "REJECTED"
    assert rejected.reject_reason == "CTP 拒单（资金不足）"


async def test_idempotency_reservation_rejects_duplicate_key_and_observes(
    db: Database,
) -> None:
    """F-82 A1-4：同 key 第二次占位返回 False，且写风险事件 + 审计。"""
    record = _record()
    assert await claim_order_idempotency(record) is True
    assert await claim_order_idempotency(record) is False

    async with db.session() as session:
        orders = (await session.execute(select(models.Order))).scalars().all()
        assert len(orders) == 1  # 重复指令不得新增订单行
        risk = (
            (
                await session.execute(
                    select(models.RiskEvent).where(models.RiskEvent.rule == projection_module.DUPLICATE_ORDER_RULE)
                )
            )
            .scalars()
            .all()
        )
        assert len(risk) == 1
        audit = (
            (
                await session.execute(
                    select(models.AuditLog).where(
                        models.AuditLog.action == projection_module.DUPLICATE_ORDER_AUDIT_ACTION
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(audit) == 1


async def test_reject_order_reservation_sets_terminal_state_only_before_submit(
    db: Database,
) -> None:
    """F-82 严重级：未下发柜台才置 REJECTED；已提交订单绝不能被误置。"""
    pending = {
        **_record(order_id="ord-res-pending", idempotency_key="key-res-pending"),
        # 生产占位记录不携带三件套（尚未下发柜台）。
        "order_ref": None,
        "front_id": None,
        "session_id": None,
        "reject_reason": RESERVATION_REASON,
    }
    assert await claim_order_idempotency(pending) is True
    async with db.session() as session:
        before = (
            await session.execute(select(models.Order).where(models.Order.order_id == "ord-res-pending"))
        ).scalar_one()
    assert (before.status, before.reject_reason, before.order_ref) == (
        "PENDING",
        RESERVATION_REASON,
        None,
    )
    assert await reject_order_reservation("ord-res-pending", "router refused") is True
    async with db.session() as session:
        row = (
            await session.execute(select(models.Order).where(models.Order.order_id == "ord-res-pending"))
        ).scalar_one()
    assert row.status == "REJECTED"
    assert str(row.reject_reason).startswith(projection_module.RESERVATION_REJECTED_PREFIX)

    submitted = {
        **_record(order_id="ord-res-submitted", idempotency_key="key-res-submitted"),
        "order_ref": None,
        "front_id": None,
        "session_id": None,
        "reject_reason": RESERVATION_REASON,
    }
    assert await claim_order_idempotency(submitted) is True
    # 提交投影补上 order_ref（已交柜台）
    await persist_order_record({**submitted, "order_ref": "101", "status": "SUBMITTED"})
    assert await reject_order_reservation("ord-res-submitted", "late error") is False
    async with db.session() as session:
        row = (
            await session.execute(select(models.Order).where(models.Order.order_id == "ord-res-submitted"))
        ).scalar_one()
    assert row.status == "SUBMITTED"
    assert row.order_ref == "101"


async def test_broker_times_are_persisted_verbatim(db: Database) -> None:
    """柜台 InsertTime/TradingDay 原样落库，不拼日期/不转时区。"""
    await persist_order_record(
        _record(
            broker_insert_time="09:01:02",
            broker_trading_day="20261114",
        )
    )
    async with db.session() as session:
        row = (await session.execute(select(models.Order))).scalars().one()
    assert row.broker_insert_time == "09:01:02"
    assert row.broker_trading_day == "20261114"


async def test_later_record_without_broker_times_does_not_clear_them(
    db: Database,
) -> None:
    """成交/迟到回报没有柜台字段时，只能补齐、不能清空已落库原值。"""
    await persist_order_record(
        _record(
            broker_insert_time="09:01:02",
            broker_trading_day="20261114",
        )
    )
    await persist_order_record(
        _record(
            status="FILLED",
            filled_quantity="3",
            broker_insert_time=None,
            broker_trading_day=None,
        )
    )
    async with db.session() as session:
        row = (await session.execute(select(models.Order))).scalars().one()
    assert row.status == "FILLED"
    assert row.broker_insert_time == "09:01:02"
    assert row.broker_trading_day == "20261114"
