"""换月计划服务：创建/复用/预检、审计与风险事件、账号隔离。

只验证“发现并生成计划”：任何用例都不发单、不改保护单/ownership。
真实 PG（db fixture）；detector 与行情/快照不参与本文件。
"""

from __future__ import annotations

import asyncio
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from futures_trading.common.order_contract import Direction
from futures_trading.common.risk_severity import RiskSeverity
from futures_trading.common.types import Quantity
from futures_trading.trading.application.roll import (
    BLOCK_OWNERSHIP_INCONSISTENT,
    OBS_NO_POSITION,
    OBS_RETAINED,
    DetectionReport,
    RollCandidate,
    RollObservation,
    service,
)
from futures_trading.trading.domain.roll_policy import (
    ROLL_STATUS_MANUAL_REQUIRED,
    ROLL_STATUS_WAITING_EXEC_BAR,
    ProtectiveSpec,
)
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import (
    AuditLog,
    RiskEvent,
    RollLeg,
    RollPlan,
)
from tests.support.roll import seed_account as _seed_account

pytestmark = pytest.mark.asyncio

LOCAL_TZ = ZoneInfo("Asia/Shanghai")
DAY = date(2026, 11, 20)
EVENT_TS = datetime(2026, 11, 20, 9, 0, tzinfo=LOCAL_TZ)


@pytest.fixture
async def service_db(db: Database, monkeypatch: pytest.MonkeyPatch) -> Database:
    monkeypatch.setattr(service, "database", db)
    return db


def q(value: str) -> Quantity:
    return Quantity(Decimal(value))


def make_candidate(**overrides: Any) -> RollCandidate:
    defaults: dict[str, Any] = {
        "account_id": 1,
        "owner_id": 1,
        "environment": "SIM",
        "symbol": "rb",
        "old_contract": "rb2701",
        "new_contract": "rb2705",
        "direction": Direction.LONG,
        "event_ts": EVENT_TS,
        "net_qty": q("5"),
        "today_qty": q("2"),
        "yesterday_qty": q("3"),
        "broker_avg_price": Decimal("3000"),
        "strategy_qty": q("5"),
        "manual_qty": q("0"),
        "external_qty": q("0"),
        "protectives": (),
        "quote_ready": False,
        "position_cap_remaining": None,
        "position_cap_source": "NOT_CONFIGURED",
        "precheck_blockers": (),
    }
    defaults.update(overrides)
    return RollCandidate(**defaults)


def protective(**overrides: Any) -> ProtectiveSpec:
    defaults: dict[str, Any] = {
        "protective_id": "po-old-1",
        "kind": "STOP_LOSS",
        "trigger_price": Decimal("2900"),
        "trigger_when": "LTE",
        "quantity": q("5"),
        "position_direction": Direction.LONG,
        "instance_id": "strat-rb-1",
        "oco_group": "oco-old",
    }
    defaults.update(overrides)
    return ProtectiveSpec(**defaults)


async def _plans(db: Database) -> list[RollPlan]:
    async with db.session() as session:
        return list((await session.execute(select(RollPlan))).scalars())


async def _legs(db: Database) -> list[RollLeg]:
    async with db.session() as session:
        return list((await session.execute(select(RollLeg).order_by(RollLeg.id))).scalars())


async def _audits(db: Database, action: str | None = None) -> list[AuditLog]:
    async with db.session() as session:
        stmt = select(AuditLog).order_by(AuditLog.id)
        if action is not None:
            stmt = stmt.where(AuditLog.action == action)
        return list((await session.execute(stmt)).scalars())


async def _risks(db: Database, rule: str | None = None) -> list[RiskEvent]:
    async with db.session() as session:
        stmt = select(RiskEvent).order_by(RiskEvent.id)
        if rule is not None:
            stmt = stmt.where(RiskEvent.rule == rule)
        return list((await session.execute(stmt)).scalars())


