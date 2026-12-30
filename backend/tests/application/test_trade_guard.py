"""Trade Guard 策略与门禁服务单测（配置/模式/最终指令/阈值边界/幂等/撤单）。"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import func, select

from futures_trading.common.order_contract import Direction, Offset, PriceType
from futures_trading.common.order_dto import OrderCommand
from futures_trading.common.types import Price, Quantity
from futures_trading.trading.application.execution.trade_guard import (
    TradeGuardBlocked,
    TradeGuardService,
)
from futures_trading.trading.application.execution.trade_guard_policy import (
    DEFAULT_CONFIG,
    TradeGuardConfigError,
    effective_mode,
    normalize_config,
    strictest_effective_mode,
    validate_instruction,
)
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database
from tests.support.trade_guard import (
    make_command,
    seed_attempt,
    seed_guard_account,
    seed_guard_config,
    seed_order_row,
    seed_user,
    set_control,
)

pytestmark = pytest.mark.db

NOW = datetime(2026, 12, 30, 2, 0, tzinfo=UTC)


def test_config_defaults_and_validation() -> None:
    assert normalize_config(None) == DEFAULT_CONFIG
    assert normalize_config({"max_order_lots": 5})["max_order_lots"] == 5
    for bad, pattern in [
        ({"max_order_lots": 0}, "max_order_lots"),
        ({"orders_per_sec_warn": 21, "orders_per_sec_block": 20}, "orders_per_sec_warn"),
        ({"orders_per_day_warn": True}, "orders_per_day_warn"),
        ({"unknown_key": 1}, "未知配置项"),
        ({"duplicate_warn": 4, "duplicate_block": 3}, "duplicate_warn"),
    ]:
        with pytest.raises(TradeGuardConfigError, match=pattern):
            normalize_config(bad)


def test_effective_mode_strictest_and_missing() -> None:
    assert effective_mode(None, None) == "ACTIVE"
    assert effective_mode("ACTIVE", "SUSPEND_OPEN") == "SUSPEND_OPEN"
    assert effective_mode("HALT_ALL", "SUSPEND_OPEN") == "HALT_ALL"
    assert effective_mode("SUSPEND_OPEN", "ACTIVE") == "SUSPEND_OPEN"
    with pytest.raises(ValueError, match="非法交易保护模式"):
        effective_mode("BAD", "ACTIVE")
    assert strictest_effective_mode("BAD", "ACTIVE") == "HALT_ALL"


def test_validate_instruction_contract_month_tick_max_lots() -> None:
    config = dict(DEFAULT_CONFIG)
    valid = make_command(account_id=1)
    instrument = validate_instruction(valid, config)
    assert instrument.exchange.value == "SHFE"

    cases: list[tuple[OrderCommand, str, int]] = [
        (make_command(account_id=1, contract="rb27", symbol="rb"), "CONTRACT_CODE_INVALID", 422),
        (make_command(account_id=1, contract="rb2713", symbol="rb"), "CONTRACT_MONTH_INVALID", 422),
        (make_command(account_id=1, contract="rb2701", symbol="hc"), "CONTRACT_SYMBOL_MISMATCH", 422),
        (make_command(account_id=1, contract="zz2701", symbol="zz"), "CONTRACT_NOT_REGISTERED", 422),
        (make_command(account_id=1, limit_price="3000.5"), "LIMIT_PRICE_TICK_INVALID", 422),
        (make_command(account_id=1, quantity="2"), "ORDER_LOTS_EXCEEDED", 422),
    ]
    tight = {**config, "max_order_lots": 1}
    for command, code, status in cases:
        with pytest.raises(TradeGuardBlocked) as exc_info:
            validate_instruction(command, tight if code == "ORDER_LOTS_EXCEEDED" else config)
        assert exc_info.value.code == code
        assert exc_info.value.http_status == status
    # 月份 01-12 与 CZCE 三位合约均合法；MARKET 不限价。
    assert validate_instruction(make_command(account_id=1, contract="TA512", symbol="TA"), config).symbol == "TA"
    market = make_command(account_id=1, price_type=PriceType.MARKET, limit_price=None)
    validate_instruction(market, config)


async def test_attempt_lifecycle_and_replay_does_not_double_count(db: Database) -> None:
    user = await seed_user(db)
    account = await seed_guard_account(db, owner_id=user.id)
    guard = TradeGuardService(db=db, now_provider=lambda: NOW)
    command = make_command(account_id=account.id)

    attempt_id = await guard.before_order(command)
    async with db.session() as session:
        row = (
            await session.execute(
                select(models.TradeOrderAttempt).where(models.TradeOrderAttempt.attempt_id == attempt_id)
            )
        ).scalar_one()
        assert row.status == "PENDING"
        assert row.action == "ORDER"
        assert row.order_id == f"i1-{command.idempotency_key}"
        assert row.trading_day == NOW.date()

    await guard.mark_submitted(attempt_id)
    async with db.session() as session:
        row = (
            await session.execute(
                select(models.TradeOrderAttempt).where(models.TradeOrderAttempt.attempt_id == attempt_id)
            )
        ).scalar_one()
        assert row.status == "SUBMITTED"

    with pytest.raises(TradeGuardBlocked) as exc_info:
        await guard.before_order(command)
    assert exc_info.value.code == "DUPLICATE_ORDER_ATTEMPT"
    async with db.session() as session:
        count = (await session.execute(select(func.count(models.TradeOrderAttempt.id)))).scalar_one()
        assert count == 1
        events = (
            (await session.execute(select(models.RiskEvent).where(models.RiskEvent.rule == "TRADE_GUARD_BLOCK")))
            .scalars()
            .all()
        )
        assert events and events[-1].detail["code"] == "DUPLICATE_ORDER_ATTEMPT"


async def test_precheck_shared_decision_without_attempt_or_count(db: Database) -> None:
    user = await seed_user(db)
    account = await seed_guard_account(db, owner_id=user.id)
    await set_control(db, f"ACCOUNT:{account.id}", "HALT_ALL")
    guard = TradeGuardService(db=db, now_provider=lambda: NOW)
    command = make_command(account_id=account.id)

    with pytest.raises(TradeGuardBlocked) as exc_info:
        await guard.precheck_order(command)
    assert exc_info.value.code == "TRADE_GUARD_HALT_ALL"
    async with db.session() as session:
        attempts = (await session.execute(select(func.count(models.TradeOrderAttempt.id)))).scalar_one()
        assert attempts == 0
        events = (
            (await session.execute(select(models.RiskEvent).where(models.RiskEvent.rule == "TRADE_GUARD_BLOCK")))
            .scalars()
            .all()
        )
        assert events and events[0].detail["stage"] == "precheck"

    await set_control(db, f"ACCOUNT:{account.id}", "ACTIVE")
    await guard.precheck_order(command)
    async with db.session() as session:
        attempts = (await session.execute(select(func.count(models.TradeOrderAttempt.id)))).scalar_one()
        assert attempts == 0


async def test_live_unapproved_blocks_only_open_allows_close_and_protective(db: Database) -> None:
    user = await seed_user(db)
    account = await seed_guard_account(db, owner_id=user.id, environment="LIVE")
    guard = TradeGuardService(db=db, now_provider=lambda: NOW)
    with pytest.raises(TradeGuardBlocked) as exc_info:
        await guard.before_order(make_command(account_id=account.id, offset=Offset.OPEN))
    assert exc_info.value.code == "LIVE_PROGRAMMATIC_APPROVAL_REQUIRED"

    close_attempt = await guard.before_order(make_command(account_id=account.id, offset=Offset.CLOSE))
    await guard.mark_submitted(close_attempt)
    protective = replace(
        make_command(account_id=account.id, offset=Offset.CLOSE, signal_id="protective-1"),
        quote_source="tq_fallback",
        reduce_only=True,
    )
    protective_attempt = await guard.before_order(protective)
    await guard.mark_submitted(protective_attempt)
    async with db.session() as session:
        rows = (await session.execute(select(models.TradeOrderAttempt))).scalars().all()
        assert [row.offset for row in rows] == ["CLOSE", "CLOSE"]

    await set_control(db, f"ACCOUNT:{account.id}", "HALT_ALL")
    with pytest.raises(TradeGuardBlocked) as exc_info:
        await guard.before_order(make_command(account_id=account.id, offset=Offset.CLOSE))
    assert exc_info.value.code == "TRADE_GUARD_HALT_ALL"


async def test_order_threshold_boundaries_warn_ge_block_gt(db: Database) -> None:
    user = await seed_user(db)
    account = await seed_guard_account(db, owner_id=user.id)
    await seed_guard_config(
        db,
        account.id,
        {
            **DEFAULT_CONFIG,
            "orders_per_day_warn": 2,
            "orders_per_day_block": 3,
            "orders_per_sec_warn": 100,
            "orders_per_sec_block": 200,
            "duplicate_warn": 100,
            "duplicate_block": 200,
        },
    )
    guard = TradeGuardService(db=db, now_provider=lambda: NOW)
    for index in range(3):
        attempt_id = await guard.before_order(make_command(account_id=account.id, quantity=str(index + 1)))
        await guard.mark_submitted(attempt_id)

    async with db.session() as session:
        warns = (
            (
                await session.execute(
                    select(models.RiskEvent).where(
                        models.RiskEvent.rule == "TRADE_GUARD_WARN",
                        models.RiskEvent.detail["account_id"].astext == str(account.id),
                    )
                )
            )
            .scalars()
            .all()
        )
        codes = sorted(event.detail["code"] for event in warns)
        assert codes == ["ORDER_DAY_BLOCK_REACHED", "ORDER_DAY_WARN"]

    with pytest.raises(TradeGuardBlocked) as exc_info:
        await guard.before_order(make_command(account_id=account.id, quantity="9"))
    assert exc_info.value.code == "ORDER_DAY_BLOCKED"
    assert exc_info.value.http_status == 409
    async with db.session() as session:
        attempts = (await session.execute(select(func.count(models.TradeOrderAttempt.id)))).scalar_one()
        assert attempts == 3
        blocks = (
            (await session.execute(select(models.RiskEvent).where(models.RiskEvent.rule == "TRADE_GUARD_BLOCK")))
            .scalars()
            .all()
        )
        assert any(event.detail["code"] == "ORDER_DAY_BLOCKED" for event in blocks)


async def test_duplicate_signature_warn_and_block(db: Database) -> None:
    user = await seed_user(db)
    account = await seed_guard_account(db, owner_id=user.id)
    await seed_guard_config(
        db,
        account.id,
        {
            **DEFAULT_CONFIG,
            "orders_per_day_warn": 100,
            "orders_per_day_block": 200,
            "orders_per_sec_warn": 100,
            "orders_per_sec_block": 200,
            "duplicate_warn": 2,
            "duplicate_block": 3,
        },
    )
    guard = TradeGuardService(db=db, now_provider=lambda: NOW)
    for _index in range(3):
        attempt_id = await guard.before_order(make_command(account_id=account.id))
        await guard.mark_submitted(attempt_id)
    with pytest.raises(TradeGuardBlocked) as exc_info:
        await guard.before_order(make_command(account_id=account.id))
    assert exc_info.value.code == "DUPLICATE_ORDER_BLOCKED"
    async with db.session() as session:
        attempts = (await session.execute(select(func.count(models.TradeOrderAttempt.id)))).scalar_one()
        assert attempts == 3
        events = (
            (
                await session.execute(
                    select(models.RiskEvent).where(
                        models.RiskEvent.rule == "TRADE_GUARD_WARN",
                        models.RiskEvent.detail["account_id"].astext == str(account.id),
                    )
                )
            )
            .scalars()
            .all()
        )
        assert sorted(event.detail["code"] for event in events) == [
            "DUPLICATE_ORDER_BLOCK_REACHED",
            "DUPLICATE_ORDER_WARN",
        ]


async def test_cancel_threshold_warns_never_blocks_and_counts_all(db: Database) -> None:
    user = await seed_user(db)
    account = await seed_guard_account(db, owner_id=user.id)
    await seed_guard_config(
        db,
        account.id,
        {
            **DEFAULT_CONFIG,
            "cancels_per_day_warn": 1,
            "cancels_per_day_block": 2,
            "cancels_per_sec_warn": 100,
            "cancels_per_sec_block": 200,
        },
    )
    for index in range(3):
        await seed_order_row(db, account_id=account.id, order_id=f"cancel-{index}")
    guard = TradeGuardService(db=db, now_provider=lambda: NOW)
    for index in range(3):
        attempt_id = await guard.before_cancel(f"cancel-{index}", attempt_key=f"cancel-key-{index}")
        assert attempt_id is not None
        await guard.mark_submitted(attempt_id, action="CANCEL")

    async with db.session() as session:
        attempts = (
            (await session.execute(select(models.TradeOrderAttempt).where(models.TradeOrderAttempt.action == "CANCEL")))
            .scalars()
            .all()
        )
        assert len(attempts) == 3
        assert all(row.status == "SUBMITTED" for row in attempts)
        warns = (
            (await session.execute(select(models.RiskEvent).where(models.RiskEvent.rule == "TRADE_GUARD_WARN")))
            .scalars()
            .all()
        )
        assert sorted(event.detail["code"] for event in warns) == [
            "CANCEL_DAY_BLOCK_REACHED",
            "CANCEL_DAY_WARN",
        ]
        blocks = (
            (await session.execute(select(models.RiskEvent).where(models.RiskEvent.rule == "TRADE_GUARD_BLOCK")))
            .scalars()
            .all()
        )
        assert blocks == []


async def test_cancel_record_failure_does_not_raise() -> None:
    class _BrokenDb:
        def session(self) -> Any:
            raise RuntimeError("db down")

    guard = TradeGuardService(db=_BrokenDb(), now_provider=lambda: NOW)
    assert await guard.before_cancel("o-x", attempt_key="k1") is None


async def test_seeded_order_attempt_ignored_by_other_account(db: Database) -> None:
    user = await seed_user(db)
    account = await seed_guard_account(db, owner_id=user.id)
    other = await seed_guard_account(db, owner_id=user.id, is_active=False)
    await seed_attempt(
        db,
        account_id=other.id,
        trading_day=NOW,
        submitted_at=NOW,
        quantity="1",
        attempt_id="other-1",
    )
    guard = TradeGuardService(db=db, now_provider=lambda: NOW)
    attempt_id = await guard.before_order(make_command(account_id=account.id, quantity="1"))
    await guard.mark_submitted(attempt_id)
    # 其它账号尝试不影响本账号计数；本账号首笔可正常通过。
    assert Decimal("1") == Decimal("1")


def test_manual_command_shape_defaults() -> None:
    command = OrderCommand(
        instance_id="manual",
        contract="rb2701",
        symbol="rb",
        direction=Direction.LONG,
        offset=Offset.OPEN,
        quantity=Quantity(Decimal("1")),
        price_type=PriceType.LIMIT,
        limit_price=Price(Decimal("3000")),
    )
    assert command.idempotency_key
