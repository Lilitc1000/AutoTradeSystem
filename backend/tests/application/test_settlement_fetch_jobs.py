"""Wave S3-B：结算单拉取作业队列（W3-07/08/09/10/12 相关）。

守住的边界（docs/agents/settlement-fetch-design.md §5）：

- 唯一键 = 幂等键：并发 enqueue 单行；``SKIP LOCKED`` 并发 claim 单执行；
- lease 过期回 PENDING 不重复计 attempts；终态不被 claim/重试/再次入队复活；
- 窗口关闭扫描：``EMPTY`` 滞留转 EMPTY，其余转 EXHAUSTED；
- EMTPY 在窗口内可重试、过窗才是 EMPTY；不可重试/单次重试分类正确；
- 入队错峰：``next_attempt_at`` 在窗口开始后 60 分钟 + jitter 内散开；
- 登录补拉只处理本人账号、幂等、priority=10。

作业表只存调度元数据；本文件同时断言表内无原文/凭证列。
"""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from futures_trading.common.security import hash_password
from futures_trading.trading.application import settlement_fetch as jobs
from futures_trading.trading.infrastructure.persistence import models

CST = ZoneInfo("Asia/Shanghai")
DAY = date(2026, 11, 3)  # 周二（交易日）
WINDOW_START = datetime(2026, 11, 3, 18, 30, tzinfo=CST)
WINDOW_NOW = datetime(2026, 11, 3, 19, 0, tzinfo=CST)


@pytest.fixture
async def queue_db(db, monkeypatch: pytest.MonkeyPatch):
    """把作业服务指向测试库（与其它 application 测试同款注入）。"""
    monkeypatch.setattr(jobs, "database", db)
    return db


async def _seed_accounts(db, account_ids: list[int], *, owner_id: int | None = None) -> None:
    async with db.session() as db_session:
        for account_id in account_ids:
            db_session.add(
                models.TradeAccount(
                    id=account_id,
                    owner_id=owner_id,
                    name=f"acct-{account_id}",
                    broker_id="9999",
                    user_id=f"u-{account_id}",
                    encrypted_password="x",
                    md_front="tcp://md",
                    trade_front=f"tcp://td-{account_id}",
                )
            )
        await db_session.flush()


async def _rows(db) -> list[models.SettlementFetchJob]:
    async with db.session() as db_session:
        return list(
            (
                await db_session.execute(
                    select(models.SettlementFetchJob).order_by(
                        models.SettlementFetchJob.id
                    )
                )
            )
            .scalars()
            .all()
        )


async def _claim_one(*, owner: str = "worker-1", now: datetime = WINDOW_NOW):
    await jobs.enqueue(
        1,
        DAY,
        trigger=jobs.TRIGGER_LOGIN,
        now=WINDOW_START,
    )
    claimed = await jobs.claim(lease_owner=owner, limit=1, now=now)
    assert len(claimed) == 1
    return claimed[0]


# ---------------------------------------------------------------- 交易日 / 窗口


def test_normalize_and_format_trading_day() -> None:
    assert jobs.normalize_trading_day("2026-11-03") == DAY
    assert jobs.normalize_trading_day("20261103") == DAY
    assert jobs.format_ctp_trading_day("2026-11-03") == "20261103"
    # UTC 16:00 已是 CST 00:00，不得按 UTC 日期截成 11-02。
    assert (
        jobs.format_ctp_trading_day(datetime(2026, 11, 2, 16, 0, tzinfo=UTC))
        == "20261103"
    )
    with pytest.raises(ValueError, match="trading_day"):
        jobs.normalize_trading_day("not-a-date")


def test_plan_enqueue_staggers_30_accounts_within_window() -> None:
    plans = [
        jobs.plan_enqueue(
            account_id,
            DAY,
            trigger=jobs.TRIGGER_SCHEDULE,
            now=datetime(2026, 11, 3, 18, 0, tzinfo=CST),
        )
        for account_id in range(1, 31)
    ]
    assert all(plan is not None for plan in plans)
    starts = [plan.next_attempt_at for plan in plans if plan is not None]
    assert min(starts) >= WINDOW_START
    assert max(starts) <= datetime(2026, 11, 3, 19, 32, tzinfo=CST)
    assert all(
        plan.window_deadline == datetime(2026, 11, 3, 23, 0, tzinfo=CST)
        for plan in plans
        if plan is not None
    )
    # 稳定 hash 错峰：30 个账号不应挤在同一秒。
    assert len(set(starts)) >= 20


