"""Wave S3-B：结算单拉取进程（W3-11/12/13/14/15 相关）。

覆盖：
- 窗口边界：窗口外不 claim、非交易日不建 job、日历不可用 fail-closed；
- 30 账号入队错峰 + 进程内会话间隔（默认 20s）；
- 双通道归属：active/retained 只走 G；交易时段禁 D；起 D 前二次复核；
- 网关不可用不降级直连；EMPTY 作为可重试而非失败终态；
- 凭证不可解密 → CANCELLED（日志/作业表无明文）；
- 账号删除/变更在导入前复核 → CANCELLED，不产生 account_id=NULL 新行。

进程测试全部使用 fake registry/Redis/总线/时钟；不连真实 CTP。
"""

from __future__ import annotations

import asyncio
import base64
import json
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from futures_trading.common.trading_calendar import TradingCalendarError
from futures_trading.processes import settlement_fetcher as fetcher_module
from futures_trading.trading.application import settlement as settlement_module
from futures_trading.trading.application import settlement_fetch as jobs
from futures_trading.trading.application.account_runtime import AccountRuntimeSnapshot
from futures_trading.trading.infrastructure.ctp.ctp_session_profile import (
    CtpSessionProfile,
)
from futures_trading.trading.infrastructure.persistence import models

CST = ZoneInfo("Asia/Shanghai")
DAY = date(2026, 11, 3)  # 周二（交易日）
WINDOW_START = datetime(2026, 11, 3, 18, 30, tzinfo=CST)
EVENING = datetime(2026, 11, 3, 19, 0, tzinfo=CST)
# STANDARD 主窗口 20:55–23:00；22:50 可 claim 所有错峰 job 且仍在窗口内。
CLAIM_NOW = datetime(2026, 11, 3, 22, 50, tzinfo=CST)
TRADING_TIME = datetime(2026, 11, 3, 21, 30, tzinfo=CST)
DEADLINE = datetime(2026, 11, 3, 23, 0, tzinfo=CST)
RAW = base64.b64encode(b"date").decode("ascii")


class FakeRegistry:
    def __init__(self, *snapshots: AccountRuntimeSnapshot) -> None:
        self._snapshots = list(snapshots)
        self.calls = 0

    async def snapshot(self, *, force: bool = False) -> AccountRuntimeSnapshot:  # noqa: ARG002
        index = min(self.calls, len(self._snapshots) - 1)
        self.calls += 1
        return self._snapshots[index]


class FakeRedis:
    def __init__(
        self,
        *,
        heartbeat: bool = True,
        result: str | None = None,
        ping: bool = True,
    ) -> None:
        self.heartbeat = heartbeat
        self.result = result
        self.ping_ok = ping
        self.deleted: list[str] = []

    async def exists(self, _key: str) -> bool:
        return self.heartbeat

    async def get(self, _key: str) -> str | None:
        return self.result

    async def delete(self, key: str) -> None:
        self.deleted.append(key)

    async def ping(self) -> bool:
        return self.ping_ok


class FakeBus:
    def __init__(self) -> None:
        self.published: list[tuple[str, dict[str, Any]]] = []

    async def publish(self, channel: str, payload: dict[str, Any]) -> None:
        self.published.append((channel, payload))


def _snapshot(
    *,
    active: tuple[int, ...] = (),
    retained: tuple[int, ...] = (),
    known: tuple[int, ...] = (1,),
    available: bool = True,
) -> AccountRuntimeSnapshot:
    return AccountRuntimeSnapshot(
        active_ids=active,
        retained_ids=retained or active,
        known_ids=known,
        accounts_available=available,
    )


def _job(
    *,
    job_id: int = 1,
    account_id: int = 1,
    day: date = DAY,
    deadline: datetime = DEADLINE,
    attempts: int = 1,
    status: str = jobs.STATUS_CLAIMED,
) -> jobs.FetchJob:
    return jobs.FetchJob(
        id=job_id,
        account_id=account_id,
        trading_day=day,
        source="ctp",
        status=status,
        priority=0,
        attempts=attempts,
        max_attempts=settings_max_attempts(),
        next_attempt_at=WINDOW_START,
        window_deadline=deadline,
        lease_owner="worker-1",
        lease_expires_at=deadline,
        trigger=jobs.TRIGGER_SCHEDULE,
        last_error_code=None,
        last_error_msg=None,
    )


def settings_max_attempts() -> int:
    from futures_trading.common.settings import settings

    return int(settings.settlement_fetch_max_attempts)


async def _seed_account(
    db,
    account_id: int = 1,
    *,
    is_active: bool = False,
    encrypted_password: str = "x",
    ctp_session_profile: str = "STANDARD",
) -> None:
    async with db.session() as db_session:
        db_session.add(
            models.TradeAccount(
                id=account_id,
                name=f"acct-{account_id}",
                broker_id="9999",
                user_id=f"u-{account_id}",
                encrypted_password=encrypted_password,
                md_front="tcp://md",
                trade_front=f"tcp://td-{account_id}",
                is_active=is_active,
                ctp_session_profile=ctp_session_profile,
            )
        )
        await db_session.flush()


