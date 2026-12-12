"""结算单拉取作业队列。

守住的边界（docs/agents/settlement-fetch-design.md §5）：

- 唯一键 = 幂等键：并发 enqueue 单行；``SKIP LOCKED`` 并发 claim 单执行；
- lease 过期回 PENDING 不重复计 attempts；终态不被 claim/重试/再次入队复活；
- 窗口关闭扫描：``EMPTY``/``NO_NEW_SETTLEMENT`` 滞留转 EMPTY，其余转 EXHAUSTED；
- STANDARD 的 ``NO_NEW_SETTLEMENT`` 过主窗口先扩展到下一交易日补拉窗口，补拉
  窗口结束才落 EMPTY（跨周末/节假日，不排周六）；
- EMPTY/NO_NEW_SETTLEMENT 在窗口内可重试、过窗才是 EMPTY；不可重试/单次重试分类正确；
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
from futures_trading.common.trading_calendar import (
    TradingCalendarError,
    next_trading_day,
)
from futures_trading.trading.application.settlement import fetch as jobs
from futures_trading.trading.application.settlement import fetch_queue as queue_module
from futures_trading.trading.application.settlement import fetch_retry as retry_module
from futures_trading.trading.application.settlement import fetch_state as state_module
from futures_trading.trading.application.settlement import fetch_window as window_module
from futures_trading.trading.infrastructure.ctp.ctp_session_profile import (
    CtpSessionProfile,
)
from futures_trading.trading.infrastructure.persistence import models

CST = ZoneInfo("Asia/Shanghai")
DAY = date(2026, 11, 3)  # 周二（交易日）
WINDOW_START = datetime(2026, 11, 3, 18, 30, tzinfo=CST)
# STANDARD 主窗口 20:55–23:00；22:50 可 claim 所有错峰 job 且仍在窗口内。
WINDOW_NOW = datetime(2026, 11, 3, 22, 50, tzinfo=CST)


@pytest.fixture
async def queue_db(db, monkeypatch: pytest.MonkeyPatch):
    """把作业服务指向测试库（与其它 application 测试同款注入）。"""
    monkeypatch.setattr(queue_module, "database", db)
    monkeypatch.setattr(retry_module, "database", db)
    monkeypatch.setattr(state_module, "database", db)
    return db


async def _seed_accounts(
    db,
    account_ids: list[int],
    *,
    owner_id: int | None = None,
    profiles: dict[int, str] | None = None,
    is_active: bool = True,
) -> None:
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
                    is_active=is_active,
                    ctp_session_profile=(profiles or {}).get(account_id, "STANDARD"),
                )
            )
        await db_session.flush()


async def _rows(db) -> list[models.SettlementFetchJob]:
    async with db.session() as db_session:
        return list(
            (await db_session.execute(select(models.SettlementFetchJob).order_by(models.SettlementFetchJob.id)))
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


async def _make_pending(
    db,
    job_id: int,
    *,
    attempts: int,
    last_error_code: str | None,
    window_deadline: datetime,
) -> None:
    """把已 claim 的作业改成可再次 claim 的 PENDING（指定次数/错误码/截止）。"""
    async with db.session() as db_session:
        row = await db_session.get(models.SettlementFetchJob, job_id)
        assert row is not None
        row.status = jobs.STATUS_PENDING
        row.attempts = attempts
        row.last_error_code = last_error_code
        row.last_error_msg = None
        row.next_attempt_at = WINDOW_NOW - timedelta(seconds=1)
        row.window_deadline = window_deadline
        row.lease_owner = None
        row.lease_expires_at = None


# ---------------------------------------------------------------- 交易日 / 窗口


def test_normalize_and_format_trading_day() -> None:
    assert jobs.normalize_trading_day("2026-11-03") == DAY
    assert jobs.normalize_trading_day("20261103") == DAY
    assert jobs.format_ctp_trading_day("2026-11-03") == "20261103"
    # UTC 16:00 已是 CST 00:00，不得按 UTC 日期截成 11-02。
    assert jobs.format_ctp_trading_day(datetime(2026, 11, 2, 16, 0, tzinfo=UTC)) == "20261103"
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
    # STANDARD 账号级主窗口 20:55–23:00，错峰在前 60 分钟 + jitter。
    assert min(starts) >= datetime(2026, 11, 3, 20, 55, tzinfo=CST)
    assert max(starts) <= datetime(2026, 11, 3, 21, 57, tzinfo=CST)
    assert all(plan.window_deadline == datetime(2026, 11, 3, 23, 0, tzinfo=CST) for plan in plans if plan is not None)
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
    # STANDARD 次日补拉 08:55–09:20。
    assert plan.window_deadline == datetime(2026, 11, 4, 9, 20, tzinfo=CST)
    assert datetime(2026, 11, 4, 8, 55, tzinfo=CST) <= plan.next_attempt_at <= plan.window_deadline

    # 09:00 仍在补拉窗口内，不得被 08:50 的旧截止误杀。
    in_window = jobs.plan_enqueue(
        DAY,
        DAY,
        trigger=jobs.TRIGGER_SCHEDULE,
        now=datetime(2026, 11, 4, 9, 0, tzinfo=CST),
    )
    assert in_window is not None

    assert (
        jobs.plan_enqueue(
            DAY,
            DAY,
            trigger=jobs.TRIGGER_SCHEDULE,
            now=datetime(2026, 11, 4, 9, 21, tzinfo=CST),
        )
        is None
    )


def test_plan_enqueue_standard_backfill_uses_next_trading_day() -> None:
    """STANDARD 补拉按交易日历推进：周五目标日 → 下周一，不排周六。"""
    friday = date(2026, 11, 6)
    # 周五主窗已过（23:05）→ 下周一 08:55–09:20。
    late = jobs.plan_enqueue(
        1,
        friday,
        trigger=jobs.TRIGGER_SCHEDULE,
        now=datetime(2026, 11, 6, 23, 5, tzinfo=CST),
    )
    assert late is not None
    assert late.window_deadline == datetime(2026, 11, 9, 9, 20, tzinfo=CST)
    assert late.next_attempt_at >= datetime(2026, 11, 9, 8, 55, tzinfo=CST)

    # 周六入队同样落到下周一，而不是周日/周六。
    weekend = jobs.plan_enqueue(
        1,
        friday,
        trigger=jobs.TRIGGER_SCHEDULE,
        now=datetime(2026, 11, 7, 10, 0, tzinfo=CST),
    )
    assert weekend is not None
    assert weekend.window_deadline == datetime(2026, 11, 9, 9, 20, tzinfo=CST)

    # 周一补拉窗口内仍指向同一个截止；过了 09:20 才无窗口。
    monday = jobs.plan_enqueue(
        1,
        friday,
        trigger=jobs.TRIGGER_SCHEDULE,
        now=datetime(2026, 11, 9, 8, 10, tzinfo=CST),
    )
    assert monday is not None
    assert monday.window_deadline == datetime(2026, 11, 9, 9, 20, tzinfo=CST)
    assert (
        jobs.plan_enqueue(
            1,
            friday,
            trigger=jobs.TRIGGER_SCHEDULE,
            now=datetime(2026, 11, 9, 9, 21, tzinfo=CST),
        )
        is None
    )


def test_plan_enqueue_day_only_skips_primary_and_uses_next_day_window() -> None:
    """DAY_ONLY 18:30 直接排次日 09:00–09:30，不生成 deadline 23:00 的死 job。"""
    plan = jobs.plan_enqueue(
        1,
        DAY,
        trigger=jobs.TRIGGER_SCHEDULE,
        now=WINDOW_START,
        profile=CtpSessionProfile.DAY_ONLY,
    )
    assert plan is not None
    assert plan.window_deadline == datetime(2026, 11, 4, 9, 30, tzinfo=CST)
    assert datetime(2026, 11, 4, 9, 0, tzinfo=CST) <= plan.next_attempt_at <= plan.window_deadline

    # 周五交易日 → 周末无日盘，补拉顺延到下周一 09:00–09:30。
    friday = date(2026, 11, 6)
    weekend_plan = jobs.plan_enqueue(
        1,
        friday,
        trigger=jobs.TRIGGER_SCHEDULE,
        now=datetime(2026, 11, 6, 18, 30, tzinfo=CST),
        profile=CtpSessionProfile.DAY_ONLY,
    )
    assert weekend_plan is not None
    assert weekend_plan.window_deadline == datetime(2026, 11, 9, 9, 30, tzinfo=CST)


def test_plan_enqueue_day_only_backfill_crosses_holiday() -> None:
    """DAY_ONLY 补拉按交易日历跨国庆：节前最后交易日 → 节后 10-08。"""
    holiday_eve = date(2026, 9, 30)
    plan = jobs.plan_enqueue(
        1,
        holiday_eve,
        trigger=jobs.TRIGGER_SCHEDULE,
        now=datetime(2026, 9, 30, 18, 30, tzinfo=CST),
        profile=CtpSessionProfile.DAY_ONLY,
    )
    assert plan is not None
    assert plan.window_deadline == datetime(2026, 10, 8, 9, 30, tzinfo=CST)
    assert datetime(2026, 10, 8, 9, 0, tzinfo=CST) <= plan.next_attempt_at


async def test_retry_day_only_window_crosses_holiday(queue_db) -> None:
    """人工 retry 的 DAY_ONLY 窗口同样按交易日历跨节假日，不按 weekday 猜。"""
    eve = date(2026, 9, 29)
    await _seed_accounts(queue_db, [1], profiles={1: "DAY_ONLY"})
    await jobs.enqueue(
        1,
        eve,
        trigger=jobs.TRIGGER_SCHEDULE,
        now=datetime(2026, 9, 29, 18, 30, tzinfo=CST),
    )
    async with queue_db.session() as db_session:
        row = (await db_session.execute(select(models.SettlementFetchJob))).scalars().one()
        row.status = jobs.STATUS_EXHAUSTED
        job_id = int(row.id)

    # 9-30 18:30：9-30 的 DAY_ONLY 窗口已过，plan 无窗口，必须走日历找
    # 国庆后首个交易日 10-08 09:00–09:30。
    result = await jobs.retry_exhausted(job_id, now=datetime(2026, 9, 30, 18, 30, tzinfo=CST))
    assert result.ok is True
    row = (await _rows(queue_db))[0]
    assert row.next_attempt_at == datetime(2026, 10, 8, 9, 0, tzinfo=CST)
    assert row.window_deadline == datetime(2026, 10, 8, 9, 30, tzinfo=CST)


async def test_retry_day_only_calendar_unavailable_fail_closed(
    queue_db,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """日历不可用不得退化成周末判断：retry 直接抛错（fail-closed）。"""
    eve = date(2026, 9, 29)
    await _seed_accounts(queue_db, [1], profiles={1: "DAY_ONLY"})
    await jobs.enqueue(
        1,
        eve,
        trigger=jobs.TRIGGER_SCHEDULE,
        now=datetime(2026, 9, 29, 18, 30, tzinfo=CST),
    )
    async with queue_db.session() as db_session:
        row = (await db_session.execute(select(models.SettlementFetchJob))).scalars().one()
        row.status = jobs.STATUS_EXHAUSTED
        job_id = int(row.id)

    def _calendar_down(*_args: object, **_kwargs: object) -> bool:
        raise TradingCalendarError("calendar down")

    monkeypatch.setattr(window_module, "is_trading_day", _calendar_down)
    with pytest.raises(TradingCalendarError):
        await jobs.retry_exhausted(job_id, now=datetime(2026, 9, 30, 18, 30, tzinfo=CST))
    # 失败不改写作业状态（调用方按失败退出）。
    row = (await _rows(queue_db))[0]
    assert row.status == jobs.STATUS_EXHAUSTED


def test_plan_enqueue_skips_simnow_7x24_profile() -> None:
    """SIMNOW_7X24 不支持结算拉取：任何时刻都不建 job。"""
    assert (
        jobs.plan_enqueue(
            1,
            DAY,
            trigger=jobs.TRIGGER_SCHEDULE,
            now=WINDOW_START,
            profile=CtpSessionProfile.SIMNOW_7X24,
        )
        is None
    )


def test_window_boundaries_are_half_open() -> None:
    assert jobs.in_any_window(datetime(2026, 11, 3, 18, 29, 59, tzinfo=CST)) is False
    assert jobs.in_any_window(WINDOW_START) is True
    assert jobs.in_any_window(datetime(2026, 11, 3, 22, 59, 59, tzinfo=CST)) is True
    assert jobs.in_any_window(datetime(2026, 11, 3, 23, 0, tzinfo=CST)) is False
    # 全局补拉信封 08:00–09:30：覆盖 DAY_ONLY 09:00–09:30。
    assert jobs.in_any_window(datetime(2026, 11, 4, 8, 0, tzinfo=CST)) is True
    assert jobs.in_any_window(datetime(2026, 11, 4, 8, 50, tzinfo=CST)) is True
    assert jobs.in_any_window(datetime(2026, 11, 4, 9, 29, 59, tzinfo=CST)) is True
    assert jobs.in_any_window(datetime(2026, 11, 4, 9, 30, tzinfo=CST)) is False


# ---------------------------------------------------------------- 入队 / claim


async def test_enqueue_many_skips_simnow_and_uses_profile_mapping(queue_db) -> None:
    await _seed_accounts(
        queue_db,
        [1, 2],
        profiles={2: "SIMNOW_7X24"},
    )
    result = await jobs.enqueue_many(
        [1, 2],
        DAY,
        trigger=jobs.TRIGGER_SCHEDULE,
        now=WINDOW_START,
    )
    assert result.candidates == 2
    assert result.written == 1
    assert result.skipped_unsupported == 1
    assert result.skipped_window == 0
    rows = await _rows(queue_db)
    assert [row.account_id for row in rows] == [1]

    # 传入 profiles 映射时复用，不再回查 DB：DB 里是 STANDARD 也按映射跳过。
    mapped = await jobs.enqueue_many(
        [1],
        DAY,
        trigger=jobs.TRIGGER_SCHEDULE,
        now=WINDOW_START,
        profiles={1: "SIMNOW_7X24"},
    )
    assert mapped.written == 0
    assert mapped.skipped_unsupported == 1


async def test_enqueue_many_skips_unknown_account_without_job(queue_db) -> None:
    """DB 不存在的 account_id 不得建 job（否则 FK violation）。"""
    await _seed_accounts(queue_db, [1])
    result = await jobs.enqueue_many(
        [1, 999],
        DAY,
        trigger=jobs.TRIGGER_SCHEDULE,
        now=WINDOW_START,
    )
    assert result.candidates == 2
    assert result.written == 1
    assert result.skipped_window == 1
    rows = await _rows(queue_db)
    assert [row.account_id for row in rows] == [1]


async def test_enqueue_many_calendar_unavailable_skips_fail_closed(
    queue_db,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """入队时日历不可用：逐账号跳过、不建 job、不向调用方冒泡。"""
    await _seed_accounts(queue_db, [1])

    def _calendar_down(*_args: object, **_kwargs: object) -> date:
        raise TradingCalendarError("calendar down")

    monkeypatch.setattr(window_module, "next_trading_day", _calendar_down)
    result = await jobs.enqueue_many(
        [1],
        DAY,
        trigger=jobs.TRIGGER_SCHEDULE,
        now=WINDOW_START,
    )
    assert result.candidates == 1
    assert result.written == 0
    assert result.skipped_window == 1
    assert await _rows(queue_db) == []


async def test_enqueue_many_includes_inactive_account(queue_db) -> None:
    """inactive 账号同样建 job：服务端在其精确窗口内由 D 通道直连拉取。"""
    await _seed_accounts(queue_db, [1])
    await _seed_accounts(queue_db, [2], is_active=False)
    result = await jobs.enqueue_many(
        [1, 2],
        DAY,
        trigger=jobs.TRIGGER_SCHEDULE,
        now=WINDOW_START,
    )
    assert result.candidates == 2
    assert result.written == 2
    assert result.skipped_window == 0
    assert not hasattr(result, "skipped_inactive")
    rows = await _rows(queue_db)
    assert [row.account_id for row in rows] == [1, 2]


async def test_enqueue_many_inactive_simnow_still_skipped(queue_db) -> None:
    """inactive 不跳过，但 SIMNOW_7X24 无论 active 与否都不建 job。"""
    await _seed_accounts(queue_db, [1], is_active=False, profiles={1: "SIMNOW_7X24"})
    result = await jobs.enqueue_many(
        [1],
        DAY,
        trigger=jobs.TRIGGER_SCHEDULE,
        now=WINDOW_START,
    )
    assert result.written == 0
    assert result.skipped_unsupported == 1
    assert await _rows(queue_db) == []


async def test_enqueue_many_profiles_mapping_missing_account_is_skipped(
    queue_db,
) -> None:
    """传入 profiles 映射缺少该 id 时同样跳过，不回落默认 STANDARD。"""
    await _seed_accounts(queue_db, [1])
    result = await jobs.enqueue_many(
        [1],
        DAY,
        trigger=jobs.TRIGGER_SCHEDULE,
        now=WINDOW_START,
        profiles={},
    )
    assert result.written == 0
    assert result.skipped_window == 1
    assert await _rows(queue_db) == []


async def test_enqueue_many_day_only_gets_next_day_window(queue_db) -> None:
    await _seed_accounts(queue_db, [1], profiles={1: "DAY_ONLY"})
    result = await jobs.enqueue_many(
        [1],
        DAY,
        trigger=jobs.TRIGGER_SCHEDULE,
        now=WINDOW_START,
    )
    assert result.written == 1
    rows = await _rows(queue_db)
    assert rows[0].window_deadline == datetime(2026, 11, 4, 9, 30, tzinfo=CST)
    assert rows[0].next_attempt_at >= datetime(2026, 11, 4, 9, 0, tzinfo=CST)


async def test_claim_day_only_at_0900_and_not_after_0930(queue_db) -> None:
    """全局补拉信封 08:00–09:30：09:00 可 claim DAY_ONLY，09:30 起不再 claim。"""
    await _seed_accounts(queue_db, [1, 2], profiles={1: "DAY_ONLY", 2: "DAY_ONLY"})
    await jobs.enqueue_many(
        [1, 2],
        DAY,
        trigger=jobs.TRIGGER_LOGIN,
        now=WINDOW_START,
        profiles={1: "DAY_ONLY", 2: "DAY_ONLY"},
    )
    claimed = await jobs.claim(
        lease_owner="w",
        limit=1,
        now=datetime(2026, 11, 4, 9, 0, tzinfo=CST),
    )
    assert len(claimed) == 1
    assert claimed[0].window_deadline == datetime(2026, 11, 4, 9, 30, tzinfo=CST)
    assert (
        await jobs.claim(
            lease_owner="w2",
            limit=1,
            now=datetime(2026, 11, 4, 9, 30, tzinfo=CST),
        )
        == []
    )


# ---------------------------------------------------------------- profile 切换窗口


async def _set_account_profile(db, account_id: int, profile: str) -> None:
    async with db.session() as db_session:
        account = await db_session.get(models.TradeAccount, account_id)
        assert account is not None
        account.ctp_session_profile = profile


async def _set_pending_attempts(db, job_id: int, attempts: int) -> None:
    async with db.session() as db_session:
        row = await db_session.get(models.SettlementFetchJob, job_id)
        assert row is not None
        row.attempts = attempts
        row.last_error_code = jobs.ERROR_NETWORK
        row.last_error_msg = "previous-window"


async def test_profile_switch_standard_to_day_only_rewrites_pending_window(
    queue_db,
) -> None:
    """STANDARD PENDING → 账号改 DAY_ONLY：旧窗口必须重写为次日 09:00–09:30。"""
    await _seed_accounts(queue_db, [1])
    await jobs.enqueue(1, DAY, trigger=jobs.TRIGGER_SCHEDULE, now=WINDOW_START)
    first = (await _rows(queue_db))[0]
    assert first.ctp_session_profile == "STANDARD"
    assert first.window_deadline == datetime(2026, 11, 3, 23, 0, tzinfo=CST)
    await _set_pending_attempts(queue_db, first.id, 3)

    await _set_account_profile(queue_db, 1, "DAY_ONLY")
    written = await jobs.enqueue(1, DAY, trigger=jobs.TRIGGER_SCHEDULE, now=WINDOW_START)
    assert written is True
    row = (await _rows(queue_db))[0]
    assert row.ctp_session_profile == "DAY_ONLY"
    assert row.window_deadline == datetime(2026, 11, 4, 9, 30, tzinfo=CST)
    assert datetime(2026, 11, 4, 9, 0, tzinfo=CST) <= row.next_attempt_at
    assert row.next_attempt_at <= row.window_deadline
    # 窗口切换视为新窗口：重置尝试次数并清空旧窗口错误。
    assert row.attempts == 0
    assert row.last_error_code is None
    assert row.last_error_msg is None


async def test_profile_switch_day_only_to_standard_rewrites_pending_window(
    queue_db,
) -> None:
    """DAY_ONLY PENDING → 账号改 STANDARD：窗口重写回当日主窗 20:55–23:00。"""
    await _seed_accounts(queue_db, [1], profiles={1: "DAY_ONLY"})
    await jobs.enqueue(1, DAY, trigger=jobs.TRIGGER_SCHEDULE, now=WINDOW_START)
    first = (await _rows(queue_db))[0]
    assert first.ctp_session_profile == "DAY_ONLY"
    assert first.window_deadline == datetime(2026, 11, 4, 9, 30, tzinfo=CST)
    await _set_pending_attempts(queue_db, first.id, 2)

    await _set_account_profile(queue_db, 1, "STANDARD")
    assert await jobs.enqueue(1, DAY, trigger=jobs.TRIGGER_SCHEDULE, now=WINDOW_START) is True
    row = (await _rows(queue_db))[0]
    assert row.ctp_session_profile == "STANDARD"
    assert row.window_deadline == datetime(2026, 11, 3, 23, 0, tzinfo=CST)
    assert datetime(2026, 11, 3, 20, 55, tzinfo=CST) <= row.next_attempt_at
    assert row.next_attempt_at <= row.window_deadline
    assert row.attempts == 0
    assert row.last_error_code is None


async def test_same_profile_enqueue_keeps_earliest_next_and_deadline(queue_db) -> None:
    """同 profile 重复入队：只提前 next_attempt_at，不延长 window_deadline。"""
    await _seed_accounts(queue_db, [1])
    await jobs.enqueue(1, DAY, trigger=jobs.TRIGGER_SCHEDULE, now=WINDOW_START)
    first = (await _rows(queue_db))[0]
    assert first.window_deadline == datetime(2026, 11, 3, 23, 0, tzinfo=CST)

    await jobs.enqueue(
        1,
        DAY,
        trigger=jobs.TRIGGER_SCHEDULE,
        now=datetime(2026, 11, 3, 21, 30, tzinfo=CST),
    )
    second = (await _rows(queue_db))[0]
    assert second.next_attempt_at == first.next_attempt_at
    assert second.window_deadline == first.window_deadline

    # 次日补拉窗口的计划（deadline 09:20）也不得延长既有主窗口 deadline。
    await jobs.enqueue(
        1,
        DAY,
        trigger=jobs.TRIGGER_SCHEDULE,
        now=datetime(2026, 11, 4, 8, 10, tzinfo=CST),
    )
    third = (await _rows(queue_db))[0]
    assert third.next_attempt_at == first.next_attempt_at
    assert third.window_deadline == datetime(2026, 11, 3, 23, 0, tzinfo=CST)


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
    assert result.skipped_unsupported == 0
    rows = await _rows(queue_db)
    assert len(rows) == 30
    assert len({row.next_attempt_at for row in rows}) >= 20

    # 22:50 时 30 个账号的 next_attempt_at（最晚 21:57）都已 due，仍在 23:00 前。
    claim_now = WINDOW_NOW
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
    assert await jobs.claim(lease_owner="w", limit=1, now=datetime(2026, 11, 3, 18, 0, tzinfo=CST)) == []


async def test_expired_lease_returns_pending_without_extra_attempt(queue_db) -> None:
    await _seed_accounts(queue_db, [1])
    job = await _claim_one(owner="worker-1")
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
    assert (
        await jobs.fail(
            job.id,
            lease_owner="other",
            error_code=jobs.ERROR_NETWORK,
            now=WINDOW_NOW,
        )
        is None
    )


async def test_claim_empty_like_past_max_attempts_before_deadline(queue_db) -> None:
    """空类作业 attempts 超上限仍可 claim，直到窗口截止（不漏窗口后半段）。"""
    await _seed_accounts(queue_db, [1])
    job = await _claim_one()
    over_max = int(job.max_attempts) + 2
    await _make_pending(
        queue_db,
        job.id,
        attempts=over_max,
        last_error_code=jobs.ERROR_NO_NEW_SETTLEMENT,
        window_deadline=datetime(2026, 11, 3, 23, 0, tzinfo=CST),
    )
    claimed = await jobs.claim(lease_owner="worker-2", limit=1, now=WINDOW_NOW)
    assert len(claimed) == 1
    assert claimed[0].id == job.id
    assert claimed[0].attempts == over_max + 1


async def test_claim_empty_like_after_deadline_not_claimed(queue_db) -> None:
    """过窗后空类作业不可再 claim（交给窗口关闭扫描收敛 EMPTY）。"""
    await _seed_accounts(queue_db, [1])
    job = await _claim_one()
    await _make_pending(
        queue_db,
        job.id,
        attempts=int(job.max_attempts) + 2,
        last_error_code=jobs.ERROR_NO_NEW_SETTLEMENT,
        window_deadline=WINDOW_NOW - timedelta(seconds=1),
    )
    assert await jobs.claim(lease_owner="worker-2", limit=1, now=WINDOW_NOW) == []


async def test_claim_network_past_max_attempts_still_blocked(queue_db) -> None:
    """普通错误仍受 max_attempts 限制，超上限即便在窗口内也不 claim。"""
    await _seed_accounts(queue_db, [1])
    job = await _claim_one()
    await _make_pending(
        queue_db,
        job.id,
        attempts=int(job.max_attempts) + 2,
        last_error_code=jobs.ERROR_NETWORK,
        window_deadline=datetime(2026, 11, 3, 23, 0, tzinfo=CST),
    )
    assert await jobs.claim(lease_owner="worker-2", limit=1, now=WINDOW_NOW) == []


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
    result = await jobs.close_stale_windows(now=datetime(2026, 11, 3, 23, 0, 1, tzinfo=CST))
    assert result == {"empty": 1, "exhausted": 0}
    rows = await _rows(queue_db)
    assert rows[0].status == jobs.STATUS_EMPTY
    assert rows[0].last_error_code == jobs.ERROR_EMPTY


async def test_fail_no_new_settlement_retries_past_max_until_window_close(
    queue_db,
) -> None:
    """NO_NEW_SETTLEMENT 属空类：attempts 超 max 仍 PENDING，主窗过窗先扩展补拉。"""
    await _seed_accounts(queue_db, [1])
    job = await _claim_one()
    async with queue_db.session() as db_session:
        row = await db_session.get(models.SettlementFetchJob, job.id)
        assert row is not None
        # 即使 attempts 已超上限，也不能提前落 EMPTY/EXHAUSTED。
        row.attempts = int(row.max_attempts) + 3
    status = await jobs.fail(
        job.id,
        lease_owner="worker-1",
        error_code=jobs.ERROR_NO_NEW_SETTLEMENT,
        error_msg="柜台返回上一交易日结算单",
        now=WINDOW_NOW,
    )
    assert status == jobs.STATUS_PENDING
    rows = await _rows(queue_db)
    assert rows[0].last_error_code == jobs.ERROR_NO_NEW_SETTLEMENT
    assert rows[0].last_error_msg == "柜台返回上一交易日结算单"

    # 主窗口（11-03 23:00）过窗：STANDARD NO_NEW 不直接 EMPTY，扩展到
    # 下一交易日 11-04 08:55–09:20，保留错误码/attempts。
    result = await jobs.close_stale_windows(now=datetime(2026, 11, 3, 23, 0, 1, tzinfo=CST))
    assert result == {"empty": 0, "exhausted": 0}
    rows = await _rows(queue_db)
    assert rows[0].status == jobs.STATUS_PENDING
    # 补拉窗口内按账号错峰：不早于 08:55、不晚于 deadline。
    assert datetime(2026, 11, 4, 8, 55, tzinfo=CST) <= rows[0].next_attempt_at
    assert rows[0].next_attempt_at < datetime(2026, 11, 4, 9, 20, tzinfo=CST)
    assert rows[0].window_deadline == datetime(2026, 11, 4, 9, 20, tzinfo=CST)
    assert rows[0].last_error_code == jobs.ERROR_NO_NEW_SETTLEMENT
    assert rows[0].last_error_msg == "柜台返回上一交易日结算单"
    assert rows[0].attempts == int(rows[0].max_attempts) + 3

    # 下一交易日补拉窗口也结束仍无新单 → EMPTY（保留 NO_NEW_SETTLEMENT）。
    result = await jobs.close_stale_windows(now=datetime(2026, 11, 4, 9, 20, 1, tzinfo=CST))
    assert result == {"empty": 1, "exhausted": 0}
    rows = await _rows(queue_db)
    assert rows[0].status == jobs.STATUS_EMPTY
    # 保留 NO_NEW_SETTLEMENT，便于区分“无新单”与真正的空内容。
    assert rows[0].last_error_code == jobs.ERROR_NO_NEW_SETTLEMENT


async def test_fail_no_new_after_deadline_stays_pending_for_scan(queue_db) -> None:
    """22:59 claim、23:00 后 fail：NO_NEW 不直接 EMPTY，由扫描扩展到补拉。"""
    await _seed_accounts(queue_db, [1])
    job = await _claim_one()
    status = await jobs.fail(
        job.id,
        lease_owner="worker-1",
        error_code=jobs.ERROR_NO_NEW_SETTLEMENT,
        now=datetime(2026, 11, 3, 23, 0, 1, tzinfo=CST),
    )
    assert status == jobs.STATUS_PENDING
    row = (await _rows(queue_db))[0]
    assert row.status == jobs.STATUS_PENDING
    # 尚未扩展：deadline 仍是主窗截止，claim 因过窗不会抢占。
    assert row.window_deadline == datetime(2026, 11, 3, 23, 0, tzinfo=CST)
    assert row.last_error_code == jobs.ERROR_NO_NEW_SETTLEMENT

    result = await jobs.close_stale_windows(now=datetime(2026, 11, 3, 23, 0, 2, tzinfo=CST))
    assert result == {"empty": 0, "exhausted": 0}
    row = (await _rows(queue_db))[0]
    assert row.status == jobs.STATUS_PENDING
    assert row.window_deadline == datetime(2026, 11, 4, 9, 20, tzinfo=CST)
    assert datetime(2026, 11, 4, 8, 55, tzinfo=CST) <= row.next_attempt_at
    assert row.next_attempt_at < datetime(2026, 11, 4, 9, 20, tzinfo=CST)


async def test_fail_day_only_no_new_after_deadline_then_scan_empty(queue_db) -> None:
    """DAY_ONLY 过窗 fail(NO_NEW) 先 PENDING，随后由扫描落 EMPTY（不跨日扩展）。"""
    await _seed_accounts(queue_db, [1], profiles={1: "DAY_ONLY"})
    await jobs.enqueue(1, DAY, trigger=jobs.TRIGGER_SCHEDULE, now=WINDOW_START)
    claimed = await jobs.claim(lease_owner="w", limit=1, now=datetime(2026, 11, 4, 9, 29, tzinfo=CST))
    assert len(claimed) == 1
    status = await jobs.fail(
        claimed[0].id,
        lease_owner="w",
        error_code=jobs.ERROR_NO_NEW_SETTLEMENT,
        now=datetime(2026, 11, 4, 9, 30, 1, tzinfo=CST),
    )
    assert status == jobs.STATUS_PENDING

    result = await jobs.close_stale_windows(now=datetime(2026, 11, 4, 9, 30, 2, tzinfo=CST))
    assert result == {"empty": 1, "exhausted": 0}
    row = (await _rows(queue_db))[0]
    assert row.status == jobs.STATUS_EMPTY
    assert row.last_error_code == jobs.ERROR_NO_NEW_SETTLEMENT


async def test_close_standard_no_new_extends_to_next_trading_day_not_weekend(
    queue_db,
) -> None:
    """周五目标日 23:00 NO_NEW → 下周一 08:55–09:20；补拉结束才 EMPTY。"""
    friday = date(2026, 11, 6)
    await _seed_accounts(queue_db, [1])
    await jobs.enqueue(
        1,
        friday,
        trigger=jobs.TRIGGER_SCHEDULE,
        now=datetime(2026, 11, 6, 18, 30, tzinfo=CST),
    )
    job = (await _rows(queue_db))[0]
    await _make_pending(
        queue_db,
        job.id,
        attempts=2,
        last_error_code=jobs.ERROR_NO_NEW_SETTLEMENT,
        window_deadline=datetime(2026, 11, 6, 23, 0, tzinfo=CST),
    )

    result = await jobs.close_stale_windows(now=datetime(2026, 11, 6, 23, 0, 1, tzinfo=CST))
    assert result == {"empty": 0, "exhausted": 0}
    row = (await _rows(queue_db))[0]
    assert row.status == jobs.STATUS_PENDING
    assert datetime(2026, 11, 9, 8, 55, tzinfo=CST) <= row.next_attempt_at
    assert row.next_attempt_at < datetime(2026, 11, 9, 9, 20, tzinfo=CST)
    assert row.window_deadline == datetime(2026, 11, 9, 9, 20, tzinfo=CST)
    # 跨周末：不得排到周六 11-07。
    assert row.window_deadline.date() == date(2026, 11, 9)
    assert row.last_error_code == jobs.ERROR_NO_NEW_SETTLEMENT
    assert row.attempts == 2

    # 下周一补拉窗口结束仍 NO_NEW → EMPTY。
    result = await jobs.close_stale_windows(now=datetime(2026, 11, 9, 9, 20, 1, tzinfo=CST))
    assert result == {"empty": 1, "exhausted": 0}
    row = (await _rows(queue_db))[0]
    assert row.status == jobs.STATUS_EMPTY
    assert row.last_error_code == jobs.ERROR_NO_NEW_SETTLEMENT


async def test_close_plain_empty_not_extended_on_primary_window(queue_db) -> None:
    """普通 EMPTY 在 23:00 主窗过窗直接落 EMPTY，不享受 NO_NEW 的补拉扩展。"""
    friday = date(2026, 11, 6)
    await _seed_accounts(queue_db, [1])
    await jobs.enqueue(
        1,
        friday,
        trigger=jobs.TRIGGER_SCHEDULE,
        now=datetime(2026, 11, 6, 18, 30, tzinfo=CST),
    )
    job = (await _rows(queue_db))[0]
    await _make_pending(
        queue_db,
        job.id,
        attempts=1,
        last_error_code=jobs.ERROR_EMPTY,
        window_deadline=datetime(2026, 11, 6, 23, 0, tzinfo=CST),
    )

    result = await jobs.close_stale_windows(now=datetime(2026, 11, 6, 23, 0, 1, tzinfo=CST))
    assert result == {"empty": 1, "exhausted": 0}
    row = (await _rows(queue_db))[0]
    assert row.status == jobs.STATUS_EMPTY
    assert row.last_error_code == jobs.ERROR_EMPTY


async def test_close_day_only_no_new_ends_without_extension(queue_db) -> None:
    """DAY_ONLY 的 NO_NEW 仍按自身 09:30 窗口结束转 EMPTY，不跨日扩展。"""
    await _seed_accounts(queue_db, [1], profiles={1: "DAY_ONLY"})
    await jobs.enqueue(1, DAY, trigger=jobs.TRIGGER_SCHEDULE, now=WINDOW_START)
    job = (await _rows(queue_db))[0]
    await _make_pending(
        queue_db,
        job.id,
        attempts=1,
        last_error_code=jobs.ERROR_NO_NEW_SETTLEMENT,
        window_deadline=datetime(2026, 11, 4, 9, 30, tzinfo=CST),
    )

    result = await jobs.close_stale_windows(now=datetime(2026, 11, 4, 9, 30, 1, tzinfo=CST))
    assert result == {"empty": 1, "exhausted": 0}
    row = (await _rows(queue_db))[0]
    assert row.status == jobs.STATUS_EMPTY
    assert row.last_error_code == jobs.ERROR_NO_NEW_SETTLEMENT


async def test_close_standard_no_new_calendar_unavailable_preserves_pending(
    queue_db,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """日历不可用 fail-closed：本轮不扩展也不伪失败，保留 PENDING 等下一轮。"""
    friday = date(2026, 11, 6)
    await _seed_accounts(queue_db, [1])
    await jobs.enqueue(
        1,
        friday,
        trigger=jobs.TRIGGER_SCHEDULE,
        now=datetime(2026, 11, 6, 18, 30, tzinfo=CST),
    )
    job = (await _rows(queue_db))[0]
    await _make_pending(
        queue_db,
        job.id,
        attempts=1,
        last_error_code=jobs.ERROR_NO_NEW_SETTLEMENT,
        window_deadline=datetime(2026, 11, 6, 23, 0, tzinfo=CST),
    )

    def _calendar_down(*_args: object, **_kwargs: object) -> date:
        raise TradingCalendarError("calendar down")

    monkeypatch.setattr(state_module, "next_trading_day", _calendar_down)
    result = await jobs.close_stale_windows(now=datetime(2026, 11, 6, 23, 0, 1, tzinfo=CST))
    assert result == {"empty": 0, "exhausted": 0}
    row = (await _rows(queue_db))[0]
    assert row.status == jobs.STATUS_PENDING
    assert row.window_deadline == datetime(2026, 11, 6, 23, 0, tzinfo=CST)

    # 日历恢复后下一轮扫描继续扩展，不丢作业。
    monkeypatch.setattr(state_module, "next_trading_day", next_trading_day)
    await jobs.close_stale_windows(now=datetime(2026, 11, 6, 23, 0, 2, tzinfo=CST))
    row = (await _rows(queue_db))[0]
    assert row.status == jobs.STATUS_PENDING
    assert row.window_deadline == datetime(2026, 11, 9, 9, 20, tzinfo=CST)


async def test_fail_empty_history_to_network_resets_attempts_and_retries(
    queue_db,
) -> None:
    """空类 → 普通错误：不受历史高 attempts 影响，重置为 1 并可再 claim。"""
    await _seed_accounts(queue_db, [1])
    job = await _claim_one()
    await _make_pending(
        queue_db,
        job.id,
        attempts=int(job.max_attempts) + 2,
        last_error_code=jobs.ERROR_NO_NEW_SETTLEMENT,
        window_deadline=datetime(2026, 11, 4, 23, 0, tzinfo=CST),
    )
    claimed = await jobs.claim(lease_owner="worker-2", limit=1, now=WINDOW_NOW)
    assert len(claimed) == 1
    status = await jobs.fail(
        claimed[0].id,
        lease_owner="worker-2",
        error_code=jobs.ERROR_NETWORK,
        error_msg="network",
        now=WINDOW_NOW,
    )
    assert status == jobs.STATUS_PENDING
    rows = await _rows(queue_db)
    assert rows[0].attempts == 1
    assert rows[0].last_error_code == jobs.ERROR_NETWORK
    again = await jobs.claim(lease_owner="worker-3", limit=1, now=rows[0].next_attempt_at)
    assert len(again) == 1
    assert again[0].id == job.id


async def test_fail_empty_to_too_large_is_still_exhausted(queue_db) -> None:
    """空类 → TOO_LARGE：不可重试错误不被宽限，直接 EXHAUSTED。"""
    await _seed_accounts(queue_db, [1])
    job = await _claim_one()
    await _make_pending(
        queue_db,
        job.id,
        attempts=int(job.max_attempts) + 2,
        last_error_code=jobs.ERROR_NO_NEW_SETTLEMENT,
        window_deadline=datetime(2026, 11, 4, 23, 0, tzinfo=CST),
    )
    claimed = await jobs.claim(lease_owner="worker-2", limit=1, now=WINDOW_NOW)
    assert len(claimed) == 1
    status = await jobs.fail(
        claimed[0].id,
        lease_owner="worker-2",
        error_code=jobs.ERROR_TOO_LARGE,
        now=WINDOW_NOW,
    )
    assert status == jobs.STATUS_EXHAUSTED
    rows = await _rows(queue_db)
    assert rows[0].last_error_code == jobs.ERROR_TOO_LARGE


async def test_fail_empty_to_decode_retries_once_then_exhausts(queue_db) -> None:
    """空类 → DECODE_FAILED 按 effective attempts=1 重试一次，下一轮 EXHAUSTED。"""
    await _seed_accounts(queue_db, [1])
    job = await _claim_one()
    await _make_pending(
        queue_db,
        job.id,
        attempts=int(job.max_attempts) + 2,
        last_error_code=jobs.ERROR_NO_NEW_SETTLEMENT,
        window_deadline=datetime(2026, 11, 4, 23, 0, tzinfo=CST),
    )
    claimed = await jobs.claim(lease_owner="worker-2", limit=1, now=WINDOW_NOW)
    assert len(claimed) == 1
    assert (
        await jobs.fail(
            claimed[0].id,
            lease_owner="worker-2",
            error_code=jobs.ERROR_DECODE_FAILED,
            now=WINDOW_NOW,
        )
        == jobs.STATUS_PENDING
    )
    rows = await _rows(queue_db)
    assert rows[0].attempts == 1
    retry_at = rows[0].next_attempt_at
    second = await jobs.claim(lease_owner="worker-3", limit=1, now=retry_at)
    assert len(second) == 1 and second[0].attempts == 2
    assert (
        await jobs.fail(
            second[0].id,
            lease_owner="worker-3",
            error_code=jobs.ERROR_DECODE_FAILED,
            now=retry_at,
        )
        == jobs.STATUS_EXHAUSTED
    )


async def test_fail_network_past_max_without_empty_history_exhausts(
    queue_db,
) -> None:
    """普通 NETWORK 的 attempts 已超上限仍直接 EXHAUSTED，不重置。"""
    await _seed_accounts(queue_db, [1])
    job = await _claim_one()
    over_max = int(job.max_attempts) + 2
    async with queue_db.session() as db_session:
        row = await db_session.get(models.SettlementFetchJob, job.id)
        assert row is not None
        row.attempts = over_max
        row.last_error_code = jobs.ERROR_NETWORK
        row.lease_owner = "worker-1"
        row.lease_expires_at = WINDOW_NOW + timedelta(minutes=5)
    status = await jobs.fail(
        job.id,
        lease_owner="worker-1",
        error_code=jobs.ERROR_NETWORK,
        now=WINDOW_NOW,
    )
    assert status == jobs.STATUS_EXHAUSTED
    rows = await _rows(queue_db)
    assert rows[0].attempts == over_max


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
    result = await jobs.close_stale_windows(now=datetime(2026, 11, 3, 23, 0, 1, tzinfo=CST))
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
    second = await jobs.claim(lease_owner="worker-1", limit=1, now=WINDOW_NOW + timedelta(seconds=61))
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
        await jobs.enqueue(account_id, DAY, trigger=jobs.TRIGGER_LOGIN, now=WINDOW_START)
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
    job = await _claim_one(owner="worker-1")
    assert (
        await jobs.fail(
            job.id,
            lease_owner="attacker",
            error_code=jobs.ERROR_NETWORK,
            now=WINDOW_NOW,
        )
        is None
    )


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


async def test_summarize_ignores_no_new_settlement_as_error(queue_db) -> None:
    """NO_NEW_SETTLEMENT 与 EMPTY 一样不算错误，不进 recent/last_error_code。"""
    await _seed_accounts(queue_db, [1])
    job = await _claim_one()
    await jobs.fail(
        job.id,
        lease_owner="worker-1",
        error_code=jobs.ERROR_NO_NEW_SETTLEMENT,
        error_msg="柜台返回上一交易日结算单",
        now=WINDOW_NOW,
    )
    summary = await jobs.summarize(now=WINDOW_NOW)
    assert summary["status_counts"][jobs.STATUS_PENDING] == 1
    assert summary["last_error_code"] is None
    assert summary["recent_error_codes"] == []


async def test_summarize_excludes_no_new_settlement_from_success_rate(
    queue_db,
) -> None:
    """NO_NEW EMPTY 不进成功率分母；普通 EMPTY 仍计入。"""
    await _seed_accounts(queue_db, [1, 2, 3])
    for account_id in (1, 2, 3):
        await jobs.enqueue(account_id, DAY, trigger=jobs.TRIGGER_LOGIN, now=WINDOW_START)
    claimed = await jobs.claim(lease_owner="w", limit=3, now=WINDOW_NOW)
    by_account = {job.account_id: job for job in claimed}
    await jobs.mark_success(by_account[1].id, lease_owner="w", now=WINDOW_NOW)
    await jobs.fail(
        by_account[2].id,
        lease_owner="w",
        error_code=jobs.ERROR_NO_NEW_SETTLEMENT,
        now=WINDOW_NOW,
    )
    await jobs.fail(
        by_account[3].id,
        lease_owner="w",
        error_code=jobs.ERROR_EMPTY,
        now=WINDOW_NOW,
    )
    # NO_NEW 会先扩展到下一交易日补拉窗口；到 11-04 09:20 后再扫描，两者都落 EMPTY。
    closed_at = datetime(2026, 11, 4, 9, 20, 1, tzinfo=CST)
    assert await jobs.close_stale_windows(now=closed_at) == {
        "empty": 2,
        "exhausted": 0,
    }
    summary = await jobs.summarize(now=closed_at)
    assert summary["success"] == 1
    assert summary["empty"] == 2
    assert summary["no_new_settlement"] == 1
    # 分母 = SUCCESS + EMPTY + EXHAUSTED - NO_NEW = 1 + 2 + 0 - 1 = 2。
    assert summary["success_rate"] == 0.5


def test_job_table_has_no_raw_or_credential_columns() -> None:
    columns = {column.name for column in models.SettlementFetchJob.__table__.columns}
    assert not any("raw_text" in name or "password" in name for name in columns)
    assert "raw_sha256" in columns and "raw_bytes" in columns


# ---------------------------------------------------------------- 登录补拉


async def test_login_backfill_only_owner_and_idempotent(queue_db) -> None:
    async with queue_db.session() as db_session:
        owner = models.WebUser(username="owner-a", password_hash=hash_password("pw123456"))
        other = models.WebUser(username="owner-b", password_hash=hash_password("pw123456"))
        db_session.add_all([owner, other])
        await db_session.flush()
        owner_id, other_id = int(owner.id), int(other.id)
    # 同一 owner 只能有一个 active 账号（部分唯一索引）；inactive 账号也要
    # 入队（窗口内走 D 直连），其他 owner 的账号不处理。
    await _seed_accounts(queue_db, [1], owner_id=owner_id)
    await _seed_accounts(queue_db, [2], owner_id=owner_id, is_active=False)
    await _seed_accounts(queue_db, [3], owner_id=other_id)

    now = datetime(2026, 11, 3, 18, 40, tzinfo=CST)
    written = await jobs.enqueue_login_backfill(owner_id, now=now)
    assert written == 2  # owner 的 active + inactive 账号；前一交易日窗口已关
    rows = await _rows(queue_db)
    assert {row.account_id for row in rows} == {1, 2}
    assert all(row.priority == jobs.PRIORITY_LOGIN for row in rows)
    assert all(row.trigger == jobs.TRIGGER_LOGIN for row in rows)

    # 重复登录幂等：不增加行、不复活 attempts。
    assert await jobs.enqueue_login_backfill(owner_id, now=now) == 2
    assert len(await _rows(queue_db)) == 2