def test_plan_enqueue_uses_next_day_backfill_then_gives_up() -> None:
    plan = jobs.plan_enqueue(
        DAY,
        DAY,
        trigger=jobs.TRIGGER_SCHEDULE,
        now=datetime(2026, 11, 4, 8, 10, tzinfo=CST),
    )
    assert plan is not None
    assert plan.window_deadline == datetime(2026, 11, 4, 8, 50, tzinfo=CST)
    assert datetime(2026, 11, 4, 8, 0, tzinfo=CST) <= plan.next_attempt_at <= plan.window_deadline

    assert (
        jobs.plan_enqueue(
            DAY,
            DAY,
            trigger=jobs.TRIGGER_SCHEDULE,
            now=datetime(2026, 11, 4, 9, 0, tzinfo=CST),
        )
        is None
    )


def test_window_boundaries_are_half_open() -> None:
    assert jobs.in_any_window(datetime(2026, 11, 3, 18, 29, 59, tzinfo=CST)) is False
    assert jobs.in_any_window(WINDOW_START) is True
    assert jobs.in_any_window(datetime(2026, 11, 3, 22, 59, 59, tzinfo=CST)) is True
    assert jobs.in_any_window(datetime(2026, 11, 3, 23, 0, tzinfo=CST)) is False
    assert jobs.in_any_window(datetime(2026, 11, 4, 8, 0, tzinfo=CST)) is True
    assert jobs.in_any_window(datetime(2026, 11, 4, 8, 50, tzinfo=CST)) is False


# ---------------------------------------------------------------- 入队 / claim


async def test_enqueue_is_idempotent_single_row(queue_db) -> None:
    await _seed_accounts(queue_db, [1])
    await jobs.enqueue(1, DAY, trigger=jobs.TRIGGER_LOGIN, now=WINDOW_START)
    await jobs.enqueue(1, DAY, trigger=jobs.TRIGGER_LOGIN, now=WINDOW_START)
    rows = await _rows(queue_db)
    assert len(rows) == 1
    assert rows[0].status == jobs.STATUS_PENDING
    assert rows[0].priority == jobs.PRIORITY_LOGIN


async def test_concurrent_enqueue_single_row(queue_db) -> None:
    await _seed_accounts(queue_db, [1])
    await asyncio.gather(
        jobs.enqueue(1, DAY, trigger=jobs.TRIGGER_LOGIN, now=WINDOW_START),
        jobs.enqueue(1, DAY, trigger=jobs.TRIGGER_LOGIN, now=WINDOW_START),
    )
    assert len(await _rows(queue_db)) == 1


async def test_enqueue_many_30_accounts_and_claim_skip_locked(queue_db) -> None:
    account_ids = list(range(1, 31))
    await _seed_accounts(queue_db, account_ids)
    result = await jobs.enqueue_many(
        account_ids,
        DAY,
        trigger=jobs.TRIGGER_SCHEDULE,
        now=datetime(2026, 11, 3, 18, 0, tzinfo=CST),
    )
    assert result.written == 30 and result.skipped_window == 0
    rows = await _rows(queue_db)
    assert len(rows) == 30
    assert len({row.next_attempt_at for row in rows}) >= 20

    # 20:00 时 30 个账号的 next_attempt_at（最晚 19:32）都已 due。
    claim_now = datetime(2026, 11, 3, 20, 0, tzinfo=CST)
    first, second = await asyncio.gather(
        jobs.claim(lease_owner="worker-a", limit=1, now=claim_now),
        jobs.claim(lease_owner="worker-b", limit=1, now=claim_now),
    )
    # SKIP LOCKED：两个 worker 各取不同行，同一行绝不被双 claim。
    assert len(first) == 1 and len(second) == 1
    assert first[0].id != second[0].id
    rows = await _rows(queue_db)
    statuses = {row.id: row.status for row in rows}
    assert statuses[first[0].id] == jobs.STATUS_CLAIMED
    assert statuses[second[0].id] == jobs.STATUS_CLAIMED
    assert sum(1 for status in statuses.values() if status == jobs.STATUS_CLAIMED) == 2


async def test_concurrent_claim_single_job_only_one_executes(queue_db) -> None:
    await _seed_accounts(queue_db, [1])
    await jobs.enqueue(1, DAY, trigger=jobs.TRIGGER_LOGIN, now=WINDOW_START)
    first, second = await asyncio.gather(
        jobs.claim(lease_owner="worker-a", limit=1, now=WINDOW_NOW),
        jobs.claim(lease_owner="worker-b", limit=1, now=WINDOW_NOW),
    )
    assert len(first) + len(second) == 1
    rows = await _rows(queue_db)
    assert sum(1 for row in rows if row.status == jobs.STATUS_CLAIMED) == 1