async def _enqueue_and_claim(*, account_id: int = 1) -> jobs.FetchJob:
    # fetcher 测试大量使用 inactive 账号验证 D 通道；入队走调用方已筛选的
    # profiles 映射（语义：调用方负责 active 判定），避免被自动入队过滤。
    await jobs.enqueue_many(
        [account_id],
        DAY,
        trigger=jobs.TRIGGER_LOGIN,
        now=WINDOW_START,
        profiles={account_id: "STANDARD"},
    )
    claimed = await jobs.claim(lease_owner="worker-1", limit=1, now=CLAIM_NOW)
    assert len(claimed) == 1
    return claimed[0]


async def _insert_and_claim_legacy_job(
    db,
    *,
    account_id: int = 1,
    deadline: datetime = DEADLINE,
) -> jobs.FetchJob:
    """插入旧版入队可能遗留的 PENDING job 并 claim（用于历史数据兼容测试）。"""
    async with db.session() as db_session:
        db_session.add(
            models.SettlementFetchJob(
                account_id=account_id,
                trading_day=DAY,
                source="ctp",
                status=jobs.STATUS_PENDING,
                priority=0,
                attempts=0,
                max_attempts=settings_max_attempts(),
                next_attempt_at=WINDOW_START,
                window_deadline=deadline,
                trigger=jobs.TRIGGER_SCHEDULE,
                created_at=WINDOW_START,
                updated_at=WINDOW_START,
            )
        )
        await db_session.flush()
    claimed = await jobs.claim(lease_owner="worker-1", limit=1, now=CLAIM_NOW)
    assert len(claimed) == 1
    return claimed[0]


async def _job_row(db, job_id: int) -> models.SettlementFetchJob | None:
    async with db.session() as db_session:
        return await db_session.get(models.SettlementFetchJob, job_id)


async def _settlements(db) -> list[models.Settlement]:
    async with db.session() as db_session:
        return list(
            (await db_session.execute(select(models.Settlement))).scalars().all()
        )


