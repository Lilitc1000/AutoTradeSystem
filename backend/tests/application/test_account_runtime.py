"""W-MA-A：AccountRuntimeRegistry 运行态判定。

覆盖：
- active 账号永远 retained；
- 四类 retained 来源（POSITION/PROTECTIVE/PENDING/OPEN_ORDERS）各自命中；
- OPEN/UNKNOWN PENDING 不构成 retained（切换时会被取消）；
- 非 active 无柜台快照且无本地证据 → IDLE，不因来源不可用而 retained
  （W-MA 修订，331 场景）；
- 来源查询异常不再单独保留账号；active 或其它来源有本地证据时仍保留；
- 账号清单查询失败 → accounts_available=False，调用方不得关闭现有会话。
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy import update

from futures_trading.common.security import hash_password
from futures_trading.trading.application import account_runtime, pending_signal_service
from futures_trading.trading.application.account_runtime import (
    RETAINED_OPEN_ORDERS,
    RETAINED_PENDING,
    RETAINED_POSITION,
    RETAINED_PROTECTIVE,
    SOURCE_PROTECTIVE,
    AccountRuntimeRegistry,
)
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import (
    Order,
    Position,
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
async def runtime_db(db: Database, monkeypatch: pytest.MonkeyPatch) -> Database:
    monkeypatch.setattr(account_runtime, "database", db)
    monkeypatch.setattr(pending_signal_service, "database", db)

    async def fake_snapshot(
        account_ids: list[int],
    ) -> tuple[dict[int, list[dict[str, object]]], str, bool, bool, None]:
        # 柜台快照“可用且无持仓”，避免 Redis 缺失时 POSITION 未知掩盖其它来源。
        return (
            {int(account_id): [] for account_id in account_ids},
            datetime.now(UTC).isoformat(),
            True,
            True,
            None,
        )

    monkeypatch.setattr(account_runtime, "read_broker_position_snapshot", fake_snapshot)
    return db


async def _seed_user(db: Database, username: str = "runtime-user") -> int:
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
    is_active: bool = False,
) -> None:
    async with db.session() as session:
        session.add(
            TradeAccount(
                id=account_id,
                owner_id=owner_id,
                name=f"runtime-{account_id}",
                broker_id="9999",
                environment="SIM",
                user_id=f"runtime-u-{account_id}",
                encrypted_password="x",
                md_front="tcp://md",
                trade_front=f"tcp://td-{account_id}",
                is_active=is_active,
            )
        )


async def _seed_instance(
    db: Database,
    *,
    instance_id: str,
    owner_id: int,
    account_id: int,
    status: str = "RUNNING",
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
                status=status,
                subscriptions=[{"symbol": "rb", "interval": "15m"}],
                state={},
                capital_slice=Decimal("1000000"),
                slice_peak=Decimal("1000000"),
                daily_pnl=Decimal("0"),
            )
        )


async def _seed_local_position(db: Database, *, instance_id: str) -> None:
    async with db.session() as session:
        session.add(
            Position(
                instance_id=instance_id,
                contract="rb2510",
                direction="LONG",
                quantity=Decimal("1"),
                avg_price=Decimal("3500"),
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


async def _seed_open_order(db: Database, *, account_id: int, suffix: str) -> None:
    async with db.session() as session:
        session.add(
            Order(
                order_id=f"runtime-o-{suffix}",
                idempotency_key=f"runtime-k-{suffix}",
                account_id=account_id,
                instance_id="runtime-inst",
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


async def _seed_pending(
    *,
    instance_id: str,
    owner_id: int,
    account_id: int,
    pending_id: str,
    intent_hint: str,
) -> None:
    snapshot = {
        "pending_id": f"pnd-{pending_id}",
        "signal_id": pending_id,
        "signal_reason": "entry",
        "symbol": "rb",
        "contract": "rb2510",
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


async def test_active_account_is_always_retained(runtime_db: Database) -> None:
    owner_id = await _seed_user(runtime_db)
    await _seed_account(runtime_db, 201, owner_id=owner_id, is_active=True)
    await _seed_account(runtime_db, 202, owner_id=owner_id, is_active=False)

    snapshot = await AccountRuntimeRegistry().snapshot()

    assert snapshot.active_ids == (201,)
    assert snapshot.retained_ids == (201,)
    assert snapshot.reasons[201] == ("ACTIVE",)
    assert snapshot.accounts_available is True
    assert snapshot.unavailable_sources == ()


async def test_position_source_retains_inactive_account(runtime_db: Database) -> None:
    owner_id = await _seed_user(runtime_db)
    await _seed_account(runtime_db, 201, owner_id=owner_id, is_active=True)
    await _seed_account(runtime_db, 202, owner_id=owner_id, is_active=False)
    await _seed_instance(runtime_db, instance_id="i-202", owner_id=owner_id, account_id=202)
    await _seed_local_position(runtime_db, instance_id="i-202")

    snapshot = await AccountRuntimeRegistry().snapshot()

    assert 202 in snapshot.retained_ids
    assert RETAINED_POSITION in snapshot.reasons[202]


async def test_protective_source_retains_inactive_account(runtime_db: Database) -> None:
    owner_id = await _seed_user(runtime_db)
    await _seed_account(runtime_db, 201, owner_id=owner_id, is_active=True)
    await _seed_account(runtime_db, 202, owner_id=owner_id, is_active=False)
    await _seed_protective(runtime_db, account_id=202, owner_id=owner_id)

    snapshot = await AccountRuntimeRegistry().snapshot()

    assert 202 in snapshot.retained_ids
    assert snapshot.reasons[202] == (RETAINED_PROTECTIVE,)


async def test_close_pending_retains_but_open_pending_does_not(
    runtime_db: Database,
) -> None:
    owner_id = await _seed_user(runtime_db)
    await _seed_account(runtime_db, 201, owner_id=owner_id, is_active=True)
    await _seed_account(runtime_db, 202, owner_id=owner_id, is_active=False)
    await _seed_instance(runtime_db, instance_id="i-202", owner_id=owner_id, account_id=202)
    await _seed_pending(
        instance_id="i-202",
        owner_id=owner_id,
        account_id=202,
        pending_id="sig-close",
        intent_hint="CLOSE",
    )

    snapshot = await AccountRuntimeRegistry().snapshot()
    assert 202 in snapshot.retained_ids
    assert snapshot.reasons[202] == (RETAINED_PENDING,)

    # OPEN 意图在切换时会被取消，不能让它把旧账号永久留在 retained。
    await _seed_account(runtime_db, 203, owner_id=owner_id, is_active=False)
    await _seed_instance(runtime_db, instance_id="i-203", owner_id=owner_id, account_id=203)
    await _seed_pending(
        instance_id="i-203",
        owner_id=owner_id,
        account_id=203,
        pending_id="sig-open",
        intent_hint="OPEN",
    )
    snapshot = await AccountRuntimeRegistry().snapshot()
    assert 203 not in snapshot.retained_ids


async def test_open_orders_source_retains_inactive_account(runtime_db: Database) -> None:
    owner_id = await _seed_user(runtime_db)
    await _seed_account(runtime_db, 201, owner_id=owner_id, is_active=True)
    await _seed_account(runtime_db, 202, owner_id=owner_id, is_active=False)
    await _seed_open_order(runtime_db, account_id=202, suffix="202")

    snapshot = await AccountRuntimeRegistry().snapshot()

    assert 202 in snapshot.retained_ids
    assert snapshot.reasons[202] == (RETAINED_OPEN_ORDERS,)


async def test_source_failure_alone_does_not_retain_inactive(
    runtime_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """来源查询异常本身不是 retained 证据（W-MA 修订）。"""
    owner_id = await _seed_user(runtime_db)
    await _seed_account(runtime_db, 201, owner_id=owner_id, is_active=True)
    await _seed_account(runtime_db, 202, owner_id=owner_id, is_active=False)

    async def broken(_account_ids: set[int]) -> set[int]:
        raise RuntimeError("protective table unavailable")

    monkeypatch.setattr(account_runtime, "_load_protective_ids", broken)

    snapshot = await AccountRuntimeRegistry().snapshot()

    assert 202 not in snapshot.retained_ids
    assert 201 in snapshot.retained_ids
    assert snapshot.reasons[201] == ("ACTIVE",)
    assert SOURCE_PROTECTIVE in snapshot.unavailable_sources


async def test_source_failure_still_keeps_active_and_local_evidence(
    runtime_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """来源异常时，active 与其它来源的本地证据仍必须保留。"""
    owner_id = await _seed_user(runtime_db, username="runtime-source-failure")
    await _seed_account(runtime_db, 201, owner_id=owner_id, is_active=True)
    await _seed_account(runtime_db, 202, owner_id=owner_id, is_active=False)
    await _seed_instance(
        runtime_db, instance_id="i-202", owner_id=owner_id, account_id=202
    )
    await _seed_local_position(runtime_db, instance_id="i-202")

    async def broken(_account_ids: set[int]) -> set[int]:
        raise RuntimeError("protective table unavailable")

    monkeypatch.setattr(account_runtime, "_load_protective_ids", broken)

    snapshot = await AccountRuntimeRegistry().snapshot()

    assert 201 in snapshot.retained_ids
    assert snapshot.reasons[201] == ("ACTIVE",)
    assert 202 in snapshot.retained_ids
    assert snapshot.reasons[202] == (RETAINED_POSITION,)
    assert SOURCE_PROTECTIVE in snapshot.unavailable_sources


async def test_inactive_without_broker_snapshot_and_no_local_evidence_is_idle(
    runtime_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """331 场景：inactive STANDARD 无柜台快照且无本地证据 → 不 retained。"""
    owner_id = await _seed_user(runtime_db, username="runtime-331")
    await _seed_account(runtime_db, 201, owner_id=owner_id, is_active=True)
    await _seed_account(runtime_db, 331, owner_id=owner_id, is_active=False)

    async def only_active_snapshot(
        account_ids: list[int],
    ) -> tuple[dict[int, list[dict[str, object]]], str, bool, bool, None]:
        # 331 从未连过 CTP，Redis 没有它的柜台持仓快照；201 快照可用且为空。
        return (
            {account_id: [] for account_id in account_ids if int(account_id) == 201},
            datetime.now(UTC).isoformat(),
            True,
            True,
            None,
        )

    monkeypatch.setattr(
        account_runtime, "read_broker_position_snapshot", only_active_snapshot
    )

    snapshot = await AccountRuntimeRegistry().snapshot()

    assert 331 not in snapshot.retained_ids
    assert snapshot.reasons_for(331) == ()
    assert "POSITION" in snapshot.unavailable_sources


async def test_broker_position_snapshot_retains_inactive_account(
    runtime_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """柜台快照确认有敞口 → inactive 账号必须 retained。"""
    owner_id = await _seed_user(runtime_db, username="runtime-broker-hit")
    await _seed_account(runtime_db, 201, owner_id=owner_id, is_active=True)
    await _seed_account(runtime_db, 202, owner_id=owner_id, is_active=False)

    async def broker_hit(
        account_ids: list[int],
    ) -> tuple[dict[int, list[dict[str, object]]], str, bool, bool, None]:
        return (
            {
                int(account_id): (
                    [{"Position": "2"}] if int(account_id) == 202 else []
                )
                for account_id in account_ids
            },
            datetime.now(UTC).isoformat(),
            True,
            True,
            None,
        )

    monkeypatch.setattr(account_runtime, "read_broker_position_snapshot", broker_hit)

    snapshot = await AccountRuntimeRegistry().snapshot()

    assert 202 in snapshot.retained_ids
    assert snapshot.reasons[202] == (RETAINED_POSITION,)
    assert "POSITION" not in snapshot.unavailable_sources


async def test_account_query_failure_reports_unavailable(
    runtime_db: Database,  # noqa: ARG001 - fixture 装配即生效（monkeypatch DB）
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def broken() -> list[account_runtime._AccountRow]:
        raise RuntimeError("accounts table unavailable")

    monkeypatch.setattr(account_runtime, "_load_account_rows", broken)

    snapshot = await AccountRuntimeRegistry().snapshot()

    assert snapshot.accounts_available is False
    assert snapshot.retained_ids == ()
    assert snapshot.unavailable_sources == ("ACCOUNTS",)


async def test_owner_disabled_is_not_retained(runtime_db: Database) -> None:
    owner_id = await _seed_user(runtime_db, username="runtime-disabled")
    async with runtime_db.session() as session:
        user = await session.get(WebUser, owner_id)
        assert user is not None
        user.status = "disabled"
    await _seed_account(runtime_db, 201, owner_id=owner_id, is_active=True)
    await _seed_account(runtime_db, 202, owner_id=owner_id, is_active=False)
    await _seed_protective(runtime_db, account_id=202, owner_id=owner_id)

    snapshot = await AccountRuntimeRegistry().snapshot()

    # W-MA 收口（INV-MA-13）：disabled owner 的账号不能作为 active/retained，
    # 交易/行情会话必须由网关立即硬关闭（不再等 300s drain）。
    assert snapshot.active_ids == ()
    assert snapshot.retained_ids == ()
    assert 201 in snapshot.disabled_ids
    assert 202 in snapshot.disabled_ids


async def test_lowercase_close_pending_retains_inactive_account(
    runtime_db: Database,
) -> None:
    """历史 intent_hint='close' 仍应让旧账号 retained（不能被小写漏判）。"""
    owner_id = await _seed_user(runtime_db, username="runtime-lower-close")
    await _seed_account(runtime_db, 201, owner_id=owner_id, is_active=True)
    await _seed_account(runtime_db, 202, owner_id=owner_id, is_active=False)
    await _seed_instance(
        runtime_db, instance_id="i-202", owner_id=owner_id, account_id=202
    )
    await _seed_pending(
        instance_id="i-202",
        owner_id=owner_id,
        account_id=202,
        pending_id="sig-close",
        intent_hint="CLOSE",
    )
    async with runtime_db.session() as session:
        await session.execute(
            update(StrategyPendingSignal)
            .where(StrategyPendingSignal.signal_id == "sig-close")
            .values(intent_hint="close")
        )

    snapshot = await AccountRuntimeRegistry().snapshot()

    assert 202 in snapshot.retained_ids
    assert RETAINED_PENDING in snapshot.reasons[202]


async def test_unusable_broker_snapshot_does_not_retain_without_evidence(
    runtime_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """快照 ok=false/过期不再单独构成 retained（W-MA 修订）。"""
    owner_id = await _seed_user(runtime_db, username="runtime-stale-broker")
    await _seed_account(runtime_db, 201, owner_id=owner_id, is_active=True)
    await _seed_account(runtime_db, 202, owner_id=owner_id, is_active=False)

    async def fake_snapshot(
        account_ids: list[int],
    ) -> tuple[dict[int, list[dict[str, object]]], str, bool, bool, None]:
        return (
            {int(account_id): [] for account_id in account_ids},
            datetime.now(UTC).isoformat(),
            False,
            True,
            None,
        )

    monkeypatch.setattr(account_runtime, "read_broker_position_snapshot", fake_snapshot)

    snapshot = await AccountRuntimeRegistry().snapshot()

    assert 202 not in snapshot.retained_ids
    assert 201 in snapshot.retained_ids
    assert snapshot.reasons[201] == ("ACTIVE",)
    assert "POSITION" in snapshot.unavailable_sources


async def test_unusable_broker_snapshot_keeps_account_with_local_evidence(
    runtime_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """快照不可用时，有本地持仓证据的 inactive 账号仍 retained。"""
    owner_id = await _seed_user(runtime_db, username="runtime-stale-local")
    await _seed_account(runtime_db, 201, owner_id=owner_id, is_active=True)
    await _seed_account(runtime_db, 202, owner_id=owner_id, is_active=False)
    await _seed_instance(
        runtime_db, instance_id="i-202", owner_id=owner_id, account_id=202
    )
    await _seed_local_position(runtime_db, instance_id="i-202")

    async def fake_snapshot(
        account_ids: list[int],
    ) -> tuple[dict[int, list[dict[str, object]]], str, bool, bool, None]:
        return (
            {int(account_id): [] for account_id in account_ids},
            datetime.now(UTC).isoformat(),
            False,
            True,
            None,
        )

    monkeypatch.setattr(account_runtime, "read_broker_position_snapshot", fake_snapshot)

    snapshot = await AccountRuntimeRegistry().snapshot()

    assert 202 in snapshot.retained_ids
    assert snapshot.reasons[202] == (RETAINED_POSITION,)
    assert "POSITION" in snapshot.unavailable_sources
