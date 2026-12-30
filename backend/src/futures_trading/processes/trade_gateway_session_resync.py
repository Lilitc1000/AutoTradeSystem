"""trade_gateway 会话 resync/预检 mixin：启动预检、账号环境与重启同步调度。

从 ``processes/trade_gateway.py`` 拆出（LF7-D1）。只迁移定义，方法体逐字
保留：启动预检退避、按需 SIM 订阅、账号环境 fail-closed、READY 后的
resync 排程/退避/作废重跑，以及三类柜台查询对齐 epoch 后重新对账。
不定义 ``__init__``/``super()``。
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Coroutine
from datetime import datetime
from typing import Any

from sqlalchemy.exc import SQLAlchemyError

from ..common.account_environment import ENVIRONMENT_LIVE, ENVIRONMENT_SIM
from ..common.market_data_dto import Tick
from ..trading.application.execution import reconcile_status_store
from ..trading.application.execution.broker_sync import apply_broker_snapshot
from ..trading.application.execution.contract_master import (
    SOURCE_CTP,
    parse_ctp_instrument_row,
    upsert_contract_masters,
)
from ..trading.application.execution.reconcile_status import (
    PREFLIGHT_RETRY_SECONDS,
    ReconcileFailureClass,
    classify_reconcile_error,
)
from ..trading.infrastructure.market_data.quote_reader import QuotePurpose, QuoteSnapshotReader
from ..trading.infrastructure.messaging.bus import MessageBus
from ..trading.infrastructure.persistence.database import database
from .trade_gateway_helpers import (
    _current_main_contract,
    _resync_retry_delay,
    _run_startup_preflight,
)
from .trade_gateway_support import GatewaySession

logger = logging.getLogger(__package__ + ".trade_gateway")


class _SessionResyncBase:
    logger: logging.Logger
    _stop: asyncio.Event
    _stopping: bool
    _preflight_ok: bool | None
    _preflight_failures: tuple[tuple[ReconcileFailureClass, str], ...]
    _requested_symbols: set[str]
    _bus: MessageBus | None
    _quote_reader: QuoteSnapshotReader
    _account_environments: dict[int, str]
    _runtime_snapshot: Any
    _resync_tasks: dict[int, asyncio.Task]
    _resync_pending: set[int]
    _resync_retries: dict[int, int]
    _sync_sessions: Callable[..., Coroutine[Any, Any, Any]]
    _refresh_session_orders: Callable[..., Coroutine[Any, Any, Any]]
    _reconcile_session: Callable[..., Coroutine[Any, Any, Any]]
    _recover_protective_orders: Callable[..., Coroutine[Any, Any, Any]]


class SessionResyncMixin(_SessionResyncBase):
    async def _wait_for_preflight(self, *, base_delay: float = PREFLIGHT_RETRY_SECONDS) -> bool:
        """启动预检直到通过或进程停止；失败期间保持 degraded（不建 CTP 会话）。"""
        attempt = 0
        while not self._stop.is_set():
            # Redis 恢复后立即补写上一轮失败状态（不等下个 10/20/30s 周期）。
            await reconcile_status_store.flush_pending_reconcile_status()
            result = await _run_startup_preflight()
            self._preflight_ok = result.ok
            self._preflight_failures = result.failures
            if result.ok:
                await reconcile_status_store.write_preflight_status(result)
                if attempt:
                    self.logger.info("启动预检恢复通过（此前失败 %d 次）", attempt)
                else:
                    self.logger.info("启动预检通过：DB/Redis/关键 schema 可用")
                return True
            attempt += 1
            delay = min(30.0, base_delay * float(2 ** min(attempt - 1, 4)))
            # next_retry_at 必须等于真实 sleep（10/20/30s），P2。
            await reconcile_status_store.write_preflight_status(result, retry_delay_seconds=delay)
            self.logger.error(
                "启动预检失败（第 %d 次，error_class=%s）：%s；%.0fs 后重试，期间不建立 CTP 会话、不放行开仓",
                attempt,
                result.failures[0][0],
                "；".join(message for _cls, message in result.failures),
                delay,
            )
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=delay)
            except TimeoutError:
                continue
        return False

    async def _ensure_symbol(self, symbol: str, account_id: int | None = None) -> None:
        """按需请求 tq_stream 订阅品种（仅 SIM），并等待 reader 读到执行快照。

        LIVE 的 CTP 动态订阅由行情网关负责；此处不预订阅、也不等待 TQ（LIVE 永不
        以 TQ 作为执行行情），由 reader 直接返回 quote_unavailable。
        """
        if self._account_environment(account_id) == ENVIRONMENT_LIVE:
            return
        if symbol in self._requested_symbols:
            return
        self._requested_symbols.add(symbol)
        if self._bus is not None:
            await self._bus.publish(
                "md.subscribe",
                {"symbols": [symbol], "intervals": ["1m", "5m", "15m", "60m"]},
            )
        contract = _current_main_contract(symbol) or None
        for _ in range(20):
            snapshot = self._quote_reader.read_sync(
                environment=ENVIRONMENT_SIM,
                account_id=account_id,
                symbol=symbol,
                contract=contract,
                purpose=QuotePurpose.EXECUTION,
                now=datetime.now(),
            )
            if snapshot.available:
                return
            await asyncio.sleep(0.1)

    def _account_environment(self, account_id: int | None) -> str:
        """账号环境；未同步/未知一律 LIVE（fail-closed）。"""
        if account_id is None:
            return ENVIRONMENT_LIVE
        return self._account_environments.get(int(account_id), ENVIRONMENT_LIVE)

    async def _active_configs(self) -> list[dict[str, Any]]:
        """active ∪ retained 账号配置（W-MA-B）。

        方法名保留给既有调用方/测试；语义已从“仅 active”扩展为“需保留会话的
        账号集合”，每个条目带 ``is_active`` 决定是否接新单。
        """
        from ..trading.application.account import AccountService  # noqa: PLC0415 - 延迟导入 AccountService，避免网关顶层依赖应用层

        configs, self._runtime_snapshot = await AccountService().runtime_configs_with_state()
        # 无 active/retained 账号即无交易会话（fail-closed）；不回退到 .env
        # 的隐式 SimNow 配置，避免无账号归属的报单绕过账号隔离。
        return configs

    async def _account_sync_loop(
        self,
        sessions: dict[int, GatewaySession],
        instruments: dict[str, Any],
        tick_provider: Callable[[str, int | None], Tick | None],
        bus: MessageBus,
    ) -> None:
        while not self._stopping:
            await asyncio.sleep(5)
            try:
                await self._sync_sessions(sessions, instruments, tick_provider, bus)
            except Exception as exc:  # noqa: BLE001 - 同步失败不杀出口
                self.logger.warning("账号会话同步失败: %s", exc)

    def _schedule_resync(
        self,
        account_id: int,
        sessions: dict[int, GatewaySession],
        *,
        delay: float = 0.0,
    ) -> None:
        """worker 重启/断线重连回调 → 排一个重启同步任务（不阻塞消费协程）。

        同步失败/作废后必须按退避重试，不能永久停在
        ``resync_complete=False``；同步进行中又收到 READY 时合并等待，
        旧任务作废后立即重跑（pending 标记）。
        """
        if self._stopping:
            return
        session = sessions.get(account_id)
        if session is None:
            # 首次连接：session 尚未注册，_sync_sessions 会走正常首次对账
            return
        # READY 后的同步任务尚未真正跑起来前，不得沿用旧对账结论/旧投影。
        session.resync_complete = False
        session.reconciled = False
        existing = self._resync_tasks.get(account_id)
        if existing is not None and not existing.done():
            self._resync_pending.add(account_id)
            self.logger.warning("账号 %s 已有重启同步在跑，本轮 READY 合并等待", account_id)
            return
        if existing is not None:
            # 旧任务已结束但回调尚未清理：先移除，避免覆盖新任务
            self._resync_tasks.pop(account_id, None)
        task = asyncio.create_task(self._delayed_resync(session, delay, sessions), name=f"resync-{account_id}")
        self._resync_tasks[account_id] = task

        def _on_resync_done(
            t: asyncio.Task[Any],
            aid: int = account_id,
            table: dict[int, GatewaySession] = sessions,
        ) -> None:
            self._resync_done(aid, table, t)

        task.add_done_callback(_on_resync_done)

    async def _delayed_resync(
        self,
        session: GatewaySession,
        delay: float,
        sessions: dict[int, GatewaySession] | None = None,
    ) -> bool:
        if delay > 0:
            await asyncio.sleep(delay)
        return await self._resync_session(session, sessions=sessions)

    async def _cancel_resync_tasks(self) -> None:
        """统一取消 resync 任务并清理 pending/retries（P2 退出清理）。"""
        self._stopping = True
        tasks = list(self._resync_tasks.values())
        self._resync_tasks.clear()
        self._resync_pending.clear()
        self._resync_retries.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _resync_done(
        self,
        account_id: int,
        sessions: dict[int, GatewaySession],
        task: asyncio.Task,
    ) -> None:
        """同步任务结束：成功清零退避；失败/作废按退避重试或按 pending 立即重跑。"""
        if self._resync_tasks.get(account_id) is task:
            self._resync_tasks.pop(account_id, None)
        if self._stopping:
            return
        ok = False
        if not task.cancelled():
            try:
                ok = bool(task.result())
            except Exception:  # noqa: BLE001 - 任务异常按失败重试
                ok = False
        session = sessions.get(account_id)
        if session is None:
            return
        pending = account_id in self._resync_pending
        self._resync_pending.discard(account_id)
        if ok:
            self._resync_retries.pop(account_id, None)
            return
        # retained 会话仍需重连/重同步（保护单与减仓依赖），不能因非 active 放弃。
        if not session.active and not session.retained:
            return
        if pending:
            # 同步期间又有 READY：旧快照已作废，立即按新会话重跑。
            # 调度变化 → 纠正 next_retry_at（不再显示不存在的退避）。
            self._resync_retries.pop(account_id, None)
            self._reschedule_status_rewrite(account_id, retry_delay_seconds=None)
            self._schedule_resync(account_id, sessions, delay=0)
            return
        count = self._resync_retries.get(account_id, 0) + 1
        self._resync_retries[account_id] = count
        delay = _resync_retry_delay(count)
        self.logger.warning("账号 %s 重启同步失败，%.0fs 后重试（第 %d 次）", account_id, delay, count)
        self._schedule_resync(account_id, sessions, delay=delay)

    def _reschedule_status_rewrite(self, account_id: int, *, retry_delay_seconds: float | None) -> None:
        """调度变化时异步纠正 Redis 里的 next_retry_at（不阻塞回调）。"""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # pragma: no cover - 仅无事件循环的同步调试路径
            return
        loop.create_task(
            reconcile_status_store.rewrite_reconcile_schedule(account_id, retry_delay_seconds=retry_delay_seconds)
        )

    async def _refresh_contract_master(self, session: GatewaySession) -> None:
        """柜台 resync 后刷新 CTP 合约主数据；失败只告警，保留旧主数据且不阻断交易。"""
        snapshot = getattr(session.gateway, "instrument_snapshot", None)
        if not callable(snapshot):
            return
        try:
            rows = await asyncio.to_thread(snapshot)
            records = [
                record
                for row in rows
                if isinstance(row, dict) and (record := parse_ctp_instrument_row(row)) is not None
            ]
            if not records:
                self.logger.warning("账号 %s 柜台合约主数据为空，保留旧主数据", session.account_id)
                return
            count = await upsert_contract_masters(database, records, source=SOURCE_CTP)
            self.logger.info("账号 %s 柜台合约主数据刷新：%d 条（source=%s）", session.account_id, count, SOURCE_CTP)
        except (OSError, RuntimeError, SQLAlchemyError, TypeError, ValueError) as exc:
            self.logger.warning(
                "账号 %s 柜台合约主数据刷新失败（保留旧主数据，不阻断交易）: %s",
                session.account_id,
                exc,
            )

    async def _resync_session(
        self,
        session: GatewaySession,
        *,
        sessions: dict[int, GatewaySession] | None = None,
    ) -> bool:
        """重启同步：fail-closed → 三类查询 → 应用修复 → 重新对账。

        返回 True 表示本地投影已补齐（对账差异不算同步失败）；False 表示
        查询失败或会话又变化，调用方按退避重试，期间保持 fail-closed。

        补拉成交只落 PG（apply_broker_snapshot 不发布 trade.fill），避免策略侧
        重复加仓；查询超时/错误保持阻断（不得当“柜台无数据”放行）。
        """
        # a. 立即撤销旧会话的对账结论，禁止沿用旧 true 放行新单；
        #    保护单依赖本地投影时也必须在同步完成前延后触发。
        session.reconciled = False
        session.resync_complete = False
        if session.resync_failed_since is None:
            session.resync_failed_since = time.monotonic()
        gateway = session.gateway
        target_epoch = int(getattr(gateway, "session_epoch", session.epoch))

        def _still_current() -> bool:
            """会话 epoch 未推进且（若传入 sessions）该 session 仍是当前注册会话。"""
            if int(getattr(gateway, "session_epoch", target_epoch)) != target_epoch:
                return False
            return sessions is None or sessions.get(session.account_id) is session

        # Redis 恢复后，resync 立即补写 pending（不等下一轮对账）。
        await reconcile_status_store.flush_pending_reconcile_status()
        self.logger.warning("账号 %s 会话重建（epoch=%s），开始柜台修复同步", session.account_id, target_epoch)
        try:
            # b. 主动拉取 ReqQryOrder + ReqQryTrade + ReqQryInvestorPosition
            snapshot = await gateway.reconciliation_snapshot()
            # c. 订单快照应用投影；成交快照按 trade_id 幂等补入并重算订单
            stats = await apply_broker_snapshot(snapshot, account_id=session.account_id)
            await self._refresh_session_orders(session)
        except Exception as exc:  # noqa: BLE001 - 查询失败必须保持 fail-closed
            session.reconciled = False
            # next_retry_at 与 _resync_done 的实际退避一致（2/4/8/16/30s）。
            count = int(self._resync_retries.get(session.account_id, 0)) + 1
            await reconcile_status_store.write_reconcile_status(
                None,
                f"重启同步失败: {exc}",
                account_id=session.account_id,
                error_class=classify_reconcile_error(exc),
                retry_delay_seconds=_resync_retry_delay(count),
            )
            self.logger.warning("账号 %s 重启同步失败，继续阻断报单: %s", session.account_id, exc)
            return False
        if not _still_current():
            # 同步期间又重启/断线或会话被替换：本轮快照可能过期，作废等待下一次 READY
            session.reconciled = False
            session.resync_complete = False
            self.logger.warning(
                "账号 %s 同步期间会话再次变化（epoch=%s→%s），本轮作废",
                session.account_id,
                target_epoch,
                getattr(gateway, "session_epoch", "?"),
            )
            return False
        # 快照已对应新会话：先对齐 epoch，再从 resync 路径对账；
        # 普通周期对账不会自行推进 epoch（否则会绕过 resync 门控）。
        session.epoch = target_epoch
        # d. 同步完成后重新对账，只有对账通过才恢复 reconciled=True
        await self._reconcile_session(session, from_resync=True, backfill_stats=stats)
        if not _still_current():
            session.reconciled = False
            session.resync_complete = False
            return False
        # 订单/成交/持仓已补拉并应用修复。reconciled 仍可能为 False
        # （对账差异），但本地投影已可信——保护单必须继续生效。
        # 合约主数据在 resync 成功路径刷新；失败只告警，保留旧主数据、不阻断交易。
        await self._refresh_contract_master(session)
        # 合约刷新最长 15s，期间可能断线/重连（epoch 变化）或会话被替换/关闭；
        # 必须再次复核，否则旧任务会把 resync_complete 重新置 True 并对已变化
        # 会话恢复保护单，与新 resync 重叠。已变化则保持 fail-closed 交由新任务接管。
        if not _still_current():
            session.reconciled = False
            session.resync_complete = False
            self.logger.warning(
                "账号 %s 合约主数据刷新期间会话变化或已关闭（epoch=%s→%s），本轮作废，不恢复保护单",
                session.account_id,
                target_epoch,
                getattr(gateway, "session_epoch", "?"),
            )
            return False
        session.resync_complete = True
        session.resync_failed_since = None
        session.next_resync_wait_log_at = 0.0
        session.resync_stall_alert_at = 0.0
        # 进程可能在 ARMED→TRIGGERED/EXECUTING 后崩溃，重启同步完成
        # 后必须按持仓恢复这些卡住的保护单，否则永久卡死、剩余仓位裸奔。
        await self._recover_protective_orders(session)
        self.logger.info(
            "账号 %s 重启同步完成：订单 %d，成交新增 %d，重复 %d，reconciled=%s",
            session.account_id,
            stats["orders"],
            stats["trades"],
            stats["duplicates"],
            session.reconciled,
        )
        return True