@pytest.fixture
async def fetcher_db(db, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(fetcher_module, "database", db)
    monkeypatch.setattr(jobs, "database", db)
    monkeypatch.setattr(settlement_module, "database", db)
    return db


def _build_fetcher(
    registry: FakeRegistry,
    *,
    redis: FakeRedis | None = None,
    bus: FakeBus | None = None,
    clock: Any = None,
    sleep: Any = None,
) -> fetcher_module.SettlementFetcher:
    fetcher = fetcher_module.SettlementFetcher(
        registry=registry,
        bus=bus,  # type: ignore[arg-type]
        redis_client=redis or FakeRedis(),
        clock=clock or (lambda: EVENING),
        sleep=sleep or asyncio.sleep,
    )
    # 测试 claim 使用固定 owner；生产 owner 由进程实例生成。
    fetcher._owner = "worker-1"  # noqa: SLF001
    return fetcher


def _no_session() -> fetcher_module.ChannelResult:
    return fetcher_module.ChannelResult.failure(
        fetcher_module.GATEWAY_NO_SESSION,
        "no session",
        provider=fetcher_module.CHANNEL_GATEWAY,
    )


# ---------------------------------------------------------------- 纯函数


def test_is_trading_session_boundaries() -> None:
    assert fetcher_module.is_trading_session(
        datetime(2026, 11, 3, 8, 54, tzinfo=CST)
    ) is False
    assert fetcher_module.is_trading_session(
        datetime(2026, 11, 3, 8, 55, tzinfo=CST)
    ) is True
    assert fetcher_module.is_trading_session(
        datetime(2026, 11, 3, 15, 4, tzinfo=CST)
    ) is True
    assert fetcher_module.is_trading_session(
        datetime(2026, 11, 3, 15, 5, tzinfo=CST)
    ) is True
    # 中金所国债期货 15:15 收盘：15:05–15:20 仍属交易时段，禁止 D 直连。
    assert fetcher_module.is_trading_session(
        datetime(2026, 11, 3, 15, 14, tzinfo=CST)
    ) is True
    assert fetcher_module.is_trading_session(
        datetime(2026, 11, 3, 15, 15, tzinfo=CST)
    ) is True
    assert fetcher_module.is_trading_session(
        datetime(2026, 11, 3, 15, 19, tzinfo=CST)
    ) is True
    assert fetcher_module.is_trading_session(
        datetime(2026, 11, 3, 15, 20, tzinfo=CST)
    ) is False
    assert fetcher_module.is_trading_session(
        datetime(2026, 11, 3, 20, 55, tzinfo=CST)
    ) is True
    # 周六日盘不是交易时段（无夜盘）。
    assert fetcher_module.is_trading_session(
        datetime(2026, 11, 7, 10, 0, tzinfo=CST)
    ) is False


def test_can_use_direct_requires_non_retained_and_non_trading_session() -> None:
    # 非 active/retained 且非交易时段：G 明确 NO_SESSION 后允许 D。
    assert fetcher_module.can_use_direct(_snapshot(), 1, EVENING) is True
    # active/retained 一定有网关会话；NO_SESSION 属异常，不降级。
    assert fetcher_module.can_use_direct(_snapshot(active=(1,)), 1, EVENING) is False
    assert (
        fetcher_module.can_use_direct(_snapshot(retained=(2,), known=(1, 2)), 2, EVENING)
        is False
    )
    # 非 active/retained 在交易时段：禁止 D。
    assert fetcher_module.can_use_direct(_snapshot(), 1, TRADING_TIME) is False
    # 运行态判定失败 fail-closed：不建任何会话。
    assert fetcher_module.can_use_direct(_snapshot(available=False), 1, EVENING) is False


async def test_session_gate_enforces_interval() -> None:
    state = {"now": 100.0}
    sleeps: list[float] = []

    def clock() -> float:
        return state["now"]

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        state["now"] += seconds

    gate = fetcher_module.SessionGate(20, clock=clock)
    await gate.wait(sleep)
    assert sleeps == []
    await gate.wait(sleep)
    assert sleeps == [20.0]
    # 刚建立会话后仍需再等一个完整间隔才能建下一个。
    assert gate.remaining() == 20.0


def test_gateway_payload_semantics() -> None:
    fetcher = _build_fetcher(FakeRegistry(_snapshot()))
    ok = fetcher._gateway_payload(  # noqa: SLF001
        {"ok": True, "raw_b64": RAW, "packets": 2, "broker_trading_day": "20261103"}
    )
    assert ok.ok and ok.raw_b64 == RAW and ok.packets == 2
    empty = fetcher._gateway_payload(  # noqa: SLF001
        {"ok": False, "error_code": "EMPTY"}
    )
    assert empty.ok is False and empty.error_code == jobs.ERROR_EMPTY
    missing_raw = fetcher._gateway_payload({"ok": True, "raw_b64": ""})  # noqa: SLF001
    assert missing_raw.error_code == jobs.ERROR_NETWORK
    no_session = fetcher._gateway_payload(  # noqa: SLF001
        {"ok": False, "error_code": "NO_SESSION"}
    )
    assert no_session.error_code == fetcher_module.GATEWAY_NO_SESSION
    # 会话存在但未就绪（drain/重连中）不是 NO_SESSION：不得授权直连。
    not_ready = fetcher._gateway_payload(  # noqa: SLF001
        {"ok": False, "error_code": "SESSION_NOT_READY"}
    )
    assert not_ready.error_code == jobs.ERROR_GATEWAY_UNAVAILABLE
    unavailable = fetcher._gateway_payload(  # noqa: SLF001
        {"ok": False, "error_code": "TIMEOUT"}
    )
    assert unavailable.error_code == jobs.ERROR_GATEWAY_UNAVAILABLE


async def test_gateway_query_success_reads_result_and_deletes_key() -> None:
    bus = FakeBus()
    result = json.dumps(
        {
            "ok": True,
            "raw_b64": RAW,
            "packets": 2,
            "broker_trading_day": "20261103",
            "request_id": "",
        }
    )
    redis = FakeRedis(heartbeat=True, result=result)
    fetcher = _build_fetcher(
        FakeRegistry(_snapshot(active=(1,))), redis=redis, bus=bus
    )
    payload = await fetcher._gateway_query(_job())  # noqa: SLF001
    assert payload.ok and payload.raw_b64 == RAW and payload.packets == 2
    assert payload.provider == fetcher_module.CHANNEL_GATEWAY
    assert redis.deleted  # 读后立即 DEL，原文不常驻 Redis
    channel, request = bus.published[0]
    assert channel == fetcher_module.SETTLEMENT_FETCH_REQUEST_CHANNEL
    # job 的 DATE 在入口固定为 YYYYMMDD（char[9]）。
    assert request["trading_day"] == "20261103"
    assert request["account_id"] == 1


async def test_gateway_missing_heartbeat_does_not_fall_back_to_direct() -> None:
    bus = FakeBus()
    fetcher = _build_fetcher(
        FakeRegistry(_snapshot(active=(1,))),
        redis=FakeRedis(heartbeat=False),
        bus=bus,
    )
    result = await fetcher._gateway_query(_job())  # noqa: SLF001
    assert result.error_code == jobs.ERROR_GATEWAY_UNAVAILABLE
    assert bus.published == []  # 心跳缺失时连请求都不发


# ---------------------------------------------------------------- 窗口 / 启动补拉


async def test_drain_outside_window_claims_nothing(fetcher_db) -> None:
    await _seed_account(fetcher_db)
    await jobs.enqueue(1, DAY, trigger=jobs.TRIGGER_LOGIN, now=WINDOW_START)
    fetcher = _build_fetcher(FakeRegistry(_snapshot()), clock=lambda: datetime(2026, 11, 3, 18, 0, tzinfo=CST))
    executed: list[int] = []

    async def _process(job: jobs.FetchJob) -> None:
        executed.append(job.id)

    fetcher._process = _process  # type: ignore[method-assign]  # noqa: SLF001
    await fetcher._drain_once(datetime(2026, 11, 3, 18, 0, tzinfo=CST))  # noqa: SLF001
    assert executed == []


async def test_startup_backfill_skips_non_trading_day(fetcher_db) -> None:
    await _seed_account(fetcher_db)
    saturday = datetime(2026, 11, 7, 10, 0, tzinfo=CST)
    fetcher = _build_fetcher(FakeRegistry(_snapshot()), clock=lambda: saturday)
    await fetcher._startup_backfill(saturday)  # noqa: SLF001
    async with fetcher_db.session() as db_session:
        rows = list(
            (await db_session.execute(select(models.SettlementFetchJob))).scalars().all()
        )
    assert rows == []


async def test_startup_backfill_skips_simnow_and_logs_unsupported(
    fetcher_db, caplog: pytest.LogCaptureFixture
) -> None:
    await _seed_account(fetcher_db, 1, is_active=True)
    await _seed_account(
        fetcher_db, 2, is_active=True, ctp_session_profile="SIMNOW_7X24"
    )
    await _seed_account(fetcher_db, 3)  # inactive，应计入 skipped_inactive
    fetcher = _build_fetcher(FakeRegistry(_snapshot(known=(1, 2, 3))))
    caplog.set_level("INFO")
    await fetcher._startup_backfill(WINDOW_START)  # noqa: SLF001
    async with fetcher_db.session() as db_session:
        rows = list(
            (await db_session.execute(select(models.SettlementFetchJob))).scalars().all()
        )
    assert rows and {row.account_id for row in rows} == {1}
    messages = [record.message for record in caplog.records]
    assert any("skipped_unsupported=" in message for message in messages)
    assert any("skipped_inactive=1" in message for message in messages)


async def test_startup_backfill_fail_closed_when_calendar_unavailable(
    fetcher_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seed_account(fetcher_db)

    def _boom(*_args: Any, **_kwargs: Any) -> bool:
        raise TradingCalendarError("calendar unavailable")

    monkeypatch.setattr(jobs, "is_trading_day", _boom)
    fetcher = _build_fetcher(FakeRegistry(_snapshot()))
    await fetcher._startup_backfill(WINDOW_START)  # noqa: SLF001
    assert await _settlements(fetcher_db) == []
    async with fetcher_db.session() as db_session:
        assert (
            await db_session.execute(select(models.SettlementFetchJob))
        ).scalars().all() == []


# ---------------------------------------------------------------- 双通道 / 失败


async def test_retained_account_uses_gateway_only(fetcher_db) -> None:
    await _seed_account(fetcher_db, is_active=True)
    job = await _enqueue_and_claim()
    fetcher = _build_fetcher(FakeRegistry(_snapshot(active=(1,))))
    called: list[str] = []

    async def _gateway_query(_job: jobs.FetchJob) -> fetcher_module.ChannelResult:
        called.append("gateway")
        return fetcher_module.ChannelResult.failure(
            jobs.ERROR_GATEWAY_UNAVAILABLE, "marker", provider="gateway"
        )

    async def _direct_query(
        _job: jobs.FetchJob, **_kwargs: Any
    ) -> fetcher_module.ChannelResult:
        called.append("direct")
        raise AssertionError("active 账号不得直连")

    fetcher._gateway_query = _gateway_query  # type: ignore[method-assign]  # noqa: SLF001
    fetcher._direct_query = _direct_query  # type: ignore[method-assign]  # noqa: SLF001
    await fetcher._process(job)  # noqa: SLF001
    assert called == ["gateway"]
    row = await _job_row(fetcher_db, job.id)
    assert row is not None and row.status == jobs.STATUS_PENDING
    assert row.last_error_code == jobs.ERROR_GATEWAY_UNAVAILABLE


async def test_trading_session_blocks_direct_and_defers(fetcher_db) -> None:
    await _seed_account(fetcher_db)
    job = await _enqueue_and_claim()
    fetcher = _build_fetcher(FakeRegistry(_snapshot()), clock=lambda: TRADING_TIME)
    called: list[str] = []

    async def _gateway_query(_job: jobs.FetchJob) -> fetcher_module.ChannelResult:
        called.append("gateway")
        return _no_session()

    async def _direct_query(
        _job: jobs.FetchJob, **_kwargs: Any
    ) -> fetcher_module.ChannelResult:
        called.append("direct")
        raise AssertionError("交易时段不得直连")

    fetcher._gateway_query = _gateway_query  # type: ignore[method-assign]  # noqa: SLF001
    fetcher._direct_query = _direct_query  # type: ignore[method-assign]  # noqa: SLF001
    await fetcher._process(job)  # noqa: SLF001
    assert called == ["gateway"]
    row = await _job_row(fetcher_db, job.id)
    assert row is not None and row.status == jobs.STATUS_PENDING
    assert row.last_error_code == jobs.ERROR_DEFERRED
    assert await _settlements(fetcher_db) == []


async def test_no_session_before_trade_window_defers_to_next_open(fetcher_db) -> None:
    """2026-11-25 事故：18:30 active STANDARD 的 NO_SESSION 必须推迟到 20:55。

    修复前按 60/120/300/600/900/1800 退避，19:09 就 EXHAUSTED；修复后第一次
    失败即 ``DEFERRED`` 到下一次交易连接窗口，attempts 不再被推到上限。
    """
    await _seed_account(fetcher_db, is_active=True)
    job = await _enqueue_and_claim()
    fetcher = _build_fetcher(
        FakeRegistry(_snapshot(active=(1,))), clock=lambda: WINDOW_START
    )

    async def _gateway_query(_job: jobs.FetchJob) -> fetcher_module.ChannelResult:
        return _no_session()

    async def _direct_query(
        _job: jobs.FetchJob, **_kwargs: Any
    ) -> fetcher_module.ChannelResult:
        raise AssertionError("窗口未开启的 active 账号不得直连")

    fetcher._gateway_query = _gateway_query  # type: ignore[method-assign]  # noqa: SLF001
    fetcher._direct_query = _direct_query  # type: ignore[method-assign]  # noqa: SLF001
    await fetcher._process(job)  # noqa: SLF001
    row = await _job_row(fetcher_db, job.id)
    assert row is not None
    assert row.status == jobs.STATUS_PENDING
    assert row.last_error_code == jobs.ERROR_DEFERRED
    assert row.next_attempt_at.astimezone(CST) == datetime(
        2026, 11, 3, 20, 55, tzinfo=CST
    )
    # 本次失败只消耗 1 次 attempt，不会在窗口开启前被推到 max 并 EXHAUSTED。
    assert row.attempts == 1
    assert await _settlements(fetcher_db) == []


async def test_out_of_window_direct_defers_without_starting_worker(fetcher_db) -> None:
    """D 直连前窗口检查：18:30 STANDARD 不在服务窗口，不发 CTP READY 等待。"""
    await _seed_account(fetcher_db)  # inactive STANDARD，原本允许 D
    job = await _enqueue_and_claim()
    fetcher = _build_fetcher(FakeRegistry(_snapshot()), clock=lambda: WINDOW_START)
    called: list[str] = []

    async def _gateway_query(_job: jobs.FetchJob) -> fetcher_module.ChannelResult:
        called.append("gateway")
        return _no_session()

    def _run_worker(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise AssertionError("不在交易连接窗口内不得建 D 会话")

    fetcher._gateway_query = _gateway_query  # type: ignore[method-assign]  # noqa: SLF001
    fetcher._run_direct_worker = _run_worker  # type: ignore[method-assign]  # noqa: SLF001
    await fetcher._process(job)  # noqa: SLF001
    assert called == ["gateway"]
    row = await _job_row(fetcher_db, job.id)
    assert row is not None
    assert row.status == jobs.STATUS_PENDING
    assert row.last_error_code == jobs.ERROR_DEFERRED
    assert row.next_attempt_at.astimezone(CST) == datetime(
        2026, 11, 3, 20, 55, tzinfo=CST
    )


async def test_direct_rechecks_runtime_and_switches_to_gateway(fetcher_db) -> None:
    await _seed_account(fetcher_db)
    job = await _enqueue_and_claim()
    # 第一次（_process）非 retained → G NO_SESSION；起 D 前二次复核发现
    # 账号刚被激活 → 回 PENDING 等下一次 G，绝不起 D 会话。
    fetcher = _build_fetcher(
        FakeRegistry(_snapshot(), _snapshot(active=(1,)))
    )
    called: list[str] = []

    async def _gateway_query(_job: jobs.FetchJob) -> fetcher_module.ChannelResult:
        called.append("gateway")
        return _no_session()

    async def _run_worker(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        called.append("direct")
        raise AssertionError("二次复核为 retained 时不得起 D 会话")

    fetcher._gateway_query = _gateway_query  # type: ignore[method-assign]  # noqa: SLF001
    fetcher._run_direct_worker = _run_worker  # type: ignore[method-assign]  # noqa: SLF001
    await fetcher._process(job)  # noqa: SLF001
    assert called == ["gateway"]
    row = await _job_row(fetcher_db, job.id)
    assert row is not None and row.status == jobs.STATUS_PENDING
    assert row.last_error_code == jobs.ERROR_GATEWAY_UNAVAILABLE


async def test_gateway_empty_is_retryable_not_terminal(fetcher_db) -> None:
    await _seed_account(fetcher_db, is_active=True)
    job = await _enqueue_and_claim()
    fetcher = _build_fetcher(FakeRegistry(_snapshot(active=(1,))))

    async def _gateway_query(_job: jobs.FetchJob) -> fetcher_module.ChannelResult:
        return fetcher_module.ChannelResult.failure(jobs.ERROR_EMPTY, "empty")

    fetcher._gateway_query = _gateway_query  # type: ignore[method-assign]  # noqa: SLF001
    await fetcher._process(job)  # noqa: SLF001
    row = await _job_row(fetcher_db, job.id)
    assert row is not None and row.status == jobs.STATUS_PENDING
    assert row.last_error_code == jobs.ERROR_EMPTY


async def test_already_present_success_uses_zero_sessions(fetcher_db) -> None:
    await _seed_account(fetcher_db)
    async with fetcher_db.session() as db_session:
        db_session.add(
            models.Settlement(
                account_id=1,
                date=datetime(2026, 11, 2, 16, 0, tzinfo=ZoneInfo("UTC")),
                source="simnow",
                diff_summary={"ok": True},
                settlement_positions=[],
            )
        )
    job = await _enqueue_and_claim()
    fetcher = _build_fetcher(FakeRegistry(_snapshot()))

    async def _fetch(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("已有正式单不得发起会话")

    fetcher._fetch = _fetch  # type: ignore[method-assign]  # noqa: SLF001
    await fetcher._process(job)  # noqa: SLF001
    row = await _job_row(fetcher_db, job.id)
    assert row is not None and row.status == jobs.STATUS_SUCCESS
    assert row.last_error_msg == jobs.ALREADY_PRESENT_MSG
    assert len(await _settlements(fetcher_db)) == 1  # 只有既有正式单


async def test_credential_decrypt_failure_cancels_without_plaintext(
    fetcher_db, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """凭证不可解密 → DirectQueryError(CREDENTIAL_INVALID)，日志无明文。

    窗口口径调整后所有 profile 的可拉取窗口都落在交易时段（D 通道被禁），
    因此直接验证 D 通道的凭证读取与分类，不再依赖 ``_process`` 的窗口路径。
    """
    await _seed_account(fetcher_db, encrypted_password="not-decryptable")
    fetcher = _build_fetcher(FakeRegistry(_snapshot()))

    def _boom(_value: str) -> str:
        raise ValueError("invalid token")

    monkeypatch.setattr(fetcher_module, "decrypt", _boom)
    with pytest.raises(fetcher_module.DirectQueryError) as exc:
        await fetcher._load_ctp_config(1)  # noqa: SLF001
    assert exc.value.code == jobs.ERROR_CREDENTIAL_INVALID
    assert "not-decryptable" not in caplog.text


async def test_process_cancels_legacy_simnow_7x24_job_without_session(fetcher_db) -> None:
    """历史 SIMNOW_7X24 job 被 claim 后直接 CANCELLED，不发起任何会话。"""
    await _seed_account(fetcher_db, ctp_session_profile="SIMNOW_7X24")
    job = await _insert_and_claim_legacy_job(fetcher_db)
    fetcher = _build_fetcher(FakeRegistry(_snapshot()))
    called: list[str] = []

    async def _fetch(*_args: Any, **_kwargs: Any) -> Any:
        called.append("fetch")
        raise AssertionError("SIMNOW_7X24 不得发起任何会话")

    fetcher._fetch = _fetch  # type: ignore[method-assign]  # noqa: SLF001
    await fetcher._process(job)  # noqa: SLF001
    row = await _job_row(fetcher_db, job.id)
    assert row is not None
    assert row.status == jobs.STATUS_CANCELLED
    assert row.last_error_code == jobs.ERROR_UNSUPPORTED_PROFILE
    assert called == []


async def test_account_deleted_during_processing_creates_no_null_rows(fetcher_db) -> None:
    await _seed_account(fetcher_db)
    job = await _enqueue_and_claim()
    async with fetcher_db.session() as db_session:
        row = await db_session.get(models.TradeAccount, 1)
        await db_session.delete(row)
    fetcher = _build_fetcher(FakeRegistry(_snapshot()))
    await fetcher._process(job)  # noqa: SLF001
    # jobs ON DELETE CASCADE；绝不产生 account_id=NULL 的新结算行。
    assert await _job_row(fetcher_db, job.id) is None
    assert await _settlements(fetcher_db) == []


async def test_account_changed_before_import_cancels(fetcher_db) -> None:
    await _seed_account(fetcher_db)
    job = await _enqueue_and_claim()
    fetcher = _build_fetcher(FakeRegistry(_snapshot()))

    async def _fetch(
        _job: jobs.FetchJob,
        *,
        snapshot: Any,  # noqa: ARG001
        **_kwargs: Any,
    ) -> fetcher_module.ChannelResult:
        # 查询成功后、导入前账号被改（updated_at 变化）。
        async with fetcher_db.session() as db_session:
            row = await db_session.get(models.TradeAccount, 1)
            row.updated_at = datetime(2026, 11, 3, 20, 0, tzinfo=ZoneInfo("UTC"))
        return fetcher_module.ChannelResult(ok=True, raw_b64=RAW, provider="gateway")

    fetcher._fetch = _fetch  # type: ignore[method-assign]  # noqa: SLF001
    await fetcher._process(job)  # noqa: SLF001
    row = await _job_row(fetcher_db, job.id)
    assert row is not None and row.status == jobs.STATUS_CANCELLED
    assert row.last_error_code == jobs.ERROR_ACCOUNT_CHANGED
    assert await _settlements(fetcher_db) == []


async def test_preflight_rejects_missing_encryption_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from futures_trading.common.settings import settings

    monkeypatch.setattr(settings, "settings_encryption_key", "")
    fetcher = _build_fetcher(FakeRegistry(_snapshot()))
    with pytest.raises(RuntimeError, match="SETTINGS_ENCRYPTION_KEY"):
        await fetcher._preflight()  # noqa: SLF001


async def test_direct_session_interval_between_accounts(
    fetcher_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """W3-12：进程内两次 D 会话建立间隔 ≥ settlement_fetch_session_interval。"""
    await _seed_account(fetcher_db, 1)
    await _seed_account(fetcher_db, 2)
    state = {"now": 0.0}
    sleeps: list[float] = []

    def clock() -> float:
        return state["now"]

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        state["now"] += seconds

    fetcher = _build_fetcher(
        FakeRegistry(_snapshot(known=(1, 2))),
        clock=lambda: EVENING,
        sleep=sleep,
    )
    fetcher._session_gate = fetcher_module.SessionGate(20, clock=clock)  # noqa: SLF001

    async def _load_config(account_id: int) -> SimpleNamespace:
        return SimpleNamespace(broker_id="9999", user_id=f"u-{account_id}")

    def _run_worker(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {
            "status": "ok",
            "raw_b64": RAW,
            "trading_day": "20261103",
            "packets": 1,
        }

    monkeypatch.setattr(fetcher, "_load_ctp_config", _load_config)
    monkeypatch.setattr(fetcher, "_run_direct_worker", _run_worker)
    first = await fetcher._direct_query(  # noqa: SLF001
        _job(account_id=1), profile=CtpSessionProfile.SIMNOW_7X24
    )
    second = await fetcher._direct_query(  # noqa: SLF001
        _job(account_id=2), profile=CtpSessionProfile.SIMNOW_7X24
    )
    assert first.ok and second.ok
    assert sleeps == [20.0]


# ---------------------------------------------------------------- review S1/S2/S3


async def test_runtime_unavailable_is_retryable_not_account_deleted(fetcher_db) -> None:
    """S1：运行态查询失败（known_ids 为空）不得当成 ACCOUNT_DELETED 终态。"""
    await _seed_account(fetcher_db)
    job = await _enqueue_and_claim()
    fetcher = _build_fetcher(FakeRegistry(_snapshot(available=False, known=())))

    async def _fetch(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("运行态不可用时不得发起任何会话")

    fetcher._fetch = _fetch  # type: ignore[method-assign]  # noqa: SLF001
    await fetcher._process(job)  # noqa: SLF001
    row = await _job_row(fetcher_db, job.id)
    assert row is not None and row.status == jobs.STATUS_PENDING
    assert row.last_error_code == jobs.ERROR_GATEWAY_UNAVAILABLE


async def test_gateway_success_on_non_retained_never_falls_back_to_direct(
    fetcher_db,
) -> None:
    """S3：非 retained（可能处于 300s drain）账号 G 成功时绝不 D。"""
    await _seed_account(fetcher_db)
    job = await _enqueue_and_claim()
    result = json.dumps(
        {
            "ok": True,
            "raw_b64": RAW,
            "packets": 1,
            "broker_trading_day": "20261103",
            "request_id": "",
        }
    )
    fetcher = _build_fetcher(
        FakeRegistry(_snapshot()),
        redis=FakeRedis(heartbeat=True, result=result),
        bus=FakeBus(),
    )

    async def _direct_query(
        _job: jobs.FetchJob, **_kwargs: Any
    ) -> fetcher_module.ChannelResult:
        raise AssertionError("G 已成功时不得直连")

    fetcher._direct_query = _direct_query  # type: ignore[method-assign]  # noqa: SLF001
    channel_result = await fetcher._fetch(  # noqa: SLF001
        job,
        snapshot=_snapshot(),
        profile=CtpSessionProfile.STANDARD,
    )
    assert channel_result.ok
    assert channel_result.provider == fetcher_module.CHANNEL_GATEWAY


async def test_direct_only_after_explicit_gateway_no_session(fetcher_db) -> None:
    """S3：只有网关明确 NO_SESSION 才允许降级 D。"""
    await _seed_account(fetcher_db)
    job = await _enqueue_and_claim()
    fetcher = _build_fetcher(FakeRegistry(_snapshot()))
    called: list[str] = []

    async def _gateway_query(_job: jobs.FetchJob) -> fetcher_module.ChannelResult:
        called.append("gateway")
        return _no_session()

    async def _direct_query(
        _job: jobs.FetchJob, **_kwargs: Any
    ) -> fetcher_module.ChannelResult:
        called.append("direct")
        return fetcher_module.ChannelResult(ok=True, raw_b64=RAW, provider="direct")

    fetcher._gateway_query = _gateway_query  # type: ignore[method-assign]  # noqa: SLF001
    fetcher._direct_query = _direct_query  # type: ignore[method-assign]  # noqa: SLF001
    result = await fetcher._fetch(  # noqa: SLF001
        job, snapshot=_snapshot(), profile=CtpSessionProfile.STANDARD
    )
    assert result.ok and result.provider == fetcher_module.CHANNEL_DIRECT
    assert called == ["gateway", "direct"]


async def test_gateway_unavailable_never_falls_back_to_direct(fetcher_db) -> None:
    """S3：网关心跳缺失/超时/查询失败回 PENDING，不降级 D。"""
    await _seed_account(fetcher_db)
    job = await _enqueue_and_claim()
    fetcher = _build_fetcher(FakeRegistry(_snapshot()))

    async def _gateway_query(_job: jobs.FetchJob) -> fetcher_module.ChannelResult:
        return fetcher_module.ChannelResult.failure(
            jobs.ERROR_GATEWAY_UNAVAILABLE, "gateway down", provider="gateway"
        )

    async def _direct_query(
        _job: jobs.FetchJob, **_kwargs: Any
    ) -> fetcher_module.ChannelResult:
        raise AssertionError("网关不可用时不得降级直连")

    fetcher._gateway_query = _gateway_query  # type: ignore[method-assign]  # noqa: SLF001
    fetcher._direct_query = _direct_query  # type: ignore[method-assign]  # noqa: SLF001
    result = await fetcher._fetch(  # noqa: SLF001
        job, snapshot=_snapshot(), profile=CtpSessionProfile.STANDARD
    )
    assert result.error_code == jobs.ERROR_GATEWAY_UNAVAILABLE


async def test_session_not_ready_never_falls_back_to_direct(fetcher_db) -> None:
    """会话存在但未 ready（drain/重连中）→ GATEWAY_UNAVAILABLE，绝不 D。"""
    await _seed_account(fetcher_db)
    job = await _enqueue_and_claim()
    fetcher = _build_fetcher(FakeRegistry(_snapshot()))

    async def _gateway_query(_job: jobs.FetchJob) -> fetcher_module.ChannelResult:
        # 与网关真实返回同路径：SESSION_NOT_READY 经 _gateway_payload 归类。
        return fetcher._gateway_payload(  # noqa: SLF001
            {"ok": False, "error_code": "SESSION_NOT_READY"}
        )

    async def _direct_query(
        _job: jobs.FetchJob, **_kwargs: Any
    ) -> fetcher_module.ChannelResult:
        raise AssertionError("会话未就绪时不得降级直连（会与 drain 会话互踢）")

    fetcher._gateway_query = _gateway_query  # type: ignore[method-assign]  # noqa: SLF001
    fetcher._direct_query = _direct_query  # type: ignore[method-assign]  # noqa: SLF001
    result = await fetcher._fetch(  # noqa: SLF001
        job, snapshot=_snapshot(), profile=CtpSessionProfile.STANDARD
    )
    assert result.error_code == jobs.ERROR_GATEWAY_UNAVAILABLE
    assert result.provider == fetcher_module.CHANNEL_GATEWAY


async def test_retained_no_session_never_falls_back_to_direct(fetcher_db) -> None:
    """S3：交易连接窗口内的 active/retained NO_SESSION 属异常，不能直连掩盖。

    窗口外（18:30–20:55）的同类 NO_SESSION 是预期状态，必须 DEFERRED 到
    下一窗口（见 ``test_no_session_before_trade_window_defers_to_next_open``），
    不能用 GATEWAY_UNAVAILABLE 在窗口开启前耗尽重试。
    """
    await _seed_account(fetcher_db, is_active=True)
    job = await _enqueue_and_claim()
    fetcher = _build_fetcher(
        FakeRegistry(_snapshot(active=(1,))), clock=lambda: TRADING_TIME
    )

    async def _gateway_query(_job: jobs.FetchJob) -> fetcher_module.ChannelResult:
        return _no_session()

    async def _direct_query(
        _job: jobs.FetchJob, **_kwargs: Any
    ) -> fetcher_module.ChannelResult:
        raise AssertionError("retained 账号不得直连")

    fetcher._gateway_query = _gateway_query  # type: ignore[method-assign]  # noqa: SLF001
    fetcher._direct_query = _direct_query  # type: ignore[method-assign]  # noqa: SLF001
    result = await fetcher._fetch(  # noqa: SLF001
        job,
        snapshot=_snapshot(active=(1,)),
        profile=CtpSessionProfile.STANDARD,
    )
    assert result.error_code == jobs.ERROR_GATEWAY_UNAVAILABLE


async def test_direct_rechecks_trading_session_after_session_gate(fetcher_db) -> None:
    """S2：20:54:59 通过初判，SessionGate.wait 跨到 20:55 后必须重新判定禁 D。"""
    await _seed_account(fetcher_db)
    job = await _enqueue_and_claim()
    state = {"now": datetime(2026, 11, 3, 20, 54, 59, tzinfo=CST)}
    gate_state = {"now": 0.0}
    sleeps: list[float] = []

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        state["now"] += timedelta(seconds=seconds)
        gate_state["now"] += seconds

    fetcher = _build_fetcher(
        FakeRegistry(_snapshot()),
        clock=lambda: state["now"],
        sleep=sleep,
    )
    fetcher._session_gate = fetcher_module.SessionGate(  # noqa: SLF001
        20, clock=lambda: gate_state["now"]
    )
    fetcher._session_gate.mark()  # noqa: SLF001 - 模拟刚建过会话，下一会话需等 20s

    async def _gateway_query(_job: jobs.FetchJob) -> fetcher_module.ChannelResult:
        return _no_session()

    def _run_worker(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise AssertionError("跨入交易时段后不得建 D 会话")

    fetcher._gateway_query = _gateway_query  # type: ignore[method-assign]  # noqa: SLF001
    fetcher._run_direct_worker = _run_worker  # type: ignore[method-assign]  # noqa: SLF001
    await fetcher._process(job)  # noqa: SLF001
    assert sleeps == [20.0]
    assert state["now"] >= datetime(2026, 11, 3, 20, 55, tzinfo=CST)
    row = await _job_row(fetcher_db, job.id)
    assert row is not None and row.status == jobs.STATUS_PENDING
    assert row.last_error_code == jobs.ERROR_DEFERRED


async def test_session_gate_serializes_concurrent_waiters() -> None:
    """SessionGate 的 remaining+sleep+mark 必须原子，避免并发同时建会话。"""
    state = {"now": 0.0}
    sleeps: list[float] = []

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        await asyncio.sleep(0)
        state["now"] += seconds

    gate = fetcher_module.SessionGate(20, clock=lambda: state["now"])
    await asyncio.gather(gate.wait(sleep), gate.wait(sleep), gate.wait(sleep))
    # 第一个无需等待，后两个各等满 20s（若未加锁会都看到 0）。
    assert sleeps == [20.0, 20.0]


class _LeaseRedis:
    """owner lease 用最小 Redis 替身（SET NX EX / GET / DELETE）。"""

    def __init__(self) -> None:
        self.data: dict[str, str] = {}

    async def set(
        self, key: str, value: str, *, nx: bool = False, ex: int | None = None  # noqa: ARG002
    ) -> bool:
        if nx and key in self.data:
            return False
        self.data[key] = value
        return True

    async def get(self, key: str) -> str | None:
        return self.data.get(key)

    async def delete(self, key: str) -> None:
        self.data.pop(key, None)


async def test_owner_lease_guarantees_single_instance() -> None:
    """INV-S3-13：双进程只有一个能拿到 owner lease；释放后另一个可接管。"""
    redis = _LeaseRedis()
    first = _build_fetcher(FakeRegistry(_snapshot()), redis=redis)  # type: ignore[arg-type]
    second = _build_fetcher(FakeRegistry(_snapshot()), redis=redis)  # type: ignore[arg-type]
    assert await first._ensure_owner_lease() is True  # noqa: SLF001
    assert await second._ensure_owner_lease() is False  # noqa: SLF001
    await first._release_owner_lease()  # noqa: SLF001
    assert await second._ensure_owner_lease() is True  # noqa: SLF001
