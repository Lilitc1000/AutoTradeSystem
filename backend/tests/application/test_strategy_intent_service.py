"""B8：新 ``strategy_order_intents`` 维护路径（停止/切换/删除/权限撤销）。

覆盖：
- 切换只取消 OPEN intent，CLOSE 减仓意图保留；
- 实例停止取消 PENDING/EXECUTING/UNKNOWN，已终态 intent 不被覆盖；
- 账号删除取消全部活动 intent；
- 用户权限撤销按 live_only 只取消 LIVE 实例，SIM 实例保留。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from futures_trading.common.security import hash_password
from futures_trading.trading.application.execution.order_outbox import (
    enqueue as enqueue_outbox,
)
from futures_trading.trading.application.execution.order_outbox import enqueue_cancel
from futures_trading.trading.application.strategy import intent as strategy_intent_service
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import (
    AuditLog,
    Order,
    OrderOutbox,
    RiskEvent,
    Strategy,
    StrategyInstance,
    StrategyOrderIntent,
    TradeAccount,
    WebUser,
)

pytestmark = pytest.mark.db

NOW = datetime(2026, 1, 5, 14, 45, tzinfo=UTC)


@pytest.fixture
async def intents_db(db: Database, monkeypatch: pytest.MonkeyPatch) -> Database:
    monkeypatch.setattr(strategy_intent_service, "database", db)
    return db


async def _seed_owner(db: Database, username: str = "intent-user") -> int:
    async with db.session() as session:
        user = WebUser(
            username=username,
            password_hash=hash_password("password8"),
            role="user",
            live_enabled=True,
        )
        session.add(user)
        await session.flush()
        return int(user.id)


async def _seed_account(
    db: Database,
    account_id: int,
    *,
    owner_id: int,
    environment: str = "SIM",
) -> None:
    async with db.session() as session:
        session.add(
            TradeAccount(
                id=account_id,
                owner_id=owner_id,
                name=f"intent-{account_id}",
                broker_id="9999",
                environment=environment,
                user_id=f"intent-u-{account_id}",
                encrypted_password="x",
                md_front="tcp://md",
                trade_front=f"tcp://td-{account_id}",
                is_active=False,
            )
        )


async def _seed_instance(
    db: Database,
    *,
    instance_id: str,
    owner_id: int,
    account_id: int | None,
) -> None:
    async with db.session() as session:
        strategy = Strategy(
            strategy_id=f"stg-{instance_id}",
            name=instance_id,
            owner_id=owner_id,
            type="USER",
            universe=["rb"],
            status="READY",
        )
        session.add(strategy)
        await session.flush()
        session.add(
            StrategyInstance(
                instance_id=instance_id,
                owner_id=owner_id,
                strategy_pk=strategy.id,
                param_version=1,
                mode="SIM",
                account_id=account_id,
                execution_environment="SIM",
                status="RUNNING",
                subscriptions=[],
                state={},
                capital_slice=Decimal("1000000"),
                slice_peak=Decimal("1000000"),
                daily_pnl=Decimal("0"),
            )
        )


async def _seed_intent(
    db: Database,
    *,
    intent_id: str,
    instance_id: str,
    account_id: int | None,
    action: str,
    status: str = "PENDING",
    symbol: str = "rb",
) -> None:
    async with db.session() as session:
        session.add(
            StrategyOrderIntent(
                intent_id=intent_id,
                intent_key=f"key-{intent_id}",
                instance_id=instance_id,
                account_id=account_id,
                rule_id="rule-1",
                symbol=symbol,
                contract="rb2510",
                action=action,
                direction="LONG",
                quantity_mode="RISK",
                requested_lots=None,
                signal_bar_close_ts=NOW,
                signal_bar_close=Decimal("3500"),
                signal_timeframe="15m",
                execution_timeframe="1m",
                execution_open_ts=NOW,
                status=status,
            )
        )


async def _statuses(db: Database, instance_id: str) -> dict[str, str]:
    async with db.session() as session:
        rows = (
            await session.execute(
                select(
                    StrategyOrderIntent.intent_id,
                    StrategyOrderIntent.status,
                    StrategyOrderIntent.cancel_reason,
                ).where(StrategyOrderIntent.instance_id == instance_id)
            )
        ).all()
    return {str(row[0]): str(row[1]) for row in rows}


async def _outbox_rows(db: Database) -> list[OrderOutbox]:
    async with db.session() as session:
        return list((await session.execute(select(OrderOutbox))).scalars().all())


async def test_switch_cancels_open_and_keeps_close(intents_db: Database) -> None:
    owner_id = await _seed_owner(intents_db)
    await _seed_account(intents_db, 202, owner_id=owner_id)
    await _seed_instance(intents_db, instance_id="i-202", owner_id=owner_id, account_id=202)
    await _seed_intent(
        intents_db, intent_id="intent-open", instance_id="i-202", account_id=202, action="OPEN"
    )
    await _seed_intent(
        intents_db, intent_id="intent-close", instance_id="i-202", account_id=202, action="CLOSE"
    )
    await _seed_intent(
        intents_db,
        intent_id="intent-executing-open",
        instance_id="i-202",
        account_id=202,
        action="OPEN",
        status="EXECUTING",
        symbol="hc",
    )

    cancelled = await strategy_intent_service.cancel_open_intents_for_account(
        202, actor="tester"
    )

    assert {item["intent_id"] for item in cancelled} == {
        "intent-open",
        "intent-executing-open",
    }
    assert await _statuses(intents_db, "i-202") == {
        "intent-open": "CANCELLED",
        "intent-close": "PENDING",
        "intent-executing-open": "CANCELLED",
    }
    async with intents_db.session() as session:
        audits = (
            await session.execute(
                select(AuditLog).where(
                    AuditLog.action == strategy_intent_service.AUDIT_INTENT_CANCELLED
                )
            )
        ).scalars().all()
        risks = (
            await session.execute(
                select(RiskEvent).where(
                    RiskEvent.rule == strategy_intent_service.RISK_INTENT_CANCELLED
                )
            )
        ).scalars().all()
    assert len(audits) == 2
    assert len(risks) == 2
    assert {row.detail["action"] for row in audits} == {"OPEN"}


async def test_stop_instance_cancels_active_intents_only(intents_db: Database) -> None:
    owner_id = await _seed_owner(intents_db, username="intent-stop")
    await _seed_account(intents_db, 202, owner_id=owner_id)
    await _seed_instance(intents_db, instance_id="i-202", owner_id=owner_id, account_id=202)
    await _seed_intent(
        intents_db, intent_id="intent-pending", instance_id="i-202", account_id=202, action="OPEN"
    )
    await _seed_intent(
        intents_db,
        intent_id="intent-executing",
        instance_id="i-202",
        account_id=202,
        action="CLOSE",
        status="EXECUTING",
    )
    await _seed_intent(
        intents_db,
        intent_id="intent-unknown",
        instance_id="i-202",
        account_id=202,
        action="OPEN",
        status="UNKNOWN",
        symbol="i",
    )
    await _seed_intent(
        intents_db,
        intent_id="intent-executed",
        instance_id="i-202",
        account_id=202,
        action="OPEN",
        status="EXECUTED",
    )

    async with intents_db.session() as session:
        cancelled = await strategy_intent_service.cancel_intents_for_instance_in_session(
            session, "i-202", reason=strategy_intent_service.CANCEL_INSTANCE_STOPPED
        )

    assert {item["intent_id"] for item in cancelled} == {
        "intent-pending",
        "intent-executing",
        "intent-unknown",
    }
    assert await _statuses(intents_db, "i-202") == {
        "intent-pending": "CANCELLED",
        "intent-executing": "CANCELLED",
        "intent-unknown": "CANCELLED",
        "intent-executed": "EXECUTED",
    }


async def test_delete_account_cancels_all_active_intents(intents_db: Database) -> None:
    owner_id = await _seed_owner(intents_db, username="intent-delete")
    await _seed_account(intents_db, 202, owner_id=owner_id)
    await _seed_instance(intents_db, instance_id="i-202", owner_id=owner_id, account_id=202)
    await _seed_intent(
        intents_db, intent_id="intent-open", instance_id="i-202", account_id=202, action="OPEN"
    )
    await _seed_intent(
        intents_db, intent_id="intent-close", instance_id="i-202", account_id=202, action="CLOSE"
    )
    # S-1 回归：策略下单 outbox 可被账号停用取消，但同账号/实例的撤单行
    # 是 reduce-only 降风险动作，绝不能被 producer 取消。
    async with intents_db.session() as session:
        order_row = await enqueue_outbox(
            outbox_id="acct-stop-order-outbox",
            source="STRATEGY",
            account_id=202,
            instance_id="i-202",
            idempotency_key="acct-stop-order-key",
            contract="rb2510",
            symbol="rb",
            direction="LONG",
            offset="OPEN",
            quantity=Decimal("1"),
            payload={},
            expires_at=datetime.now(UTC) + timedelta(seconds=60),
            signal_id="intent-open",
            session=session,
        )
        assert order_row.status == "PENDING"
        session.add(
            Order(
                order_id="acct-stop-cancel-target",
                idempotency_key="acct-stop-cancel-target-key",
                account_id=202,
                instance_id="i-202",
                contract="rb2510",
                symbol="rb",
                direction="LONG",
                offset="OPEN",
                quantity=Decimal("1"),
                price_type="LIMIT",
                limit_price=Decimal("3500"),
                status="SUBMITTED",
                filled_quantity=Decimal("0"),
            )
        )
        await session.flush()
        cancel_row, created = await enqueue_cancel(
            session,
            outbox_id="acct-stop-cancel-outbox",
            target_order_id="acct-stop-cancel-target",
            account_id=202,
            actor="tester",
            reason="unit",
            now=datetime.now(UTC),
        )
        assert created is True

    async with intents_db.session() as session:
        await strategy_intent_service.cancel_intents_for_account_in_session(
            session, 202, reason=strategy_intent_service.CANCEL_ACCOUNT_INACTIVE
        )

    assert await _statuses(intents_db, "i-202") == {
        "intent-open": "CANCELLED",
        "intent-close": "CANCELLED",
    }
    outbox_rows = {row.outbox_id: row for row in await _outbox_rows(intents_db)}
    order_row = outbox_rows["acct-stop-order-outbox"]
    assert order_row.status == "CANCELLED"
    assert order_row.result_code == "ACCOUNT_INACTIVE"
    cancel_row = outbox_rows[cancel_row.outbox_id]
    assert cancel_row.command_type == "CANCEL"
    assert cancel_row.status == "PENDING"
    assert cancel_row.result_code is None


async def test_owner_cancel_live_only_keeps_sim_intents(intents_db: Database) -> None:
    owner_id = await _seed_owner(intents_db, username="intent-owner")
    await _seed_account(intents_db, 301, owner_id=owner_id, environment="LIVE")
    await _seed_account(intents_db, 302, owner_id=owner_id, environment="SIM")
    await _seed_instance(intents_db, instance_id="i-live", owner_id=owner_id, account_id=301)
    await _seed_instance(intents_db, instance_id="i-sim", owner_id=owner_id, account_id=302)
    await _seed_intent(
        intents_db, intent_id="intent-live", instance_id="i-live", account_id=301, action="OPEN"
    )
    await _seed_intent(
        intents_db, intent_id="intent-sim", instance_id="i-sim", account_id=302, action="OPEN"
    )

    await strategy_intent_service.cancel_intents_for_owner(
        owner_id, reason=strategy_intent_service.CANCEL_LIVE_DISABLED, live_only=True
    )

    assert await _statuses(intents_db, "i-live") == {"intent-live": "CANCELLED"}
    assert await _statuses(intents_db, "i-sim") == {"intent-sim": "PENDING"}
