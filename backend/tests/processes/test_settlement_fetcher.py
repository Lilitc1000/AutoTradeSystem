"""结算单拉取进程。

覆盖：
- 窗口边界：窗口外不 claim、非交易日不建 job、日历不可用 fail-closed；
- 30 账号入队错峰 + 进程内会话间隔（默认 20s）；
- 双通道归属：active/retained 只走 G；inactive 在精确窗口内可走 D（含交易
  时段）；job 窗口/CTP 服务窗口外仍 DEFER；起 D 前二次复核；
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
from futures_trading.trading.application.account.runtime import AccountRuntimeSnapshot
from futures_trading.trading.application.settlement import fetch as jobs
from futures_trading.trading.application.settlement import import_service as settlement_module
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


async def _job_row(db, job_id: int) -> models.SettlementFetchJob | None:
    async with db.session() as db_session:
        return await db_session.get(models.SettlementFetchJob, job_id)


async def _settlements(db) -> list[models.Settlement]:
    async with db.session() as db_session:
        return list(
            (await db_session.execute(select(models.Settlement))).scalars().all()
        )


async def _jobs(db) -> list[models.SettlementFetchJob]:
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
    # 中金所国债期货 15:15 收盘：15:05–15:20 仍属交易时段（仅用于 D 日志标记）。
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


def test_can_use_direct_allows_non_retained_in_trading_session() -> None:
    # 非 active/retained 且非交易时段：G 明确 NO_SESSION 后允许 D。
    assert fetcher_module.can_use_direct(_snapshot(), 1, EVENING) is True
    # active/retained 一定有网关会话；NO_SESSION 属异常，不降级。
    assert fetcher_module.can_use_direct(_snapshot(active=(1,)), 1, EVENING) is False
    assert (
        fetcher_module.can_use_direct(_snapshot(retained=(2,), known=(1, 2)), 2, EVENING)
        is False
    )
    # 非 active/retained 在交易时段：允许 D（inactive 结算由服务端拉取）。
    assert fetcher_module.can_use_direct(_snapshot(), 1, TRADING_TIME) is True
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
    """周六补拉最近交易日：周五目标日的补拉窗口在周一，不排到周六。"""
    await _seed_account(fetcher_db)
    saturday = datetime(2026, 11, 7, 10, 0, tzinfo=CST)
    fetcher = _build_fetcher(FakeRegistry(_snapshot()), clock=lambda: saturday)
    await fetcher._startup_backfill(saturday)  # noqa: SLF001
    async with fetcher_db.session() as db_session:
        rows = list(
            (await db_session.execute(select(models.SettlementFetchJob))).scalars().all()
        )
    # 只为周五目标日提前建周一补拉 job，不为周六本身建 job。
    assert [row.trading_day for row in rows] == [date(2026, 11, 6)]
    assert rows[0].window_deadline == datetime(2026, 11, 9, 9, 20, tzinfo=CST)


async def test_startup_backfill_skips_simnow_and_includes_inactive(
    fetcher_db, caplog: pytest.LogCaptureFixture
) -> None:
    await _seed_account(fetcher_db, 1, is_active=True)
    await _seed_account(
        fetcher_db, 2, is_active=True, ctp_session_profile="SIMNOW_7X24"
    )
    await _seed_account(fetcher_db, 3)  # inactive STANDARD：也要建 job
    fetcher = _build_fetcher(FakeRegistry(_snapshot(known=(1, 2, 3))))
    caplog.set_level("INFO")
    await fetcher._startup_backfill(WINDOW_START)  # noqa: SLF001
    async with fetcher_db.session() as db_session:
        rows = list(
            (await db_session.execute(select(models.SettlementFetchJob))).scalars().all()
        )
    assert rows and {row.account_id for row in rows} == {1, 3}
    messages = [record.message for record in caplog.records]
    assert any("skipped_unsupported=" in message for message in messages)
    assert not any("skipped_inactive" in message for message in messages)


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


async def test_startup_backfill_survives_enqueue_calendar_error(
    fetcher_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """启动补拉期间 plan 的日历异常不得冒泡；跳过且不写 job。"""
    await _seed_account(fetcher_db)

    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise TradingCalendarError("calendar unavailable")

    monkeypatch.setattr(jobs, "next_trading_day", _boom)
    fetcher = _build_fetcher(FakeRegistry(_snapshot()), clock=lambda: WINDOW_START)
    await fetcher._startup_backfill(WINDOW_START)  # noqa: SLF001
    async with fetcher_db.session() as db_session:
        assert (
            await db_session.execute(select(models.SettlementFetchJob))
        ).scalars().all() == []


async def test_startup_backfill_continues_when_enqueue_raises(
    fetcher_db,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """单日 enqueue_many 异常不拖垮启动补拉，其余交易日继续尝试。"""
    await _seed_account(fetcher_db)
    calls: list[date] = []

    async def _boom(*args: Any, **_kwargs: Any) -> Any:
        calls.append(args[1])
        raise RuntimeError("db down")

    monkeypatch.setattr(fetcher_module.job_queue, "enqueue_many", _boom)
    fetcher = _build_fetcher(FakeRegistry(_snapshot()), clock=lambda: WINDOW_START)
    caplog.set_level("WARNING")
    await fetcher._startup_backfill(WINDOW_START)  # noqa: SLF001
    assert calls  # 未被首个交易日异常中断
    messages = [record.message for record in caplog.records]
    assert any("失败（继续其他日期）" in message for message in messages)


# ---------------------------------------------------------------- 每日定时入队


def _local(day: int, hour: int, minute: int) -> datetime:
    return datetime(2026, 11, day, hour, minute, tzinfo=CST)


async def test_daily_enqueue_once_per_local_day(
    fetcher_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同一本地自然日只查/写一次（启动补拉之外的每日调度）。"""
    await _seed_account(fetcher_db, 1, is_active=True)
    calls: list[datetime] = []
    original = jobs.enqueue_many

    async def _spy(*args: Any, **kwargs: Any) -> Any:
        calls.append(kwargs.get("now"))
        return await original(*args, **kwargs)

    monkeypatch.setattr(jobs, "enqueue_many", _spy)
    monkeypatch.setattr(fetcher_module, "is_trading_day", lambda _day: True)
    fetcher = _build_fetcher(FakeRegistry(_snapshot()), clock=lambda: _local(3, 8, 19))

    await fetcher._enqueue_daily(_local(3, 8, 19))  # noqa: SLF001
    await fetcher._enqueue_daily(_local(3, 16, 30))  # noqa: SLF001
    assert len(calls) == 1
    assert len(await _jobs(fetcher_db)) == 1
    assert fetcher._last_daily_enqueue_day == date(2026, 11, 3)  # noqa: SLF001


