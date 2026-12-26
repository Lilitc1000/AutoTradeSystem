"""重启恢复 intent 收敛与 ownership/柜台一致性。

纯函数覆盖决策矩阵；真实 PG 覆盖 PENDING 不复活、EXECUTING/UNKNOWN 按
订单投影收敛/撤单、ownership 与柜台一致/不一致。
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

import pytest
from sqlalchemy import select

from futures_trading.trading.application.execution.broker_position_snapshot import (
    BrokerPositionSnapshot,
)
from futures_trading.trading.application.execution.lock_guard import SNAPSHOT_OK
from futures_trading.trading.application.execution.projections import DerivedPosition
from futures_trading.trading.application.strategy.live import strategy_live_recovery as recovery
from futures_trading.trading.application.strategy.live.strategy_live_recovery import (
    OrderRecoveryState,
    decide_intent_recovery,
    ownership_diffs,
    recover_instance_intents,
    split_order_ids,
)
from futures_trading.trading.infrastructure.persistence.models import (
    AuditLog,
    Order,
    OrderOutbox,
    RiskEvent,
    StrategyOrderIntent,
    StrategyPositionOwnership,
)


def _order(
    order_id: str,
    *,
    status: str = "FILLED",
    quantity: str = "5",
    filled: str = "5",
) -> OrderRecoveryState:
    return OrderRecoveryState(
        order_id=order_id,
        status=status,
        quantity=Decimal(quantity),
        filled=Decimal(filled),
    )


async def test_split_order_ids_is_stable_and_deduped() -> None:
    assert split_order_ids(None) == ()
    assert split_order_ids("a, b,a,,") == ("a", "b")


async def test_decide_requires_order_identity() -> None:
    decision = decide_intent_recovery(intent_id="i1", order_ids=(), orders={})
    assert decision.status == "UNKNOWN"
    assert decision.unresolved is True


async def test_decide_active_order_requests_cancel_and_stays_unknown() -> None:
    decision = decide_intent_recovery(
        intent_id="i1",
        order_ids=("o1", "o2"),
        orders={
            "o1": _order("o1", status="FILLED", filled="2"),
            "o2": _order("o2", status="PARTIAL", quantity="3", filled="1"),
        },
    )
    assert decision.status == "UNKNOWN"
    assert decision.cancel_orders == ("o2",)


async def test_decide_missing_local_order_stays_unknown() -> None:
    decision = decide_intent_recovery(intent_id="i1", order_ids=("o1",), orders={})
    assert decision.status == "UNKNOWN"
    assert decision.cancel_orders == ("o1",)


async def test_decide_fully_filled_is_executed() -> None:
    decision = decide_intent_recovery(
        intent_id="i1",
        order_ids=("o1", "o2"),
        orders={
            "o1": _order("o1", quantity="2", filled="2"),
            "o2": _order("o2", quantity="3", filled="3"),
        },
    )
    assert decision.status == "EXECUTED"


async def test_decide_partial_then_cancelled_is_cancelled() -> None:
    decision = decide_intent_recovery(
        intent_id="i1",
        order_ids=("o1",),
        orders={"o1": _order("o1", status="CANCELLED", quantity="5", filled="2")},
    )
    assert decision.status == "CANCELLED"
    assert decision.cancel_reason == recovery.RESTART_RECOVERY_REASON


async def test_decide_all_rejected_is_rejected() -> None:
    decision = decide_intent_recovery(
        intent_id="i1",
        order_ids=("o1", "o2"),
        orders={
            "o1": _order("o1", status="REJECTED", filled="0"),
            "o2": _order("o2", status="REJECTED", filled="0"),
        },
    )
    assert decision.status == "REJECTED"


def _position(contract: str, direction: str, quantity: str) -> DerivedPosition:
    value = Decimal(quantity)
    return DerivedPosition(
        instance_id="si-recovery",
        contract=contract,
        symbol="rb",
        direction=direction,
        quantity=value,
        today_quantity=value,
        yesterday_quantity=Decimal("0"),
        avg_price=Decimal("3500"),
    )


async def test_ownership_diffs_flags_unavailable_snapshot() -> None:
    diffs = ownership_diffs(
        [("rb", "rb2701", "LONG", Decimal("2"))],
        [],
        "missing",
    )
    assert diffs == ["BROKER_POSITION_SNAPSHOT_MISSING"]


async def test_ownership_diffs_matches_contract_and_direction() -> None:
    assert (
        ownership_diffs(
            [("rb", "rb2701", "LONG", Decimal("2"))],
            [_position("rb2701", "LONG", "2")],
            SNAPSHOT_OK,
        )
        == []
    )
    diffs = ownership_diffs(
        [("rb", "rb2701", "LONG", Decimal("2"))],
        [_position("rb2701", "LONG", "1")],
        SNAPSHOT_OK,
    )
    assert diffs
    assert "ownership=2" in diffs[0]


async def test_ownership_diffs_flags_external_and_excess_positions() -> None:
    """P0：柜台有本实例无归属的持仓（外部/其它策略）必须判差异。

    无 ownership 时也不能直接返回一致；否则外部持仓会与新开仓叠加。
    """
    external = ownership_diffs(
        [],
        [_position("rb2701", "LONG", "1")],
        SNAPSHOT_OK,
    )
    assert external
    assert external[0].startswith("EXTERNAL/rb2701/LONG")
    assert "broker=1" in external[0]

    # 数量多出同样判差异（只减仓），不能因为方向一致就放行。
    excess = ownership_diffs(
        [("rb", "rb2701", "LONG", Decimal("2"))],
        [_position("rb2701", "LONG", "3")],
        SNAPSHOT_OK,
    )
    assert excess
    assert "ownership=2 broker=3" in excess[0]


pytestmark = pytest.mark.asyncio


@pytest.fixture
async def recovery_db(db):
    from futures_trading.trading.infrastructure.persistence.models import (
        TradeAccount,
        WebUser,
    )

    async with db.session() as session:
        session.add(
            WebUser(
                id=1,
                username="recovery-owner",
                password_hash="x",
                role="user",
                status="active",
                live_enabled=True,
            )
        )
    async with db.session() as session:
        session.add(
            TradeAccount(
                id=7,
                owner_id=1,
                name="recovery-account",
                broker_id="9999",
                environment="SIM",
                ctp_session_profile="STANDARD",
                user_id="recovery-user",
                encrypted_password="enc",
                encrypted_auth_code="enc",
                md_front="tcp://127.0.0.1:1",
                trade_front="tcp://127.0.0.1:2",
                is_active=True,
            )
        )
    async with db.session() as session:
        session.add(
            TradeAccount(
                id=8,
                owner_id=1,
                name="recovery-other-account",
                broker_id="9999",
                environment="SIM",
                ctp_session_profile="STANDARD",
                user_id="recovery-other-user",
                encrypted_password="enc",
                encrypted_auth_code="enc",
                md_front="tcp://127.0.0.1:3",
                trade_front="tcp://127.0.0.1:4",
                # 同一 owner 只允许一个 active 账号；其它账号只作历史账本夹具。
                is_active=False,
            )
        )
    return db


def _intent(
    *,
    intent_id: str,
    status: str,
    action: str = "OPEN",
    order_ids: str | None = None,
    account_id: int | None = 7,
    symbol: str = "rb",
    contract: str = "rb2701",
) -> StrategyOrderIntent:
    return StrategyOrderIntent(
        intent_id=intent_id,
        intent_key=f"key-{intent_id}",
        instance_id="si-recovery",
        account_id=account_id,
        rule_id="s1",
        symbol=symbol,
        contract=contract,
        action=action,
        direction="LONG",
        quantity_mode="RISK",
        signal_bar_close_ts=datetime(2026, 1, 5, 9, 15),
        signal_bar_close=Decimal("3500"),
        signal_timeframe="15m",
        execution_timeframe="1m",
        execution_open_ts=datetime(2026, 1, 5, 9, 16),
        status=status,
        order_ids=order_ids,
    )


def _order_row(
    *,
    order_id: str,
    status: str,
    quantity: str = "5",
    filled: str = "0",
    account_id: int = 7,
) -> Order:
    return Order(
        order_id=order_id,
        idempotency_key=f"idem-{order_id}",
        account_id=account_id,
        instance_id="si-recovery",
        signal_id="intent-1",
        contract="rb2701",
        symbol="rb",
        direction="LONG",
        offset="OPEN",
        quantity=Decimal(quantity),
        price_type="LIMIT",
        limit_price=Decimal("3500"),
        status=status,
        filled_quantity=Decimal(filled),
    )


async def test_recovery_cancels_pending_without_publishing(recovery_db) -> None:
    async with recovery_db.session() as session:
        session.add(_intent(intent_id="i-pending", status="PENDING"))
    async with recovery_db.session() as session:
        report = await recover_instance_intents(
            session,
            instance_id="si-recovery",
            account_id=7,
        )
    assert report.cancelled_pending == 1
    assert report.can_trade is True
    async with recovery_db.session() as session:
        row = (
            await session.execute(select(StrategyOrderIntent).where(StrategyOrderIntent.intent_id == "i-pending"))
        ).scalar_one()
        assert row.status == "CANCELLED"
        assert row.cancel_reason == recovery.RESTART_DROP_REASON
        audits = (
            (await session.execute(select(AuditLog).where(AuditLog.action == recovery.AUDIT_INTENT_RECOVERY)))
            .scalars()
            .all()
        )
        assert audits


async def test_recovery_ignores_other_account_intents(recovery_db) -> None:
    """P0：恢复只收敛当前绑定账号；其它账号的 intent/订单不得撤单/收敛。"""
    async with recovery_db.session() as session:
        session.add(
            _intent(
                intent_id="i-other",
                status="EXECUTING",
                order_ids="o-other",
                account_id=8,
            )
        )
        session.add(
            _intent(
                intent_id="i-other-pending",
                status="PENDING",
                account_id=8,
                symbol="cu",
                contract="cu2701",
            )
        )
        session.add(_order_row(order_id="o-other", status="PARTIAL", filled="1", account_id=8))
    async with recovery_db.session() as session:
        report = await recover_instance_intents(
            session,
            instance_id="si-recovery",
            account_id=7,
        )
    assert report.can_trade is True
    assert report.unknown == 0
    async with recovery_db.session() as session:
        rows = (
            (
                await session.execute(
                    select(StrategyOrderIntent).where(StrategyOrderIntent.intent_id.in_(("i-other", "i-other-pending")))
                )
            )
            .scalars()
            .all()
        )
        assert {row.status for row in rows} == {"EXECUTING", "PENDING"}


async def test_recovery_null_account_intent_fail_closed(recovery_db) -> None:
    """P0：历史 intent 没有 account_id → 不收敛、不撤单，但阻断恢复开仓。"""
    async with recovery_db.session() as session:
        session.add(
            _intent(
                intent_id="i-null",
                status="EXECUTING",
                order_ids="o-null",
                account_id=None,
            )
        )
        session.add(_order_row(order_id="o-null", status="PARTIAL", filled="1"))
    async with recovery_db.session() as session:
        report = await recover_instance_intents(
            session,
            instance_id="si-recovery",
            account_id=7,
        )
    assert report.unknown == 1
    assert report.can_trade is False
    assert "i-null" in report.unresolved_intents
    async with recovery_db.session() as session:
        row = (
            await session.execute(select(StrategyOrderIntent).where(StrategyOrderIntent.intent_id == "i-null"))
        ).scalar_one()
        assert row.status == "EXECUTING"
        risks = (
            (await session.execute(select(RiskEvent).where(RiskEvent.rule == recovery.RISK_RECOVERY_UNKNOWN)))
            .scalars()
            .all()
        )
        assert risks


async def test_recovery_converges_terminal_order(recovery_db) -> None:
    async with recovery_db.session() as session:
        session.add(_intent(intent_id="i-done", status="EXECUTING", order_ids="o-done"))
        session.add(_order_row(order_id="o-done", status="FILLED", filled="5"))
    async with recovery_db.session() as session:
        report = await recover_instance_intents(session, instance_id="si-recovery", account_id=7)
    assert report.executed == 1
    assert report.can_trade is True


async def test_recovery_cancels_active_order_and_stays_unknown(recovery_db) -> None:
    async with recovery_db.session() as session:
        session.add(_intent(intent_id="i-active", status="EXECUTING", order_ids="o-active"))
        session.add(_order_row(order_id="o-active", status="PARTIAL", filled="2"))
    async with recovery_db.session() as session:
        report = await recover_instance_intents(
            session,
            instance_id="si-recovery",
            account_id=7,
        )
    assert report.unknown == 1
    assert report.can_trade is False
    async with recovery_db.session() as session:
        cancel_rows = list(
            (await session.execute(select(OrderOutbox).where(OrderOutbox.target_order_id == "o-active")))
            .scalars()
            .all()
        )
        assert len(cancel_rows) == 1
        assert cancel_rows[0].command_type == "CANCEL"
        assert cancel_rows[0].account_id == 7
        row = (
            await session.execute(select(StrategyOrderIntent).where(StrategyOrderIntent.intent_id == "i-active"))
        ).scalar_one()
        assert row.status == "UNKNOWN"
        risks = (
            (await session.execute(select(RiskEvent).where(RiskEvent.rule == recovery.RISK_RECOVERY_UNKNOWN)))
            .scalars()
            .all()
        )
        assert risks


async def test_ownership_consistency_uses_broker_snapshot(recovery_db) -> None:
    async with recovery_db.session() as session:
        session.add(
            StrategyPositionOwnership(
                instance_id="si-recovery",
                account_id=7,
                symbol="rb",
                contract="rb2701",
                direction="LONG",
                rule_id="s1",
                opened_qty=Decimal("2"),
                remaining_qty=Decimal("2"),
                acquired_at=datetime(2026, 1, 5, 9, 16),
            )
        )
    snapshot = BrokerPositionSnapshot(
        positions=[_position("rb2701", "LONG", "2")],
        state=SNAPSHOT_OK,
    )
    async with recovery_db.session() as session:
        diffs = await recovery.evaluate_ownership_consistency(
            session,
            instance_id="si-recovery",
            account_id=7,
            snapshot=snapshot,
        )
    assert diffs == []
    mismatched = BrokerPositionSnapshot(
        positions=[_position("rb2701", "LONG", "1")],
        state=SNAPSHOT_OK,
    )
    async with recovery_db.session() as session:
        diffs = await recovery.evaluate_ownership_consistency(
            session,
            instance_id="si-recovery",
            account_id=7,
            snapshot=mismatched,
        )
    assert diffs


async def test_ownership_without_rows_still_checks_broker_snapshot(
    recovery_db,
) -> None:
    """P0：本实例没有 ownership 也必须读柜台快照。

    柜台有的持仓对实例来说就是外部持仓（不得放行新开仓）；快照不可用
    同样必须判差异并保持只减仓，不能因“没有 ownership”直接返回一致。
    """
    external = BrokerPositionSnapshot(
        positions=[_position("rb2701", "LONG", "1")],
        state=SNAPSHOT_OK,
    )
    async with recovery_db.session() as session:
        diffs = await recovery.evaluate_ownership_consistency(
            session,
            instance_id="si-recovery",
            account_id=7,
            snapshot=external,
        )
    assert diffs
    assert diffs[0].startswith("EXTERNAL/rb2701/LONG")

    unavailable = BrokerPositionSnapshot(
        positions=[],
        state="missing",
        detail="没有柜台持仓快照",
    )
    async with recovery_db.session() as session:
        diffs = await recovery.evaluate_ownership_consistency(
            session,
            instance_id="si-recovery",
            account_id=7,
            snapshot=unavailable,
        )
    assert diffs == ["BROKER_POSITION_SNAPSHOT_MISSING"]


async def test_ownership_query_is_account_scoped(recovery_db) -> None:
    """P0：其它账号的 ownership 不得参与本账号的一致性判定。"""
    async with recovery_db.session() as session:
        session.add(
            StrategyPositionOwnership(
                instance_id="si-recovery",
                account_id=8,
                symbol="rb",
                contract="rb2701",
                direction="LONG",
                rule_id="s1",
                opened_qty=Decimal("2"),
                remaining_qty=Decimal("2"),
                acquired_at=datetime(2026, 1, 5, 9, 16),
            )
        )
    snapshot = BrokerPositionSnapshot(positions=[], state=SNAPSHOT_OK)
    async with recovery_db.session() as session:
        diffs = await recovery.evaluate_ownership_consistency(
            session,
            instance_id="si-recovery",
            account_id=7,
            snapshot=snapshot,
        )
    # 账号 8 的归属不会被当成账号 7 的 ownership；快照为空 → 一致。
    assert diffs == []


async def test_ownership_one_vs_broker_two_blocks_recovery(recovery_db) -> None:
    """C5 P0：SIM 重启时 ownership=1、柜台=2 必须判差异并保持只减仓。

    C5 事故中 SIM 因“非 LIVE”跳过 ownership↔柜台对账，柜台 2 手而
    ownership 只有 1 条仍报 can_trade=true。该用例锁定数字口径：
    差异 → recovery payload can_trade=false；快照不可用同样阻断。
    """
    async with recovery_db.session() as session:
        session.add(
            StrategyPositionOwnership(
                instance_id="si-own-mismatch",
                account_id=7,
                symbol="ag",
                contract="ag2702",
                direction="LONG",
                rule_id="s1",
                opened_qty=Decimal("1"),
                remaining_qty=Decimal("1"),
                acquired_at=datetime(2026, 1, 5, 9, 16),
            )
        )
    broker_two = BrokerPositionSnapshot(
        positions=[_position("ag2702", "LONG", "2")],
        state=SNAPSHOT_OK,
    )
    async with recovery_db.session() as session:
        diffs = await recovery.evaluate_ownership_consistency(
            session,
            instance_id="si-own-mismatch",
            account_id=7,
            snapshot=broker_two,
        )
    assert len(diffs) == 1
    assert diffs[0].startswith("ag/ag2702/LONG: ownership=1.0000 broker=2")
    payload = recovery.recovery_audit_payload("si-own-mismatch", recovery.IntentRecoveryReport(), ownership_diffs=diffs)
    assert payload["ownership_diffs"] == diffs
    assert payload["can_trade"] is False

    unavailable = BrokerPositionSnapshot(positions=[], state="missing")
    async with recovery_db.session() as session:
        diffs_missing = await recovery.evaluate_ownership_consistency(
            session,
            instance_id="si-own-mismatch",
            account_id=7,
            snapshot=unavailable,
        )
    assert diffs_missing == ["BROKER_POSITION_SNAPSHOT_MISSING"]
    assert (
        recovery.recovery_audit_payload(
            "si-own-mismatch",
            recovery.IntentRecoveryReport(),
            ownership_diffs=diffs_missing,
        )["can_trade"]
        is False
    )


async def test_recovery_open_executed_rebuilds_ownership(recovery_db) -> None:
    """成交后重启（ownership 未落库）：按订单累计成交重建归属，不重复开仓。"""
    async with recovery_db.session() as session:
        session.add(
            StrategyPositionOwnership(
                instance_id="si-recovery",
                account_id=7,
                symbol="ag",
                contract="ag2702",
                direction="LONG",
                rule_id="s1",
                opened_qty=Decimal("1"),
                remaining_qty=Decimal("0"),
                reserved_qty=Decimal("1"),
                acquired_at=datetime(2026, 1, 5, 9, 16),
            )
        )
    async with recovery_db.session() as session:
        session.add(
            _intent(
                intent_id="i-open-executed",
                status="EXECUTING",
                order_ids="o-open-executed",
                symbol="ag",
                contract="ag2702",
            )
        )
    async with recovery_db.session() as session:
        session.add(
            _order_row(
                order_id="o-open-executed",
                status="FILLED",
                quantity="1",
                filled="1",
            )
        )
    async with recovery_db.session() as session:
        report = await recover_instance_intents(session, instance_id="si-recovery", account_id=7)
    assert report.executed == 1
    async with recovery_db.session() as session:
        rows = list(
            (
                await session.execute(
                    select(StrategyPositionOwnership).where(StrategyPositionOwnership.instance_id == "si-recovery")
                )
            )
            .scalars()
            .all()
        )
    assert len(rows) == 1
    assert Decimal(rows[0].remaining_qty) == Decimal("1")
    assert Decimal(rows[0].reserved_qty) == Decimal("0")
    assert rows[0].released_at is None


async def test_recovery_open_rejected_releases_reservation(recovery_db) -> None:
    """拒单后重启：占位释放（reservation 原因），允许下一根重新评估。"""
    async with recovery_db.session() as session:
        session.add(
            StrategyPositionOwnership(
                instance_id="si-recovery",
                account_id=7,
                symbol="ag",
                contract="ag2702",
                direction="LONG",
                rule_id="s1",
                opened_qty=Decimal("1"),
                remaining_qty=Decimal("0"),
                reserved_qty=Decimal("1"),
                acquired_at=datetime(2026, 1, 5, 9, 16),
            )
        )
    async with recovery_db.session() as session:
        session.add(
            _intent(
                intent_id="i-open-rejected",
                status="EXECUTING",
                order_ids="o-open-rejected",
                symbol="ag",
                contract="ag2702",
            )
        )
    async with recovery_db.session() as session:
        session.add(
            _order_row(
                order_id="o-open-rejected",
                status="REJECTED",
                quantity="1",
                filled="0",
            )
        )
    async with recovery_db.session() as session:
        report = await recover_instance_intents(session, instance_id="si-recovery", account_id=7)
    assert report.rejected == 1
    async with recovery_db.session() as session:
        row = (
            await session.execute(
                select(StrategyPositionOwnership).where(StrategyPositionOwnership.instance_id == "si-recovery")
            )
        ).scalar_one()
    assert row.released_at is not None
    assert row.release_reason == recovery.RESERVATION_RELEASE_REASON
    assert Decimal(row.reserved_qty) == Decimal("0")


async def test_recovery_close_filled_reduces_ownership(recovery_db) -> None:
    """平仓成交后重启：按成交回减 ownership，减到 0 释放 FLAT。"""
    async with recovery_db.session() as session:
        session.add(
            StrategyPositionOwnership(
                instance_id="si-recovery",
                account_id=7,
                symbol="ag",
                contract="ag2702",
                direction="LONG",
                rule_id="s1",
                opened_qty=Decimal("1"),
                remaining_qty=Decimal("1"),
                reserved_qty=Decimal("0"),
                acquired_at=datetime(2026, 1, 5, 9, 16),
            )
        )
    async with recovery_db.session() as session:
        session.add(
            _intent(
                intent_id="i-close-executed",
                status="EXECUTING",
                action="CLOSE",
                order_ids="o-close-executed",
                symbol="ag",
                contract="ag2702",
            )
        )
    async with recovery_db.session() as session:
        session.add(
            _order_row(
                order_id="o-close-executed",
                status="FILLED",
                quantity="1",
                filled="1",
            )
        )
    async with recovery_db.session() as session:
        report = await recover_instance_intents(session, instance_id="si-recovery", account_id=7)
    assert report.executed == 1
    async with recovery_db.session() as session:
        row = (
            await session.execute(
                select(StrategyPositionOwnership).where(StrategyPositionOwnership.instance_id == "si-recovery")
            )
        ).scalar_one()
    assert Decimal(row.remaining_qty) == Decimal("0")
    assert row.released_at is not None
    assert row.release_reason == "FLAT"


# ---------------------------------------------------------------- 撤单 outbox


async def test_recovery_writes_cancel_outbox_in_same_transaction(
    recovery_db,
) -> None:
    async with recovery_db.session() as session:
        session.add(
            _intent(
                intent_id="i-active-outbox",
                status="EXECUTING",
                order_ids="o-active-outbox",
            )
        )
        session.add(_order_row(order_id="o-active-outbox", status="PARTIAL", filled="2"))
    async with recovery_db.session() as session:
        report = await recover_instance_intents(
            session,
            instance_id="si-recovery",
            account_id=7,
        )

    assert report.unknown == 1
    # 硬切后撤单只写 outbox，不在事务内 direct publish（INV-O4A-7）。
    async with recovery_db.session() as session:
        rows = list(
            (await session.execute(select(OrderOutbox).where(OrderOutbox.target_order_id == "o-active-outbox")))
            .scalars()
            .all()
        )
        assert len(rows) == 1
        row = rows[0]
        assert row.command_type == "CANCEL"
        assert row.status == "PENDING"
        assert row.account_id == 7
        assert row.source == "STRATEGY"
        assert row.quantity == Decimal("3")
        assert row.expires_at.tzinfo is not None
        intent = (
            await session.execute(select(StrategyOrderIntent).where(StrategyOrderIntent.intent_id == "i-active-outbox"))
        ).scalar_one()
        assert intent.status == "UNKNOWN"


async def test_recovery_cancel_outbox_rolls_back_with_transaction(
    recovery_db,
) -> None:
    async with recovery_db.session() as session:
        session.add(
            _intent(
                intent_id="i-rollback-outbox",
                status="EXECUTING",
                order_ids="o-rollback-outbox",
            )
        )
        session.add(_order_row(order_id="o-rollback-outbox", status="PARTIAL", filled="1"))

    with pytest.raises(RuntimeError, match="force rollback"):
        async with recovery_db.session() as session:
            await recover_instance_intents(
                session,
                instance_id="si-recovery",
                account_id=7,
            )
            raise RuntimeError("force rollback")

    async with recovery_db.session() as session:
        rows = list(
            (await session.execute(select(OrderOutbox).where(OrderOutbox.target_order_id == "o-rollback-outbox")))
            .scalars()
            .all()
        )
        # C13：事务回滚则撤单 outbox 不落，绝不“已发撤单但状态没落库”。
        assert rows == []
        intent = (
            await session.execute(
                select(StrategyOrderIntent).where(StrategyOrderIntent.intent_id == "i-rollback-outbox")
            )
        ).scalar_one()
        assert intent.status == "EXECUTING"


def _as_resting(row: StrategyOrderIntent, client_id: str = "R-1") -> StrategyOrderIntent:
    row.order_kind = "RESTING_LIMIT"
    row.limit_price = Decimal("3490")
    row.ttl_bars = 2
    row.ttl_remaining = 2
    row.client_order_id = client_id
    return row


async def test_recovery_pending_resting_intent_is_cancelled_not_revived(recovery_db) -> None:
    """B-02 P2a：重启时尚未提交的 resting intent 必须 RESTART_DROPPED，不重放挂单。"""
    async with recovery_db.session() as session:
        session.add(_as_resting(_intent(intent_id="i-rest-pending", status="PENDING"), "R-PENDING"))
    async with recovery_db.session() as session:
        report = await recover_instance_intents(session, instance_id="si-recovery", account_id=7)
    assert report.cancelled_pending == 1
    assert report.can_trade is True
    async with recovery_db.session() as session:
        row = (
            await session.execute(select(StrategyOrderIntent).where(StrategyOrderIntent.intent_id == "i-rest-pending"))
        ).scalar_one()
        assert row.status == "CANCELLED"
        assert row.cancel_reason == recovery.RESTART_DROP_REASON
        assert row.order_kind == "RESTING_LIMIT"
        assert row.client_order_id == "R-PENDING"


async def test_recovery_executing_resting_with_active_order_cancels_and_stays_unknown(recovery_db) -> None:
    """B-02 P2a：已挂 resting 单重启时按订单投影收敛；有活动单→UNKNOWN+CANCEL。"""
    async with recovery_db.session() as session:
        session.add(
            _as_resting(
                _intent(intent_id="i-rest-active", status="EXECUTING", order_ids="o-rest-active"),
                "R-ACTIVE",
            )
        )
        session.add(_order_row(order_id="o-rest-active", status="PARTIAL", filled="1"))
    async with recovery_db.session() as session:
        report = await recover_instance_intents(session, instance_id="si-recovery", account_id=7)
    assert report.unknown == 1
    assert report.can_trade is False
    async with recovery_db.session() as session:
        cancel_rows = list(
            (await session.execute(select(OrderOutbox).where(OrderOutbox.target_order_id == "o-rest-active")))
            .scalars()
            .all()
        )
        assert len(cancel_rows) == 1
        assert cancel_rows[0].command_type == "CANCEL"
        row = (
            await session.execute(select(StrategyOrderIntent).where(StrategyOrderIntent.intent_id == "i-rest-active"))
        ).scalar_one()
        assert row.status == "UNKNOWN"
        assert row.ttl_remaining == 2
        assert row.cancel_reason is None


async def test_recovery_universe_removed_open_uses_unique_cancel_reason(recovery_db) -> None:
    """滚动名单重启恢复时，已移出品种的 OPEN 统一用 UNIVERSE_REMOVED（PENDING 与撤单 outbox）。"""
    async with recovery_db.session() as session:
        session.add(_intent(intent_id="u-removed", status="PENDING", symbol="i", contract="i2701"))
        session.add(_intent(intent_id="u-keep", status="PENDING"))
        session.add(
            _intent(
                intent_id="u-rest-active",
                status="EXECUTING",
                order_ids="o-u-rest",
                symbol="cu",
                contract="cu2701",
            )
        )
        session.add(_intent(intent_id="u-close", status="PENDING", action="CLOSE", symbol="i", contract="i2701"))
        session.add(_order_row(order_id="o-u-rest", status="PARTIAL", filled="1"))
    async with recovery_db.session() as session:
        report = await recover_instance_intents(
            session,
            instance_id="si-recovery",
            account_id=7,
            universe_removed=frozenset({"i", "cu"}),
        )
    assert report.cancelled_pending == 3
    assert report.unknown == 1
    async with recovery_db.session() as session:
        rows = {
            row.intent_id: row
            for row in (
                await session.execute(
                    select(StrategyOrderIntent).where(
                        StrategyOrderIntent.intent_id.in_(("u-removed", "u-keep", "u-rest-active", "u-close"))
                    )
                )
            )
            .scalars()
            .all()
        }
        assert rows["u-removed"].status == "CANCELLED"
        assert rows["u-removed"].cancel_reason == "UNIVERSE_REMOVED"
        assert rows["u-keep"].cancel_reason == recovery.RESTART_DROP_REASON
        # CLOSE 不属于被移除品种的新开仓：仍走恢复丢弃原因。
        assert rows["u-close"].cancel_reason == recovery.RESTART_DROP_REASON
        assert rows["u-rest-active"].status == "UNKNOWN"
        cancel_rows = (
            (await session.execute(select(OrderOutbox).where(OrderOutbox.target_order_id == "o-u-rest")))
            .scalars()
            .all()
        )
        assert len(cancel_rows) == 1
        assert cancel_rows[0].command_type == "CANCEL"
        assert cancel_rows[0].payload["reason"] == "UNIVERSE_REMOVED"


async def test_recovery_universe_block_all_marks_open_entry_blocked(recovery_db) -> None:
    """全局 blocked 时恢复把 OPEN（含其它品种）取消原因记为 UNIVERSE_ENTRY_BLOCKED。"""
    async with recovery_db.session() as session:
        session.add(_intent(intent_id="b-open", status="PENDING", symbol="rb"))
        session.add(_intent(intent_id="b-close", status="PENDING", action="CLOSE", symbol="rb"))
    async with recovery_db.session() as session:
        report = await recover_instance_intents(
            session,
            instance_id="si-recovery",
            account_id=7,
            universe_block_all=True,
        )
    assert report.cancelled_pending == 2
    async with recovery_db.session() as session:
        rows = {
            row.intent_id: row
            for row in (
                await session.execute(
                    select(StrategyOrderIntent).where(StrategyOrderIntent.intent_id.in_(("b-open", "b-close")))
                )
            )
            .scalars()
            .all()
        }
        assert rows["b-open"].cancel_reason == "UNIVERSE_ENTRY_BLOCKED"
        assert rows["b-close"].cancel_reason == recovery.RESTART_DROP_REASON