async def test_claim_outside_window_returns_empty(queue_db) -> None:
    await _seed_accounts(queue_db, [1])
    await jobs.enqueue(1, DAY, trigger=jobs.TRIGGER_LOGIN, now=WINDOW_START)
    assert await jobs.claim(
        lease_owner="w", limit=1, now=datetime(2026, 11, 3, 18, 0, tzinfo=CST)
    ) == []


async def test_expired_lease_returns_pending_without_extra_attempt(queue_db) -> None:
    await _seed_accounts(queue_db, [1])
    job = await _claim_one( owner="worker-1")
    assert job.attempts == 1
    expired_now = WINDOW_NOW + timedelta(seconds=200)
    assert await jobs.release_expired_leases(now=expired_now) == 1
    rows = await _rows(queue_db)
    assert rows[0].status == jobs.STATUS_PENDING
    assert rows[0].attempts == 1
    reclaimed = await jobs.claim(lease_owner="worker-2", limit=1, now=expired_now)
    assert len(reclaimed) == 1
    assert reclaimed[0].attempts == 2


async def test_terminal_job_not_claimed_or_revived(queue_db) -> None:
    await _seed_accounts(queue_db, [1])
    job = await _claim_one()
    assert await jobs.mark_success(job.id, lease_owner="worker-1", now=WINDOW_NOW)
    assert await jobs.claim(lease_owner="other", limit=1, now=WINDOW_NOW) == []
    # 终态再次入队不复活（ON CONFLICT DO UPDATE 仅 PENDING）。
    await jobs.enqueue(1, DAY, trigger=jobs.TRIGGER_LOGIN, now=WINDOW_NOW)
    rows = await _rows(queue_db)
    assert len(rows) == 1 and rows[0].status == jobs.STATUS_SUCCESS
    assert await jobs.fail(
        job.id,
        lease_owner="other",
        error_code=jobs.ERROR_NETWORK,
        now=WINDOW_NOW,
    ) is None


# ---------------------------------------------------------------- 失败分类 / 窗口关闭


async def test_fail_empty_retries_in_window_then_becomes_empty(queue_db) -> None:
    await _seed_accounts(queue_db, [1])
    job = await _claim_one()
    status = await jobs.fail(
        job.id,
        lease_owner="worker-1",
        error_code=jobs.ERROR_EMPTY,
        now=WINDOW_NOW,
    )
    assert status == jobs.STATUS_PENDING
    rows = await _rows(queue_db)
    assert rows[0].last_error_code == jobs.ERROR_EMPTY
    # 窗口关闭扫描：EMPTY 滞留 → EMPTY（不是 EXHAUSTED）。
    result = await jobs.close_stale_windows(
        now=datetime(2026, 11, 3, 23, 0, 1, tzinfo=CST)
    )
    assert result == {"empty": 1, "exhausted": 0}
    rows = await _rows(queue_db)
    assert rows[0].status == jobs.STATUS_EMPTY
    assert rows[0].last_error_code == jobs.ERROR_EMPTY


async def test_fail_network_exhausts_on_window_close(queue_db) -> None:
    await _seed_accounts(queue_db, [1])
    job = await _claim_one()
    assert (
        await jobs.fail(
            job.id,
            lease_owner="worker-1",
            error_code=jobs.ERROR_NETWORK,
            now=WINDOW_NOW,
        )
        == jobs.STATUS_PENDING
    )
    result = await jobs.close_stale_windows(
        now=datetime(2026, 11, 3, 23, 0, 1, tzinfo=CST)
    )
    assert result == {"empty": 0, "exhausted": 1}
    rows = await _rows(queue_db)
    assert rows[0].status == jobs.STATUS_EXHAUSTED
    assert rows[0].last_error_code == jobs.ERROR_NETWORK


async def test_single_retry_decode_failed_then_exhausted(queue_db) -> None:
    await _seed_accounts(queue_db, [1])
    job = await _claim_one()
    assert (
        await jobs.fail(
            job.id,
            lease_owner="worker-1",
            error_code=jobs.ERROR_DECODE_FAILED,
            now=WINDOW_NOW,
        )
        == jobs.STATUS_PENDING
    )
    second = await jobs.claim(
        lease_owner="worker-1", limit=1, now=WINDOW_NOW + timedelta(seconds=61)
    )
    assert len(second) == 1 and second[0].attempts == 2
    assert (
        await jobs.fail(
            second[0].id,
            lease_owner="worker-1",
            error_code=jobs.ERROR_DECODE_FAILED,
            now=WINDOW_NOW + timedelta(seconds=62),
        )
        == jobs.STATUS_EXHAUSTED
    )