class TestCreateAndReuse:
    async def test_strategy_position_creates_waiting_plan_with_legs(self, service_db: Database) -> None:
        owner_id, account_id = await _seed_account(service_db, username="plan-a")
        candidate = make_candidate(account_id=account_id, owner_id=owner_id)

        outcome = await service.create_or_reuse_plan(candidate)

        assert outcome.status == ROLL_STATUS_WAITING_EXEC_BAR
        assert outcome.reused is False
        plans = await _plans(service_db)
        assert len(plans) == 1
        plan = plans[0]
        assert plan.account_id == account_id
        assert plan.status == ROLL_STATUS_WAITING_EXEC_BAR
        assert plan.ownership_kind == "STRATEGY"
        assert plan.planned_qty == Decimal("5")
        assert plan.target_exec_bar_ts is None
        assert plan.last_error == "QUOTE_UNAVAILABLE"
        legs = await _legs(service_db)
        assert [(leg.leg_type, leg.contract, leg.quantity, leg.leg_group) for leg in legs] == [
            ("CLOSE_OLD", "rb2701", Decimal("3"), "STRATEGY"),
            ("CLOSE_OLD", "rb2701", Decimal("2"), "STRATEGY"),
            ("OPEN_NEW", "rb2705", Decimal("5"), "STRATEGY"),
        ]
        assert [leg.seq for leg in legs] == [0, 1, 0]  # 先昨仓 3 手、再今仓 2 手、开新
        assert {leg.status for leg in legs} == {"PENDING"}
        audits = await _audits(service_db)
        assert [row.action for row in audits] == ["roll.detected", "roll.deferred"]
        assert await _risks(service_db) == []

    async def test_preopen_plan_persists_trigger_and_abnormal_reason(self, service_db: Database) -> None:
        owner_id, account_id = await _seed_account(service_db, username="plan-abnormal")
        candidate = make_candidate(account_id=account_id, owner_id=owner_id)

        outcome = await service.create_or_reuse_plan(
            candidate,
            trigger_source="live_preopen",
            abnormal_reason=service.ABNORMAL_PREOPEN_LATE,
        )
        assert outcome.reused is False
        plan = (await _plans(service_db))[0]
        assert plan.trigger_source == "live_preopen"
        assert plan.abnormal_reason == service.ABNORMAL_PREOPEN_LATE
        detail = (await _audits(service_db, service.AUDIT_DETECTED))[0].detail
        assert detail["trigger_source"] == "live_preopen"
        assert detail["abnormal_reason"] == service.ABNORMAL_PREOPEN_LATE

    async def test_repeated_detection_reuses_plan_and_audit_once(self, service_db: Database) -> None:
        owner_id, account_id = await _seed_account(service_db, username="plan-reuse")
        candidate = make_candidate(account_id=account_id, owner_id=owner_id)

        first = await service.create_or_reuse_plan(candidate)
        second = await service.create_or_reuse_plan(candidate)

        assert first.plan_id == second.plan_id
        assert first.reused is False and second.reused is True
        assert len(await _plans(service_db)) == 1
        assert len(await _legs(service_db)) == 3
        assert len(await _audits(service_db)) == 2  # detected + deferred，各一次

    async def test_concurrent_create_keeps_single_plan(self, service_db: Database) -> None:
        owner_id, account_id = await _seed_account(service_db, username="plan-race")
        candidate = make_candidate(account_id=account_id, owner_id=owner_id)

        outcomes = await asyncio.gather(
            service.create_or_reuse_plan(candidate),
            service.create_or_reuse_plan(candidate),
        )

        assert len({outcome.plan_id for outcome in outcomes}) == 1
        assert sum(1 for outcome in outcomes if outcome.reused) == 1
        assert len(await _plans(service_db)) == 1
        assert len(await _legs(service_db)) == 3

    async def test_account_isolation_plans_and_audits(self, service_db: Database) -> None:
        owner_a, account_a = await _seed_account(service_db, username="iso-a")
        owner_b, account_b = await _seed_account(service_db, username="iso-b")

        await service.create_or_reuse_plan(make_candidate(account_id=account_a, owner_id=owner_a))
        await service.create_or_reuse_plan(make_candidate(account_id=account_b, owner_id=owner_b))

        plans = await _plans(service_db)
        assert {plan.account_id for plan in plans} == {account_a, account_b}
        audits = await _audits(service_db, "roll.detected")
        assert {row.detail["account_id"] for row in audits} == {account_a, account_b}
        for row in audits:
            assert row.detail["plan_id"] in {plan.plan_id for plan in plans}