async def test_daily_enqueue_runs_again_on_next_local_day(
    fetcher_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seed_account(fetcher_db, 1, is_active=True)
    calls: list[datetime] = []
    original = jobs.enqueue_many

    async def _spy(*args: Any, **kwargs: Any) -> Any:
        calls.append(kwargs.get("now"))
        return await original(*args, **kwargs)

    monkeypatch.setattr(jobs, "enqueue_many", _spy)
    monkeypatch.setattr(fetcher_module, "is_trading_day", lambda _day: True)
    fetcher = _build_fetcher(FakeRegistry(_snapshot()))

    await fetcher._enqueue_daily(_local(3, 8, 19))  # noqa: SLF001
    await fetcher._enqueue_daily(_local(4, 8, 19))  # noqa: SLF001
    assert len(calls) == 2
    rows = await _jobs(fetcher_db)
    assert {row.trading_day for row in rows} == {
        date(2026, 11, 3),
        date(2026, 11, 4),
    }


async def test_daily_enqueue_non_trading_day_marks_checked_without_job(
    fetcher_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """非交易日不入队但标记当天已检查，避免每轮重复查询/刷日志。"""
    await _seed_account(fetcher_db, 1, is_active=True)
    trading = {"ok": False}
    monkeypatch.setattr(
        fetcher_module, "is_trading_day", lambda _day: trading["ok"]
    )
    fetcher = _build_fetcher(FakeRegistry(_snapshot()))

    await fetcher._enqueue_daily(_local(3, 8, 19))  # noqa: SLF001
    assert await _jobs(fetcher_db) == []
    assert fetcher._last_daily_enqueue_day == date(2026, 11, 3)  # noqa: SLF001

    # 同日即使日历恢复也不再查询/入队（已标记已检查）。
    trading["ok"] = True
    await fetcher._enqueue_daily(_local(3, 8, 20))  # noqa: SLF001
    assert await _jobs(fetcher_db) == []


async def test_daily_enqueue_calendar_unavailable_fail_closed_not_marked(
    fetcher_db,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await _seed_account(fetcher_db, 1, is_active=True)

    def _boom(_day: Any) -> bool:
        raise TradingCalendarError("calendar unavailable")

    monkeypatch.setattr(fetcher_module, "is_trading_day", _boom)
    caplog.set_level("INFO")
    fetcher = _build_fetcher(FakeRegistry(_snapshot()))

    await fetcher._enqueue_daily(_local(3, 8, 19))  # noqa: SLF001
    assert await _jobs(fetcher_db) == []
    assert fetcher._last_daily_enqueue_day is None  # noqa: SLF001
    assert any("fail-closed" in record.message for record in caplog.records)


async def test_daily_enqueue_day_only_at_0819_creates_next_day_window(
    fetcher_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DAY_ONLY 08:19 启动：必须创建次日 09:00–09:30 job（不依赖 18:30 主窗）。"""
    await _seed_account(
        fetcher_db, 1, is_active=True, ctp_session_profile="DAY_ONLY"
    )
    monkeypatch.setattr(fetcher_module, "is_trading_day", lambda _day: True)
    fetcher = _build_fetcher(FakeRegistry(_snapshot()))
    now = _local(3, 8, 19)

    await fetcher._enqueue_daily(now)  # noqa: SLF001
    rows = await _jobs(fetcher_db)
    assert len(rows) == 1
    row = rows[0]
    assert row.trading_day == date(2026, 11, 3)
    assert row.ctp_session_profile == "DAY_ONLY"
    assert row.trigger == jobs.TRIGGER_SCHEDULE
    assert row.window_deadline == datetime(2026, 11, 4, 9, 30, tzinfo=CST)
    assert datetime(2026, 11, 4, 9, 0, tzinfo=CST) <= row.next_attempt_at
    assert row.next_attempt_at <= row.window_deadline


async def test_daily_enqueue_runs_outside_global_window(
    fetcher_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """窗口外（12:00）也要入队；不能因不在 18:30–23:00 就跳过。"""
    await _seed_account(fetcher_db, 1, is_active=True)
    monkeypatch.setattr(fetcher_module, "is_trading_day", lambda _day: True)
    fetcher = _build_fetcher(FakeRegistry(_snapshot()))
    noon = _local(3, 12, 0)
    assert jobs.in_any_window(noon) is False

    await fetcher._enqueue_daily(noon)  # noqa: SLF001
    rows = await _jobs(fetcher_db)
    assert len(rows) == 1
    assert rows[0].window_deadline == datetime(2026, 11, 3, 23, 0, tzinfo=CST)


async def test_run_enqueues_daily_before_window_check(
    fetcher_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """主循环顺序：窗口维护 → 每日入队 → 判断 in_any_window。"""
    await _seed_account(fetcher_db, 1, is_active=True)
    monkeypatch.setattr(fetcher_module, "is_trading_day", lambda _day: True)
    fetcher = _build_fetcher(FakeRegistry(_snapshot()), clock=lambda: _local(3, 12, 0))
    observed: dict[str, bool] = {}

    async def _noop_preflight() -> None:
        return None

    async def _noop_maintenance(*, now: datetime) -> int:  # noqa: ARG001
        return 0

    def _in_window(_now: datetime) -> bool:
        observed["daily_done"] = (
            fetcher._last_daily_enqueue_day  # noqa: SLF001
            == date(2026, 11, 3)
        )
        return False

    async def _sleep_until_window(_now: datetime) -> None:
        fetcher._stop.set()  # noqa: SLF001

    monkeypatch.setattr(fetcher, "_preflight", _noop_preflight)
    monkeypatch.setattr(jobs, "release_expired_leases", _noop_maintenance)
    monkeypatch.setattr(jobs, "close_stale_windows", _noop_maintenance)
    monkeypatch.setattr(jobs, "in_any_window", _in_window)
    monkeypatch.setattr(fetcher, "_sleep_until_window", _sleep_until_window)

    await fetcher._run()  # noqa: SLF001
    assert observed.get("daily_done") is True
    assert len(await _jobs(fetcher_db)) == 1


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


async def test_trading_session_allows_direct_for_inactive(fetcher_db) -> None:
    """inactive STANDARD 在交易时段（21:30）G 明确 NO_SESSION 后允许 D。"""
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
        return fetcher_module.ChannelResult(ok=True, raw_b64=RAW, provider="direct")

    fetcher._gateway_query = _gateway_query  # type: ignore[method-assign]  # noqa: SLF001
    fetcher._direct_query = _direct_query  # type: ignore[method-assign]  # noqa: SLF001
    result = await fetcher._fetch(  # noqa: SLF001
        job, snapshot=_snapshot(), profile=CtpSessionProfile.STANDARD
    )
    assert result.ok and result.provider == fetcher_module.CHANNEL_DIRECT
    assert called == ["gateway", "direct"]


@pytest.mark.parametrize(
    ("moment", "day", "deadline"),
    [
        # 331 类 inactive STANDARD：STANDARD 次日补拉窗口 08:55–09:20。
        (
            datetime(2026, 11, 3, 9, 0, tzinfo=CST),
            date(2026, 11, 2),
            datetime(2026, 11, 3, 9, 20, tzinfo=CST),
        ),
        # STANDARD 主窗口 20:55–23:00（夜盘交易时段起点）。
        (
            datetime(2026, 11, 3, 20, 55, tzinfo=CST),
            date(2026, 11, 3),
            datetime(2026, 11, 3, 23, 0, tzinfo=CST),
        ),
    ],
)
async def test_inactive_standard_direct_in_exact_window(
    fetcher_db,
    moment: datetime,
    day: date,
    deadline: datetime,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """inactive STANDARD 在 09:00 / 20:55 的 job 窗口内可起 D 直连。"""
    await _seed_account(fetcher_db)
    job = _job(day=day, deadline=deadline)
    fetcher = _build_fetcher(FakeRegistry(_snapshot()), clock=lambda: moment)

    async def _load_config(account_id: int) -> SimpleNamespace:
        return SimpleNamespace(broker_id="9999", user_id=f"u-{account_id}")

    def _run_worker(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {
            "status": "ok",
            "raw_b64": RAW,
            "trading_day": day.strftime("%Y%m%d"),
            "packets": 1,
        }

    monkeypatch.setattr(fetcher, "_load_ctp_config", _load_config)
    monkeypatch.setattr(fetcher, "_run_direct_worker", _run_worker)
    caplog.set_level("INFO")
    result = await fetcher._direct_query(  # noqa: SLF001
        job, profile=CtpSessionProfile.STANDARD
    )
    assert result.ok and result.provider == fetcher_module.CHANNEL_DIRECT
    assert any(
        "inactive direct settlement during trading" in record.message
        for record in caplog.records
    )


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
    await _seed_account(fetcher_db)  # inactive STANDARD：窗口内允许 D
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


async def test_gateway_previous_day_is_no_new_then_window_close_is_empty(
    fetcher_db,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """无交易日柜台返回上一交易日单：窗口内 PENDING(NO_NEW)，补拉结束 EMPTY。

    修复前该响应记 DATE_MISMATCH，反复重试到 attempts 上限后 EXHAUSTED；
    现在按“无新结算单”处理，不写结算行、不误判失败。STANDARD 主窗过窗先
    扩展到下一交易日补拉窗口，补拉窗口结束才落 EMPTY。
    """
    await _seed_account(fetcher_db, is_active=True)
    job = await _enqueue_and_claim()
    fetcher = _build_fetcher(
        FakeRegistry(_snapshot(active=(1,))), clock=lambda: CLAIM_NOW
    )
    old_text = (
        "日期 Date：20261102\n"
        "资金状况 Account Summary\n"
        "客户权益 Client Equity：             1000000.00\n"
    )
    raw_b64 = base64.b64encode(old_text.encode("gbk")).decode("ascii")

    async def _gateway_query(_job: jobs.FetchJob) -> fetcher_module.ChannelResult:
        return fetcher_module.ChannelResult(
            ok=True,
            raw_b64=raw_b64,
            packets=1,
            provider=fetcher_module.CHANNEL_GATEWAY,
        )

    fetcher._gateway_query = _gateway_query  # type: ignore[method-assign]  # noqa: SLF001
    await fetcher._process(job)  # noqa: SLF001
    row = await _job_row(fetcher_db, job.id)
    assert row is not None and row.status == jobs.STATUS_PENDING
    assert row.last_error_code == jobs.ERROR_NO_NEW_SETTLEMENT
    assert "上一交易日" in (row.last_error_msg or "")
    assert "结算单未生成，等待重试" in caplog.text
    assert "结算单作业分类失败" not in caplog.text
    assert await _settlements(fetcher_db) == []

    result = await jobs.close_stale_windows(
        now=datetime(2026, 11, 3, 23, 0, 1, tzinfo=CST)
    )
    assert result == {"empty": 0, "exhausted": 0}
    row = await _job_row(fetcher_db, job.id)
    assert row is not None and row.status == jobs.STATUS_PENDING
    assert row.window_deadline == datetime(2026, 11, 4, 9, 20, tzinfo=CST)

    result = await jobs.close_stale_windows(
        now=datetime(2026, 11, 4, 9, 20, 1, tzinfo=CST)
    )
    assert result == {"empty": 1, "exhausted": 0}
    row = await _job_row(fetcher_db, job.id)
    assert row is not None and row.status == jobs.STATUS_EMPTY
    assert row.last_error_code == jobs.ERROR_NO_NEW_SETTLEMENT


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

    D 通道在交易时段也允许（inactive 结算由服务端拉取），这里直接验证凭证
    读取与分类，不依赖 ``_process`` 的窗口路径。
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


async def test_process_cancels_simnow_7x24_pending_job_without_session(fetcher_db) -> None:
    """真实 PENDING job 落到 SIMNOW_7X24 账号后直接 CANCELLED，不发起会话。"""
    await _seed_account(fetcher_db, ctp_session_profile="SIMNOW_7X24")
    job = await _enqueue_and_claim()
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


async def test_import_validation_error_is_parse_failed_not_network(
    fetcher_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """导入阶段未知结算方向等 ValidationError → PARSE_FAILED，不再落 NETWORK。

    PARSE_FAILED 属队列“最多重试 1 次”语义：首次失败回 PENDING 并记录该码，
    第二次失败即 EXHAUSTED，不按网络错误持续退避。
    """
    from futures_trading.common.errors import ValidationError

    await _seed_account(fetcher_db)
    job = await _enqueue_and_claim()
    fetcher = _build_fetcher(FakeRegistry(_snapshot()))

    async def _fetch(
        _job: jobs.FetchJob, **_kwargs: Any
    ) -> fetcher_module.ChannelResult:
        return fetcher_module.ChannelResult(ok=True, raw_b64=RAW, provider="gateway")

    async def _boom(**_kwargs: Any) -> Any:
        raise ValidationError("未知结算方向: 'X'")

    monkeypatch.setattr(fetcher, "_fetch", _fetch)
    monkeypatch.setattr(fetcher_module, "import_fetched_settlement", _boom)
    await fetcher._process(job)

    row = await _job_row(fetcher_db, job.id)
    assert row is not None
    assert row.last_error_code == jobs.ERROR_PARSE_FAILED
    assert row.last_error_code != jobs.ERROR_NETWORK
    assert row.status == jobs.STATUS_PENDING
    assert await _settlements(fetcher_db) == []
    # 第 2 次尝试不再回 PENDING，而是终态 EXHAUSTED。
    status, _backoff = jobs._decide_failure(
        _job(attempts=2),
        jobs.ERROR_PARSE_FAILED,
        current=CLAIM_NOW,
    )
    assert status == jobs.STATUS_EXHAUSTED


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
    """进程内两次 D 会话建立间隔 ≥ settlement_fetch_session_interval。"""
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


# ---------------------------------------------------------------- review 记录


async def test_runtime_unavailable_is_retryable_not_account_deleted(fetcher_db) -> None:
    """运行态查询失败（known_ids 为空）不得当成 ACCOUNT_DELETED 终态。"""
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
    """非 retained（可能处于 300s drain）账号 G 成功时绝不 D。"""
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
    """只有网关明确 NO_SESSION 才允许降级 D。"""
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
    """网关心跳缺失/超时/查询失败回 PENDING，不降级 D。"""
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
    """交易连接窗口内的 active/retained NO_SESSION 属异常，不能直连掩盖。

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


async def test_direct_rechecks_service_window_after_session_gate(fetcher_db) -> None:
    """15:19:59 通过初判，SessionGate.wait 跨到 15:20 后服务窗口关闭 → DEFER。"""
    await _seed_account(fetcher_db)
    job = _job()
    state = {"now": datetime(2026, 11, 3, 15, 19, 59, tzinfo=CST)}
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

    def _run_worker(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise AssertionError("跨出服务窗口后不得建 D 会话")

    fetcher._run_direct_worker = _run_worker  # type: ignore[method-assign]  # noqa: SLF001
    result = await fetcher._direct_query(  # noqa: SLF001
        job, profile=CtpSessionProfile.STANDARD
    )
    assert sleeps == [20.0]
    assert state["now"] >= datetime(2026, 11, 3, 15, 20, tzinfo=CST)
    assert result.error_code == jobs.ERROR_DEFERRED
    assert result.retry_at == datetime(2026, 11, 3, 20, 55, tzinfo=CST)


async def test_active_account_never_uses_direct_in_trading_session() -> None:
    """1690 类 active STANDARD：交易时段 G NO_SESSION 也只走 G，不降级 D。"""
    job = _job(account_id=1690)
    snapshot = _snapshot(active=(1690,), known=(1690,))
    fetcher = _build_fetcher(FakeRegistry(snapshot), clock=lambda: TRADING_TIME)

    async def _gateway_query(_job: jobs.FetchJob) -> fetcher_module.ChannelResult:
        return _no_session()

    async def _direct_query(
        _job: jobs.FetchJob, **_kwargs: Any
    ) -> fetcher_module.ChannelResult:
        raise AssertionError("active 账号不得直连")

    fetcher._gateway_query = _gateway_query  # type: ignore[method-assign]  # noqa: SLF001
    fetcher._direct_query = _direct_query  # type: ignore[method-assign]  # noqa: SLF001
    result = await fetcher._fetch(  # noqa: SLF001
        job, snapshot=snapshot, profile=CtpSessionProfile.STANDARD
    )
    assert result.error_code == jobs.ERROR_GATEWAY_UNAVAILABLE


async def test_same_account_jobs_are_serialized() -> None:
    """同一账号即使被重复 claim，进程内也不并发建会话。"""
    fetcher = _build_fetcher(FakeRegistry(_snapshot()))
    active = 0
    peak = 0
    order: list[int] = []

    async def _process(job: jobs.FetchJob) -> None:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        order.append(job.id)
        await asyncio.sleep(0.05)
        active -= 1

    fetcher._process = _process  # type: ignore[method-assign]  # noqa: SLF001
    await asyncio.gather(
        fetcher._process_job(_job(job_id=1, account_id=331)),  # noqa: SLF001
        fetcher._process_job(_job(job_id=2, account_id=331)),  # noqa: SLF001
    )
    assert peak == 1
    assert sorted(order) == [1, 2]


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
