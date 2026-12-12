"""F-15：回测 worker 运行期孤儿 PENDING 巡检。

覆盖运行期（非启动）重排：孤儿接管、已在队列不重复、取消/超限不误处理、
多 worker 锁互斥、异常隔离。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select

from futures_trading.processes import backtest_worker
from futures_trading.trading.application.strategy.backtest import backtest_service as backtest_service
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import BacktestRun

pytestmark = pytest.mark.asyncio


class _FakeRedis:
    """最小 async Redis 替身：队列 + NX 锁。"""

    def __init__(self, queued: list[str] | None = None) -> None:
        self.queue = list(queued or [])
        self.lock_owner: str | None = None
        self.deleted: list[str] = []

    async def set(
        self,
        key: str,  # noqa: ARG002 - FakeRedis.set 对齐真实签名，key 参数未被使用
        value: str,
        *,
        nx: bool = False,
        ex: int | None = None,  # noqa: ARG002 - FakeRedis.set 对齐真实签名，ex 过期参数未被使用
    ) -> bool | None:
        if nx and self.lock_owner is not None:
            return None
        self.lock_owner = str(value)
        return True

    async def lrange(
        self,
        key: str,  # noqa: ARG002 - FakeRedis.lrange 对齐真实签名，key 参数未被使用
        start: int,  # noqa: ARG002 - FakeRedis.lrange 对齐真实签名，start 参数未被使用
        end: int,  # noqa: ARG002 - FakeRedis.lrange 对齐真实签名，end 参数未被使用
    ) -> list[str]:
        return list(self.queue)

    async def delete(self, key: str) -> int:
        self.lock_owner = None
        self.deleted.append(key)
        return 1


async def _seed(db: Database, run_id: str, *, created_at: datetime, **kwargs: Any) -> None:
    async with db.session() as session:
        session.add(
            BacktestRun(
                run_id=run_id,
                strategy_id="stg-test",
                param_version=1,
                universe=["rb"],
                interval_minutes=1440,
                start_date=created_at,
                end_date=created_at,
                status="PENDING",
                created_at=created_at,
                request={"symbols": ["rb"], "interval": "day"},
                **kwargs,
            )
        )


async def _row(db: Database, run_id: str) -> BacktestRun:
    async with db.session() as session:
        return (await session.execute(select(BacktestRun).where(BacktestRun.run_id == run_id))).scalar_one()


def _worker(
    monkeypatch: pytest.MonkeyPatch,
    db: Database,
    redis: _FakeRedis,
) -> backtest_worker.BacktestWorker:
    monkeypatch.setattr(backtest_service, "database", db)
    worker = backtest_worker.BacktestWorker()
    worker._redis = redis  # type: ignore[assignment]  # 测试动态赋值 worker._redis 替换实现，实例属性静态类型不一致
    return worker


async def test_runtime_sweep_requeues_orphan(db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime(2026, 11, 12, 10, 0, tzinfo=UTC)
    await _seed(db, "orphan", created_at=now - timedelta(minutes=10))
    enqueued: list[str] = []

    async def _enqueue(run_id: str) -> None:
        enqueued.append(run_id)

    monkeypatch.setattr(backtest_worker, "enqueue", _enqueue)
    redis = _FakeRedis()
    worker = _worker(monkeypatch, db, redis)

    assert await worker.sweep_orphan_pending(now=now) == ["orphan"]
    assert enqueued == ["orphan"]
    row = await _row(db, "orphan")
    assert row.retry_count == 1
    assert "巡检" in (row.error or "")
    # 锁正常释放，下一轮巡检可再次竞争。
    assert redis.lock_owner is None


async def test_runtime_sweep_skips_queued(db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime(2026, 11, 12, 10, 0, tzinfo=UTC)
    await _seed(db, "queued", created_at=now - timedelta(minutes=10))
    enqueued: list[str] = []

    async def _enqueue(run_id: str) -> None:
        enqueued.append(run_id)

    monkeypatch.setattr(backtest_worker, "enqueue", _enqueue)
    worker = _worker(monkeypatch, db, _FakeRedis(queued=["queued"]))

    assert await worker.sweep_orphan_pending(now=now) == []
    assert enqueued == []
    assert (await _row(db, "queued")).retry_count == 0


async def test_runtime_sweep_cancel_and_exhausted_not_requeued(db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime(2026, 11, 12, 10, 0, tzinfo=UTC)
    await _seed(db, "cancelled", created_at=now - timedelta(minutes=10), cancel_requested=True)
    await _seed(
        db,
        "exhausted",
        created_at=now - timedelta(minutes=10),
        retry_count=backtest_service.MAX_RETRIES,
    )
    enqueued: list[str] = []

    async def _enqueue(run_id: str) -> None:
        enqueued.append(run_id)

    monkeypatch.setattr(backtest_worker, "enqueue", _enqueue)
    worker = _worker(monkeypatch, db, _FakeRedis())

    assert await worker.sweep_orphan_pending(now=now) == []
    assert enqueued == []
    assert (await _row(db, "cancelled")).status == "CANCELLED"
    assert (await _row(db, "exhausted")).status == "FAILED"


async def test_runtime_sweep_lock_contention_skips(db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime(2026, 11, 12, 10, 0, tzinfo=UTC)
    await _seed(db, "orphan", created_at=now - timedelta(minutes=10))
    enqueued: list[str] = []

    async def _enqueue(run_id: str) -> None:
        enqueued.append(run_id)

    monkeypatch.setattr(backtest_worker, "enqueue", _enqueue)
    redis = _FakeRedis()
    redis.lock_owner = "other-worker"
    worker = _worker(monkeypatch, db, redis)

    assert await worker.sweep_orphan_pending(now=now) == []
    assert enqueued == []
    assert (await _row(db, "orphan")).retry_count == 0


async def test_runtime_sweep_failure_does_not_raise(db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    async def _boom(*_args: Any, **_kwargs: Any) -> list[str]:
        raise RuntimeError("redis down")

    monkeypatch.setattr(backtest_worker, "recover_pending_not_queued", _boom)
    worker = _worker(monkeypatch, db, _FakeRedis())

    # 巡检异常被隔离，worker 主循环不退出。
    await worker._sweep_orphans_guarded()