class TestPrecheckAndPolicy:
    async def test_ownership_inconsistency_becomes_manual_required(self, service_db: Database) -> None:
        owner_id, account_id = await _seed_account(service_db, username="manual-own")
        candidate = make_candidate(
            account_id=account_id,
            owner_id=owner_id,
            precheck_blockers=(BLOCK_OWNERSHIP_INCONSISTENT,),
        )

        outcome = await service.create_or_reuse_plan(candidate)

        assert outcome.status == ROLL_STATUS_MANUAL_REQUIRED
        assert outcome.manual_required is True
        plans = await _plans(service_db)
        assert plans[0].status == ROLL_STATUS_MANUAL_REQUIRED
        assert plans[0].last_error is not None
        assert "OWNERSHIP_INCONSISTENT" in plans[0].last_error
        assert await _legs(service_db) == []  # 硬阻断不落可执行腿
        assert len(await _risks(service_db, "ROLL_MANUAL_REQUIRED")) == 1
        actions = {row.action for row in await _audits(service_db)}
        assert {"roll.precheck_blocked", "roll.manual_required"} <= actions

    async def test_external_without_avg_marks_cost_unknown_followup(self, service_db: Database) -> None:
        owner_id, account_id = await _seed_account(service_db, username="cost-unknown")
        candidate = make_candidate(
            account_id=account_id,
            owner_id=owner_id,
            net_qty=q("5"),
            strategy_qty=q("3"),
            manual_qty=q("2"),
            external_qty=q("2"),
            broker_avg_price=None,
        )

        outcome = await service.create_or_reuse_plan(candidate)

        assert outcome.status == ROLL_STATUS_WAITING_EXEC_BAR
        plans = await _plans(service_db)
        assert plans[0].cost_unknown_qty == Decimal("2")
        assert plans[0].planned_qty == Decimal("3")
        assert len(await _risks(service_db, "ROLL_COST_UNKNOWN")) == 1
        # 只平/开已知均价部分，未知均价部分留在旧合约。
        legs = await _legs(service_db)
        assert [leg.contract for leg in legs] == ["rb2701", "rb2705"]
        assert sum(leg.quantity for leg in legs if leg.leg_type == "CLOSE_OLD") == Decimal("3")

    async def test_position_cap_reduces_open_and_writes_risk(self, service_db: Database) -> None:
        owner_id, account_id = await _seed_account(service_db, username="cap")
        candidate = make_candidate(
            account_id=account_id,
            owner_id=owner_id,
            strategy_qty=q("5"),
            position_cap_remaining=q("3"),
            position_cap_source="INSTANCE_RISK_LIMITS",
        )

        await service.create_or_reuse_plan(candidate)

        plan = (await _plans(service_db))[0]
        assert plan.reduced_qty == Decimal("2")
        assert plan.open_filled == Decimal("0")
        legs = await _legs(service_db)
        close_qty = sum(leg.quantity for leg in legs if leg.leg_type == "CLOSE_OLD")
        open_qty = sum(leg.quantity for leg in legs if leg.leg_type == "OPEN_NEW")
        assert close_qty == Decimal("5")  # 旧仓全平
        assert open_qty == Decimal("3")  # 新仓缩到上限
        assert len(await _risks(service_db, "ROLL_REDUCED_BY_POSITION_LIMIT")) == 1

    async def test_protective_orders_become_cancel_and_rebuild_legs(self, service_db: Database) -> None:
        owner_id, account_id = await _seed_account(service_db, username="protective")
        candidate = make_candidate(
            account_id=account_id,
            owner_id=owner_id,
            protectives=(protective(),),
        )

        outcome = await service.create_or_reuse_plan(candidate)

        assert outcome.status == ROLL_STATUS_WAITING_EXEC_BAR
        legs = await _legs(service_db)
        types = [leg.leg_type for leg in legs]
        assert types.count("PROTECTIVE_CANCEL") == 1
        cancel = next(leg for leg in legs if leg.leg_type == "PROTECTIVE_CANCEL")
        rebuild = next(leg for leg in legs if leg.leg_type == "PROTECTIVE_REBUILD")
        assert cancel.contract == "rb2701"
        assert cancel.protective_id == "po-old-1"
        assert rebuild.contract == "rb2705"
        assert rebuild.quantity == Decimal("5")
        assert rebuild.cost_basis_source == "BROKER_AVG"
        assert rebuild.cost_basis_price == Decimal("3000")

    async def test_protective_quantity_above_ownership_is_manual_required(self, service_db: Database) -> None:
        owner_id, account_id = await _seed_account(service_db, username="protective-over")
        candidate = make_candidate(
            account_id=account_id,
            owner_id=owner_id,
            protectives=(protective(quantity=q("6")),),
        )

        outcome = await service.create_or_reuse_plan(candidate)

        assert outcome.status == ROLL_STATUS_MANUAL_REQUIRED
        assert await _legs(service_db) == []
        assert len(await _risks(service_db, "ROLL_MANUAL_REQUIRED")) == 1


