"""回测时间线隔离：只落 Parquet，绝不写入 ``strategy_state_events``（B8-B）。

回测事件与实盘事件同 schema，但存储必须隔离：
- 回测产物 = ``data/backtest/{run_id}/timeline.parquet``；
- 实盘事件表 ``strategy_state_events`` 只允许真实 ``instance_id``；
- 禁止用 ``instance_id=run_id`` 混入，避免回测任务删除/覆盖同名实盘实例事件。
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from futures_trading.trading.application.strategy.backtest import backtest_service as backtest_service
from futures_trading.trading.application.strategy.backtest.runner import BacktestReport
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import (
    BacktestRun,
    StrategyStateEvent,
)

pytestmark = pytest.mark.db

NOW = datetime(2026, 1, 5, 9, 15, tzinfo=UTC)
RUN_ID = "bt-ir-isolation"


def _report() -> BacktestReport:
    return BacktestReport(
        run_id=RUN_ID,
        config={"kind": "IR", "engine_version": "strategy-ir-v1"},
        metrics={},
        equity_curve=[{"ts": NOW.isoformat(), "equity": "1000000"}],
        trades=[],
        timeline=[
            {
                "seq": 1,
                "event_type": "CONDITION_TRUE",
                "severity": "INFO",
                "ts": NOW,
                "bar_close_ts": NOW,
                "symbol": "rb",
                "rule_id": "s1",
                "timeframe": "15m",
                "machine_state": "FLAT",
                "phase": None,
                "intent_id": None,
                "intent_status": None,
                "payload": {"price": Decimal("3500")},
                "reason": "demo",
            }
        ],
    )


async def _seed_run(db: Database) -> None:
    async with db.session() as session:
        session.add(
            BacktestRun(
                run_id=RUN_ID,
                owner_id=None,
                strategy_id="stg-ir",
                param_version=1,
                universe=["rb"],
                interval_minutes=1,
                start_date=NOW,
                end_date=NOW,
                status="RUNNING",
                progress=0,
                request={},
            )
        )


async def _count_events(db: Database) -> int:
    async with db.session() as session:
        return int(
            (await session.execute(select(func.count()).select_from(StrategyStateEvent))).scalar_one()
        )


async def test_finish_run_does_not_write_state_events(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(backtest_service, "database", db)
    await _seed_run(db)
    status = await backtest_service.finish_run(RUN_ID, _report())
    assert status == "SUCCEEDED"
    # 回测时间线不落实盘事件表（只由 run_job 写 timeline.parquet）。
    assert await _count_events(db) == 0


async def test_finish_run_does_not_touch_run_id_named_instance_events(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """即使实盘实例名恰好等于 run_id，回测也不得删除/覆盖其事件。"""
    monkeypatch.setattr(backtest_service, "database", db)
    await _seed_run(db)
    async with db.session() as session:
        session.add(
            StrategyStateEvent(
                instance_id=RUN_ID,
                seq=1,
                event_type="OWNERSHIP_ACQUIRED",
                severity="INFO",
                ts=NOW,
                symbol="rb",
                rule_id="live-rule",
                payload={"source": "live"},
                schema_version=1,
            )
        )
    await backtest_service.finish_run(RUN_ID, _report())
    async with db.session() as session:
        rows = (
            (await session.execute(select(StrategyStateEvent))).scalars().all()
        )
    assert len(rows) == 1
    assert rows[0].event_type == "OWNERSHIP_ACQUIRED"
    assert rows[0].payload == {"source": "live"}
    assert await _count_events(db) == 1
