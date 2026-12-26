"""换月检测水位边界：失败/可恢复观察不写完成水位、可同日重判；replay 不写 RiskEvent。"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from futures_trading.common.order_contract import Direction
from futures_trading.common.types import Quantity
from futures_trading.trading.application.roll import (
    OBS_ACCOUNTS_UNAVAILABLE,
    OBS_MAIN_CONTRACT_UNAVAILABLE,
    OBS_RETAINED,
    OBS_SNAPSHOT_UNAVAILABLE,
    DetectionReport,
    RollCandidate,
    RollObservation,
    service,
)
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import AuditLog, RiskEvent, RollPlan
from tests.support.roll import seed_account

pytestmark = pytest.mark.asyncio

WM_DAY = date(2026, 11, 20)
WM_EVENT_TS = datetime(2026, 11, 20, 9, 0, tzinfo=ZoneInfo("Asia/Shanghai"))


def _wm_candidate(owner_id: int, account_id: int) -> RollCandidate:
    return RollCandidate(
        account_id=account_id,
        owner_id=owner_id,
        environment="SIM",
        symbol="rb",
        old_contract="rb2701",
        new_contract="rb2705",
        direction=Direction.LONG,
        event_ts=WM_EVENT_TS,
        net_qty=Quantity(Decimal("5")),
        today_qty=Quantity(Decimal("2")),
        yesterday_qty=Quantity(Decimal("3")),
        broker_avg_price=Decimal("3000"),
        strategy_qty=Quantity(Decimal("5")),
        manual_qty=Quantity(Decimal("0")),
        external_qty=Quantity(Decimal("0")),
        protectives=(),
        quote_ready=False,
        position_cap_remaining=None,
        position_cap_source="NOT_CONFIGURED",
    )


async def _wm_plans(db: Database) -> list[RollPlan]:
    async with db.session() as session:
        return list((await session.execute(select(RollPlan))).scalars())


async def _wm_audits(db: Database, action: str) -> list[AuditLog]:
    async with db.session() as session:
        rows = await session.execute(select(AuditLog).where(AuditLog.action == action).order_by(AuditLog.id))
        return list(rows.scalars())


async def _wm_risks(db: Database, rule: str | None = None) -> list[RiskEvent]:
    async with db.session() as session:
        stmt = select(RiskEvent).order_by(RiskEvent.id)
        if rule is not None:
            stmt = stmt.where(RiskEvent.rule == rule)
        return list((await session.execute(stmt)).scalars())


def _wm_install_detect(monkeypatch: pytest.MonkeyPatch, reports: list[DetectionReport]) -> list[int]:
    calls = [0]

    async def _detect(_day: date, **_kwargs: Any) -> DetectionReport:
        report = reports[calls[0]]
        calls[0] += 1
        return report

    monkeypatch.setattr(service, "detect", _detect)
    return calls


@pytest.fixture
async def wm_db(db: Database, monkeypatch: pytest.MonkeyPatch) -> Database:
    monkeypatch.setattr(service, "database", db)
    return db


class TestWatermarkIncomplete:
    async def test_file_level_validated_error_skips_watermark_until_fixed(
        self, wm_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        owner_id, account_id = await seed_account(wm_db, username="wm-file")
        reports = [
            DetectionReport(WM_DAY, (), (), ("validated_missing:x",), 0),
            DetectionReport(WM_DAY, (_wm_candidate(owner_id, account_id),), (), (), 1),
        ]
        calls = _wm_install_detect(monkeypatch, reports)

        first = await service.run_detection(WM_DAY, refresh_ok=True)
        assert first["checked"] is False
        assert first["errors"] == 1
        assert await _wm_plans(wm_db) == []
        assert await _wm_audits(wm_db, service.AUDIT_CHECKED) == []
        assert len(await _wm_risks(wm_db, "ROLL_VALIDATED_UNAVAILABLE")) == 1

        second = await service.run_detection(WM_DAY, refresh_ok=True)
        assert second["checked"] is True
        assert second["planned"] == 1
        assert calls[0] == 2
        assert len(await _wm_plans(wm_db)) == 1
        assert len(await _wm_audits(wm_db, service.AUDIT_CHECKED)) == 1

    async def test_single_symbol_and_row_errors_keep_watermark(
        self, wm_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        owner_id, account_id = await seed_account(wm_db, username="wm-row")
        report = DetectionReport(
            WM_DAY,
            (_wm_candidate(owner_id, account_id),),
            (),
            ("validated_invalid_symbol:rb", "validated_row_invalid:rb"),
            1,
        )

        _wm_install_detect(monkeypatch, [report])

        summary = await service.run_detection(WM_DAY, refresh_ok=True)

        assert summary["checked"] is True
        assert summary["planned"] == 1
        assert len(await _wm_plans(wm_db)) == 1
        assert len(await _wm_audits(wm_db, service.AUDIT_CHECKED)) == 1

    @pytest.mark.parametrize(
        "reason",
        [OBS_ACCOUNTS_UNAVAILABLE, OBS_SNAPSHOT_UNAVAILABLE, OBS_MAIN_CONTRACT_UNAVAILABLE],
    )
    async def test_recoverable_observation_allows_retry_same_day(
        self, wm_db: Database, monkeypatch: pytest.MonkeyPatch, reason: str
    ) -> None:
        owner_id, account_id = await seed_account(wm_db, username=f"wm-{reason.lower()[:16]}")
        observation = RollObservation(account_id, "rb", "rb2701", "rb2705", WM_EVENT_TS, reason)
        reports = [
            DetectionReport(WM_DAY, (), (observation,), (), 1),
            DetectionReport(WM_DAY, (_wm_candidate(owner_id, account_id),), (), (), 1),
        ]
        calls = _wm_install_detect(monkeypatch, reports)

        first = await service.run_detection(WM_DAY, refresh_ok=True)
        assert first["checked"] is False
        assert await _wm_audits(wm_db, service.AUDIT_CHECKED) == []

        second = await service.run_detection(WM_DAY, refresh_ok=True)
        assert second["checked"] is True
        assert second["planned"] == 1
        assert calls[0] == 2
        assert len(await _wm_plans(wm_db)) == 1
        assert len(await _wm_audits(wm_db, service.AUDIT_CHECKED)) == 1

    async def test_candidate_creation_failure_allows_retry_same_day(
        self, wm_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        owner_id, account_id = await seed_account(wm_db, username="wm-failed")
        candidate = _wm_candidate(owner_id, account_id)
        report = DetectionReport(WM_DAY, (candidate,), (), (), 1)
        real_create = service.create_or_reuse_plan
        attempts = 0

        async def _flaky_create(item: RollCandidate, **kwargs: Any):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RuntimeError("transient create failure")
            return await real_create(item, **kwargs)

        _wm_install_detect(monkeypatch, [report, report])
        monkeypatch.setattr(service, "create_or_reuse_plan", _flaky_create)

        first = await service.run_detection(WM_DAY, refresh_ok=True)
        assert first["checked"] is False
        assert first["failed"] == 1
        assert await _wm_plans(wm_db) == []
        assert await _wm_audits(wm_db, service.AUDIT_CHECKED) == []
        assert len(await _wm_risks(wm_db, "ROLL_PLAN_CREATE_FAILED")) == 1

        second = await service.run_detection(WM_DAY, refresh_ok=True)
        assert second["checked"] is True
        assert second["planned"] == 1
        assert len(await _wm_plans(wm_db)) == 1
        assert len(await _wm_audits(wm_db, service.AUDIT_CHECKED)) == 1


class TestReplayObservationAndWatermark:
    async def test_replay_observations_do_not_emit_risk_events(
        self, wm_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        owner_id, account_id = await seed_account(wm_db, username="wm-replay-risk")
        report = DetectionReport(
            WM_DAY,
            (_wm_candidate(owner_id, account_id),),
            (RollObservation(account_id, "rb", "rb2701", "rb2705", WM_EVENT_TS, OBS_RETAINED),),
            (),
            1,
        )

        _wm_install_detect(monkeypatch, [report])

        summary = await service.run_detection(WM_DAY, refresh_ok=True, mode="replay")

        assert summary["checked"] is True
        assert summary["planned"] == 0
        assert summary["observations"] == 2
        observed = await _wm_audits(wm_db, service.AUDIT_OBSERVED)
        assert len(observed) == 2
        assert {row.detail["reason"] for row in observed} == {OBS_RETAINED, service.OBS_REPLAY_ONLY}
        assert await _wm_risks(wm_db) == []
        assert await _wm_plans(wm_db) == []

    async def test_replay_recoverable_observation_allows_replay_retry(
        self, wm_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        owner_id, account_id = await seed_account(wm_db, username="wm-replay-retry")
        observation = RollObservation(account_id, "rb", "rb2701", "rb2705", WM_EVENT_TS, OBS_SNAPSHOT_UNAVAILABLE)
        reports = [
            DetectionReport(WM_DAY, (), (observation,), (), 1),
            DetectionReport(WM_DAY, (_wm_candidate(owner_id, account_id),), (), (), 1),
        ]
        calls = _wm_install_detect(monkeypatch, reports)

        first = await service.run_detection(WM_DAY, refresh_ok=True, mode="replay")
        assert first["checked"] is False
        assert await _wm_audits(wm_db, service.AUDIT_CHECKED) == []

        second = await service.run_detection(WM_DAY, refresh_ok=True, mode="replay")
        assert second["checked"] is True
        assert second["observations"] == 1
        assert calls[0] == 2
        assert await _wm_plans(wm_db) == []
        assert await _wm_risks(wm_db) == []
        assert len(await _wm_audits(wm_db, service.AUDIT_CHECKED)) == 1