class TestObservationsAndRun:
    async def test_observation_deduped_per_day(self, service_db: Database) -> None:
        owner_id, account_id = await _seed_account(service_db, username="observe")
        observation = RollObservation(account_id, "rb", "rb2701", "rb2705", EVENT_TS, OBS_NO_POSITION)

        await service.record_observation(observation, day=DAY)
        await service.record_observation(observation, day=DAY)

        audits = await _audits(service_db, "roll.observed")
        assert len(audits) == 1
        assert audits[0].detail["account_id"] == account_id
        assert await _risks(service_db) == []

    async def test_retained_observation_writes_high_and_no_plan(self, service_db: Database) -> None:
        owner_id, account_id = await _seed_account(service_db, username="retained")
        observation = RollObservation(account_id, "rb", "rb2701", "rb2705", EVENT_TS, OBS_RETAINED)

        await service.record_observation(observation, day=DAY)

        risks = await _risks(service_db, "ROLL_RETAINED_SKIPPED")
        assert len(risks) == 1
        assert risks[0].severity == RiskSeverity.HIGH
        assert risks[0].detail["account_id"] == account_id
        assert await _plans(service_db) == []

    async def test_refresh_failure_does_not_detect_or_create_plan(
        self, service_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        called = False

        async def _must_not_run(*_args: Any, **_kwargs: Any) -> DetectionReport:
            nonlocal called
            called = True
            return DetectionReport(DAY, (), (), (), 0)

        monkeypatch.setattr(service, "detect", _must_not_run)

        summary = await service.run_detection(DAY, refresh_ok=False)

        assert called is False
        assert summary["errors"] == 1
        assert await _plans(service_db) == []
        assert len(await _risks(service_db, "ROLL_VALIDATED_UNAVAILABLE")) == 1

    async def test_run_detection_creates_plan_and_records_observation(
        self, service_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        owner_id, account_id = await _seed_account(service_db, username="run")
        candidate = make_candidate(account_id=account_id, owner_id=owner_id)
        report = DetectionReport(
            DAY,
            (candidate,),
            (RollObservation(account_id, "hc", "hc2701", "hc2705", EVENT_TS, OBS_NO_POSITION),),
            (),
            1,
        )

        async def _fake_detect(_day: date, **_kwargs: Any) -> DetectionReport:
            return report

        monkeypatch.setattr(service, "detect", _fake_detect)

        summary = await service.run_detection(DAY, refresh_ok=True)

        assert summary["planned"] == 1
        assert summary["observations"] == 1
        assert len(await _plans(service_db)) == 1
        assert len(await _audits(service_db, "roll.observed")) == 1

    async def test_validated_errors_write_high_without_plans(
        self, service_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def _fake_detect(_day: date, **_kwargs: Any) -> DetectionReport:
            return DetectionReport(DAY, (), (), ("validated_missing:x",), 0)

        monkeypatch.setattr(service, "detect", _fake_detect)

        summary = await service.run_detection(DAY, refresh_ok=True)

        assert summary["errors"] == 1
        assert await _plans(service_db) == []
        assert len(await _risks(service_db, "ROLL_VALIDATED_UNAVAILABLE")) == 1

    async def test_detection_failure_writes_p1(self, service_db: Database) -> None:
        await service.record_detection_failure(DAY, "db unavailable")

        risks = await _risks(service_db, "ROLL_DETECTION_FAILED")
        assert len(risks) == 1
        assert risks[0].severity == RiskSeverity.HIGH
        assert risks[0].detail["error"] == "db unavailable"


class TestCostBasisFallback:
    """P1：旧仓基准价优先柜台均价，其次本地成交加权均价；都无才 COST_UNKNOWN。"""

    async def test_trades_avg_used_when_broker_avg_missing(self, service_db: Database) -> None:
        owner_id, account_id = await _seed_account(service_db, username="basis-trades")
        candidate = make_candidate(
            account_id=account_id,
            owner_id=owner_id,
            broker_avg_price=None,
            trades_avg_price=Decimal("3120"),
        )

        outcome = await service.create_or_reuse_plan(candidate)

        assert outcome.status == ROLL_STATUS_WAITING_EXEC_BAR
        plan = (await _plans(service_db))[0]
        assert plan.cost_basis_price == Decimal("3120")
        # 回退本地成交均价时来源必须标 TRADES，不能仍标 OWNERSHIP。
        assert plan.cost_basis_source == "TRADES"

    async def test_trades_avg_fallback_labels_rebuild_leg_as_trades(self, service_db: Database) -> None:
        owner_id, account_id = await _seed_account(service_db, username="basis-trades-protective")
        candidate = make_candidate(
            account_id=account_id,
            owner_id=owner_id,
            broker_avg_price=None,
            trades_avg_price=Decimal("3120"),
            protectives=(protective(),),
        )

        await service.create_or_reuse_plan(candidate)

        rebuild = next(leg for leg in await _legs(service_db) if leg.leg_type == "PROTECTIVE_REBUILD")
        assert rebuild.cost_basis_source == "TRADES"
        assert rebuild.cost_basis_price == Decimal("3120")

    async def test_missing_both_avg_and_manual_protective_is_manual_required(self, service_db: Database) -> None:
        owner_id, account_id = await _seed_account(service_db, username="basis-none")
        candidate = make_candidate(
            account_id=account_id,
            owner_id=owner_id,
            broker_avg_price=None,
            trades_avg_price=None,
            strategy_qty=q("0"),
            manual_qty=q("5"),
            external_qty=q("0"),
            protectives=(protective(instance_id=None),),
        )

        outcome = await service.create_or_reuse_plan(candidate)

        assert outcome.status == ROLL_STATUS_MANUAL_REQUIRED
        plan = (await _plans(service_db))[0]
        assert "COST_UNKNOWN" in (plan.last_error or "")
        assert await _legs(service_db) == []
        assert len(await _risks(service_db, "ROLL_MANUAL_REQUIRED")) == 1


class TestCandidateIsolation:
    """P1：单候选异常不中止整轮检测，记录失败事件后继续。"""

    async def test_candidate_failure_does_not_abort_other_candidates(
        self, service_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        owner_a, account_a = await _seed_account(service_db, username="iso-fail-a")
        owner_b, account_b = await _seed_account(service_db, username="iso-fail-b")
        bad = make_candidate(account_id=account_a, owner_id=owner_a)
        good = make_candidate(account_id=account_b, owner_id=owner_b)
        report = DetectionReport(DAY, (bad, good), (), (), 2)

        async def _fake_detect(_day: date, **_kwargs: Any) -> DetectionReport:
            return report

        real_create = service.create_or_reuse_plan

        async def _create(candidate: RollCandidate, **kwargs: Any):
            if candidate.account_id == account_a:
                raise RuntimeError("candidate boom")
            return await real_create(candidate, **kwargs)

        monkeypatch.setattr(service, "detect", _fake_detect)
        monkeypatch.setattr(service, "create_or_reuse_plan", _create)

        summary = await service.run_detection(DAY, refresh_ok=True)

        assert summary["failed"] == 1
        assert summary["planned"] == 1
        plans = await _plans(service_db)
        assert [plan.account_id for plan in plans] == [account_b]
        risks = await _risks(service_db, "ROLL_PLAN_CREATE_FAILED")
        assert len(risks) == 1
        assert risks[0].severity == RiskSeverity.HIGH
        assert risks[0].detail["account_id"] == account_a

    async def test_plan_failure_event_is_deduped(self, service_db: Database) -> None:
        owner_id, account_id = await _seed_account(service_db, username="fail-dedup")
        candidate = make_candidate(account_id=account_id, owner_id=owner_id)

        await service.record_plan_failure(candidate, "boom", day=DAY)
        await service.record_plan_failure(candidate, "boom", day=DAY)

        assert len(await _risks(service_db, "ROLL_PLAN_CREATE_FAILED")) == 1
        assert len(await _audits(service_db, "roll.precheck_blocked")) == 1


class TestConcurrentDedup:
    """P1：审计/风险 dedup 并发下仍最多写一次（事务级 advisory lock）。"""

    async def test_concurrent_observation_writes_single_audit_and_risk(self, service_db: Database) -> None:
        _owner_id, account_id = await _seed_account(service_db, username="obs-race")
        observation = RollObservation(account_id, "rb", "rb2701", "rb2705", EVENT_TS, OBS_RETAINED)

        await asyncio.gather(
            service.record_observation(observation, day=DAY),
            service.record_observation(observation, day=DAY),
        )

        assert len(await _audits(service_db, "roll.observed")) == 1
        assert len(await _risks(service_db, "ROLL_RETAINED_SKIPPED")) == 1


class TestWatermarkAndReplay:
    """检测水位幂等：同 day/mode 只执行一次；replay 只观察/审计，不建计划。"""

    async def test_replay_writes_observation_only_and_no_plan(
        self, service_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        owner_id, account_id = await _seed_account(service_db, username="replay")
        candidate = make_candidate(account_id=account_id, owner_id=owner_id)
        report = DetectionReport(DAY, (candidate,), (), (), 1)

        async def _fake_detect(_day: date, **_kwargs: Any) -> DetectionReport:
            return report

        monkeypatch.setattr(service, "detect", _fake_detect)

        summary = await service.run_detection(DAY, refresh_ok=True, mode="replay")

        assert summary["mode"] == "replay"
        assert summary["checked"] is True
        assert summary["planned"] == 0
        assert summary["observations"] == 1
        assert await _plans(service_db) == []
        observed = await _audits(service_db, "roll.observed")
        assert len(observed) == 1
        assert observed[0].detail["reason"] == service.OBS_REPLAY_ONLY
        assert await _risks(service_db) == []
        assert len(await _audits(service_db, service.AUDIT_CHECKED)) == 1

    async def test_repeated_detection_skips_and_does_not_duplicate_observation(
        self, service_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        owner_id, account_id = await _seed_account(service_db, username="idem")
        candidate = make_candidate(account_id=account_id, owner_id=owner_id)
        observation = RollObservation(account_id, "hc", "hc2701", "hc2705", EVENT_TS, OBS_NO_POSITION)
        report = DetectionReport(DAY, (candidate,), (observation,), (), 1)
        calls = 0

        async def _fake_detect(_day: date, **_kwargs: Any) -> DetectionReport:
            nonlocal calls
            calls += 1
            return report

        monkeypatch.setattr(service, "detect", _fake_detect)

        first = await service.run_detection(DAY, refresh_ok=True)
        second = await service.run_detection(DAY, refresh_ok=True)

        assert first["checked"] is True and first["planned"] == 1
        assert second["checked"] is False
        assert calls == 1
        assert len(await _plans(service_db)) == 1
        assert len(await _audits(service_db, "roll.observed")) == 1
        assert len(await _audits(service_db, service.AUDIT_CHECKED)) == 1

    async def test_replay_watermark_does_not_block_normal_detection(
        self, service_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        owner_id, account_id = await _seed_account(service_db, username="replay-normal")
        candidate = make_candidate(account_id=account_id, owner_id=owner_id)
        report = DetectionReport(DAY, (candidate,), (), (), 1)

        async def _fake_detect(_day: date, **_kwargs: Any) -> DetectionReport:
            return report

        monkeypatch.setattr(service, "detect", _fake_detect)

        replay = await service.run_detection(DAY, refresh_ok=True, mode="replay")
        normal = await service.run_detection(DAY, refresh_ok=True, mode="normal")

        assert replay["checked"] is True and replay["planned"] == 0
        assert normal["checked"] is True and normal["planned"] == 1
        assert len(await _plans(service_db)) == 1
