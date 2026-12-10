"""结算单自动拉取进程（设计 §4/§7/§8）。

单实例 ``ProcessBase`` 进程，只做“作业编排”，不承载业务规则：

- 启动预检 DB/Redis/``SETTINGS_ENCRYPTION_KEY``，缺失即拒绝启动；
- 释放过期 lease → 最近 N 个交易日幂等补拉 → 窗口内 claim；
- 双通道（INV-S3-02）：
  - **所有账号先走 G 探测**（trade_gateway 现有 td 会话，Redis request/result，
    短 TTL）：成功即用结果；**只有明确 ``NO_SESSION``** 才允许降级 D；会话存在但
    worker 未就绪（``SESSION_NOT_READY``，drain/重连中）、心跳缺失/超时等网关不可用
    **一律不降级直连**，回 PENDING 重试。这样 active/retained 以及 300s
    INACTIVE_DRAIN 期间的旧会话都优先被 G 命中，不会二次登录互踢；
  - 仅当 G 明确返回 ``NO_SESSION`` 且账号非 active/retained、且处于该 job 的
    精确结算窗口与账号 profile 的 CTP 交易连接窗口内，才走 **D**（短生命周期
    td worker）；inactive 账号在交易时段也允许 D（服务端拉结算），起 D 前记录
    ``inactive direct settlement during trading``；窗口外仍 DEFER；D 起会话前先让
    SessionGate 节流，再重新取 ``datetime.now()`` 做运行态+窗口复核，
    判定失败不建会话（fail-closed）；
- 限流：进程内会话间隔 + 入队 ``next_attempt_at`` 错峰，避免多账号登录风暴；
- 退出：SIGTERM 后不再 claim，等待当前 job 完成（导入事务保护，半写不存在）。

凭证只在 D 通道函数局部解密并立即交给 spawn 子进程；父进程不缓存明文，
日志/作业表只记录 ``account_id``/``error_code``/耗时/字节数（INV-S3-01）。
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import multiprocessing
import queue as queue_module
import shutil
import tempfile
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import select, text

from ..common.beijing_time import CST, now_cst, to_cst
from ..common.crypto import decrypt
from ..common.errors import ValidationError
from ..common.settings import settings
from ..common.trading_calendar import TradingCalendarError, is_trading_day
from ..trading.application.account import (
    AccountRuntimeRegistry,
    AccountRuntimeSnapshot,
)
from ..trading.application.settlement import (
    FetchedSettlementError,
    has_formal_settlement,
    import_fetched_settlement,
)
from ..trading.application.settlement import fetch as job_queue
from ..trading.infrastructure.ctp.adapters import CtpConfig
from ..trading.infrastructure.ctp.ctp_session_profile import (
    CtpSessionProfile,
    ctp_session_profile_or_default,
    next_trade_connection_open,
    trade_connection_allowed,
)
from ..trading.infrastructure.ctp.field_limits import validate_ctp_config
from ..trading.infrastructure.ctp.worker import (
    AUTH_ERROR,
    QUERY_ERROR,
    READY,
    SETTLEMENT_INFO,
    run_ctp_worker,
)
from ..trading.infrastructure.messaging.bus import MessageBus
from ..trading.infrastructure.persistence.database import database
from ..trading.infrastructure.persistence.models import TradeAccount
from .base import ProcessBase

# 与 trade_gateway 只读通道保持一致（同一 Redis 频道/key 约定）。
SETTLEMENT_FETCH_REQUEST_CHANNEL = "settlement.fetch.request"
SETTLEMENT_FETCH_RESULT_KEY = f"{settings.redis_key_prefix}:settlement.fetch.result"
GATEWAY_HEARTBEAT_KEY = f"{settings.redis_key_prefix}:proc:trade_gateway:hb"

CHANNEL_GATEWAY = "gateway"
CHANNEL_DIRECT = "direct"

# 网关明确“本进程当前没有该账号会话”（区别于心跳缺失/超时等 G 不可用）。
# 只作为进程内信号，用于决定是否允许降级 D，绝不写入 job.last_error_code。
GATEWAY_NO_SESSION = "NO_SESSION"

# INV-S3-13：全局单实例 owner lease（Redis SET NX EX + 每轮续租）。
# TTL 必须覆盖“单个 job 的最长处理时间”（G 15s / D READY 30s+查询 15s /
# shutdown grace 90s）再加一个轮询周期，避免处理期间 lease 过期被第二个实例
# 接管；进程崩溃后最多一个 TTL 即自动释放。
OWNER_LEASE_KEY = f"{settings.redis_key_prefix}:settlement.fetch:owner"
_OWNER_LEASE_TTL_SECONDS = 180

_DIRECT_READY_TIMEOUT_SECONDS = 30.0
_DIRECT_QUERY_TIMEOUT_SECONDS = 15.0
_DIRECT_JOIN_SECONDS = 15


class DirectQueryError(RuntimeError):
    """D 通道失败分类（有限枚举报错码，可重试/终态由 job_queue 决定）。"""

    def __init__(self, code: str, message: str | None = None) -> None:
        self.code = code
        super().__init__(f"{code}: {message}" if message else code)


@dataclass(frozen=True)
class ChannelResult:
    """一次拉取的结果（原文只在本进程内存中短暂存在）。"""

    ok: bool = False
    raw_b64: str = ""
    packets: int = 0
    broker_trading_day: str = ""
    error_code: str | None = None
    error_msg: str | None = None
    provider: str = ""
    # DEFERRED 的精确重试时刻（如 CTP 交易连接窗口 20:55 开启）；为空时按
    # 作业窗口截止时间推迟。由 ``_fail_job`` 转成 ``next_attempt_at``。
    retry_at: datetime | None = None

    @classmethod
    def failure(
        cls,
        code: str,
        message: str | None = None,
        *,
        provider: str = "",
        retry_at: datetime | None = None,
    ) -> ChannelResult:
        return cls(
            ok=False,
            error_code=code,
            error_msg=message,
            provider=provider,
            retry_at=retry_at,
        )


@dataclass(frozen=True)
class AccountMeta:
    """claim 时的账号快照（不含明文凭证/客户号）。"""

    account_id: int
    updated_at: datetime
    # 作业执行时一次性读取，供 G/D 通道判定 CTP 交易连接窗口，避免重复查库。
    ctp_session_profile: CtpSessionProfile


def is_trading_session(moment: datetime) -> bool:
    """是否处于日盘/夜盘时段（保守宽窗口）。

    日盘 08:55–15:20（宽于 ``trading/infrastructure/trading_sessions.py`` 的
    08:55–15:05，多出的 15:05–15:20 覆盖中金所国债期货 15:15 收盘及收盘后的
    成交/结算回报）、夜盘 20:55 起、凌晨延续到 02:35。交易时段**不再是** D 通道
    的禁止条件；此函数只用于在 inactive 账号直连拉结算时记录
    ``inactive direct settlement during trading`` 日志。
    """
    local = to_cst(moment)
    minutes = local.hour * 60 + local.minute
    weekday = local.weekday()
    if weekday < 5 and 8 * 60 + 55 <= minutes < 15 * 60 + 20:
        return True
    if weekday < 5 and minutes >= 20 * 60 + 55:
        return True
    # 周二~周六凌晨（周一 00:00 是周日，无夜盘）。
    return bool(weekday in (1, 2, 3, 4, 5) and minutes < 2 * 60 + 35)


def can_use_direct(
    snapshot: AccountRuntimeSnapshot,
    account_id: int,
    moment: datetime,
) -> bool:
    """G 明确 ``NO_SESSION`` 后是否允许降级 D 通道。

    - 运行态不可用 / retained：一律不允许（active 永远在 retained_ids；retained
      说明网关本应持有会话，NO_SESSION 属异常，不能用直连掩盖）；
    - 交易时段不再一刀切禁止：inactive 账号的结算只能由服务端在 job 精确窗口内
      直连拉取；profile 服务窗口与 job 窗口由 ``_direct_query`` 二次复核。
    """
    _ = moment  # 保留签名便于调用方/测试表达同一时刻；判定不再看交易时段。
    if not snapshot.accounts_available:
        return False
    return account_id not in snapshot.retained_ids


class SessionGate:
    """进程内会话节流（默认每 ``interval`` 秒最多建一个 CTP 会话）。

    ``remaining + sleep + mark`` 必须在同一把锁内完成；否则并发 D 作业会同时
    看到剩余 0 秒并各自建立会话，破坏“全局会话间隔”与单实例语义。
    """

    def __init__(self, interval_seconds: float, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._interval = max(0.0, float(interval_seconds))
        self._clock = clock
        self._last: float | None = None
        self._lock = asyncio.Lock()

    def remaining(self) -> float:
        if self._last is None or self._interval <= 0:
            return 0.0
        return max(0.0, self._interval - (self._clock() - self._last))

    def mark(self) -> None:
        self._last = self._clock()

    async def wait(self, sleep: Callable[[float], Any]) -> None:
        async with self._lock:
            delay = self.remaining()
            if delay > 0:
                await sleep(delay)
            self.mark()


class SettlementFetcher(ProcessBase):
    """结算单自动拉取进程。"""

    name = "settlement_fetcher"

    def __init__(
        self,
        *,
        registry: AccountRuntimeRegistry | None = None,
        bus: MessageBus | None = None,
        redis_client: Any = None,
        direct_runner: Callable[..., None] = run_ctp_worker,
        clock: Callable[[], datetime] | None = None,
        sleep: Callable[[float], Any] | None = None,
    ) -> None:
        super().__init__()
        self._registry = registry or AccountRuntimeRegistry()
        self._bus_override = bus
        self._bus: MessageBus | None = bus
        self._client_override = redis_client
        self._direct_runner = direct_runner
        self._clock = clock or now_cst
        self._sleep = sleep or asyncio.sleep
        self._owner = f"{self.name}:{uuid.uuid4().hex[:12]}"
        self._session_gate = SessionGate(
            settings.settlement_fetch_session_interval_seconds
        )
        # INV-S3-13：全局单实例 lease 是否已由本进程持有。
        self._owner_lease_held = False
        # 每日定时入队按“本地自然日”去重（与启动/登录补拉幂等，不重复行）。
        self._last_daily_enqueue_day: date | None = None
        # 进程内按账号串行（防御异常情况下同一账号被并发处理）。
        self._account_locks: dict[int, asyncio.Lock] = {}

    # ---- 基础设施 ----

    def _now(self) -> datetime:
        return self._clock()

    def _redis_client(self) -> Any:
        client = self._client_override or self._redis
        if client is None:
            raise RuntimeError("Redis 客户端未初始化")
        return client

    def _message_bus(self) -> MessageBus:
        if self._bus is None:
            self._bus = self._bus_override or MessageBus()
        return self._bus

    async def _wait_or_stop(self, seconds: float) -> None:
        if seconds <= 0:
            return
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=seconds)
        except TimeoutError:
            return

    # ---- 生命周期 ----

    async def _run(self) -> None:
        await self._preflight()
        try:
            now = self._now()
            await job_queue.release_expired_leases(now=now)
            await self._startup_backfill(now)
            while not self._stop.is_set():
                now = self._now()
                try:
                    await job_queue.release_expired_leases(now=now)
                    await job_queue.close_stale_windows(now=now)
                except Exception as exc:  # noqa: BLE001 - 单轮 DB 异常不退出进程
                    self.logger.warning(
                        "结算单拉取窗口维护失败（下一轮重试）：%s", exc
                    )
                    await self._wait_or_stop(
                        settings.settlement_fetch_poll_seconds
                    )
                    continue
                # 每日定时入队必须在窗口外也执行：DAY_ONLY 无主窗口，若只在
                # 18:30–23:00 内判断，则次日 09:00 的补拉 job 永远不会创建。
                await self._enqueue_daily(now)
                if not job_queue.in_any_window(now):
                    # 窗口外不持有/续租 owner lease，避免 5 分钟睡眠期间过期，
                    # 到窗口开始再竞争（窗口维护是幂等条件 UPDATE，可多实例并行）。
                    await self._sleep_until_window(now)
                    continue
                if not await self._ensure_owner_lease():
                    self.logger.info(
                        "结算单拉取 owner lease 被其它实例持有，本进程等待（不 claim）"
                    )
                    await self._wait_or_stop(settings.settlement_fetch_poll_seconds)
                    continue
                try:
                    await self._drain_once(now)
                except Exception as exc:  # noqa: BLE001 - claim 失败退避，不拖垮进程
                    self.logger.warning(
                        "结算单拉取 claim/处理异常（下一轮重试）：%s", exc
                    )
                await self._wait_or_stop(settings.settlement_fetch_poll_seconds)
        finally:
            await self._release_owner_lease()
        self.logger.info("结算单拉取进程停止：不再 claim 新作业")

    async def _ensure_owner_lease(self) -> bool:
        """获取/续租全局单实例 lease（INV-S3-13）；失败即不 claim。

        Redis ``SET NX EX`` 保证同一时刻只有一个 fetcher 进入 claim；本进程已
        持有时用“读值比较后 SET”续租。Redis 异常按“未持有”处理（fail-closed，
        宁可不跑也不双实例抢会话）。
        """
        client = self._redis_client()
        try:
            if self._owner_lease_held:
                current = await client.get(OWNER_LEASE_KEY)
                if str(current or "") != self._owner:
                    self._owner_lease_held = False
                    return False
                await client.set(
                    OWNER_LEASE_KEY, self._owner, ex=_OWNER_LEASE_TTL_SECONDS
                )
                return True
            acquired = await client.set(
                OWNER_LEASE_KEY,
                self._owner,
                nx=True,
                ex=_OWNER_LEASE_TTL_SECONDS,
            )
        except Exception as exc:  # noqa: BLE001 - Redis 失败不得进入 claim
            self.logger.warning("结算单拉取 owner lease 读写失败（不 claim）：%s", exc)
            return False
        self._owner_lease_held = bool(acquired)
        return self._owner_lease_held

    async def _release_owner_lease(self) -> None:
        """退出时仅在仍持有 lease 时释放，避免误删新实例的锁。"""
        if not self._owner_lease_held:
            return
        self._owner_lease_held = False
        try:
            client = self._redis_client()
            current = await client.get(OWNER_LEASE_KEY)
            if str(current or "") == self._owner:
                await client.delete(OWNER_LEASE_KEY)
        except Exception as exc:  # noqa: BLE001 - 退出清理失败不覆盖退出码
            self.logger.warning("结算单拉取 owner lease 释放失败：%s", exc)

    async def _preflight(self) -> None:
        if not str(settings.settings_encryption_key or "").strip():
            raise RuntimeError(
                "SETTINGS_ENCRYPTION_KEY 缺失：无法解密账号凭证，结算单拉取拒绝启动"
            )
        async with database.session() as session:
            await session.execute(text("SELECT 1"))
        client = self._redis_client()
        if not await client.ping():
            raise RuntimeError("Redis ping 失败：结算单拉取拒绝启动")

    async def _startup_backfill(self, now: datetime) -> None:
        """启动补拉最近 N 个交易日（幂等；非交易日/日历不可用不猜）。"""
        try:
            days = job_queue.recent_trading_days(now=now)
        except TradingCalendarError as exc:
            self.logger.error(
                "skipped_non_trading_day：交易日历不可用，跳过启动补拉（fail-closed）：%s",
                exc,
            )
            return
        if not days:
            return
        account_ids = await self._all_account_ids()
        if not account_ids:
            self.logger.info("启动补拉：无交易账号，跳过")
            return
        for day in days:
            try:
                result = await job_queue.enqueue_many(
                    [int(value) for value in account_ids],
                    day,
                    trigger=job_queue.TRIGGER_RESTART,
                    now=now,
                )
            except TradingCalendarError as exc:
                # 入队内部已按账号 fail-closed 跳过；这里兜底防未来改动把
                # 日历异常冒泡导致进程启动失败。
                self.logger.warning(
                    "启动补拉 day=%s 跳过：交易日历不可用（fail-closed）：%s",
                    day,
                    exc,
                )
                continue
            except Exception as exc:  # noqa: BLE001 - 单日入队失败不拖垮启动
                self.logger.warning(
                    "启动补拉 day=%s 失败（继续其他日期）：%s", day, exc
                )
                continue
            self.logger.info(
                "启动补拉 day=%s candidates=%s written=%s skipped_window=%s "
                "skipped_unsupported=%s",
                day,
                result.candidates,
                result.written,
                result.skipped_window,
                result.skipped_unsupported,
            )

    async def _all_account_ids(self) -> list[int]:
        async with database.session() as session:
            rows = (
                await session.execute(
                    select(TradeAccount.id).order_by(TradeAccount.id)
                )
            ).scalars().all()
        return [int(value) for value in rows if value is not None]

    async def _enqueue_daily(self, now: datetime) -> None:
        """按本地自然日最多一次调度入队（窗口外也执行；失败不标记完成）。

        - 只对 ``is_trading_day(today)`` 为真的自然日入队；
        - 非交易日跳过并标记当天已检查，避免每轮重复查询/刷日志；
        - 日历不可用 ``TradingCalendarError`` fail-closed 并告警，**不**退化为
          仅周末判断，也不标记当天已处理（下一轮重试）；
        - 入队本身按 profile 过滤：SIMNOW_7X24 跳过；inactive 账号也建 job
          （在精确窗口内由 D 通道直连拉取）；
        - 与启动补拉/登录补拉共用 ``ON CONFLICT`` 幂等键，不重复行。
        """
        local = to_cst(now)
        today = local.date()
        if self._last_daily_enqueue_day == today:
            return
        try:
            # 日历缓存过期时可能同步 urlopen（最长 20s），放线程避免阻塞事件循环
            # 与心跳/停止信号。
            trading = await asyncio.to_thread(is_trading_day, today)
        except TradingCalendarError as exc:
            self.logger.error(
                "每日结算入队跳过 day=%s：交易日历不可用（fail-closed，下一轮重试）：%s",
                today,
                exc,
            )
            return
        if not trading:
            # 当天已检查（非交易日）：标记以避免每轮重复查询/刷日志；
            # 日历异常分支不标记，保留下一轮重试。
            self._last_daily_enqueue_day = today
            self.logger.info(
                "每日结算入队跳过 day=%s reason=skipped_non_trading_day", today
            )
            return
        try:
            account_ids = await self._all_account_ids()
        except Exception as exc:  # noqa: BLE001 - DB 异常下一轮重试，不标记完成
            self.logger.warning(
                "每日结算入队读取账号失败（下一轮重试）：%s", exc
            )
            return
        if not account_ids:
            self._last_daily_enqueue_day = today
            self.logger.info(
                "每日结算入队 day=%s candidates=0 written=0 skipped_window=0 "
                "skipped_unsupported=0（无交易账号）",
                today,
            )
            return
        try:
            result = await job_queue.enqueue_many(
                account_ids,
                today,
                trigger=job_queue.TRIGGER_SCHEDULE,
                now=now,
            )
        except Exception as exc:  # noqa: BLE001 - 入队失败下一轮重试，不标记完成
            self.logger.warning(
                "每日结算入队失败 day=%s（下一轮重试）：%s", today, exc
            )
            return
        self._last_daily_enqueue_day = today
        self.logger.info(
            "每日结算入队 day=%s candidates=%s written=%s skipped_window=%s "
            "skipped_unsupported=%s",
            today,
            result.candidates,
            result.written,
            result.skipped_window,
            result.skipped_unsupported,
        )

    async def _sleep_until_window(self, now: datetime) -> None:
        """窗口外睡眠（最多 5 分钟），到最近窗口开始再 claim。"""
        local = to_cst(now)
        candidates: list[datetime] = []
        for day in (local.date(), local.date() + timedelta(days=1)):
            for spec in (job_queue.primary_window(), job_queue.backfill_window()):
                start = datetime.combine(day, spec.start, tzinfo=CST)
                if start > local:
                    candidates.append(start)
        delay = (
            min((moment - local).total_seconds() for moment in candidates)
            if candidates
            else 300.0
        )
        await self._wait_or_stop(min(max(delay, 1.0), 300.0))

    async def _drain_once(self, now: datetime) -> None:
        claimed = await job_queue.claim(
            lease_owner=self._owner,
            limit=settings.settlement_fetch_max_concurrency,
            now=now,
        )
        if not claimed:
            return
        semaphore = asyncio.Semaphore(settings.settlement_fetch_max_concurrency)

        async def _run_job(job: job_queue.FetchJob) -> None:
            async with semaphore:
                await self._process_job(job)

        tasks = [asyncio.create_task(_run_job(job)) for job in claimed]
        if not self._stop.is_set():
            # 正常作业有自己的通道超时（G 15s / D READY 30s + 查询 15s），
            # 不施加 shutdown grace；否则一次正常的慢 job 会被当成停机收尾
            # 取消，留下 CLAIMED 行等 lease 过期（review 顺带项）。
            await asyncio.gather(*tasks)
            return
        try:
            # 仅在收到 SIGTERM 后施加收尾上限（设计 §4：默认 90s，与会话
            # 上限同量级）；超时 job 不写终态，由租约过期回收，避免半写。
            await asyncio.wait_for(
                asyncio.gather(*tasks),
                timeout=float(settings.settlement_fetch_shutdown_grace_seconds),
            )
        except TimeoutError:
            self.logger.warning(
                "结算单作业超过 shutdown grace=%ss，未完成作业由 lease 过期回收",
                settings.settlement_fetch_shutdown_grace_seconds,
            )
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _process_job(self, job: job_queue.FetchJob) -> None:
        # 进程内按账号串行：同一账号即使被异常重复 claim，也不会并发建会话。
        lock = self._account_locks.get(job.account_id)
        if lock is None:
            lock = asyncio.Lock()
            self._account_locks[job.account_id] = lock
        async with lock:
            await self._process_job_locked(job)

    async def _process_job_locked(self, job: job_queue.FetchJob) -> None:
        try:
            await self._process(job)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 单作业异常不得停在 CLAIMED
            self.logger.warning(
                "结算单作业异常 job=%s account=%s：%s（按可重试失败收敛）",
                job.id,
                job.account_id,
                type(exc).__name__,
            )
            try:
                await job_queue.fail(
                    job.id,
                    lease_owner=self._owner,
                    error_code=job_queue.ERROR_NETWORK,
                    error_msg=type(exc).__name__,
                    now=self._now(),
                )
            except Exception as finish_exc:  # noqa: BLE001 - lease 过期会回收
                self.logger.warning(
                    "结算单作业失败写回失败 job=%s：%s", job.id, finish_exc
                )

    async def _process(self, job: job_queue.FetchJob) -> None:
        now = self._now()
        meta = await self._load_account_meta(job.account_id)
        if meta is None:
            await self._cancel(
                job, job_queue.ERROR_ACCOUNT_DELETED, "账号已删除，取消拉取"
            )
            return
        # SIMNOW_7X24 不支持结算拉取：历史遗留 job 可能仍被 claim（旧版入队
        # 未按 profile 跳过），这里读到账号 meta 后直接取消，绝不发起会话。
        if meta.ctp_session_profile is CtpSessionProfile.SIMNOW_7X24:
            await self._cancel(
                job,
                job_queue.ERROR_UNSUPPORTED_PROFILE,
                "账号 CTP 服务窗口 profile 不支持结算拉取",
            )
            return
        # 已有正式单：零会话直接成功。
        if await has_formal_settlement(job.account_id, job.trading_day):
            await job_queue.mark_success(
                job.id,
                lease_owner=self._owner,
                already_present=True,
                now=now,
            )
            self.logger.info(
                "结算单作业已存在正式单 job=%s account=%s day=%s",
                job.id,
                job.account_id,
                job.trading_day,
            )
            return

        snapshot = await self._registry.snapshot(force=True)
        # 先看 accounts_available 再看 known_ids：运行态查询失败时 known_ids 为空，
        # 绝不能把“查询失败”误判成“账号已删除”并写终态 CANCELLED（review）。
        if not snapshot.accounts_available:
            await job_queue.fail(
                job.id,
                lease_owner=self._owner,
                error_code=job_queue.ERROR_GATEWAY_UNAVAILABLE,
                error_msg="账号运行态判定不可用（fail-closed，不建会话）",
                now=now,
            )
            return
        if job.account_id not in snapshot.known_ids:
            await self._cancel(
                job, job_queue.ERROR_ACCOUNT_DELETED, "账号已删除，取消拉取"
            )
            return

        result = await self._fetch(
            job, snapshot=snapshot, profile=meta.ctp_session_profile
        )
        if not result.ok:
            await self._fail_job(job, result, now=self._now())
            return

        # 查询完成到导入前复核账号（INV-S3-11）：删除/变更都不拿旧凭证结果写新账号。
        problem = await self._recheck_account(meta)
        if problem == "deleted":
            await self._cancel(
                job, job_queue.ERROR_ACCOUNT_DELETED, "账号在查询期间被删除"
            )
            return
        if problem == "changed":
            await self._cancel(
                job, job_queue.ERROR_ACCOUNT_CHANGED, "账号在查询期间被修改"
            )
            return

        try:
            raw_bytes = base64.b64decode(result.raw_b64.encode("ascii"), validate=True)
        except Exception:  # noqa: BLE001 - 原文异常按 DECODE_FAILED，不落库
            await job_queue.fail(
                job.id,
                lease_owner=self._owner,
                error_code=job_queue.ERROR_DECODE_FAILED,
                error_msg="网关/worker 返回的原文不是合法 base64",
                now=self._now(),
            )
            return
        try:
            imported = await import_fetched_settlement(
                account_id=job.account_id,
                raw_b64=result.raw_b64,
                trading_day=job.trading_day,
                packets=result.packets or None,
                broker_trading_day=result.broker_trading_day or None,
            )
        except FetchedSettlementError as exc:
            await job_queue.fail(
                job.id,
                lease_owner=self._owner,
                error_code=exc.code,
                error_msg=str(exc),
                now=self._now(),
            )
            if exc.code == job_queue.ERROR_NO_NEW_SETTLEMENT:
                # 柜台尚未生成新结算单是正常等待，不是失败；避免把 INFO 日志
                # 伪装成异常，运维只对真正可重试/终态错误告警。
                self.logger.info(
                    "结算单未生成，等待重试 job=%s account=%s day=%s code=%s",
                    job.id,
                    job.account_id,
                    job.trading_day,
                    exc.code,
                )
            else:
                self.logger.info(
                    "结算单作业分类失败 job=%s account=%s day=%s code=%s",
                    job.id,
                    job.account_id,
                    job.trading_day,
                    exc.code,
                )
            return
        except ValidationError as exc:
            # 未知结算方向等解析契约错误不是网络问题：写 PARSE_FAILED，按队列
            # 单次重试语义收敛终态，绝不再落到 ERROR_NETWORK 无限退避。
            await job_queue.fail(
                job.id,
                lease_owner=self._owner,
                error_code=job_queue.ERROR_PARSE_FAILED,
                error_msg=str(exc),
                now=self._now(),
            )
            self.logger.info(
                "结算单解析失败 job=%s account=%s day=%s code=%s",
                job.id,
                job.account_id,
                job.trading_day,
                job_queue.ERROR_PARSE_FAILED,
            )
            return
        except Exception as exc:  # noqa: BLE001 - DB/导入临时失败按 NETWORK 退避
            await job_queue.fail(
                job.id,
                lease_owner=self._owner,
                error_code=job_queue.ERROR_NETWORK,
                error_msg=type(exc).__name__,
                now=self._now(),
            )
            return

        if imported.get("already_present"):
            await job_queue.mark_success(
                job.id, lease_owner=self._owner, already_present=True, now=self._now()
            )
            return
        await job_queue.mark_success(
            job.id,
            lease_owner=self._owner,
            settlement_id=imported.get("settlement_id"),
            raw_bytes=len(raw_bytes),
            raw_sha256=hashlib.sha256(raw_bytes).hexdigest(),
            now=self._now(),
        )
        self.logger.info(
            "结算单作业成功 job=%s account=%s day=%s bytes=%s provider=%s",
            job.id,
            job.account_id,
            job.trading_day,
            len(raw_bytes),
            result.provider or "-",
        )

    async def _cancel(
        self, job: job_queue.FetchJob, error_code: str, message: str
    ) -> None:
        await job_queue.mark_cancelled(
            job.id,
            lease_owner=self._owner,
            error_code=error_code,
            error_msg=message,
            now=self._now(),
        )
        self.logger.warning(
            "结算单作业取消 job=%s account=%s code=%s", job.id, job.account_id, error_code
        )

    async def _cleanup(self) -> None:
        """关闭 MessageBus 连接（ProcessBase 只负责心跳 Redis）。"""
        if self._bus is not None:
            try:
                await self._bus.close()
            except Exception as exc:  # noqa: BLE001 - 退出清理失败不覆盖退出码
                self.logger.warning("结算单拉取 MessageBus 关闭失败：%s", exc)
        await super()._cleanup()

    # ---- 账号 ----

    async def _load_account_meta(self, account_id: int) -> AccountMeta | None:
        async with database.session() as session:
            row = await session.get(TradeAccount, account_id)
            if row is None:
                return None
            return AccountMeta(
                account_id=int(row.id),
                updated_at=row.updated_at,
                ctp_session_profile=ctp_session_profile_or_default(
                    row.ctp_session_profile
                ),
            )

    async def _recheck_account(self, meta: AccountMeta) -> str | None:
        """删除 → ``deleted``；查询期间被改前台/凭证 → ``changed``。"""
        async with database.session() as session:
            row = await session.get(TradeAccount, meta.account_id)
            if row is None:
                return "deleted"
            if row.updated_at != meta.updated_at:
                return "changed"
        return None

    async def _load_ctp_config(self, account_id: int) -> CtpConfig:
        """读取并解密账号凭证（只在本函数局部存在，旋即交给 spawn 子进程）。"""
        async with database.session() as session:
            row = await session.get(TradeAccount, account_id)
            if row is None:
                raise DirectQueryError(
                    job_queue.ERROR_ACCOUNT_DELETED, "账号不存在"
                )
            try:
                password = decrypt(row.encrypted_password)
                auth_code = (
                    decrypt(row.encrypted_auth_code)
                    if row.encrypted_auth_code
                    else ""
                )
            except Exception as exc:  # noqa: BLE001 - 解密失败必须 fail-closed
                raise DirectQueryError(
                    job_queue.ERROR_CREDENTIAL_INVALID, "账号凭证不可解密"
                ) from exc
            config = CtpConfig(
                broker_id=row.broker_id,
                user_id=row.user_id,
                password=password,
                app_id=row.app_id or "",
                auth_code=auth_code,
                md_front=row.md_front,
                trade_front=row.trade_front,
                # 交易账号必须带账号上下文；结算拉取不会写行情快照。
                account_id=account_id,
                ctp_session_profile=row.ctp_session_profile,
            )
        # 在起 worker 之前校验字段（超长/缺失得到明确分类，而非 worker 内裸异常）。
        validate_ctp_config(config, mode="td")
        return config

    # ---- 双通道 ----

    async def _fetch(
        self,
        job: job_queue.FetchJob,
        *,
        snapshot: AccountRuntimeSnapshot,
        profile: CtpSessionProfile,
    ) -> ChannelResult:
        """G 优先探测，明确 NO_SESSION 才按窗口/运行态决定是否降级 D。

        - G 成功：直接使用结果（active/retained/300s drain 旧会话都命中）；
        - G 其它失败（心跳缺失/超时/查询失败/会话未就绪）：按原分类回 PENDING
          **不降级**；
        - G 明确 NO_SESSION 且 active/retained 账号不在 CTP 交易连接窗口内：
          网关停 td worker 属预期，回 ``DEFERRED`` 并推迟到下一次窗口开启
          （如 18:30 → 20:55），不得判成 GATEWAY_UNAVAILABLE 在窗口前耗尽重试；
        - G 明确 NO_SESSION：非 active/retained 账号可由 D 通道在 job 精确窗口
          内直连（交易时段也允许）；retained 账号 NO_SESSION 属异常，回
          GATEWAY_UNAVAILABLE 等下一次重试（review）。
        """
        result = await self._gateway_query(job)
        if result.ok or result.error_code != GATEWAY_NO_SESSION:
            return result
        # G 探测本身可能等待到跨入交易时段；用当前时刻重新判定。
        moment = self._now()
        if (
            not trade_connection_allowed(profile, moment)
            and (
                snapshot.is_active(job.account_id)
                or snapshot.is_retained(job.account_id)
            )
        ):
            # 2026-11-25 事故：18:30 主窗口开始、夜盘 20:55 才重连 CTP，
            # 窗口开启前的 NO_SESSION 是预期状态；推迟到 20:55 而不是按
            # 60/120/300/600/900/1800 退避，否则 19:09 就耗尽 attempt。
            return self._defer_to_trade_window(
                profile,
                moment,
                "CTP 交易连接窗口未开启（active/retained 账号网关无会话），"
                "推迟到下一窗口",
                provider=CHANNEL_GATEWAY,
            )
        if job.account_id in snapshot.retained_ids:
            return ChannelResult.failure(
                job_queue.ERROR_GATEWAY_UNAVAILABLE,
                "retained 账号网关明确无会话（异常，不降级直连）",
                provider=CHANNEL_GATEWAY,
            )
        if not can_use_direct(snapshot, job.account_id, moment):
            return ChannelResult.failure(
                job_queue.ERROR_DEFERRED,
                "账号运行态不满足直连条件（fail-closed，不建会话）",
                provider=CHANNEL_GATEWAY,
            )
        return await self._direct_query(job, profile=profile)

    def _defer_to_trade_window(
        self,
        profile: CtpSessionProfile,
        now: datetime,
        message: str,
        *,
        provider: str,
    ) -> ChannelResult:
        """窗口未开启：``DEFERRED`` 到下一次交易连接窗口（如夜盘 20:55）。"""
        return ChannelResult.failure(
            job_queue.ERROR_DEFERRED,
            message,
            provider=provider,
            retry_at=next_trade_connection_open(profile, now),
        )

    async def _fail_job(
        self, job: job_queue.FetchJob, result: ChannelResult, *, now: datetime
    ) -> None:
        """失败收敛；``DEFERRED`` 推迟到指定窗口，其余走作业队列表退避。"""
        code = result.error_code or job_queue.ERROR_NETWORK
        delay: int | None = None
        if code == job_queue.ERROR_DEFERRED:
            if result.retry_at is not None:
                # 交易连接窗口未开启：精确推迟到下一次窗口（如 18:30→20:55）。
                target = result.retry_at
                if target.tzinfo is None:
                    target = target.replace(tzinfo=CST)
                current = to_cst(now)
                delay = max(1, int((target - current).total_seconds()))
            else:
                deadline = job.window_deadline
                if deadline.tzinfo is None:
                    deadline = deadline.replace(tzinfo=CST)
                delay = max(1, int((deadline - now).total_seconds()))
        await job_queue.fail(
            job.id,
            lease_owner=self._owner,
            error_code=code,
            error_msg=result.error_msg,
            delay_seconds=delay,
            now=now,
        )
        self.logger.info(
            "结算单作业失败 job=%s account=%s day=%s code=%s provider=%s",
            job.id,
            job.account_id,
            job.trading_day,
            code,
            result.provider or "-",
        )

    async def _gateway_query(self, job: job_queue.FetchJob) -> ChannelResult:
        """G 通道：复用 trade_gateway 现有会话（不建会话、不降级直连）。"""
        client = self._redis_client()
        try:
            alive = bool(await client.exists(GATEWAY_HEARTBEAT_KEY))
        except Exception as exc:  # noqa: BLE001 - Redis 失败按网关不可用
            return ChannelResult.failure(
                job_queue.ERROR_GATEWAY_UNAVAILABLE,
                f"网关心跳读取失败：{type(exc).__name__}",
                provider=CHANNEL_GATEWAY,
            )
        if not alive:
            return ChannelResult.failure(
                job_queue.ERROR_GATEWAY_UNAVAILABLE,
                "trade_gateway 心跳缺失（不降级直连）",
                provider=CHANNEL_GATEWAY,
            )
        request_id = uuid.uuid4().hex
        try:
            await self._message_bus().publish(
                SETTLEMENT_FETCH_REQUEST_CHANNEL,
                {
                    "job_id": str(job.id),
                    "account_id": job.account_id,
                    # 网关/worker 只接受 YYYYMMDD（char[9]），入口固定格式。
                    "trading_day": job_queue.format_ctp_trading_day(job.trading_day),
                    "request_id": request_id,
                },
            )
        except Exception as exc:  # noqa: BLE001 - 发布失败按网关不可用退避
            return ChannelResult.failure(
                job_queue.ERROR_GATEWAY_UNAVAILABLE,
                f"请求发布失败：{type(exc).__name__}",
                provider=CHANNEL_GATEWAY,
            )
        result_key = f"{SETTLEMENT_FETCH_RESULT_KEY}:{job.id}"
        deadline = time.monotonic() + settings.settlement_fetch_gateway_timeout_seconds
        while time.monotonic() < deadline:
            try:
                raw = await client.get(result_key)
            except Exception as exc:  # noqa: BLE001 - Redis 读失败按网关不可用
                return ChannelResult.failure(
                    job_queue.ERROR_GATEWAY_UNAVAILABLE,
                    f"结果读取失败：{type(exc).__name__}",
                    provider=CHANNEL_GATEWAY,
                )
            if raw:
                # TTL 120s 兜底；DEL 失败不影响本次结果。
                with contextlib.suppress(Exception):
                    await client.delete(result_key)
                try:
                    payload = json.loads(raw)
                except json.JSONDecodeError:
                    return ChannelResult.failure(
                        job_queue.ERROR_GATEWAY_UNAVAILABLE,
                        "网关结果不是合法 JSON",
                        provider=CHANNEL_GATEWAY,
                    )
                if str(payload.get("request_id") or "") not in ("", request_id):
                    # 旧作业残留 key：忽略并继续等本次结果（TTL 兜底清理）。
                    continue
                return self._gateway_payload(payload)
            await self._sleep(settings.settlement_fetch_poll_seconds)
        return ChannelResult.failure(
            job_queue.ERROR_GATEWAY_UNAVAILABLE,
            "等待网关结果超时（不降级直连）",
            provider=CHANNEL_GATEWAY,
        )

    def _gateway_payload(self, payload: dict[str, Any]) -> ChannelResult:
        """网关 ``ok`` 仅表示“拿到可导入原文”；EMPTY 由 error_code/kind 区分。"""
        error_code = str(payload.get("error_code") or "").strip()
        if not payload.get("ok") or error_code:
            code = {
                "EMPTY": job_queue.ERROR_EMPTY,
                "TOO_LARGE": job_queue.ERROR_TOO_LARGE,
                "DECODE_FAILED": job_queue.ERROR_DECODE_FAILED,
                # 只把“明确无会话”透传给进程内决策；会话未就绪/其它网关失败
                # 一律 GATEWAY_UNAVAILABLE 回 PENDING，绝不降级直连。
                "NO_SESSION": GATEWAY_NO_SESSION,
                "SESSION_NOT_READY": job_queue.ERROR_GATEWAY_UNAVAILABLE,
            }.get(error_code.upper(), job_queue.ERROR_GATEWAY_UNAVAILABLE)
            return ChannelResult.failure(
                code, error_code or "网关返回失败", provider=CHANNEL_GATEWAY
            )
        raw_b64 = str(payload.get("raw_b64") or "")
        if not raw_b64:
            return ChannelResult.failure(
                job_queue.ERROR_NETWORK,
                "网关返回 ok 但原文为空",
                provider=CHANNEL_GATEWAY,
            )
        return ChannelResult(
            ok=True,
            raw_b64=raw_b64,
            packets=int(payload.get("packets") or 0),
            broker_trading_day=str(payload.get("broker_trading_day") or ""),
            provider=CHANNEL_GATEWAY,
        )

    async def _direct_query(
        self, job: job_queue.FetchJob, *, profile: CtpSessionProfile
    ) -> ChannelResult:
        """D 通道：先按会话间隔节流，再复核运行态/窗口，最后起 worker。

        原实现把节流和读凭证放在二次复核之后，20s 的 ``SessionGate.wait`` 可能
        跨入交易时段（20:54:59 → 20:55:xx）或跨过账号被激活/删除/改凭证；现在
        等完节流后用 ``datetime.now()`` 重新判定，失败绝不建会话（review）。

        窗口复核（2026-11-25 事故）：``trade_connection_allowed`` 为 False
        时直接 ``DEFERRED`` 到下一窗口，**不发** CTP READY 等待（否则 30s 超时
        被误分类成 NETWORK 并继续按窗口内退避耗尽 attempts）。inactive 账号在
        交易时段允许 D，起会话前记录 ``inactive direct settlement during
        trading``；job 的精确结算窗口已关闭时同样 DEFER，不建会话。
        """
        # 先占用会话间隔槽，再复核；否则并发 D 会同时通过复核后各自起会话。
        await self._session_gate.wait(self._sleep)
        snapshot = await self._registry.snapshot(force=True)
        # now 必须在 snapshot 之后取样：snapshot 可能耗时，用旧时刻判定窗口
        # 会漏掉刚跨入的夜盘边界（20:54:59 → 20:55:xx）。
        now = self._now()
        if not snapshot.accounts_available:
            return ChannelResult.failure(
                job_queue.ERROR_GATEWAY_UNAVAILABLE,
                "运行态二次复核不可用（fail-closed，不建会话）",
                provider=CHANNEL_DIRECT,
            )
        if job.account_id not in snapshot.known_ids:
            return ChannelResult.failure(
                job_queue.ERROR_ACCOUNT_DELETED,
                "账号在起会话前被删除",
                provider=CHANNEL_DIRECT,
            )
        if job.account_id in snapshot.retained_ids:
            # 等待期间账号刚被激活/仍有敞口：说明 G 的 NO_SESSION 已过期，
            # 回 PENDING 让下一轮重新 G 探测，绝不再直连。
            return ChannelResult.failure(
                job_queue.ERROR_GATEWAY_UNAVAILABLE,
                "起 D 前复核发现账号已 active/retained（不建直连会话）",
                provider=CHANNEL_DIRECT,
            )
        deadline = job.window_deadline
        if deadline.tzinfo is None:
            deadline = deadline.replace(tzinfo=CST)
        if now >= deadline:
            # claim 后等待（节流/复核）可能跨过 job 的精确结算窗口；窗口外
            # 不再起会话，等窗口关闭扫描收敛。
            return ChannelResult.failure(
                job_queue.ERROR_DEFERRED,
                "结算拉取窗口已关闭，不建立直连会话",
                provider=CHANNEL_DIRECT,
            )
        if not trade_connection_allowed(profile, now):
            # 不在 CTP 交易连接窗口内（如 15:20/18:30）：不建会话、不等 READY，
            # 直接推迟到下一次窗口开启（20:55），避免 NETWORK 超时耗尽 attempts。
            return self._defer_to_trade_window(
                profile,
                now,
                "CTP 交易连接窗口未开启，不建立直连会话",
                provider=CHANNEL_DIRECT,
            )
        if is_trading_session(now):
            # inactive/non-retained 账号在交易时段直连拉结算：G 无会话是预期
            # （网关不为 inactive 账号常连），仍属高风险操作，留明确日志便于
            # 与 trade_gateway 会话时间线对照；不含凭证/PII。
            self.logger.warning(
                "inactive direct settlement during trading account=%s job=%s "
                "window=%s profile=%s",
                job.account_id,
                job.id,
                deadline.isoformat(),
                profile.value,
            )
        # 凭证在复核之后读取：等待期间改凭证时拿到的是最新值；查询后再由
        # ``_recheck_account`` 用 updated_at 兜底取消（INV-S3-11）。
        try:
            config = await self._load_ctp_config(job.account_id)
        except DirectQueryError as exc:
            return ChannelResult.failure(exc.code, str(exc), provider=CHANNEL_DIRECT)
        try:
            message = await asyncio.to_thread(
                self._run_direct_worker,
                config,
                job.trading_day,
            )
        except DirectQueryError as exc:
            return ChannelResult.failure(exc.code, str(exc), provider=CHANNEL_DIRECT)
        except TimeoutError as exc:
            return ChannelResult.failure(
                job_queue.ERROR_NETWORK, f"D 通道超时：{exc}", provider=CHANNEL_DIRECT
            )
        except Exception as exc:  # noqa: BLE001 - worker 启动/崩溃按网络失败
            return ChannelResult.failure(
                job_queue.ERROR_NETWORK,
                f"D 通道异常：{type(exc).__name__}",
                provider=CHANNEL_DIRECT,
            )
        return self._worker_payload(message)

    def _worker_payload(self, message: dict[str, Any]) -> ChannelResult:
        status = str(message.get("status") or "ok")
        if status != "ok":
            code = {
                "empty": job_queue.ERROR_EMPTY,
                "too_large": job_queue.ERROR_TOO_LARGE,
                "decode_failed": job_queue.ERROR_DECODE_FAILED,
            }.get(status, job_queue.ERROR_NETWORK)
            return ChannelResult.failure(code, status, provider=CHANNEL_DIRECT)
        raw_b64 = str(message.get("raw_b64") or "")
        if not raw_b64:
            return ChannelResult.failure(
                job_queue.ERROR_NETWORK,
                "worker 返回 ok 但原文为空",
                provider=CHANNEL_DIRECT,
            )
        return ChannelResult(
            ok=True,
            raw_b64=raw_b64,
            packets=int(message.get("packets") or 0),
            broker_trading_day=str(message.get("trading_day") or ""),
            provider=CHANNEL_DIRECT,
        )

    def _run_direct_worker(self, config: CtpConfig, trading_day: date) -> dict[str, Any]:
        """同步短会话：spawn td worker → READY → query_settlement → 收尾。

        在 ``asyncio.to_thread`` 中执行，避免阻塞心跳/停止信号。
        """
        ctx = multiprocessing.get_context("spawn")
        flow_dir = tempfile.mkdtemp(prefix="ats-settlement-")
        config.flow_dir = flow_dir
        cmd_q: Any = ctx.Queue()
        query_q: Any = ctx.Queue()
        q: Any = ctx.Queue()
        worker = ctx.Process(
            target=self._direct_runner,
            args=(
                q,
                cmd_q,
                config,
                [],
                settings.settlement_fetch_session_lifetime_seconds,
                "td",
            ),
            kwargs={"query_q": query_q},
            name="ctp-settlement-fetch",
            daemon=True,
        )
        worker.start()
        try:
            deadline = time.monotonic() + _DIRECT_READY_TIMEOUT_SECONDS
            ready = False
            auth_error = False
            while time.monotonic() < deadline and worker.is_alive():
                try:
                    item = q.get(timeout=0.2)
                except queue_module.Empty:
                    continue
                if not isinstance(item, dict):
                    continue
                if item.get("type") == READY:
                    ready = True
                    break
                if item.get("type") == AUTH_ERROR:
                    auth_error = True
                    break
            if not ready:
                if auth_error:
                    raise DirectQueryError(
                        job_queue.ERROR_AUTH, "CTP 认证/登录失败"
                    )
                if not worker.is_alive():
                    raise DirectQueryError(
                        job_queue.ERROR_NETWORK,
                        f"worker 提前退出 exitcode={worker.exitcode}",
                    )
                raise DirectQueryError(
                    job_queue.ERROR_NETWORK, "等待 CTP READY 超时"
                )

            request_id = 1
            cmd_q.put(
                {
                    "action": "query_settlement",
                    "values": {
                        "BrokerID": config.broker_id,
                        "InvestorID": config.user_id,
                        # 固定 YYYYMMDD（char[9]），禁止把 ISO 日期原样下发。
                        "TradingDay": job_queue.format_ctp_trading_day(trading_day),
                        "request_id": request_id,
                    },
                }
            )
            query_deadline = time.monotonic() + _DIRECT_QUERY_TIMEOUT_SECONDS
            while time.monotonic() < query_deadline:
                try:
                    item = query_q.get(timeout=0.2)
                except queue_module.Empty:
                    continue
                if not isinstance(item, dict):
                    continue
                if int(item.get("request_id") or 0) not in (0, request_id):
                    continue
                if item.get("type") == QUERY_ERROR:
                    raise DirectQueryError(
                        job_queue.ERROR_NETWORK,
                        f"柜台查询失败 ErrorID={item.get('error_id')}",
                    )
                if item.get("type") == SETTLEMENT_INFO:
                    return item
            raise DirectQueryError(job_queue.ERROR_NETWORK, "结算单查询超时")
        finally:
            if worker.is_alive():
                worker.terminate()
                worker.join(timeout=_DIRECT_JOIN_SECONDS)
            else:
                worker.join(timeout=1)
            shutil.rmtree(flow_dir, ignore_errors=True)


def main() -> None:
    SettlementFetcher().run()


if __name__ == "__main__":
    main()
