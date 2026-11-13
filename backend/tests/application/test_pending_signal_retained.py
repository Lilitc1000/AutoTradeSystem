"""W-MA-A：账号切换后 PENDING 的取消/保留口径。

用户 2026-11-13 裁决（覆盖设计页 Q2 原建议）：
- 旧账号未执行的 OPEN/UNKNOWN PENDING 在切换时取消/不执行；
- ``intent_hint=CLOSE`` 的减仓 PENDING 与保护单继续；
- 运行态判定失败时保守保留，不把查询失败当成账号失效。
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy import update

from futures_trading.common.security import hash_password
from futures_trading.trading.application import account_runtime, pending_signal_service
from futures_trading.trading.application.account_runtime import AccountRuntimeRegistry
from futures_trading.trading.application.pending_signal_service import (
    cancel_inactive_pending,
    cancel_open_pending_for_account,
)
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import (
    ProtectiveOrder,
    Strategy,
    StrategyInstance,
    StrategyPendingSignal,
    TradeAccount,
    WebUser,
)

pytestmark = pytest.mark.db

SIGNAL_TS = datetime(2026, 1, 5, 14, 45)


@pytest.fixture
async def pending_db(db: Database, monkeypatch: pytest.MonkeyPatch) -> Database:
    monkeypatch.setattr(pending_signal_service, "database", db)
    monkeypatch.setattr(account_runtime, "database", db)

    async def fake_snapshot(
        account_ids: list[int],
    ) -> tuple[dict[int, list[dict[str, object]]], str, bool, bool, None]:
        return (
            {int(account_id): [] for account_id in account_ids},
            datetime.now(UTC).isoformat(),
            True,
            True,
            None,
        )

    monkeypatch.setattr(account_runtime, "read_broker_position_snapshot", fake_snapshot)
    return db


async def _seed_owner(db: Database) -> int:
    async with db.session() as session:
        user = WebUser(
            username="pending-retained",
            password_hash=hash_password("password8"),
            role="user",
            live_enabled=True,
        )
        session.add(user)
        await session.flush()
        return int(user.id)


async def _seed_account(
    db: Database, account_id: int, *, owner_id: int, is_active: bool
) -> None:
    async with db.session() as session:
        session.add(
            TradeAccount(
                id=account_id,
                owner_id=owner_id,
                name=f"pending-{account_id}",
                broker_id="9999",
                environment="SIM",
                user_id=f"pending-u-{account_id}",
                encrypted_password="x",
                md_front="tcp://md",
                trade_front=f"tcp://td-{account_id}",
                is_active=is_active,
            )
        )


async def _seed_instance(
    db: Database, *, instance_id: str, owner_id: int, account_id: int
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


async def _seed_protective(db: Database, *, account_id: int, owner_id: int) -> None:
    async with db.session() as session:
        session.add(
            ProtectiveOrder(
                protective_id=f"po-{account_id}",
                owner_id=owner_id,
                account_id=account_id,
                contract="rb2510",
                symbol="rb",
                position_direction="LONG",
                kind="STOP_LOSS",
                trigger_price=Decimal("3400"),
                trigger_when="LTE",
                quantity=Decimal("1"),
                trailing_mode="NONE",
                status="ARMED",
            )
        )


async def _seed_pending(
    *,
    instance_id: str,
    owner_id: int,
    account_id: int,
    pending_id: str,
    intent_hint: str,
    contract: str = "rb2510",
) -> None:
    snapshot = {
        "pending_id": f"pnd-{pending_id}",
        "signal_id": pending_id,
        "signal_reason": "entry",
        "symbol": "rb",
        "contract": contract,
        "interval_minutes": 15,
        "direction": "LONG",
        "intent_hint": intent_hint,
        "signal_ts": SIGNAL_TS.isoformat(),
        "signal_bar_close": "3500",
        "atr14_at_signal": "20",
        "gap_atr_mult": "1",
        "gap_pct": "0.005",
        "stop_loss": "3450",
        "take_profit": None,
        "trailing_mode": "NONE",
        "trail_distance": None,
    }
    inserted = await pending_signal_service.create_pending(
        instance_id=instance_id,
        owner_id=owner_id,
        account_id=account_id,
        strategy_version_pk=None,
        snapshot=snapshot,
    )
    assert inserted is True


async def _pending_status(db: Database, instance_id: str) -> dict[str, str]:
    from sqlalchemy import select

    async with db.session() as session:
        rows = (
            await session.execute(
                select(
                    StrategyPendingSignal.signal_id,
                    StrategyPendingSignal.status,
                ).where(StrategyPendingSignal.instance_id == instance_id)
            )
        ).all()
    return {str(row[0]): str(row[1]) for row in rows}


async def test_switch_cancels_open_and_unknown_but_keeps_close(
    pending_db: Database,
) -> None:
    owner_id = await _seed_owner(pending_db)
    await _seed_account(pending_db, 201, owner_id=owner_id, is_active=True)
    await _seed_account(pending_db, 202, owner_id=owner_id, is_active=False)
    await _seed_instance(
        pending_db, instance_id="i-202", owner_id=owner_id, account_id=202
    )
    await _seed_pending(
        instance_id="i-202",
        owner_id=owner_id,
        account_id=202,
        pending_id="sig-open",
        intent_hint="OPEN",
        contract="rb2510",
    )
    await _seed_pending(
        instance_id="i-202",
        owner_id=owner_id,
        account_id=202,
        pending_id="sig-unknown",
        intent_hint="UNKNOWN",
        contract="rb2601",
    )
    await _seed_pending(
        instance_id="i-202",
        owner_id=owner_id,
        account_id=202,
        pending_id="sig-close",
        intent_hint="CLOSE",
        contract="rb2605",
    )

    cancelled = await cancel_open_pending_for_account(202, actor="tester")

    assert {item["signal_id"] for item in cancelled} == {"sig-open", "sig-unknown"}
    assert await _pending_status(pending_db, "i-202") == {
        "sig-open": "CANCELLED",
        "sig-unknown": "CANCELLED",
        "sig-close": "PENDING",
    }


async def test_inactive_sweep_keeps_close_for_retained_account(
    pending_db: Database,
) -> None:
    owner_id = await _seed_owner(pending_db)
    await _seed_account(pending_db, 201, owner_id=owner_id, is_active=True)
    await _seed_account(pending_db, 202, owner_id=owner_id, is_active=False)
    await _seed_instance(
        pending_db, instance_id="i-202", owner_id=owner_id, account_id=202
    )
    # 保护单让 202 成为 retained；巡检不得取消它的 CLOSE 减仓意图。
    await _seed_protective(pending_db, account_id=202, owner_id=owner_id)
    await _seed_pending(
        instance_id="i-202",
        owner_id=owner_id,
        account_id=202,
        pending_id="sig-open",
        intent_hint="OPEN",
        contract="rb2510",
    )
    await _seed_pending(
        instance_id="i-202",
        owner_id=owner_id,
        account_id=202,
        pending_id="sig-close",
        intent_hint="CLOSE",
        contract="rb2605",
    )

    snapshot = await AccountRuntimeRegistry().snapshot()
    assert 202 in snapshot.retained_ids

    await cancel_inactive_pending(instance_id="i-202")

    assert await _pending_status(pending_db, "i-202") == {
        "sig-open": "CANCELLED",
        "sig-close": "PENDING",
    }


async def test_inactive_sweep_is_conservative_when_registry_unavailable(
    pending_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner_id = await _seed_owner(pending_db)
    await _seed_account(pending_db, 201, owner_id=owner_id, is_active=True)
    await _seed_account(pending_db, 202, owner_id=owner_id, is_active=False)
    await _seed_instance(
        pending_db, instance_id="i-202", owner_id=owner_id, account_id=202
    )
    await _seed_pending(
        instance_id="i-202",
        owner_id=owner_id,
        account_id=202,
        pending_id="sig-open",
        intent_hint="OPEN",
    )

    async def broken() -> list[account_runtime._AccountRow]:
        raise RuntimeError("accounts unavailable")

    monkeypatch.setattr(account_runtime, "_load_account_rows", broken)

    await cancel_inactive_pending(instance_id="i-202")

    # 判定失败 → retained_ids=None → 非 active 账号保守保留（不误取消）。
    assert await _pending_status(pending_db, "i-202") == {"sig-open": "PENDING"}


async def test_lowercase_intent_hint_is_kept_as_close(pending_db: Database) -> None:
    """历史行 intent_hint='close' 必须按 CLOSE 处理（不取消）。"""
    owner_id = await _seed_owner(pending_db)
    await _seed_account(pending_db, 201, owner_id=owner_id, is_active=True)
    await _seed_account(pending_db, 202, owner_id=owner_id, is_active=False)
    await _seed_instance(
        pending_db, instance_id="i-202", owner_id=owner_id, account_id=202
    )
    await _seed_pending(
        instance_id="i-202",
        owner_id=owner_id,
        account_id=202,
        pending_id="sig-open",
        intent_hint="OPEN",
        contract="rb2510",
    )
    await _seed_pending(
        instance_id="i-202",
        owner_id=owner_id,
        account_id=202,
        pending_id="sig-close",
        intent_hint="CLOSE",
        contract="rb2605",
    )
    async with pending_db.session() as session:
        await session.execute(
            update(StrategyPendingSignal)
            .where(StrategyPendingSignal.signal_id == "sig-close")
            .values(intent_hint="close")
        )
        await session.execute(
            update(StrategyPendingSignal)
            .where(StrategyPendingSignal.signal_id == "sig-open")
            .values(intent_hint=" open ")
        )

    cancelled = await cancel_open_pending_for_account(202)

    assert {item["signal_id"] for item in cancelled} == {"sig-open"}
    assert await _pending_status(pending_db, "i-202") == {
        "sig-open": "CANCELLED",
        "sig-close": "PENDING",
    }
