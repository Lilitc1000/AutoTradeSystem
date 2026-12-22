"""策略域重置脚本测试：dry-run 不写、apply 清空并重新 seed 普通 CODE。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import cast
from uuid import uuid4

import pytest
from sqlalchemy import func, select, text

from futures_trading.trading.application.strategy import default_strategies
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import (
    AuditLog,
    BacktestRun,
    BacktestTrade,
    ProtectiveOrder,
    Settlement,
    Strategy,
    StrategyInstance,
    StrategyLog,
    StrategyOrderIntent,
    StrategyPositionOwnership,
    StrategyStateEvent,
    StrategySymbolState,
    StrategyVersion,
    TradeAccount,
    WebUser,
)
from scripts.dev import reset_strategy_domain as script

pytestmark = pytest.mark.asyncio

TEMPLATE_KEY = default_strategies.DEFAULT_TEMPLATE_KEY


@dataclass(frozen=True)
class SeededDomain:
    alice_id: int
    bob_id: int
    account_id: int
    legacy_strategy_id: str
    legacy_instance_id: str
    legacy_run_id: str


async def _insert_domain(
    db: Database,
    *,
    with_running_instance: bool = False,
    protective_status: str | None = None,
    with_pending_backtest: bool = False,
    with_archive_row: bool = False,
) -> SeededDomain:
    """插入一套旧策略域数据 + 非策略域数据。"""
    now = datetime.now(UTC)
    async with db.session() as session:
        alice = WebUser(
            username="reset_alice",
            password_hash="test-hash",
            role="admin",
            status="active",
            default_strategy_seeded_at=now,
        )
        bob = WebUser(
            username="reset_bob",
            password_hash="test-hash",
            role="user",
            status="disabled",
            default_strategy_seeded_at=now,
        )
        session.add_all([alice, bob])
        await session.flush()

        account = TradeAccount(
            owner_id=alice.id,
            name="reset-alice-sim",
            user_id="reset-test-user",
            encrypted_password="test-only-not-a-secret",
            md_front="md.test",
            trade_front="td.test",
            environment="SIM",
            is_active=False,
        )
        session.add(account)
        await session.flush()
        session.add(Settlement(account_id=account.id, date=now, source="reset-test"))

        strategy = Strategy(
            strategy_id="stg-reset-legacy",
            name="旧策略",
            owner_id=alice.id,
            type="USER",
            universe=["rb"],
            code="old-code",
            params_schema={},
            current_version=1,
            status="READY",
        )
        session.add(strategy)
        await session.flush()

        version = StrategyVersion(
            strategy_pk=strategy.id,
            version=1,
            params={},
            code="old-code",
            code_hash="old-hash",
            params_schema={},
            changelog="旧版本",
            kind="LEGACY",
        )
        session.add(version)
        await session.flush()

        instance = StrategyInstance(
            instance_id="inst-reset-legacy",
            owner_id=alice.id,
            strategy_pk=strategy.id,
            strategy_version_pk=version.id,
            param_version=1,
            account_id=account.id,
            execution_environment="SIM",
            status="RUNNING" if with_running_instance else "STOPPED",
            subscriptions=["rb@1m"],
            state={},
            capital_slice=Decimal("100000"),
            slice_peak=Decimal("100000"),
            runtime_kind="LEGACY",
        )
        session.add(instance)
        await session.flush()

        session.add_all(
            [
                StrategyLog(
                    instance_id=instance.instance_id,
                    level="INFO",
                    message="旧日志",
                ),
                StrategySymbolState(
                    instance_id=instance.instance_id,
                    symbol="rb",
                    rule_id="",
                    state={},
                    last_bars={},
                    cooldown={},
                ),
                StrategyPositionOwnership(
                    instance_id=instance.instance_id,
                    account_id=account.id,
                    symbol="rb",
                    contract="rb2510",
                    direction="LONG",
                    rule_id="",
                    opened_qty=Decimal("1"),
                    remaining_qty=Decimal("1"),
                    acquired_at=now,
                ),
                StrategyStateEvent(
                    instance_id=instance.instance_id,
                    seq=1,
                    event_type="OLD_EVENT",
                    payload={},
                ),
                StrategyOrderIntent(
                    intent_id="intent-reset-legacy",
                    intent_key="intent-key-reset-legacy",
                    instance_id=instance.instance_id,
                    account_id=account.id,
                    rule_id="",
                    symbol="rb",
                    contract="rb2510",
                    action="OPEN",
                    direction="LONG",
                    quantity_mode="FIXED",
                    requested_lots=1,
                    signal_bar_close_ts=now,
                    signal_bar_close=Decimal("3000"),
                    signal_timeframe="1m",
                    execution_timeframe="1m",
                    execution_open_ts=now,
                    status="CANCELLED",
                ),
            ]
        )

        run = BacktestRun(
            run_id="bt-reset-legacy",
            owner_id=alice.id,
            strategy_id=strategy.strategy_id,
            param_version=1,
            universe=["rb"],
            interval_minutes=1,
            start_date=now,
            end_date=now,
            status="SUCCEEDED",
        )
        session.add(run)
        await session.flush()
        session.add(
            BacktestTrade(
                run_pk=run.id,
                contract="rb2510",
                direction="LONG",
                offset="OPEN",
                quantity=Decimal("1"),
                price=Decimal("3000"),
                ts=now,
            )
        )

        if with_pending_backtest:
            session.add(
                BacktestRun(
                    run_id=f"bt-reset-pending-{uuid4().hex[:8]}",
                    owner_id=alice.id,
                    strategy_id=strategy.strategy_id,
                    param_version=1,
                    universe=["rb"],
                    interval_minutes=1,
                    start_date=now,
                    end_date=now,
                    status="PENDING",
                )
            )

        if with_archive_row:
            # 只读归档表无 ORM 模型，create_all 不会建；fresh 测试库显式补最小表结构，
            # 已迁移库上 IF NOT EXISTS 为空操作。
            await session.execute(
                text(
                    """
                    CREATE TABLE IF NOT EXISTS strategy_pending_signals_archive (
                        id SERIAL PRIMARY KEY,
                        pending_id VARCHAR(64) NOT NULL UNIQUE,
                        instance_id VARCHAR(64) NOT NULL,
                        owner_id INTEGER,
                        account_id INTEGER,
                        strategy_version_pk INTEGER
                            REFERENCES strategy_versions(id) ON DELETE SET NULL,
                        signal_id VARCHAR(32) NOT NULL UNIQUE,
                        symbol VARCHAR(32) NOT NULL,
                        contract VARCHAR(32) NOT NULL,
                        interval_minutes INTEGER NOT NULL,
                        direction VARCHAR(8) NOT NULL,
                        signal_ts TIMESTAMPTZ NOT NULL,
                        signal_bar_close NUMERIC(20, 8) NOT NULL,
                        gap_atr_mult NUMERIC(12, 8) NOT NULL,
                        gap_pct NUMERIC(12, 8) NOT NULL,
                        expires_at TIMESTAMPTZ NOT NULL,
                        status VARCHAR(16) NOT NULL
                    )
                    """
                )
            )
            # 只读归档表无 ORM 模型，用原始 SQL 插入会被 SET NULL 的行。
            await session.execute(
                text(
                    """
                    INSERT INTO strategy_pending_signals_archive
                      (pending_id, instance_id, owner_id, account_id,
                       strategy_version_pk, signal_id, symbol, contract,
                       interval_minutes, direction, signal_ts, signal_bar_close,
                       gap_atr_mult, gap_pct, expires_at, status)
                    VALUES
                      (:pending_id, :instance_id, :owner_id, :account_id,
                       :version_pk, :signal_id, 'rb', 'rb2510',
                       1, 'LONG', :ts, :bar_close, :gap, :gap, :ts, 'CANCELLED')
                    """
                ),
                {
                    "pending_id": f"archive-{uuid4().hex[:8]}",
                    "instance_id": instance.instance_id,
                    "owner_id": int(alice.id),
                    "account_id": int(account.id),
                    "version_pk": int(version.id),
                    "signal_id": uuid4().hex[:16],
                    "ts": now,
                    "bar_close": Decimal("3000"),
                    "gap": Decimal("1"),
                },
            )

        if protective_status is not None:
            session.add(
                ProtectiveOrder(
                    protective_id="po-reset-legacy",
                    owner_id=alice.id,
                    account_id=account.id,
                    instance_id=instance.instance_id,
                    contract="rb2510",
                    symbol="rb",
                    position_direction="LONG",
                    kind="STOP_LOSS",
                    trigger_price=Decimal("2900"),
                    trigger_when="LTE",
                    quantity=Decimal("1"),
                    trailing_mode="NONE",
                    status=protective_status,
                    created_by="strategy",
                )
            )

        return SeededDomain(
            alice_id=int(alice.id),
            bob_id=int(bob.id),
            account_id=int(account.id),
            legacy_strategy_id=strategy.strategy_id,
            legacy_instance_id=instance.instance_id,
            legacy_run_id=run.run_id,
        )


async def _strategy_domain_table_count(db: Database, model: type) -> int:
    async with db.session() as session:
        return int((await session.execute(select(func.count()).select_from(model))).scalar_one())


async def _domain_counts(db: Database) -> dict[str, int]:
    async with db.session() as session:
        return await script._table_counts(session)


async def _marker(db: Database, username: str) -> datetime | None:
    async with db.session() as session:
        value = (
            await session.execute(select(WebUser.default_strategy_seeded_at).where(WebUser.username == username))
        ).scalar_one_or_none()
        return cast("datetime | None", value)


async def _strategies(db: Database) -> list[Strategy]:
    async with db.session() as session:
        return list((await session.execute(select(Strategy))).scalars().all())


async def _reset_strategy_versions(db: Database) -> list[StrategyVersion]:
    async with db.session() as session:
        return list((await session.execute(select(StrategyVersion))).scalars().all())


async def test_dry_run_counts_without_deleting(db: Database, capsys: pytest.CaptureFixture[str]) -> None:
    await _insert_domain(db)
    before = await _domain_counts(db)

    report = await script.reset_strategy_domain(apply=False, db=db)

    assert report.applied is False
    assert report.counts_before == before
    assert await _domain_counts(db) == before
    assert await _strategy_domain_table_count(db, Strategy) == 1
    assert await _marker(db, "reset_alice") is not None
    output = capsys.readouterr().out
    assert "dry-run" in output
    assert "strategies=1" in output
    assert "strategy_instances=1" in output


async def test_apply_clears_domain_and_reseeds_active_users_as_code(
    db: Database,
) -> None:
    seeded = await _insert_domain(db)
    accounts_before = await _strategy_domain_table_count(db, TradeAccount)
    settlements_before = await _strategy_domain_table_count(db, Settlement)
    users_before = await _strategy_domain_table_count(db, WebUser)

    report = await script.reset_strategy_domain(apply=True, db=db)

    assert report.applied is True
    assert report.counts_after == {
        "strategies": 1,
        "strategy_versions": 1,
        "strategy_instances": 0,
        "strategy_order_intents": 0,
        "strategy_state_events": 0,
        "strategy_logs": 0,
        "strategy_position_ownership": 0,
        "strategy_symbol_states": 0,
        "backtest_runs": 0,
        "backtest_trades": 0,
    }
    assert report.seeded_strategy_ids and len(report.seeded_strategy_ids) == 1

    strategies = await _strategies(db)
    assert len(strategies) == 1
    strategy = strategies[0]
    assert strategy.owner_id == seeded.alice_id
    assert strategy.strategy_id != seeded.legacy_strategy_id
    assert strategy.current_version == 1
    assert strategy.source_template_key == TEMPLATE_KEY

    versions = await _reset_strategy_versions(db)
    assert len(versions) == 1
    assert versions[0].kind == "CODE"
    assert versions[0].version == 1
    assert versions[0].strategy_pk == strategy.id

    # 旧 LEGACY 不复活；inactive 用户不 seed，但 marker 已重置。
    assert await _marker(db, "reset_alice") is not None
    assert await _marker(db, "reset_bob") is None
    assert await _strategy_domain_table_count(db, Strategy) == 1

    # 非策略域数据不受影响。
    assert await _strategy_domain_table_count(db, WebUser) == users_before
    assert await _strategy_domain_table_count(db, TradeAccount) == accounts_before
    assert await _strategy_domain_table_count(db, Settlement) == settlements_before


async def test_apply_refuses_online_instances_without_force(db: Database) -> None:
    await _insert_domain(db, with_running_instance=True)
    before = await _domain_counts(db)

    with pytest.raises(script.ResetRefused, match="在线策略实例"):
        await script.reset_strategy_domain(apply=True, db=db)

    assert await _domain_counts(db) == before
    assert await _marker(db, "reset_alice") is not None

    report = await script.reset_strategy_domain(apply=True, force=True, db=db)
    assert report.applied is True
    assert report.counts_after["strategy_instances"] == 0


async def test_apply_refuses_orphan_protective_without_allow(db: Database) -> None:
    await _insert_domain(db, protective_status="ARMED")
    before = await _domain_counts(db)

    with pytest.raises(script.ResetRefused, match="活动保护单"):
        await script.reset_strategy_domain(apply=True, db=db)

    assert await _domain_counts(db) == before
    assert await _strategy_domain_table_count(db, ProtectiveOrder) == 1

    report = await script.reset_strategy_domain(apply=True, allow_orphan_protectives=True, db=db)
    assert report.applied is True
    assert report.active_strategy_protectives == 1
    # 保护单不在删除范围，保留为孤儿并提示 ops 处置。
    assert await _strategy_domain_table_count(db, ProtectiveOrder) == 1
    assert await _strategy_domain_table_count(db, Strategy) == 1


@pytest.mark.parametrize("status", ["TRIGGERED", "EXECUTING"])
async def test_apply_refuses_non_armed_active_protective(db: Database, status: str) -> None:
    """活动保护单口径含 TRIGGERED/EXECUTING，不只 ARMED。"""
    await _insert_domain(db, protective_status=status)
    before = await _domain_counts(db)

    with pytest.raises(script.ResetRefused, match="活动保护单"):
        await script.reset_strategy_domain(apply=True, db=db)

    assert await _domain_counts(db) == before
    assert await _strategy_domain_table_count(db, ProtectiveOrder) == 1


async def test_apply_refuses_pending_backtest_without_force(db: Database) -> None:
    await _insert_domain(db, with_pending_backtest=True)
    before = await _domain_counts(db)

    with pytest.raises(script.ResetRefused, match="PENDING/RUNNING 回测任务"):
        await script.reset_strategy_domain(apply=True, db=db)

    assert await _domain_counts(db) == before

    report = await script.reset_strategy_domain(apply=True, force=True, db=db)
    assert report.applied is True
    assert report.pending_backtests == 1
    assert report.counts_after["backtest_runs"] == 0


async def test_apply_records_archive_rows_affected_and_keeps_archive(
    db: Database,
) -> None:
    await _insert_domain(db, with_archive_row=True)

    report = await script.reset_strategy_domain(apply=True, db=db)

    assert report.applied is True
    assert report.archive_rows_affected == 1
    async with db.session() as session:
        detail = (
            await session.execute(
                select(AuditLog.detail)
                .where(AuditLog.action == script.AUDIT_ACTION)
                .order_by(AuditLog.id.desc())
                .limit(1)
            )
        ).scalar_one()
        remaining = (await session.execute(text("SELECT count(*) FROM strategy_pending_signals_archive"))).scalar_one()
        nulled = (
            await session.execute(
                text("SELECT count(*) FROM strategy_pending_signals_archive WHERE strategy_version_pk IS NULL")
            )
        ).scalar_one()
    assert detail["strategy_pending_signals_archive_affected"] == 1
    # 归档不删除；只把 strategy_version_pk 置空（ON DELETE SET NULL）。
    assert int(remaining) == 1
    assert int(nulled) == 1


async def test_apply_rolls_back_when_seed_fails(db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    await _insert_domain(db)
    before = await _domain_counts(db)

    async def _boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("seed boom")

    monkeypatch.setattr(script, "seed_default_strategy", _boom)
    with pytest.raises(RuntimeError, match="seed boom"):
        await script.reset_strategy_domain(apply=True, db=db)

    assert await _domain_counts(db) == before
    assert await _marker(db, "reset_alice") is not None
    assert await _strategy_domain_table_count(db, BacktestRun) == 1
