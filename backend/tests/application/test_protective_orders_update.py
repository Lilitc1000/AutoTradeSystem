"""保护单：改价/撤单与策略单更新边界。"""

from __future__ import annotations

from decimal import Decimal

import pytest
from sqlalchemy import select

from futures_trading.common.errors import ValidationError
from futures_trading.common.risk_severity import RiskSeverity
from futures_trading.trading.application.risk_protection import order_service as service
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import (
    AuditLog,
    ProtectiveOrder,
    RiskEvent,
)
from tests.application._protective_orders_support import (
    _legacy_trailing_row,
    _seed,
    _seed_fill,
    _strategy_row,
)
from tests.application._protective_orders_support import (
    holding as holding,
)
from tests.application._protective_orders_support import (
    protective_db as protective_db,
)

pytestmark = pytest.mark.asyncio

# 持仓均价：rb2701 多头 3100、空头 3150（tick_size=1）。
LONG_AVG = Decimal("3100")
SHORT_AVG = Decimal("3150")


class TestProtectiveOrders:
    async def test_update_and_cancel_only_armed(self, holding: Database) -> None:
        aid, _bid, ca, _cb = await _seed(holding)
        row = await service.create_protective_order(
            account_id=ca,
            contract="rb2701",
            symbol="rb",
            position_direction="LONG",
            kind="STOP_LOSS",
            trigger_price=3000,
            quantity=1,
            owner_id=aid,
        )
        updated = await service.update_protective_order(row["id"], owner_id=aid, trigger_price=3010, quantity=2)
        assert updated["trigger_price"] == "3010"
        assert updated["quantity"] == "2"
        cancelled = await service.cancel_protective_order(row["id"], owner_id=aid)
        assert cancelled["status"] == "CANCELLED"
        with pytest.raises(service.ProtectiveError) as exc:
            await service.update_protective_order(row["id"], owner_id=aid, trigger_price=3020)
        assert exc.value.status_code == 409
        assert exc.value.code == "PROTECTIVE_NOT_ARMED"
        with pytest.raises(ValidationError, match="不能撤销"):
            await service.cancel_protective_order(row["id"], owner_id=aid)
        async with holding.session() as session:
            db_row = await session.get(ProtectiveOrder, row["id"])
            assert db_row is not None and db_row.status == "CANCELLED"
            assert db_row.trigger_price == Decimal("3010")

    async def test_update_failure_keeps_old_price(self, holding: Database) -> None:
        aid, _bid, ca, _cb = await _seed(holding)
        row = await service.create_protective_order(
            account_id=ca,
            contract="rb2701",
            symbol="rb",
            position_direction="LONG",
            kind="STOP_LOSS",
            trigger_price=3000,
            quantity=1,
            owner_id=aid,
        )
        with pytest.raises(service.ProtectiveError) as exc:
            await service.update_protective_order(row["id"], owner_id=aid, trigger_price=3100)
        assert exc.value.code == "TRIGGER_PRICE_OUT_OF_RANGE"
        async with holding.session() as session:
            db_row = await session.get(ProtectiveOrder, row["id"])
            assert db_row is not None
            assert db_row.trigger_price == Decimal("3000")

    async def test_update_rejects_trailing_request(self, holding: Database) -> None:
        aid, _bid, ca, _cb = await _seed(holding)
        row = await service.create_protective_order(
            account_id=ca,
            contract="rb2701",
            symbol="rb",
            position_direction="LONG",
            kind="STOP_LOSS",
            trigger_price=3000,
            quantity=1,
            owner_id=aid,
        )
        with pytest.raises(service.ProtectiveError) as exc:
            await service.update_protective_order(
                row["id"],
                owner_id=aid,
                trigger_price=2990,
                trailing_mode="TICKS",
                trail_distance=10,
            )
        assert exc.value.code == "TRAILING_DEPRECATED"

    async def test_strategy_managed_row_rejects_manual_update(self, holding: Database) -> None:
        """C08：策略维护单（instance_id 非空）人工改价 409，且无副作用/审计。"""
        aid, _bid, ca, _cb = await _seed(holding)
        row_id = await _strategy_row(holding, aid, ca)
        with pytest.raises(service.ProtectiveError) as exc:
            await service.update_protective_order(row_id, owner_id=aid, trigger_price=3010, actor="po-a")
        assert exc.value.status_code == 409
        assert exc.value.code == "PROTECTIVE_STRATEGY_MANAGED"
        assert exc.value.context == {
            "instance_ids": ["strat-rb-1"],
            "protective_id": "po-strategy-1",
        }
        async with holding.session() as session:
            db_row = await session.get(ProtectiveOrder, row_id)
            assert db_row is not None
            assert db_row.trigger_price == Decimal("3000")
            actions = (await session.execute(select(AuditLog.action))).scalars().all()
        assert "protective.update" not in actions

    async def test_strategy_update_own_armed_leg_succeeds_and_audits(self, holding: Database) -> None:
        """R-08：策略可更新本实例 ARMED 单腿，审计带 source=strategy/before/after。"""
        aid, _bid, ca, _cb = await _seed(holding)
        row_id = await _strategy_row(holding, aid, ca, trigger_price="3000")
        updated = await service.update_strategy_protective_order(
            instance_id="strat-rb-1",
            account_id=ca,
            contract="rb2701",
            symbol="rb",
            kind="STOP_LOSS",
            trigger_price=Decimal("3010"),
            reason="tighten",
        )
        assert updated["id"] == row_id
        assert updated["trigger_price"] == "3010"
        assert updated["instance_id"] == "strat-rb-1"
        assert updated["changed"] is True
        async with holding.session() as session:
            row = await session.get(ProtectiveOrder, row_id)
            assert row is not None and row.trigger_price == Decimal("3010")
            audit = (await session.execute(select(AuditLog).where(AuditLog.action == "protective.update"))).scalar_one()
            assert audit.actor == "strat-rb-1"
            assert audit.detail["source"] == "strategy"
            assert audit.detail["protective_id"] == "po-strategy-1"
            assert Decimal(audit.detail["before_trigger_price"]) == Decimal("3000")
            assert Decimal(audit.detail["after_trigger_price"]) == Decimal("3010")
            assert audit.detail["changed"] is True
            risks = (await session.execute(select(RiskEvent))).scalars().all()
        assert risks == []

    async def test_strategy_update_same_value_is_idempotent_with_changed_false(self, holding: Database) -> None:
        """Q5：同值更新成功、changed=false、写审计但不写 RiskEvent。"""
        aid, _bid, ca, _cb = await _seed(holding)
        row_id = await _strategy_row(holding, aid, ca, trigger_price="3000")
        async with holding.session() as session:
            before = await session.get(ProtectiveOrder, row_id)
            assert before is not None
            before_updated_at = before.updated_at
        updated = await service.update_strategy_protective_order(
            instance_id="strat-rb-1",
            account_id=ca,
            contract="rb2701",
            symbol="rb",
            kind="STOP_LOSS",
            trigger_price=Decimal("3000"),
        )
        assert updated["changed"] is False
        async with holding.session() as session:
            row = await session.get(ProtectiveOrder, row_id)
            assert row is not None
            assert row.trigger_price == Decimal("3000")
            assert row.updated_at == before_updated_at
            audit = (await session.execute(select(AuditLog).where(AuditLog.action == "protective.update"))).scalar_one()
            assert audit.detail["changed"] is False
            risks = (await session.execute(select(RiskEvent))).scalars().all()
        assert risks == []

    async def test_strategy_update_other_instance_or_account_is_404(self, holding: Database) -> None:
        """INV-B4-02：他人/非自身实例按 0 张处理，不泄露存在性。"""
        aid, _bid, ca, cb = await _seed(holding)
        row_id = await _strategy_row(holding, aid, ca, trigger_price="3000")
        for kwargs in (
            {
                "instance_id": "other-instance",
                "account_id": ca,
            },
            {
                "instance_id": "strat-rb-1",
                "account_id": cb,
            },
        ):
            with pytest.raises(service.ProtectiveError) as exc:
                await service.update_strategy_protective_order(
                    contract="rb2701",
                    symbol="rb",
                    kind="STOP_LOSS",
                    trigger_price=Decimal("3010"),
                    **kwargs,
                )
            assert exc.value.status_code == 404
            assert exc.value.code == "PROTECTIVE_STRATEGY_UPDATE_NOT_FOUND"
        async with holding.session() as session:
            row = await session.get(ProtectiveOrder, row_id)
            assert row is not None and row.trigger_price == Decimal("3000")
            actions = (await session.execute(select(AuditLog.action))).scalars().all()
        assert "protective.update" not in actions

    async def test_strategy_update_ambiguous_is_409_and_keeps_both(self, holding: Database) -> None:
        """INV-B4-04：同实例同品种同 kind 多张不自动选，整体拒绝。"""
        aid, _bid, ca, _cb = await _seed(holding)
        first = await _strategy_row(holding, aid, ca, protective_id="po-strategy-1", trigger_price="3000")
        second = await _strategy_row(holding, aid, ca, protective_id="po-strategy-2", trigger_price="2990")
        with pytest.raises(service.ProtectiveError) as exc:
            await service.update_strategy_protective_order(
                instance_id="strat-rb-1",
                account_id=ca,
                contract="rb2701",
                symbol="rb",
                kind="STOP_LOSS",
                trigger_price=Decimal("3010"),
            )
        assert exc.value.status_code == 409
        assert exc.value.code == "PROTECTIVE_STRATEGY_UPDATE_AMBIGUOUS"
        async with holding.session() as session:
            rows = {
                int(row.id): row.trigger_price
                for row in (
                    await session.execute(select(ProtectiveOrder).where(ProtectiveOrder.id.in_([first, second])))
                ).scalars()
            }
            assert rows == {first: Decimal("3000"), second: Decimal("2990")}
            actions = (await session.execute(select(AuditLog.action))).scalars().all()
        assert "protective.update" not in actions

    async def test_strategy_update_ignores_historical_terminal_rows(self, holding: Database) -> None:
        """P0：同键 1 张 ARMED + N 张历史终态时仍可唯一更新 ARMED 行。"""
        aid, _bid, ca, _cb = await _seed(holding)
        armed = await _strategy_row(
            holding,
            aid,
            ca,
            protective_id="po-strategy-armed",
            trigger_price="3000",
        )
        cancelled = await _strategy_row(
            holding,
            aid,
            ca,
            protective_id="po-strategy-cancelled",
            trigger_price="2900",
        )
        filled = await _strategy_row(
            holding,
            aid,
            ca,
            protective_id="po-strategy-filled",
            trigger_price="2800",
        )
        async with holding.session() as session:
            cancelled_row = await session.get(ProtectiveOrder, cancelled)
            filled_row = await session.get(ProtectiveOrder, filled)
            assert cancelled_row is not None and filled_row is not None
            cancelled_row.status = "CANCELLED"
            filled_row.status = "FILLED"
        updated = await service.update_strategy_protective_order(
            instance_id="strat-rb-1",
            account_id=ca,
            contract="rb2701",
            symbol="rb",
            kind="STOP_LOSS",
            trigger_price=Decimal("3010"),
        )
        assert updated["id"] == armed
        assert updated["trigger_price"] == "3010"
        async with holding.session() as session:
            armed_row = await session.get(ProtectiveOrder, armed)
            cancelled_row = await session.get(ProtectiveOrder, cancelled)
            filled_row = await session.get(ProtectiveOrder, filled)
            assert armed_row is not None and armed_row.trigger_price == Decimal("3010")
            assert cancelled_row is not None
            assert cancelled_row.status == "CANCELLED"
            assert cancelled_row.trigger_price == Decimal("2900")
            assert filled_row is not None
            assert filled_row.status == "FILLED"
            assert filled_row.trigger_price == Decimal("2800")

    async def test_strategy_update_history_only_rows_is_not_armed_with_status(self, holding: Database) -> None:
        """P0：同键只剩历史终态时按 NOT_ARMED 拒绝并回传本实例状态。"""
        aid, _bid, ca, _cb = await _seed(holding)
        first = await _strategy_row(holding, aid, ca, protective_id="po-strategy-cancelled")
        second = await _strategy_row(holding, aid, ca, protective_id="po-strategy-filled")
        async with holding.session() as session:
            first_row = await session.get(ProtectiveOrder, first)
            second_row = await session.get(ProtectiveOrder, second)
            assert first_row is not None and second_row is not None
            first_row.status = "CANCELLED"
            second_row.status = "FILLED"
        with pytest.raises(service.ProtectiveError) as exc:
            await service.update_strategy_protective_order(
                instance_id="strat-rb-1",
                account_id=ca,
                contract="rb2701",
                symbol="rb",
                kind="STOP_LOSS",
                trigger_price=Decimal("3010"),
            )
        assert exc.value.status_code == 409
        assert exc.value.code == "PROTECTIVE_NOT_ARMED"
        assert exc.value.context["statuses"] == ["CANCELLED", "FILLED"]

    async def test_strategy_update_rejects_non_armed_and_trailing(self, holding: Database) -> None:
        """INV-B4-03：非 ARMED / 旧 trailing 一律 409，DB 不变。"""
        aid, _bid, ca, _cb = await _seed(holding)
        cancelled = await _strategy_row(holding, aid, ca, protective_id="po-strategy-cancelled")
        trailing = await _strategy_row(
            holding,
            aid,
            ca,
            protective_id="po-strategy-trailing",
            kind="TAKE_PROFIT",
            trigger_price="3200",
            trailing_mode="TICKS",
        )
        async with holding.session() as session:
            row = await session.get(ProtectiveOrder, cancelled)
            assert row is not None
            row.status = "CANCELLED"
        with pytest.raises(service.ProtectiveError) as exc:
            await service.update_strategy_protective_order(
                instance_id="strat-rb-1",
                account_id=ca,
                contract="rb2701",
                symbol="rb",
                kind="STOP_LOSS",
                trigger_price=Decimal("3010"),
            )
        assert exc.value.status_code == 409
        assert exc.value.code == "PROTECTIVE_NOT_ARMED"
        with pytest.raises(service.ProtectiveError) as exc:
            await service.update_strategy_protective_order(
                instance_id="strat-rb-1",
                account_id=ca,
                contract="rb2701",
                symbol="rb",
                kind="TAKE_PROFIT",
                trigger_price=Decimal("3190"),
            )
        assert exc.value.status_code == 409
        assert exc.value.code == "TRAILING_LEGACY_READONLY"
        async with holding.session() as session:
            row = await session.get(ProtectiveOrder, trailing)
            assert row is not None and row.trigger_price == Decimal("3200")

    async def test_strategy_quantity_update_is_bounded_by_parent_remaining(self, holding: Database) -> None:
        """INV-B4-05：数量必须 ≤ 父单剩余；无父单时只允许价格更新。"""
        aid, _bid, ca, _cb = await _seed(holding)
        async with holding.session() as session:
            parent_order_id = await _seed_fill(
                session,
                ca,
                "rb2701",
                "LONG",
                "3100",
                quantity="2",
                tag="strategy-parent",
            )
        row_id = await _strategy_row(
            holding,
            aid,
            ca,
            parent_order_id=parent_order_id,
            quantity="1",
        )
        updated = await service.update_strategy_protective_order(
            instance_id="strat-rb-1",
            account_id=ca,
            contract="rb2701",
            symbol="rb",
            kind="STOP_LOSS",
            quantity=Decimal("2"),
        )
        assert updated["quantity"] == "2"
        with pytest.raises(service.ProtectiveError) as exc:
            await service.update_strategy_protective_order(
                instance_id="strat-rb-1",
                account_id=ca,
                contract="rb2701",
                symbol="rb",
                kind="STOP_LOSS",
                quantity=Decimal("3"),
            )
        assert exc.value.status_code == 409
        assert exc.value.code == "PROTECTIVE_QUANTITY_EXCEEDS_REMAINING"
        async with holding.session() as session:
            row = await session.get(ProtectiveOrder, row_id)
            assert row is not None and row.quantity == Decimal("2")

    async def test_strategy_quantity_without_parent_is_rejected_but_price_succeeds(self, holding: Database) -> None:
        """无法可信计算剩余量时拒绝数量更新；单独价格更新仍合法。"""
        aid, _bid, ca, _cb = await _seed(holding)
        await _strategy_row(holding, aid, ca, trigger_price="3000")
        with pytest.raises(service.ProtectiveError) as exc:
            await service.update_strategy_protective_order(
                instance_id="strat-rb-1",
                account_id=ca,
                contract="rb2701",
                symbol="rb",
                kind="STOP_LOSS",
                quantity=Decimal("1"),
            )
        assert exc.value.status_code == 409
        assert exc.value.code == "PROTECTIVE_QUANTITY_UNAVAILABLE"
        updated = await service.update_strategy_protective_order(
            instance_id="strat-rb-1",
            account_id=ca,
            contract="rb2701",
            symbol="rb",
            kind="STOP_LOSS",
            trigger_price=Decimal("2990"),
        )
        assert updated["trigger_price"] == "2990"
        assert updated["changed"] is True

    async def test_strategy_rejection_risk_event_is_throttled(self, holding: Database) -> None:
        """Q6：同 (instance, reason, symbol, kind) 60s 内只写一条 RiskEvent。"""
        _aid, _bid, ca, _cb = await _seed(holding)
        kwargs = {
            "instance_id": "strat-rb-1",
            "account_id": ca,
            "reason_code": "PROTECTIVE_STRATEGY_UPDATE_NOT_FOUND",
            "symbol": "rb",
            "kind": "STOP_LOSS",
            "contract": "rb2701",
        }
        await service.record_strategy_protective_update_rejection(**kwargs)
        await service.record_strategy_protective_update_rejection(**kwargs)
        async with holding.session() as session:
            risks = (await session.execute(select(RiskEvent))).scalars().all()
        assert len(risks) == 1
        assert risks[0].rule == "PROTECTIVE_STRATEGY_UPDATE"
        assert risks[0].severity == RiskSeverity.HIGH
        assert risks[0].detail["reason_code"] == kwargs["reason_code"]
        assert risks[0].detail["account_id"] == ca

        other = dict(kwargs, reason_code="PROTECTIVE_QUANTITY_EXCEEDS_REMAINING")
        await service.record_strategy_protective_update_rejection(**other)
        async with holding.session() as session:
            assert len((await session.execute(select(RiskEvent))).scalars().all()) == 2

    async def test_strategy_single_leg_update_does_not_touch_oco_sibling(self, holding: Database) -> None:
        """Q4/INV-B4-08：策略只改目标腿，兄弟腿与 oco_group 保持不变。"""
        aid, _bid, ca, _cb = await _seed(holding)
        stop_id = await _strategy_row(
            holding,
            aid,
            ca,
            protective_id="po-strategy-stop",
            kind="STOP_LOSS",
            trigger_price="3000",
            oco_group="oco-strategy",
        )
        take_id = await _strategy_row(
            holding,
            aid,
            ca,
            protective_id="po-strategy-take",
            kind="TAKE_PROFIT",
            trigger_price="3200",
            oco_group="oco-strategy",
        )
        updated = await service.update_strategy_protective_order(
            instance_id="strat-rb-1",
            account_id=ca,
            contract="rb2701",
            symbol="rb",
            kind="STOP_LOSS",
            trigger_price=Decimal("3010"),
        )
        assert updated["id"] == stop_id
        async with holding.session() as session:
            stop = await session.get(ProtectiveOrder, stop_id)
            take = await session.get(ProtectiveOrder, take_id)
            assert stop is not None and stop.trigger_price == Decimal("3010")
            assert stop.oco_group == "oco-strategy"
            assert take is not None and take.trigger_price == Decimal("3200")
            assert take.oco_group == "oco-strategy"
            actions = (await session.execute(select(AuditLog.action))).scalars().all()
        assert actions.count("protective.update") == 1
        assert "protective.oco.update" not in actions

    async def test_legacy_trailing_row_is_readonly(self, holding: Database) -> None:
        aid, _bid, ca, _cb = await _seed(holding)
        row_id = await _legacy_trailing_row(holding, aid, ca)
        with pytest.raises(service.ProtectiveError) as exc:
            await service.update_protective_order(row_id, owner_id=aid, trigger_price=2990)
        assert exc.value.status_code == 409
        assert exc.value.code == "TRAILING_LEGACY_READONLY"
        # 仍可撤销
        cancelled = await service.cancel_protective_order(row_id, owner_id=aid)
        assert cancelled["status"] == "CANCELLED"