async def test_too_large_is_exhausted_and_cancel_codes_are_cancelled(queue_db) -> None:
    await _seed_accounts(queue_db, [1, 2])
    for account_id in (1, 2):
        await jobs.enqueue(
            account_id, DAY, trigger=jobs.TRIGGER_LOGIN, now=WINDOW_START
        )
    claimed = await jobs.claim(lease_owner="w", limit=2, now=WINDOW_NOW)
    by_account = {job.account_id: job for job in claimed}
    assert (
        await jobs.fail(
            by_account[1].id,
            lease_owner="w",
            error_code=jobs.ERROR_TOO_LARGE,
            now=WINDOW_NOW,
        )
        == jobs.STATUS_EXHAUSTED
    )
    assert (
        await jobs.fail(
            by_account[2].id,
            lease_owner="w",
            error_code=jobs.ERROR_ACCOUNT_DELETED,
            now=WINDOW_NOW,
        )
        == jobs.STATUS_CANCELLED
    )
    rows = {row.account_id: row for row in await _rows(queue_db)}
    assert rows[1].last_error_code == jobs.ERROR_TOO_LARGE
    assert rows[2].last_error_code == jobs.ERROR_ACCOUNT_DELETED


async def test_fail_code_not_overwriting_other_lease(queue_db) -> None:
    await _seed_accounts(queue_db, [1])
    job = await _claim_one( owner="worker-1")
    assert await jobs.fail(
        job.id,
        lease_owner="attacker",
        error_code=jobs.ERROR_NETWORK,
        now=WINDOW_NOW,
    ) is None


async def test_summarize_counts_without_raw_or_credentials(queue_db) -> None:
    await _seed_accounts(queue_db, [1, 2])
    await jobs.enqueue(1, DAY, trigger=jobs.TRIGGER_LOGIN, now=WINDOW_START)
    await jobs.enqueue(2, DAY, trigger=jobs.TRIGGER_LOGIN, now=WINDOW_START)
    claimed = await jobs.claim(lease_owner="w", limit=2, now=WINDOW_NOW)
    await jobs.mark_success(claimed[0].id, lease_owner="w", now=WINDOW_NOW)
    await jobs.fail(
        claimed[1].id,
        lease_owner="w",
        error_code=jobs.ERROR_NETWORK,
        now=WINDOW_NOW,
    )
    summary = await jobs.summarize(now=WINDOW_NOW)
    assert summary["status_counts"][jobs.STATUS_SUCCESS] == 1
    assert summary["status_counts"][jobs.STATUS_PENDING] == 1
    assert summary["success_rate"] == 1.0
    # 可重试失败的 next_attempt_at 已退避 60s，本轮不 due。
    assert summary["due_pending"] == 0
    later = await jobs.summarize(now=WINDOW_NOW + timedelta(seconds=61))
    assert later["due_pending"] == 1
    text = str(summary)
    for forbidden in ("raw_text", "password", "auth_code", "客户号"):
        assert forbidden not in text


def test_job_table_has_no_raw_or_credential_columns() -> None:
    columns = {column.name for column in models.SettlementFetchJob.__table__.columns}
    assert not any("raw_text" in name or "password" in name for name in columns)
    assert "raw_sha256" in columns and "raw_bytes" in columns


# ---------------------------------------------------------------- 登录补拉


async def test_login_backfill_only_owner_and_idempotent(queue_db) -> None:
    async with queue_db.session() as db_session:
        owner = models.WebUser(
            username="owner-a", password_hash=hash_password("pw123456")
        )
        other = models.WebUser(
            username="owner-b", password_hash=hash_password("pw123456")
        )
        db_session.add_all([owner, other])
        await db_session.flush()
        owner_id, other_id = int(owner.id), int(other.id)
    await _seed_accounts(queue_db, [1, 2], owner_id=owner_id)
    await _seed_accounts(queue_db, [3], owner_id=other_id)

    now = datetime(2026, 11, 3, 18, 40, tzinfo=CST)
    written = await jobs.enqueue_login_backfill(owner_id, now=now)
    assert written == 2  # 今天 1 行/账号；前一交易日的补拉窗口已关
    rows = await _rows(queue_db)
    assert {row.account_id for row in rows} == {1, 2}
    assert all(row.priority == jobs.PRIORITY_LOGIN for row in rows)
    assert all(row.trigger == jobs.TRIGGER_LOGIN for row in rows)

    # 重复登录幂等：不增加行、不复活 attempts。
    assert await jobs.enqueue_login_backfill(owner_id, now=now) == 2
    assert len(await _rows(queue_db)) == 2
