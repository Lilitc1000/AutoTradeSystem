"""F-82 A1-6b：PENDING 持久化服务（真实 PG）。"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

import pytest
from sqlalchemy import select

from futures_trading.common.errors import ValidationError
from futures_trading.trading.application import pending_signal_service
from futures_trading.trading.infrastructure.persistence import models

pytestmark = pytest.mark.db

SIGNAL_TS = datetime(2026, 1, 5, 14, 45)


def _snapshot(signal_id: str = "sig-1", **overrides: object) -> dict:
    data: dict = {
        "pending_id": f"pnd-{signal_id}",
        "signal_id": signal_id,
        "signal_reason": "entry",
        "symbol": "rb",
        "contract": "rb2510",
        "interval_minutes": 15,
        "direction": "LONG",
        "intent_hint": "OPEN",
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
    data.update(overrides)
    return data


async def _rows(db, instance_id: str = "si-pending") -> list[models.StrategyPendingSignal]:
    async with db.session() as session:
        return list(
            (
                await session.execute(
                    select(models.StrategyPendingSignal)
                    .where(models.StrategyPendingSignal.instance_id == instance_id)
                    .order_by(models.StrategyPendingSignal.id)
                )
            )
            .scalars()
            .all()
        )


class TestCreate:
    async def test_create_is_idempotent_by_signal_id(self, db, monkeypatch) -> None:
        monkeypatch.setattr(pending_signal_service, "database", db)
        assert await pending_signal_service.create_pending(
            instance_id="si-pending",
            owner_id=None,
            account_id=None,
            strategy_version_pk=None,
            snapshot=_snapshot(),
        )
        assert not await pending_signal_service.create_pending(
            instance_id="si-pending",
            owner_id=None,
            account_id=None,
            strategy_version_pk=None,
            snapshot=_snapshot(),
        )
        rows = await _rows(db)
        assert len(rows) == 1
        assert rows[0].status == "PENDING"
        assert rows[0].expires_at is not None
        assert rows[0].gap_atr_mult == Decimal("1")

    async def test_same_direction_active_intent_is_unique(self, db, monkeypatch) -> None:
        monkeypatch.setattr(pending_signal_service, "database", db)
        assert await pending_signal_service.create_pending(
            instance_id="si-pending",
            owner_id=None,
            account_id=None,
            strategy_version_pk=None,
            snapshot=_snapshot("sig-1"),
        )
        # 同实例同品种同合约同方向：活动唯一索引冲突 → 幂等忽略。
        assert not await pending_signal_service.create_pending(
            instance_id="si-pending",
            owner_id=None,
            account_id=None,
            strategy_version_pk=None,
            snapshot=_snapshot("sig-2"),
        )
        rows = await _rows(db)
        assert [row.signal_id for row in rows] == ["sig-1"]

    async def test_terminal_pending_allows_new_active_intent(self, db, monkeypatch) -> None:
        monkeypatch.setattr(pending_signal_service, "database", db)
        await pending_signal_service.create_pending(
            instance_id="si-pending",
            owner_id=None,
            account_id=None,
            strategy_version_pk=None,
            snapshot=_snapshot("sig-1"),
        )
        await pending_signal_service.apply_pending_ops(
            "si-pending",
            [
                {
                    "op": "transition",
                    "pending_id": "pnd-sig-1",
                    "status": "DISCARDED",
                    "reason": "test",
                }
            ],
            owner_id=None,
            account_id=None,
            strategy_version_pk=None,
        )
        assert await pending_signal_service.create_pending(
            instance_id="si-pending",
            owner_id=None,
            account_id=None,
            strategy_version_pk=None,
            snapshot=_snapshot("sig-2"),
        )
        assert [row.signal_id for row in await _rows(db)] == ["sig-1", "sig-2"]


class TestLoad:
    async def test_load_only_returns_pending(self, db, monkeypatch) -> None:
        monkeypatch.setattr(pending_signal_service, "database", db)
        async with db.session() as session:
            session.add(
                models.TradeAccount(
                    id=101,
                    name="acct-101",
                    broker_id="9999",
                    user_id="u-101",
                    encrypted_password="x",
                    md_front="tcp://md",
                    trade_front="tcp://td-101",
                )
            )
        await pending_signal_service.create_pending(
            instance_id="si-pending",
            owner_id=None,
            account_id=101,
            strategy_version_pk=None,
            snapshot=_snapshot("sig-1"),
        )
        await pending_signal_service.create_pending(
            instance_id="si-pending",
            owner_id=None,
            account_id=101,
            strategy_version_pk=None,
            # 6c：同合约反向会替代，本用例只测 EXECUTING 过滤 → 换月合约独立。
            snapshot=_snapshot(
                "sig-2", contract="rb2601", pending_id="pnd-sig-2"
            ),
        )
        await pending_signal_service.apply_pending_ops(
            "si-pending",
            [
                {
                    "op": "transition",
                    "pending_id": "pnd-sig-2",
                    "status": "EXECUTING",
                    "first_price": "3501",
                    "gap_abs": "1",
                    "gap_ratio": "0.000286",
                    "gap_mode": "ATR",
                    "order_ids": ["BUS-000001"],
                }
            ],
            owner_id=None,
            account_id=101,
            strategy_version_pk=None,
        )
        loaded = await pending_signal_service.load_pending_for_instance(
            "si-pending", account_id=101
        )
        assert [item["signal_id"] for item in loaded] == ["sig-1"]
        assert loaded[0]["signal_ts"] == SIGNAL_TS
        assert loaded[0]["atr14_at_signal"] == Decimal("20")
        assert loaded[0]["status"] == "PENDING"

    async def test_load_excludes_other_account_pending(self, db, monkeypatch) -> None:
        """INV-82-15：停机换账号后重启，不得加载旧账号 PENDING。"""
        monkeypatch.setattr(pending_signal_service, "database", db)
        async with db.session() as session:
            for account_id in (101, 202):
                session.add(
                    models.TradeAccount(
                        id=account_id,
                        name=f"acct-{account_id}",
                        broker_id="9999",
                        user_id=f"u-{account_id}",
                        encrypted_password="x",
                        md_front="tcp://md",
                        trade_front=f"tcp://td-{account_id}",
                    )
                )
        await pending_signal_service.create_pending(
            instance_id="si-pending",
            owner_id=None,
            account_id=101,
            strategy_version_pk=None,
            snapshot=_snapshot("sig-a"),
        )
        await pending_signal_service.create_pending(
            instance_id="si-pending",
            owner_id=None,
            account_id=202,
            strategy_version_pk=None,
            # 6c：同合约反向会替代，跨账号隔离用换月合约验证独立加载。
            snapshot=_snapshot("sig-b", contract="rb2601"),
        )
        loaded_a = await pending_signal_service.load_pending_for_instance(
            "si-pending", account_id=101
        )
        loaded_b = await pending_signal_service.load_pending_for_instance(
            "si-pending", account_id=202
        )
        loaded_no_account = await pending_signal_service.load_pending_for_instance(
            "si-pending", account_id=None
        )
        assert [item["signal_id"] for item in loaded_a] == ["sig-a"]
        assert [item["signal_id"] for item in loaded_b] == ["sig-b"]
        assert loaded_no_account == []  # B-015：无绑定账号 fail-closed

    async def test_account_load_ignores_null_account_history(
        self, db, monkeypatch
    ) -> None:
        """按 101 查询时，account_id IS NULL 的历史 PENDING 不加载。"""
        monkeypatch.setattr(pending_signal_service, "database", db)
        async with db.session() as session:
            session.add(
                models.TradeAccount(
                    id=101,
                    name="acct-101",
                    broker_id="9999",
                    user_id="u-101",
                    encrypted_password="x",
                    md_front="tcp://md",
                    trade_front="tcp://td-101",
                )
            )
        await pending_signal_service.create_pending(
            instance_id="si-pending",
            owner_id=None,
            account_id=None,
            strategy_version_pk=None,
            snapshot=_snapshot("sig-null", direction="SHORT"),
        )
        await pending_signal_service.create_pending(
            instance_id="si-pending",
            owner_id=None,
            account_id=101,
            strategy_version_pk=None,
            # 6c：同向同合约会合并，换月合约独立挂起以验证账号过滤。
            snapshot=_snapshot("sig-101", contract="rb2601"),
        )
        loaded = await pending_signal_service.load_pending_for_instance(
            "si-pending", account_id=101
        )
        assert [item["signal_id"] for item in loaded] == ["sig-101"]
        assert loaded[0]["account_id"] == 101

    async def test_load_instrument_gap_limits(self, db, monkeypatch) -> None:
        monkeypatch.setattr(pending_signal_service, "database", db)
        async with db.session() as session:
            session.add(
                models.Instrument(
                    symbol="rb",
                    contract="rb2510",
                    exchange="SHFE",
                    multiplier=Decimal("10"),
                    tick_size=Decimal("1"),
                    margin_rate=Decimal("0.12"),
                    gap_limits={"atr_mult": "1.5", "pct": "0.008"},
                )
            )
            session.add(
                models.Instrument(
                    symbol="hc",
                    contract="hc2510",
                    exchange="SHFE",
                    multiplier=Decimal("10"),
                    tick_size=Decimal("1"),
                    margin_rate=Decimal("0.12"),
                )
            )
        limits = await pending_signal_service.load_instrument_gap_limits(["rb", "hc"])
        assert limits == {"rb": {"atr_mult": "1.5", "pct": "0.008"}}


class TestTransitions:
    async def test_executing_transition_persists_execution_evidence(
        self, db, monkeypatch
    ) -> None:
        monkeypatch.setattr(pending_signal_service, "database", db)
        await pending_signal_service.create_pending(
            instance_id="si-pending",
            owner_id=None,
            account_id=None,
            strategy_version_pk=None,
            snapshot=_snapshot(),
        )
        transitions = await pending_signal_service.apply_pending_ops(
            "si-pending",
            [
                {
                    "op": "transition",
                    "pending_id": "pnd-sig-1",
                    "status": "EXECUTING",
                    "first_price": "3501",
                    "gap_abs": "1",
                    "gap_ratio": "0.000286",
                    "gap_mode": "ATR",
                    "order_ids": ["BUS-000001", "BUS-000002"],
                }
            ],
            owner_id=None,
            account_id=None,
            strategy_version_pk=None,
        )
        assert transitions == [
            {
                "pending_id": "pnd-sig-1",
                "status": "EXECUTING",
                "applied": True,
                "order_ids": ["BUS-000001", "BUS-000002"],
                "account_id": None,
            }
        ]
        row = (await _rows(db))[0]
        assert row.status == "EXECUTING"
        assert row.first_price == Decimal("3501")
        assert row.gap_mode == "ATR"
        assert row.order_ids == "BUS-000001,BUS-000002"

        await pending_signal_service.mark_pending_executed(transitions)
        assert (await _rows(db))[0].status == "EXECUTED"

    async def test_repeated_transition_is_not_applied(self, db, monkeypatch) -> None:
        monkeypatch.setattr(pending_signal_service, "database", db)
        await pending_signal_service.create_pending(
            instance_id="si-pending",
            owner_id=None,
            account_id=None,
            strategy_version_pk=None,
            snapshot=_snapshot(),
        )
        op = {
            "op": "transition",
            "pending_id": "pnd-sig-1",
            "status": "EXECUTING",
            "first_price": "3501",
            "order_ids": ["BUS-000001"],
        }
        first = await pending_signal_service.apply_pending_ops(
            "si-pending",
            [op],
            owner_id=None,
            account_id=None,
            strategy_version_pk=None,
        )
        second = await pending_signal_service.apply_pending_ops(
            "si-pending",
            [op],
            owner_id=None,
            account_id=None,
            strategy_version_pk=None,
        )
        assert first[0]["applied"] is True
        assert second[0]["applied"] is False
        assert (await _rows(db))[0].status == "EXECUTING"

    async def test_discard_writes_risk_event(self, db, monkeypatch) -> None:
        monkeypatch.setattr(pending_signal_service, "database", db)
        await pending_signal_service.create_pending(
            instance_id="si-pending",
            owner_id=None,
            account_id=None,
            strategy_version_pk=None,
            snapshot=_snapshot(),
        )
        await pending_signal_service.apply_pending_ops(
            "si-pending",
            [
                {
                    "op": "transition",
                    "pending_id": "pnd-sig-1",
                    "status": "DISCARDED",
                    "first_price": "3521",
                    "gap_abs": "21",
                    "gap_ratio": "0.006",
                    "gap_mode": "ATR",
                    "reason": "gap 超阈值",
                    "risk_rule": "PENDING_GAP_EXCEEDED",
                    "risk": {
                        "rule": "PENDING_GAP_EXCEEDED",
                        "severity": "P1",
                        "detail": {"pending_id": "pnd-sig-1", "gap_abs": "21"},
                    },
                }
            ],
            owner_id=None,
            account_id=None,
            strategy_version_pk=None,
        )
        row = (await _rows(db))[0]
        assert row.status == "DISCARDED"
        assert row.risk_rule == "PENDING_GAP_EXCEEDED"
        async with db.session() as session:
            events = (
                (await session.execute(select(models.RiskEvent))).scalars().all()
            )
        assert [(event.rule, event.severity) for event in events] == [
            ("PENDING_GAP_EXCEEDED", "P1")
        ]

    async def test_unknown_transition_status_is_rejected(self, db, monkeypatch) -> None:
        monkeypatch.setattr(pending_signal_service, "database", db)
        await pending_signal_service.create_pending(
            instance_id="si-pending",
            owner_id=None,
            account_id=None,
            strategy_version_pk=None,
            snapshot=_snapshot(),
        )
        with pytest.raises(ValidationError, match="非法 PENDING 目标状态"):
            await pending_signal_service.apply_pending_ops(
                "si-pending",
                [{"op": "transition", "pending_id": "pnd-sig-1", "status": "BOGUS"}],
                owner_id=None,
                account_id=None,
                strategy_version_pk=None,
            )


async def test_create_rejects_missing_required_snapshot(db, monkeypatch) -> None:
    monkeypatch.setattr(pending_signal_service, "database", db)
    with pytest.raises(ValidationError, match="PENDING 快照缺少字段"):
        await pending_signal_service.create_pending(
            instance_id="si-pending",
            owner_id=None,
            account_id=None,
            strategy_version_pk=None,
            snapshot={"signal_id": "sig-x", "symbol": "rb"},
        )


# ---------------------------------------------------------------- A1-6c
async def _seed_instance(
    db,
    *,
    instance_id: str = "si-pending",
    owner_id: int | None = None,
    account_id: int | None = None,
    environment: str | None = None,
    status: str = "RUNNING",
) -> None:
    """建最小 Strategy + StrategyInstance（PENDING 外键/巡检 join 需要）。"""
    async with db.session() as session:
        if owner_id is not None and await session.get(models.WebUser, owner_id) is None:
            session.add(
                models.WebUser(
                    id=owner_id,
                    username=f"user-{owner_id}",
                    password_hash="x",
                    role="user",
                    status="active",
                    live_enabled=True,
                )
            )
            await session.flush()
        strategy = models.Strategy(
            strategy_id=f"st-{instance_id}",
            name="demo",
            owner_id=owner_id,
            type="manual",
            universe=["rb"],
        )
        session.add(strategy)
        await session.flush()
        session.add(
            models.StrategyInstance(
                instance_id=instance_id,
                owner_id=owner_id,
                strategy_pk=strategy.id,
                param_version=1,
                mode="SIM",
                account_id=account_id,
                execution_environment=environment,
                status=status,
                subscriptions=[{"symbol": "rb", "interval": "15m"}],
                capital_slice=Decimal("1000000"),
                slice_peak=Decimal("1000000"),
            )
        )


async def _seed_account(
    db,
    account_id: int,
    *,
    is_active: bool,
    environment: str = "SIM",
    owner_id: int | None = None,
) -> None:
    async with db.session() as session:
        session.add(
            models.TradeAccount(
                id=account_id,
                owner_id=owner_id,
                name=f"acct-{account_id}",
                broker_id="9999",
                environment=environment,
                user_id=f"u-{account_id}",
                encrypted_password="x",
                md_front="tcp://md",
                trade_front=f"tcp://td-{account_id}",
                is_active=is_active,
            )
        )


async def _audit_actions(db, action: str) -> list[models.AuditLog]:
    async with db.session() as session:
        return list(
            (
                await session.execute(
                    select(models.AuditLog)
                    .where(models.AuditLog.action == action)
                    .order_by(models.AuditLog.id)
                )
            )
            .scalars()
            .all()
        )


class TestMultiPending:
    async def test_same_direction_merge_keeps_earliest_and_audits(
        self, db, monkeypatch
    ) -> None:
        monkeypatch.setattr(pending_signal_service, "database", db)
        await pending_signal_service.create_pending(
            instance_id="si-pending",
            owner_id=None,
            account_id=None,
            strategy_version_pk=None,
            snapshot=_snapshot("sig-1"),
        )
        assert not await pending_signal_service.create_pending(
            instance_id="si-pending",
            owner_id=None,
            account_id=None,
            strategy_version_pk=None,
            snapshot=_snapshot("sig-2"),
        )
        rows = await _rows(db)
        assert [row.signal_id for row in rows] == ["sig-1"]
        assert len(await _audit_actions(db, "strategy.pending_merged")) == 1
        async with db.session() as session:
            events = (await session.execute(select(models.RiskEvent))).scalars().all()
        assert [(event.rule, event.severity) for event in events] == [
            ("PENDING_MERGED", "P2")
        ]

    async def test_reverse_signal_supersedes_in_same_transaction(
        self, db, monkeypatch
    ) -> None:
        monkeypatch.setattr(pending_signal_service, "database", db)
        results = await pending_signal_service.apply_pending_ops(
            "si-pending",
            [
                {"op": "create", "pending": _snapshot("sig-long")},
                {
                    "op": "create",
                    "pending": _snapshot("sig-short", direction="SHORT"),
                },
            ],
            owner_id=None,
            account_id=None,
            strategy_version_pk=None,
        )
        # create 结果必须保留，便于观测合并/替代（不能静默丢返回值）。
        assert [item["applied"] for item in results] == [True, True]
        assert results[1]["superseded"] == ["pnd-sig-long"]
        rows = await _rows(db)
        assert [(row.signal_id, row.status) for row in rows] == [
            ("sig-long", "SUPERSEDED"),
            ("sig-short", "PENDING"),
        ]
        assert len(await _audit_actions(db, "strategy.pending_superseded")) == 1
        assert len(await _audit_actions(db, "strategy.pending_created")) == 2

    async def test_reverse_only_supersedes_pending_not_executing(
        self, db, monkeypatch
    ) -> None:
        monkeypatch.setattr(pending_signal_service, "database", db)
        await pending_signal_service.create_pending(
            instance_id="si-pending",
            owner_id=None,
            account_id=None,
            strategy_version_pk=None,
            snapshot=_snapshot("sig-long"),
        )
        await pending_signal_service.apply_pending_ops(
            "si-pending",
            [
                {
                    "op": "transition",
                    "pending_id": "pnd-sig-long",
                    "status": "EXECUTING",
                    "order_ids": ["BUS-1"],
                },
                {
                    "op": "create",
                    "pending": _snapshot("sig-short", direction="SHORT"),
                },
            ],
            owner_id=None,
            account_id=None,
            strategy_version_pk=None,
        )
        rows = {row.signal_id: row.status for row in await _rows(db)}
        # 在途订单不得被 DB 层抹掉；反向新意图独立挂起。
        assert rows == {"sig-long": "EXECUTING", "sig-short": "PENDING"}

    async def test_cross_account_same_direction_is_not_merged(
        self, db, monkeypatch
    ) -> None:
        """A 账号 EXECUTING 不得吞掉 B 账号同向新意图（INV-82-15）。"""
        monkeypatch.setattr(pending_signal_service, "database", db)
        await _seed_account(db, 101, is_active=True)
        await _seed_account(db, 202, is_active=True)
        await pending_signal_service.create_pending(
            instance_id="si-pending",
            owner_id=None,
            account_id=101,
            strategy_version_pk=None,
            snapshot=_snapshot("sig-a"),
        )
        await pending_signal_service.apply_pending_ops(
            "si-pending",
            [
                {
                    "op": "transition",
                    "pending_id": "pnd-sig-a",
                    "status": "EXECUTING",
                    "order_ids": ["BUS-A"],
                }
            ],
            owner_id=None,
            account_id=101,
            strategy_version_pk=None,
        )
        assert await pending_signal_service.create_pending(
            instance_id="si-pending",
            owner_id=None,
            account_id=202,
            strategy_version_pk=None,
            snapshot=_snapshot("sig-b"),
        )
        rows = await _rows(db)
        assert [(row.signal_id, row.status, row.account_id) for row in rows] == [
            ("sig-a", "EXECUTING", 101),
            ("sig-b", "PENDING", 202),
        ]
        assert len(await _audit_actions(db, "strategy.pending_account_isolated")) == 1
        async with db.session() as session:
            events = (await session.execute(select(models.RiskEvent))).scalars().all()
        assert [(event.rule, event.severity) for event in events] == [
            ("PENDING_ACCOUNT_ISOLATED", "P2")
        ]

    async def test_rejected_transition_writes_audit_and_risk(
        self, db, monkeypatch
    ) -> None:
        monkeypatch.setattr(pending_signal_service, "database", db)
        await pending_signal_service.create_pending(
            instance_id="si-pending",
            owner_id=None,
            account_id=None,
            strategy_version_pk=None,
            snapshot=_snapshot("sig-1"),
        )
        await pending_signal_service.apply_pending_ops(
            "si-pending",
            [
                {
                    "op": "transition",
                    "pending_id": "pnd-sig-1",
                    "status": "REJECTED",
                    "first_price": "3501",
                    "reason": "REJECTED: 风控拒绝",
                    "risk_rule": "PENDING_REJECTED",
                    "risk": {
                        "rule": "PENDING_REJECTED",
                        "severity": "P2",
                        "detail": {"pending_id": "pnd-sig-1", "outcome": "REJECTED"},
                    },
                }
            ],
            owner_id=None,
            account_id=None,
            strategy_version_pk=None,
        )
        row = (await _rows(db))[0]
        assert row.status == "REJECTED"
        assert row.risk_rule == "PENDING_REJECTED"
        audits = await _audit_actions(db, "strategy.pending_rejected")
        assert len(audits) == 1
        assert audits[0].detail["pending_id"] == "pnd-sig-1"
        async with db.session() as session:
            events = (await session.execute(select(models.RiskEvent))).scalars().all()
        assert [(event.rule, event.severity) for event in events] == [
            ("PENDING_REJECTED", "P2")
        ]

    async def test_month_roll_contract_is_not_merged(self, db, monkeypatch) -> None:
        monkeypatch.setattr(pending_signal_service, "database", db)
        await pending_signal_service.create_pending(
            instance_id="si-pending",
            owner_id=None,
            account_id=None,
            strategy_version_pk=None,
            snapshot=_snapshot("sig-old", contract="rb2510"),
        )
        assert await pending_signal_service.create_pending(
            instance_id="si-pending",
            owner_id=None,
            account_id=None,
            strategy_version_pk=None,
            snapshot=_snapshot("sig-new", contract="rb2601", pending_id="pnd-sig-new"),
        )
        rows = await _rows(db)
        assert [(row.signal_id, row.contract, row.status) for row in rows] == [
            ("sig-old", "rb2510", "PENDING"),
            ("sig-new", "rb2601", "PENDING"),
        ]


class TestExpiry:
    async def test_expire_marks_expired_and_writes_events(self, db, monkeypatch) -> None:
        monkeypatch.setattr(pending_signal_service, "database", db)
        await pending_signal_service.create_pending(
            instance_id="si-pending",
            owner_id=None,
            account_id=None,
            strategy_version_pk=None,
            snapshot=_snapshot("sig-1"),
        )
        async with db.session() as session:
            row = (await session.execute(select(models.StrategyPendingSignal))).scalar_one()
            row.expires_at = datetime(2026, 1, 1, 0, 0)
        expired = await pending_signal_service.expire_pending(
            now=datetime(2026, 1, 2, 0, 0)
        )
        assert [item["signal_id"] for item in expired] == ["sig-1"]
        row = (await _rows(db))[0]
        assert row.status == "EXPIRED"
        assert row.risk_rule == "PENDING_NO_MARKET"
        async with db.session() as session:
            events = (await session.execute(select(models.RiskEvent))).scalars().all()
        assert [(event.rule, event.severity) for event in events] == [
            ("PENDING_NO_MARKET", "P2")
        ]
        assert len(await _audit_actions(db, "strategy.pending_expired")) == 1
        # 幂等：再次清理不重复写事件。
        assert await pending_signal_service.expire_pending(
            now=datetime(2026, 1, 2, 0, 0)
        ) == []
        assert len(await _audit_actions(db, "strategy.pending_expired")) == 1

    async def test_expired_is_not_loaded(self, db, monkeypatch) -> None:
        monkeypatch.setattr(pending_signal_service, "database", db)
        await pending_signal_service.create_pending(
            instance_id="si-pending",
            owner_id=None,
            account_id=None,
            strategy_version_pk=None,
            snapshot=_snapshot("sig-1"),
        )
        async with db.session() as session:
            row = (await session.execute(select(models.StrategyPendingSignal))).scalar_one()
            row.expires_at = datetime(2026, 1, 1, 0, 0)
        await pending_signal_service.expire_pending(now=datetime(2026, 1, 2, 0, 0))
        assert await pending_signal_service.load_pending_for_instance("si-pending") == []


class TestCancel:
    async def test_stop_instance_cancels_pending(self, db, monkeypatch) -> None:
        from futures_trading.trading.application import strategy_service

        monkeypatch.setattr(pending_signal_service, "database", db)
        monkeypatch.setattr(strategy_service, "database", db)
        await _seed_instance(db)
        await pending_signal_service.create_pending(
            instance_id="si-pending",
            owner_id=None,
            account_id=None,
            strategy_version_pk=None,
            snapshot=_snapshot("sig-1"),
        )
        await strategy_service.stop_instance("si-pending", actor_name="tester")
        row = (await _rows(db))[0]
        assert row.status == "CANCELLED"
        assert row.risk_rule == "PENDING_CANCELLED"
        audits = await _audit_actions(db, "strategy.pending_cancelled")
        assert len(audits) == 1
        assert audits[0].actor == "tester"

    async def test_set_instance_status_stopped_cancels_pending(
        self, db, monkeypatch
    ) -> None:
        from futures_trading.trading.application import strategy_service

        monkeypatch.setattr(pending_signal_service, "database", db)
        monkeypatch.setattr(strategy_service, "database", db)
        await _seed_instance(db)
        await pending_signal_service.create_pending(
            instance_id="si-pending",
            owner_id=None,
            account_id=None,
            strategy_version_pk=None,
            snapshot=_snapshot("sig-1"),
        )
        # 账号切换/无激活账号停机走 set_instance_status("STOPPED")。
        await strategy_service.set_instance_status("si-pending", "STOPPED", "account changed")
        assert (await _rows(db))[0].status == "CANCELLED"

    async def test_recovering_keeps_pending(self, db, monkeypatch) -> None:
        from futures_trading.trading.application import strategy_service

        monkeypatch.setattr(pending_signal_service, "database", db)
        monkeypatch.setattr(strategy_service, "database", db)
        await _seed_instance(db)
        await pending_signal_service.create_pending(
            instance_id="si-pending",
            owner_id=None,
            account_id=None,
            strategy_version_pk=None,
            snapshot=_snapshot("sig-1"),
        )
        await strategy_service.set_instance_status("si-pending", "RECOVERING", "crash")
        assert (await _rows(db))[0].status == "PENDING"

    async def test_user_disabled_cancels_all_pending(self, db, monkeypatch) -> None:
        from futures_trading.trading.application import user_service

        monkeypatch.setattr(pending_signal_service, "database", db)
        monkeypatch.setattr(user_service, "database", db)
        await _seed_instance(db, instance_id="si-live", owner_id=7)
        await _seed_instance(db, instance_id="si-sim", owner_id=7)
        for instance_id, signal_id in (("si-live", "sig-live"), ("si-sim", "sig-sim")):
            await pending_signal_service.create_pending(
                instance_id=instance_id,
                owner_id=7,
                account_id=None,
                strategy_version_pk=None,
                snapshot=_snapshot(signal_id),
            )
        await user_service.update_user(7, actor_id=99, status="disabled", actor_name="admin")
        assert {row.status for row in await _rows(db, "si-live")} == {"CANCELLED"}
        assert {row.status for row in await _rows(db, "si-sim")} == {"CANCELLED"}

    async def test_live_revoked_cancels_only_live(self, db, monkeypatch) -> None:
        from futures_trading.trading.application import user_service

        monkeypatch.setattr(pending_signal_service, "database", db)
        monkeypatch.setattr(user_service, "database", db)
        await _seed_account(db, 101, is_active=True, environment="LIVE")
        await _seed_account(db, 102, is_active=True, environment="SIM")
        await _seed_instance(
            db,
            instance_id="si-live",
            owner_id=8,
            account_id=101,
            environment="LIVE",
        )
        await _seed_instance(
            db,
            instance_id="si-sim",
            owner_id=8,
            account_id=102,
            environment="SIM",
        )
        for instance_id, account_id, signal_id in (
            ("si-live", 101, "sig-live"),
            ("si-sim", 102, "sig-sim"),
        ):
            await pending_signal_service.create_pending(
                instance_id=instance_id,
                owner_id=8,
                account_id=account_id,
                strategy_version_pk=None,
                snapshot=_snapshot(signal_id),
            )
        await user_service.update_user(8, actor_id=99, live_enabled=False, actor_name="admin")
        assert {row.status for row in await _rows(db, "si-live")} == {"CANCELLED"}
        assert {row.status for row in await _rows(db, "si-sim")} == {"PENDING"}

    async def test_account_switch_cancels_old_account_pending(self, db, monkeypatch) -> None:
        from futures_trading.trading.application import account_service

        monkeypatch.setattr(pending_signal_service, "database", db)
        monkeypatch.setattr(account_service, "database", db)
        await _seed_account(db, 101, is_active=True)
        await _seed_account(db, 102, is_active=False)
        await pending_signal_service.create_pending(
            instance_id="si-pending",
            owner_id=None,
            account_id=101,
            strategy_version_pk=None,
            snapshot=_snapshot("sig-101"),
        )
        service = account_service.AccountService()
        await service.activate(102)
        assert (await _rows(db))[0].status == "CANCELLED"

    async def test_delete_account_cancels_pending_before_fk_null(self, db, monkeypatch) -> None:
        from futures_trading.trading.application import account_service

        monkeypatch.setattr(pending_signal_service, "database", db)
        monkeypatch.setattr(account_service, "database", db)
        await _seed_account(db, 101, is_active=True)
        await pending_signal_service.create_pending(
            instance_id="si-pending",
            owner_id=None,
            account_id=101,
            strategy_version_pk=None,
            snapshot=_snapshot("sig-101"),
        )
        await account_service.AccountService().delete_account(101)
        row = (await _rows(db))[0]
        # 删除前已取消；随后外键 SET NULL 只影响历史列，不影响终态。
        assert row.status == "CANCELLED"
        assert row.risk_rule == "PENDING_CANCELLED"
        assert len(await _audit_actions(db, "strategy.pending_cancelled")) == 1


class TestInactiveSweep:
    async def test_stopped_instance_is_cancelled(self, db, monkeypatch) -> None:
        monkeypatch.setattr(pending_signal_service, "database", db)
        await _seed_instance(db, status="STOPPED")
        await pending_signal_service.create_pending(
            instance_id="si-pending",
            owner_id=None,
            account_id=None,
            strategy_version_pk=None,
            snapshot=_snapshot("sig-1"),
        )
        cancelled = await pending_signal_service.cancel_inactive_pending()
        assert [item["signal_id"] for item in cancelled] == ["sig-1"]
        assert (await _rows(db))[0].status == "CANCELLED"

    async def test_disabled_user_pending_is_cancelled_on_sweep(self, db, monkeypatch) -> None:
        monkeypatch.setattr(pending_signal_service, "database", db)
        await _seed_instance(db, owner_id=11, status="RUNNING")
        async with db.session() as session:
            user = await session.get(models.WebUser, 11)
            assert user is not None
            user.status = "disabled"
        await pending_signal_service.create_pending(
            instance_id="si-pending",
            owner_id=11,
            account_id=None,
            strategy_version_pk=None,
            snapshot=_snapshot("sig-1"),
        )
        cancelled = await pending_signal_service.cancel_inactive_pending()
        assert [item["signal_id"] for item in cancelled] == ["sig-1"]

    async def test_inactive_account_pending_is_cancelled_on_sweep(
        self, db, monkeypatch
    ) -> None:
        monkeypatch.setattr(pending_signal_service, "database", db)
        await _seed_account(db, 101, is_active=False)
        await _seed_instance(db)
        await pending_signal_service.create_pending(
            instance_id="si-pending",
            owner_id=None,
            account_id=101,
            strategy_version_pk=None,
            snapshot=_snapshot("sig-1"),
        )
        cancelled = await pending_signal_service.cancel_inactive_pending()
        assert [item["signal_id"] for item in cancelled] == ["sig-1"]

    async def test_healthy_pending_is_kept(self, db, monkeypatch) -> None:
        monkeypatch.setattr(pending_signal_service, "database", db)
        await _seed_account(db, 101, is_active=True)
        await _seed_instance(db, account_id=101, environment="SIM")
        await pending_signal_service.create_pending(
            instance_id="si-pending",
            owner_id=None,
            account_id=101,
            strategy_version_pk=None,
            snapshot=_snapshot("sig-1"),
        )
        assert await pending_signal_service.cancel_inactive_pending() == []
        assert (await _rows(db))[0].status == "PENDING"

    async def test_mark_executed_writes_audit(self, db, monkeypatch) -> None:
        monkeypatch.setattr(pending_signal_service, "database", db)
        await pending_signal_service.create_pending(
            instance_id="si-pending",
            owner_id=None,
            account_id=None,
            strategy_version_pk=None,
            snapshot=_snapshot("sig-1"),
        )
        transitions = await pending_signal_service.apply_pending_ops(
            "si-pending",
            [
                {
                    "op": "transition",
                    "pending_id": "pnd-sig-1",
                    "status": "EXECUTING",
                    "order_ids": ["BUS-1", "BUS-2"],
                }
            ],
            owner_id=None,
            account_id=None,
            strategy_version_pk=None,
        )
        await pending_signal_service.mark_pending_executed(transitions)
        assert (await _rows(db))[0].status == "EXECUTED"
        audits = await _audit_actions(db, "strategy.pending_executed")
        assert audits[0].detail["pending_ids"] == ["pnd-sig-1"]
        assert audits[0].detail["order_ids"] == ["BUS-1", "BUS-2"]
