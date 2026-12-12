"""trade_gateway：交易出口进程（M3-e2）——**单一 CTP 交易连接**。

为什么独立成进程（方案 C）：
- 手动下单（前端）与策略信号（strategy_core）都经 Redis `trade.order`
  频道进来，由 ExecutionService 统一执行——同一条链路（追单/滑点/风控），
  手动单不是二等公民
- 只有一个 td 连接（SimNow 并发限制下必须），策略进程崩溃不影响交易
  出口（挂单/持仓状态存活——7×24 无人值守的关键分层）
- 成交回报由 CtpTradeGateway 自动发 `trade.fill`（strategy_core 消费）
- 执行结果另发 `trade.order.status`（新频道）供前端追踪手动单

行情：只订阅 md.bar.* 缓存最新 bar 作为定价基准（不做聚合——那是
md_gateway 的职责）。

--dry-run：不连 CTP，只消费指令并打印（验证总线链路/调试，不占连接）。
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import time
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast
from uuid import uuid4

import redis as redis_sync
from sqlalchemy import select

from ..common.account_environment import ENVIRONMENT_LIVE
from ..common.errors import ValidationError
from ..common.instrument_registry import get_instrument, known_symbols
from ..common.market_data_dto import Tick
from ..common.order_dto import OrderCommand
from ..common.risk_severity import RiskSeverity
from ..common.settings import settings
from ..common.types import ZERO
from ..trading.application.account import effective_environment
from ..trading.application.execution import reconciliation_service
from ..trading.application.execution.manual_close_runner import ManualCloseRunner
from ..trading.application.execution.order_outbox_consumer import (
    consume_cancels,
    consume_orders,
)
from ..trading.application.execution.order_outbox_dispatch import outbox_dispatch_loop
from ..trading.application.execution.order_projection import (
    persist_order_record,
)
from ..trading.application.execution.outbox_consumer_support import (
    CANCEL_CHANNEL,
    ORDER_CHANNEL,
    QUOTE_UNAVAILABLE,
    ExecutionQuoteDenial,
    deny_order_by_margin,
    deny_order_by_permission,
    deny_order_by_quote,
    symbol_of,
)
from ..trading.application.execution.reconcile_status import ReconcileFailureClass
from ..trading.application.execution.reconciliation import broker_scope_totals
from ..trading.application.risk_protection import (
    AUTO_CANCEL_SOURCE_FILL_SNAPSHOT,
    cancel_flat_armed_protectives,
    data_unavailable_denial,
    sync_armed_protective_quantities,
)
from ..trading.infrastructure.ctp.ctp_session_profile import (
    ctp_session_profile_or_default,
    next_ctp_service_open,
    trade_connection_allowed,
)
from ..trading.infrastructure.ctp.field_limits import validate_ctp_config
from ..trading.infrastructure.market_data.quote_reader import (
    QuotePurpose,
    QuoteSnapshot,
    QuoteSnapshotReader,
    QuoteUnavailableReason,
)
from ..trading.infrastructure.messaging.bus import MessageBus
from ..trading.infrastructure.persistence.database import database
from ..trading.infrastructure.persistence.models import (
    AuditLog,
    Order,
    RiskEvent,
    TradeAccount,
)
from .base import ProcessBase
from .trade_gateway_guards import (
    _order_permission_denied,
    _order_quote_check,
    _reject_order,
    _reserve_order,
)
from .trade_gateway_helpers import (
    INACTIVE_DRAIN_SECONDS,
    PROTECTIVE_LOG_INTERVAL_SECONDS,
    ROLL_LOOP_INTERVAL_SECONDS,
    ROLL_PRICE_LIMIT_BAND,
    SETTLEMENT_FETCH_MAX_INFLIGHT,
    _current_main_contract,
    _normalize_contract,
    _tick_from_payload,
)
from .trade_gateway_margin import _instance_position, _order_margin_check
from .trade_gateway_protective_execute import ProtectiveExecuteMixin
from .trade_gateway_protective_recovery import ProtectiveRecoveryMixin
from .trade_gateway_protective_trigger import ProtectiveTriggerMixin
from .trade_gateway_reconcile import ReconcileMixin
from .trade_gateway_session_resync import SessionResyncMixin
from .trade_gateway_settlement_fetch import SettlementFetchMixin
from .trade_gateway_support import (
    GatewaySession,
    _AccountRouter,
    _ensure_not_locked,
    _ScopedBus,
)

logger = logging.getLogger(__name__)


class TradeGateway(
    SettlementFetchMixin,
    ReconcileMixin,
    SessionResyncMixin,
    ProtectiveExecuteMixin,
    ProtectiveRecoveryMixin,
    ProtectiveTriggerMixin,
    ProcessBase,
):
    """交易出口：订阅 trade.order → ExecutionService → CTP（单连接 + 账号热切换）。"""

    name = "trade_gateway"

    def __init__(self, symbols: list[str], *, dry_run: bool = False) -> None:
        super().__init__()
        self._symbols = symbols
        self._dry_run = dry_run
        self._stopping = False
        self._preflight_ok: bool | None = None
        self._preflight_failures: tuple[tuple[ReconcileFailureClass, str], ...] = ()
        self._reconciled = False
        self._settlement_day: str | None = None
        # 只读通道：结果写短 TTL Redis key；测试可注入 fake client。
        self._settlement_fetch_redis: Any = None
        self._settlement_fetch_inflight = 0
        # 串行上限 = SETTLEMENT_FETCH_MAX_INFLIGHT（默认 1）：慢查询只排队，
        # 事件循环保持可调度，订单消费/对账/保护单不被阻塞。
        self._settlement_fetch_semaphore = asyncio.Semaphore(SETTLEMENT_FETCH_MAX_INFLIGHT)
        self._requested_symbols: set[str] = set()
        self._bus: MessageBus | None = None
        self._order_record_queue: asyncio.Queue[dict[str, Any]] | None = None
        self._resync_tasks: dict[int, asyncio.Task] = {}
        # resync 失败/作废的退避重试状态。
        # - pending：同步期间又收到 READY，旧任务作废后必须立即重跑；
        # - retries：失败次数，用于指数退避（2/4/8/16/30s）。
        self._resync_pending: set[int] = set()
        self._resync_retries: dict[int, int] = {}
        # 保护单等待/行情过期日志限频（key -> monotonic 时间戳）。
        self._log_throttled_at: dict[str, float] = {}
        # 保护单行情合约不匹配的限频（日志 + risk_events）。
        self._contract_mismatch_logged_at: dict[str, float] = {}
        # CTP-D：保护单 TD/MD 不可用与 TQ 回退告警限频（rule:protective_id）。
        self._protective_alert_at: dict[str, float] = {}
        # rearm 失败退避/最大重试（protective row.id -> 次数/下次允许时间）。
        self._protective_rearm_attempts: dict[int, int] = {}
        self._protective_rearm_after: dict[int, float] = {}
        # 成交后即时持仓快照（按账号合并 + 1s 节流）。独立 task，
        # 不阻塞订单消费/对账/保护单；失败保留旧快照并写风险事件。
        self._fill_snapshot_tasks: dict[int, asyncio.Task[None]] = {}
        self._fill_snapshot_last: dict[int, float] = {}
        self._snapshot_stale_at: dict[int, float] = {}
        self._quote_redis = redis_sync.Redis.from_url(settings.redis_url, decode_responses=True, socket_timeout=0.5)
        # 账号环境 + 统一 reader。环境由 _sync_sessions 每轮刷新；
        # 缺失按 LIVE fail-closed（禁止默认 SIM/回退 TQ）。capability 与快照
        # 共用同一同步连接：session_down 必须在执行链优先于快照新鲜度。
        self._account_environments: dict[int, str] = {}
        # W-MA 收口：最近一次 runtime_configs 附带的运行态快照（用于识别
        # owner disabled / 账号已删除并立即硬关闭 retained 会话）。
        self._runtime_snapshot: Any = None
        # 账号不在交易连接窗口时"未启动/不重连"日志去重（每段关闭期一条）。
        self._ctp_window_closed_logged: set[int] = set()
        self._quote_reader = QuoteSnapshotReader(sync_client=self._quote_redis, capability_client=self._quote_redis)

    def _read_quote(self, symbol: str, contract: str | None, account_id: int | None) -> QuoteSnapshot:
        """经统一 reader 读取该账号的执行行情（LIVE 只读本账号 CTP）。"""
        resolved = contract or _current_main_contract(symbol)
        return self._quote_reader.read_sync(
            environment=self._account_environment(account_id),
            account_id=account_id,
            symbol=symbol,
            contract=resolved or None,
            purpose=QuotePurpose.EXECUTION,
            now=datetime.now(),
        )

    def _quote_payload(
        self, symbol: str, contract: str | None = None, account_id: int | None = None
    ) -> dict[str, Any] | None:
        """读取执行快照 payload（reader 选源；LIVE 无 CTP → None）。

        返回原始 payload 而非最终 Tick：保护单/R-10 仍各自做合约/时效/正数校验，
        避免把 reader 的判定与业务阈值耦合；来源已由 reader 按环境收敛。
        """
        snapshot = self._read_quote(symbol, contract, account_id)
        return dict(snapshot.raw_payload) if snapshot.raw_payload is not None else None

    def _tick_from_snapshot(self, contract: str, account_id: int | None = None) -> Tick | None:
        """执行定价 Tick：仅返回可执行快照（LIVE=CTP，SIM=TQ/整体切 CTP）。"""
        symbol = symbol_of(contract)
        snapshot = self._read_quote(symbol, contract, account_id)
        if not snapshot.executable:
            return None
        return _tick_from_payload(snapshot.to_payload(), contract)

    def _protective_tick(self, row: Any) -> Tick | None:
        """保护单专用行情：合约级确认 + 过期判定（契约 §8.1.6）。

        - payload 带 ``contract``（tq_stream）：归一化后必须等于保护单合约；
        - payload 无 ``contract``（CTP 旧发布端）：仅当保护单合约等于
          ``main_contract_service.resolve(symbol)`` 的当前主力才允许触发；
        - 否则视为合约不可确认，本轮延后并写限频 P1 风险事件；
        - 行情缺失/无法解析同样延后并限频告警，绝不用旧价或主力价代替。
        过期（120s）检查由调用方 ``_check_protectives`` 统一执行。
        """
        normalized = _normalize_contract(str(row.contract))
        symbol = symbol_of(normalized)
        quote_key = (
            f"md:ctp:last:{row.account_id}:{normalized}"
            if self._account_environment(row.account_id) == ENVIRONMENT_LIVE
            else f"md:last:{symbol}"
        )
        payload = self._quote_payload(symbol, normalized, row.account_id)
        if payload is None:
            self._log_throttled(
                f"protective-quote-missing:{normalized}",
                "保护单 %s 行情缺失（%s），本轮延后",
                row.protective_id,
                quote_key,
                level=logging.WARNING,
            )
            return None
        seen = str(payload.get("contract") or "").strip()
        if seen:
            if _normalize_contract(seen) != normalized:
                self._note_contract_mismatch(row, seen)
                return None
        else:
            main_contract = _current_main_contract(symbol)
            if normalized != main_contract:
                self._note_contract_mismatch(row, "")
                return None
        tick = _tick_from_payload(payload, normalized)
        if tick is None:
            self._log_throttled(
                f"protective-quote-invalid:{normalized}",
                "保护单 %s 行情快照不可解析（%s），本轮延后",
                row.protective_id,
                quote_key,
                level=logging.WARNING,
            )
        return tick

    def _note_contract_mismatch(self, row: Any, seen_contract: str) -> None:
        """合约不匹配：限频日志 + 限频 P1 风险事件（不触发、不改状态）。"""
        key = f"contract-mismatch:{row.protective_id}"
        now = time.monotonic()
        last = self._contract_mismatch_logged_at.get(key, 0.0)
        if now - last < PROTECTIVE_LOG_INTERVAL_SECONDS:
            return
        self._contract_mismatch_logged_at[key] = now
        self.logger.warning(
            "保护单 %s 行情合约不匹配（期望 %s，收到 %s），本轮延后",
            row.protective_id,
            row.contract,
            seen_contract or "<无 contract>",
        )
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # pragma: no cover - 仅在无事件循环的同步调试路径
            return
        loop.create_task(
            self._persist_risk_event(
                "PROTECTIVE_CONTRACT_MISMATCH",
                {
                    "protective_id": row.protective_id,
                    "account_id": row.account_id,
                    "expected_contract": row.contract,
                    "seen_contract": seen_contract or "<missing>",
                },
                severity=RiskSeverity.HIGH,
                instance_id=row.instance_id,
            )
        )

    async def _run(self) -> None:
        bus = MessageBus()
        self._bus = bus

        def tick_provider(contract: str, account_id: int | None = None) -> Tick | None:
            return self._tick_from_snapshot(contract, account_id)

        if self._dry_run:
            self.logger.info("dry-run 模式：订阅 %s / %s（不连 CTP）", ORDER_CHANNEL, CANCEL_CHANNEL)
            await asyncio.gather(
                consume_orders(None, bus, self.logger, dry_run=True),
                consume_cancels(None, bus, self.logger, dry_run=True),
            )
            return

        instruments = {s: get_instrument(s) for s in known_symbols()}
        sessions: dict[int, GatewaySession] = {}
        self._order_record_queue = asyncio.Queue()
        router = _AccountRouter(
            sessions,
            self._ensure_symbol,
            refresh=self._refresh_session_orders,
            lock_check=_ensure_not_locked,
        )
        tasks: list[asyncio.Task] = []
        try:
            # 先启动订单订阅/消费，再连接 CTP。首次连接/重连可能耗时
            # 30s+，期间 trade.order 的 pub/sub 没有订阅者就会永久丢单；
            # 消费任务只创建一次（_run 不重复调用），连接完成前收到的指令由
            # Router 明确拒绝（账号未激活/未对账），但不会被静默丢弃。
            tasks.append(
                asyncio.create_task(
                    consume_orders(
                        router,
                        bus,
                        self.logger,
                        reserve=_reserve_order,
                        reject=_reject_order,
                        permission_check=_order_permission_denied,
                        quote_check=lambda cmd: _order_quote_check(
                            cmd,
                            read_quote=self._read_quote,
                            environment_for=self._account_environment,
                            ensure_symbol=self._ensure_symbol,
                        ),
                        margin_check=lambda cmd: _order_margin_check(
                            cmd,
                            quote_payload=self._quote_payload,
                            main_contract=_current_main_contract,
                            account_funds=self._cached_broker_account,
                        ),
                        ready_check=router.ensure_ready,
                    ),
                    name="orders",
                )
            )
            # 撤单与报单同源消费，连接完成前收到的撤单由 Router
            # fail-closed（未激活/未对账），不会直连 CTP 或开第二会话。
            tasks.append(asyncio.create_task(consume_cancels(router, bus, self.logger), name="order-cancels"))
            tasks.append(asyncio.create_task(self._consume_order_records(), name="order-projection"))
            # 自愈预检：DB/Redis/schema 未就绪时进程不退出（避免容器重启循环），
            # 但也不建立 CTP 会话、不放行开仓；按退避重试直到恢复。
            # 订单/撤单消费已先启动，期间指令由 Router fail-closed 拒绝。
            if not await self._wait_for_preflight():
                self.logger.warning("进程停止信号先于启动预检通过，未建立任何 CTP 会话")
                return
            await self._sync_sessions(sessions, instruments, tick_provider, bus)
            tasks.extend(
                [
                    asyncio.create_task(
                        self._account_sync_loop(sessions, instruments, tick_provider, bus),
                        name="account-sync",
                    ),
                    asyncio.create_task(self._reconcile_all_loop(sessions), name="reconcile"),
                    asyncio.create_task(self._settlement_all_loop(sessions), name="settlement"),
                    # 正式结算单拉取只读通道（独立 task）。仅复用现有
                    # 会话查询，不落库、不建会话；异常/慢查询隔离于订单路径。
                    asyncio.create_task(self._settlement_fetch_loop(sessions), name="settlement-fetch"),
                    asyncio.create_task(self._protective_loop(sessions), name="protective-orders"),
                    # 人工平仓任务执行器与成交后即时快照各自独立协程，
                    # 任何异常都在循环内隔离，不阻塞订单消费/对账/保护单。
                    asyncio.create_task(self._manual_close_loop(sessions), name="manual-close"),
                    asyncio.create_task(self._fill_snapshot_loop(sessions), name="fill-snapshot"),
                    # 换月执行器（默认 30s）；启动 resync 完成后
                    # 自动恢复非终态计划，未完成 resync/对账时延后。
                    asyncio.create_task(self._roll_loop(sessions, router), name="roll"),
                ]
            )
            # outbox 投递器与订单消费并行；硬切后永远启动。
            # 不新增进程；gateway 离线期间 outbox 行由 DB 保留，重启后补发。
            # 放在启动预检之后，避免 DB/Redis 未就绪时刷投递错误。
            tasks.append(
                asyncio.create_task(
                    outbox_dispatch_loop(
                        publish=bus.publish_order_command,
                        publish_cancel=bus.publish_order_cancel,
                        stop=self._stop,
                        lease_owner=f"trade_gateway-{uuid4().hex[:8]}",
                        logger=self.logger,
                    ),
                    name="outbox-dispatch",
                )
            )
            _done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
            for task in tasks:
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            for task in _done:
                exc = task.exception()
                if exc is not None:
                    raise exc
        finally:
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            # P2：resync 任务独立于主任务列表，必须统一取消并清空重试状态，
            # 否则 gateway.stop 后仍可能残留后台任务/再次调度。
            await self._cancel_resync_tasks()
            # 成交后即时快照的合并 task 同样必须取消（不进 tasks 列表）。
            snapshot_tasks = list(self._fill_snapshot_tasks.values())
            self._fill_snapshot_tasks.clear()
            for task in snapshot_tasks:
                task.cancel()
            if snapshot_tasks:
                await asyncio.gather(*snapshot_tasks, return_exceptions=True)
            for session in list(sessions.values()):
                with contextlib.suppress(Exception):
                    await session.gateway.stop()
            sessions.clear()
            self._quote_redis.close()
            await bus.close()

    async def _sync_sessions(
        self,
        sessions: dict[int, GatewaySession],
        instruments: dict[str, Any],
        tick_provider: Callable[[str, int | None], Tick | None],
        bus: MessageBus,
    ) -> None:
        from ..trading.application.execution import ExecutionService  # noqa: PLC0415 - 建会话时延迟导入 ExecutionService，避免顶层依赖应用层
        from ..trading.infrastructure.ctp.adapters import CtpConfig, CtpTradeGateway  # noqa: PLC0415 - 延迟导入 CTP 适配器，避免网关顶层加载 CTP SDK

        self._runtime_snapshot = None
        try:
            configs = await self._active_configs()
        except Exception as exc:  # noqa: BLE001 - 判定失败必须保留现有会话
            # INV-MA-5：查询失败不得当成“无账号”关闭会话；下一轮（5s）重试。
            self.logger.warning("账号运行态判定失败，保留现有交易会话：%s", exc)
            return
        runtime_snapshot = self._runtime_snapshot
        active_ids = {int(item["account_id"]) for item in configs if bool(item.get("is_active", True))}
        runtime_ids = {int(item["account_id"]) for item in configs}
        retained_reasons = {int(item["account_id"]): tuple(item.get("retained_reasons") or ()) for item in configs}
        now = asyncio.get_running_loop().time()
        for account_id, session in list(sessions.items()):
            if account_id not in runtime_ids:
                # W-MA 收口：disabled owner / 已删除账号必须立即硬关闭，不能与
                # “无敞口 300s drain”共用（否则保护单在该窗口内失去执行通道）。
                hard_reason = self._hard_closed_reason(runtime_snapshot, account_id)
                if hard_reason is not None:
                    await self._hard_close_session(sessions, account_id, session, hard_reason)
                    continue
                # 无 retained 敞口：此时才开始 300s 延迟回报窗口。
                if session.active or session.retained:
                    previous_reasons = tuple(session.retained_reasons)
                    session.active = False
                    session.retained = False
                    session.retained_reasons = ()
                    session.retained_since = None
                    session.deactivated_at = now
                    self.logger.info(
                        "账号 %s 无 retained 敞口，保留旧会话 %.0fs 接收延迟回报；新订单将被拒绝",
                        account_id,
                        INACTIVE_DRAIN_SECONDS,
                    )
                    await self._audit_account_runtime(
                        account_id,
                        "account.retained_released",
                        {"reasons": list(previous_reasons), "source": "trade_gateway"},
                    )
                if now - float(session.deactivated_at or now) >= INACTIVE_DRAIN_SECONDS:
                    self.logger.info("账号 %s 延迟回报窗口结束，断开旧会话", account_id)
                    with contextlib.suppress(Exception):
                        await session.gateway.stop()
                    sessions.pop(account_id, None)
                    self._account_environments.pop(account_id, None)
                    # P2：账号移除后清理 resync 重试/待处理状态，避免残留。
                    self._resync_pending.discard(account_id)
                    self._resync_retries.pop(account_id, None)
                    stale_task = self._resync_tasks.pop(account_id, None)
                    if stale_task is not None:
                        stale_task.cancel()
                continue
            if account_id in active_ids:
                if not session.active or session.retained:
                    session.active = True
                    session.retained = False
                    session.retained_reasons = ()
                    session.retained_since = None
                    session.deactivated_at = None
                    # 停用期间柜台可能发生成交/撤单；重新激活必须作废旧
                    # 对账结论并重新做三类查询，不得复用 resync_complete=True。
                    session.reconciled = False
                    session.resync_complete = False
                    session.resync_failed_since = None
                    self.logger.info("账号 %s 重新激活，作废旧对账结论并重新发起柜台同步", account_id)
            else:
                reasons = retained_reasons.get(account_id, ())
                if session.active or not session.retained:
                    session.active = False
                    session.retained = True
                    session.retained_since = now
                    session.deactivated_at = None
                    # retained 期间柜台可能继续产生成交/撤单，必须保持对账有效。
                    self.logger.info(
                        "账号 %s 转为 retained（%s）：保留会话执行减仓/保护/对账，拒绝新开仓",
                        account_id,
                        ",".join(reasons) or "UNKNOWN",
                    )
                    await self._audit_account_runtime(
                        account_id,
                        "account.retained",
                        {"reasons": list(reasons), "source": "trade_gateway"},
                    )
                session.retained_reasons = reasons
            # 同步失败/作废后无进行中任务时，由周期同步重新发起；
            # 不得永久停在 resync_complete=False 而让保护单一直延后。
            if not session.resync_complete and account_id not in self._resync_tasks:
                self.logger.warning("账号 %s 重启同步未完成且无进行中任务，重新发起 resync", account_id)
                self._schedule_resync(account_id, sessions, delay=0)
        for item in configs:
            account_id = int(item["account_id"])
            self._account_environments[account_id] = effective_environment(item.get("environment"))
            # SIMNOW_7X24 账号只在 CTP 服务窗口（16:00–次日 09:00）内
            # 建连；STANDARD 走通用交易宽窗口（工作日 08:55–15:16、夜盘
            # 20:55–次日 02:35）。窗口外不启动、也不重连交易 worker：已有
            # 会话主动 stop，否则适配器 supervisor 会持续重建并刷 4097；
            # 窗口开启后由本循环（5s 周期）自动恢复。
            profile = ctp_session_profile_or_default(item.get("ctp_session_profile"))
            if not trade_connection_allowed(profile):
                stale_session = sessions.pop(account_id) if account_id in sessions else None
                if stale_session is not None:
                    with contextlib.suppress(Exception):
                        await stale_session.gateway.stop()
                    self._account_environments.pop(account_id, None)
                    self._resync_pending.discard(account_id)
                    self._resync_retries.pop(account_id, None)
                    stale_task = self._resync_tasks.pop(account_id, None)
                    if stale_task is not None:
                        stale_task.cancel()
                if account_id not in self._ctp_window_closed_logged:
                    self._ctp_window_closed_logged.add(account_id)
                    self.logger.info(
                        "账号 %s 不在交易连接窗口（profile=%s）：%s；下次窗口开启 %s",
                        account_id,
                        profile.value,
                        (
                            "已停止交易 worker，等待窗口自动恢复"
                            if stale_session is not None
                            else "不启动/不重连交易 worker"
                        ),
                        next_ctp_service_open(profile).strftime("%Y-%m-%d %H:%M"),
                    )
                continue
            self._ctp_window_closed_logged.discard(account_id)
            if account_id in sessions:
                continue
            config_values = {
                key: item[key]
                for key in (
                    "broker_id",
                    "user_id",
                    "password",
                    "app_id",
                    "auth_code",
                    "md_front",
                    "trade_front",
                )
            }
            try:
                ctp_config = CtpConfig(
                    **config_values,
                    flow_dir=f"/tmp/futures_ctp/{account_id}",
                )
                # F-115：CtpConfig 构造期不再统一校验（md 路径字段不同），
                # 交易路径在此显式按 td 全字段校验历史账号。
                validate_ctp_config(ctp_config, mode="td")
            except ValidationError as exc:
                # F-115：历史非法账号（超长字段）跳过单账号，不拖垮其他账号，
                # 更不进入 worker 重建循环；等用户编辑修正后自动恢复。
                self.logger.error("交易账号 %s 配置非法，跳过连接：%s", account_id, exc)
                continue
            scoped = _ScopedBus(bus, account_id)

            # 一个进程内多账号共享记录写点，必须补 account_id（M8/账号隔离
            # 读链路按账号隔离的前提；先保证新订单行带账号）。
            # 用具名闭包而非 lambda：默认参数在定义时绑定当前账号，
            # 同时可标注类型（mypy 无法推断带默认参数的 lambda）。
            def _record_sink(record: dict[str, Any], aid: int = account_id) -> None:
                self._record_order_projection({**record, "account_id": aid})

            # worker 重启/断线重连：立即 fail-closed 并触发柜台三类查询修复
            # （复用同一 _resync_session 入口）。
            def _on_session_reset(aid: int = account_id, table: dict[int, GatewaySession] = sessions) -> None:
                self._schedule_resync(aid, table)

            gateway = CtpTradeGateway(
                ctp_config,
                scoped,
                instruments,
                record_sink=_record_sink,
                on_session_reset=_on_session_reset,
            )
            try:
                await gateway.start()
            except Exception as exc:  # noqa: BLE001 - 单账号失败不拖垮其它账号
                self.logger.error("交易账号 %s 连接失败: %s", account_id, exc)
                with contextlib.suppress(Exception):
                    await gateway.stop()
                continue
            is_active = account_id in active_ids
            session = GatewaySession(
                account_id=account_id,
                owner_id=item.get("owner_id"),
                user_id=str(item.get("user_id", "")),
                gateway=gateway,
                executor=ExecutionService(
                    gateway,
                    tick_provider,
                    instruments,
                    overfill_sink=self._record_overfill_event,
                    # INV-F10-24：执行器自身追价撤单必须与用户/外部撤单可辨识，
                    # 人工平仓 runner 据此决定零成交 CANCELLED 是否允许重试。
                    cancel_marker=self._record_executor_cancel,
                ),
                active=is_active,
                retained=not is_active,
                retained_reasons=retained_reasons.get(account_id, ()) if not is_active else (),
                retained_since=now if not is_active else None,
                # 会话代数尚未对齐：首次同步完成前 Router 一律拒绝新单
                epoch=0,
            )
            sessions[account_id] = session
            # 网关进程重启也属于「重启」：首次连接同样先查柜台
            # （ReqQryOrder+ReqQryTrade+ReqQryInvestorPosition）、应用订单/成交
            # 快照，再对账；否则停机期间的外部成交永远补不进本地。
            if not await self._resync_session(session):
                # 失败不永久停在 False；由 _resync_tasks/周期同步退避重试。
                self._schedule_resync(account_id, sessions, delay=2.0)
            self.logger.info(
                "交易出口已连接账号 %s（owner=%s，user=%s，reconciled=%s）",
                account_id,
                session.owner_id,
                session.user_id,
                session.reconciled,
            )

    @staticmethod
    def _hard_closed_reason(runtime_snapshot: Any, account_id: int) -> str | None:
        """账号已禁用/删除 → 返回硬关闭原因；否则 None（走 300s drain）。"""
        if runtime_snapshot is None:
            return None
        if int(account_id) in runtime_snapshot.disabled_ids:
            return "OWNER_DISABLED"
        if int(account_id) not in runtime_snapshot.known_ids:
            return "ACCOUNT_DELETED"
        return None

    async def _hard_close_session(
        self,
        sessions: dict[int, GatewaySession],
        account_id: int,
        session: GatewaySession,
        reason: str,
    ) -> None:
        """立即关闭 disabled/deleted 账号的 retained 会话（不等 300s drain）。

        retained 不再成立时保护单/减仓必须马上失去执行通道并显式告警；同时取消
        该账号残余活动 intent，避免账号恢复后旧 intent 被执行。
        """
        self.logger.error(
            "账号 %s 运行态=%s：retained 不再成立，立即关闭交易会话（不进入 drain）",
            account_id,
            reason,
        )
        await self._cancel_account_pending(account_id)
        with contextlib.suppress(Exception):
            await session.gateway.stop()
        sessions.pop(account_id, None)
        self._account_environments.pop(account_id, None)
        self._resync_pending.discard(account_id)
        self._resync_retries.pop(account_id, None)
        stale_task = self._resync_tasks.pop(account_id, None)
        if stale_task is not None:
            stale_task.cancel()
        await self._persist_risk_event(
            "ACCOUNT_RETAINED_HARD_CLOSED",
            {"account_id": account_id, "reason": reason, "source": "trade_gateway"},
            severity=RiskSeverity.HIGH,
        )
        await self._audit_account_runtime(
            account_id,
            "account.hard_closed",
            {"reason": reason, "source": "trade_gateway"},
        )

    async def _cancel_account_pending(self, account_id: int) -> None:
        """取消该账号残余活动 intent；失败只告警（巡检兜底）。"""
        from ..trading.application.strategy.intent import CANCEL_ACCOUNT_INACTIVE, cancel_intents_for_account_in_session

        try:
            async with database.session() as db_session:
                await cancel_intents_for_account_in_session(
                    db_session,
                    account_id,
                    reason=f"{CANCEL_ACCOUNT_INACTIVE}（账号已禁用/删除）",
                    actor="trade_gateway",
                )
        except Exception as exc:  # noqa: BLE001 - 强制关闭已生效，intent 交巡检
            self.logger.warning("账号 %s 硬关闭时取消 intent 失败（巡检兜底）：%s", account_id, exc)

    def _record_order_projection(self, record: dict[str, Any]) -> None:
        """CtpTradeGateway 的订单记录回调 → 单写点队列（事件循环内调用）。"""
        if self._order_record_queue is not None:
            self._order_record_queue.put_nowait(record)

    def _record_overfill_event(self, detail: dict[str, Any]) -> None:
        """执行器发现超量时写 P0 风险事件（异步落库，不阻塞交易返回）。"""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        loop.create_task(self._persist_overfill(detail), name="execution-overfill")

    async def _record_executor_cancel(self, order_id: str) -> None:
        """记录执行器自身追价撤单（INV-F10-24 来源辨识）。

        与用户 API 撤单的 ``order.cancel.request`` 区分：人工平仓 runner 只有
        看到 ``order.cancel.executor`` 才把零成交 CANCELLED 当作“执行器自身
        撤单”允许重试；两者都没有时按外部未知接管处理，不重报。
        标记失败只告警，runner 会保守转人工。
        """
        try:
            async with database.session() as session:
                session.add(
                    AuditLog(
                        action="order.cancel.executor",
                        actor="trade_gateway",
                        detail={"order_id": order_id, "source": "EXECUTOR_CHASE"},
                    )
                )
        except Exception as exc:  # noqa: BLE001 - 标记失败不得影响撤单/追单
            self.logger.warning("执行器撤单标记落库失败 order_id=%s: %s", order_id, exc)

    async def _persist_overfill(self, detail: dict[str, Any]) -> None:
        try:
            async with database.session() as session:
                session.add(
                    RiskEvent(
                        rule="ORDER_OVERFILL",
                        severity=RiskSeverity.CRITICAL,
                        instance_id=str(detail.get("instance_id") or "") or None,
                        detail={key: str(value) for key, value in detail.items()},
                    )
                )
        except Exception as exc:  # noqa: BLE001 - 风险事件失败不影响交易
            self.logger.warning("执行超量风险事件落库失败: %s", exc)

    async def _audit_account_runtime(self, account_id: int, action: str, detail: dict[str, Any]) -> None:
        """账号 active/retained 状态审计；落库失败只告警，不影响会话同步。"""
        try:
            async with database.session() as session:
                session.add(
                    AuditLog(
                        action=action,
                        actor="trade_gateway",
                        detail={"account_id": account_id, **detail},
                    )
                )
        except Exception as exc:  # noqa: BLE001 - 审计失败不得拖垮交易会话
            self.logger.warning("账号运行态审计落库失败 %s/%s: %s", action, account_id, exc)

    async def _persist_risk_event(
        self,
        rule: str,
        detail: dict[str, Any],
        *,
        severity: RiskSeverity = RiskSeverity.HIGH,
        instance_id: str | None = None,
    ) -> None:
        """写保护单/同步类风险事件；落库失败只告警，不影响交易链路。"""
        try:
            async with database.session() as session:
                session.add(
                    RiskEvent(
                        rule=rule,
                        severity=severity,
                        instance_id=str(instance_id) if instance_id else None,
                        detail={key: str(value) for key, value in detail.items()},
                    )
                )
        except Exception as exc:  # noqa: BLE001 - 风险事件失败不影响交易
            self.logger.warning("风险事件落库失败 %s: %s", rule, exc)

    def _log_throttled(self, key: str, message: str, *args: Any, level: int = 20) -> None:
        """同一 key 的日志至少间隔 PROTECTIVE_LOG_INTERVAL_SECONDS。"""
        now = time.monotonic()
        last = self._log_throttled_at.get(key, 0.0)
        if now - last < PROTECTIVE_LOG_INTERVAL_SECONDS:
            return
        self._log_throttled_at[key] = now
        self.logger.log(level, message, *args)

    async def _consume_order_records(self) -> None:
        """订单生命周期投影消费者（提交/挂单/成交/撤单/拒单落 PG orders）。"""
        queue = self._order_record_queue
        if queue is None:
            return
        while not self._stopping:
            record = await queue.get()
            try:
                await persist_order_record(record)
            except Exception as exc:  # noqa: BLE001 - 单条失败不拖垮出口
                self.logger.warning("订单投影落库失败 order_id=%s: %s", record.get("order_id"), exc)

    async def _refresh_session_orders(self, session: GatewaySession) -> None:
        """从 PG 恢复该账号活动订单的三件套映射（撤单前不再依赖纯内存）。"""
        async with database.session() as db_session:
            rows = (
                (
                    await db_session.execute(
                        select(Order).where(
                            Order.account_id == session.account_id,
                            Order.status.in_(("PENDING", "SUBMITTED", "PARTIAL")),
                            Order.order_ref.is_not(None),
                        )
                    )
                )
                .scalars()
                .all()
            )
        payloads = [
            {
                "order_id": row.order_id,
                "idempotency_key": row.idempotency_key,
                "account_id": row.account_id,
                "instance_id": row.instance_id,
                "signal_id": row.signal_id,
                "contract": row.contract,
                "symbol": row.symbol,
                "direction": row.direction,
                "offset": row.offset,
                "quantity": str(row.quantity),
                "price_type": row.price_type,
                "limit_price": str(row.limit_price) if row.limit_price is not None else None,
                "status": row.status,
                "filled_quantity": str(row.filled_quantity),
                "avg_fill_price": (str(row.avg_fill_price) if row.avg_fill_price is not None else None),
                "reject_reason": row.reject_reason,
                "order_ref": row.order_ref,
                "front_id": row.front_id,
                "session_id": row.session_id,
                # 保护单参数随活动订单一起恢复，重启后成交仍能建 OCO。
                "stop_loss_price": (str(row.stop_loss_price) if row.stop_loss_price is not None else None),
                "take_profit_price": (str(row.take_profit_price) if row.take_profit_price is not None else None),
                "trailing_mode": row.trailing_mode,
                "trail_distance": (str(row.trail_distance) if row.trail_distance is not None else None),
            }
            for row in rows
        ]
        restore = getattr(session.gateway, "restore_orders", None)
        if restore is not None:
            restore(payloads)

    async def _manual_close_loop(self, sessions: dict[int, GatewaySession]) -> None:
        """人工平仓任务执行器（独立协程；不阻塞订单消费/对账/保护单）。

        任务一旦经 ``/trading/close-tasks`` 创建，就必须有人推进，否则会
        永久停在 PENDING。
        """
        runner = ManualCloseRunner(
            sessions,
            tick_provider=self._tick_from_snapshot,
            on_filled=lambda account_id: self._on_manual_close_filled(account_id, sessions),
            logger_=self.logger,
        )
        while not self._stopping:
            claimed = 0
            try:
                claimed = await runner.run_once()
            except Exception as exc:
                self.logger.exception("人工平仓任务循环异常: %s", exc)
            if claimed == 0:
                await asyncio.sleep(max(settings.manual_close_poll_seconds, 1))

    async def _roll_loop(self, sessions: dict[int, GatewaySession], router: _AccountRouter) -> None:
        """低频换月执行循环（默认 30s）。

        只推进已落库的非终态 ``roll_plans``：不在 16:30 收盘后下单，等
        事件后第一个可交易执行 bar 的 open；所有订单仍经 ``_AccountRouter``
        （唯一交易出口）执行。单轮异常只记录，不拖垮订单消费/对账/保护单。
        """
        while not self._stopping:
            try:
                await self._roll_once(sessions, router)
            except Exception as exc:
                self.logger.exception("换月执行循环异常: %s", exc)
            await asyncio.sleep(ROLL_LOOP_INTERVAL_SECONDS)

    async def _roll_once(self, sessions: dict[int, GatewaySession], router: _AccountRouter) -> None:
        from ..trading.application.roll import (  # noqa: PLC0415 - 换月循环内延迟导入 roll，避免模块级循环依赖
            RollAccountState,
            RollExecutionDeps,
            run_once,
        )

        profiles = await self._account_profiles(list(sessions))
        accounts: dict[int, RollAccountState] = {}
        for account_id, session in sessions.items():
            if not session.active and not session.retained:
                continue
            accounts[int(account_id)] = RollAccountState(
                account_id=int(account_id),
                active=bool(session.active),
                retained=bool(session.retained),
                reconciled=bool(session.reconciled),
                resync_complete=bool(session.resync_complete),
                profile=profiles.get(int(account_id), "STANDARD"),
            )

        async def _submit(command: Any) -> Any:
            return await self._execute_roll_order(command, router)

        report = await run_once(
            RollExecutionDeps(
                accounts=accounts,
                submit=_submit,
                tick_provider=self._tick_from_snapshot,
                price_validator=self._roll_price_validator,
            )
        )
        if report.advanced or report.completed or report.manual or report.failed:
            self.logger.info(
                "换月执行：advanced=%s completed=%s manual=%s failed=%s",
                report.advanced,
                report.completed,
                report.manual,
                report.failed,
            )

    async def _execute_roll_order(self, command: OrderCommand, router: _AccountRouter) -> Any:
        """换月订单的唯一出口：复用普通订单的权限/行情/R-10/幂等占位门控。

        不能直接调 ``router.execute``：那会跳过 ``consume_orders`` 的
        R-10 单品种限额、quote_check 与 DB 幂等占位（P0）。
        """
        from ..trading.application.roll import (  # noqa: PLC0415 - 延迟导入换月异常与状态类型，避免模块级循环依赖
            RollOrderBlocked,
        )

        bus = self._bus
        if bus is None:
            raise RollOrderBlocked("BUS_UNAVAILABLE", True)
        try:
            denied = await _order_permission_denied(command)
        except Exception as exc:
            raise RollOrderBlocked("PERMISSION_DB_UNAVAILABLE", False) from exc
        if denied is not None:
            with contextlib.suppress(Exception):
                await deny_order_by_permission(bus, command, denied, self.logger)
            raise RollOrderBlocked(denied.reason_code, False)

        try:
            quote_denied = await _order_quote_check(
                command,
                read_quote=self._read_quote,
                environment_for=self._account_environment,
                ensure_symbol=self._ensure_symbol,
            )
        except Exception as exc:  # noqa: BLE001 - 行情门异常 fail-closed
            quote_denied = ExecutionQuoteDenial(
                QUOTE_UNAVAILABLE,
                f"执行行情门异常：{exc}",
                {
                    "reason": QuoteUnavailableReason.REDIS_UNAVAILABLE.value,
                    "environment": None,
                    "account_id": command.account_id,
                    "contract": command.contract,
                    "error": str(exc),
                },
            )
        if quote_denied is not None:
            with contextlib.suppress(Exception):
                await deny_order_by_quote(bus, command, quote_denied, self.logger)
            raise RollOrderBlocked(quote_denied.reason_code, True)

        try:
            margin_denied = await _order_margin_check(
                command,
                quote_payload=self._quote_payload,
                main_contract=_current_main_contract,
                account_funds=self._cached_broker_account,
            )
        except Exception as exc:  # noqa: BLE001 - 守卫异常 fail-closed
            margin_denied = data_unavailable_denial(command, f"风控评估异常: {exc}")
        if margin_denied is not None:
            with contextlib.suppress(Exception):
                await deny_order_by_margin(bus, command, margin_denied, self.logger)
            raise RollOrderBlocked(margin_denied.error_code, True)

        try:
            claimed = await _reserve_order(command)
        except Exception as exc:
            raise RollOrderBlocked("IDEMPOTENCY_STORE_UNAVAILABLE", True) from exc
        if not claimed:
            raise RollOrderBlocked("DUPLICATE", True)

        try:
            return await router.execute(command)
        except Exception as exc:
            # 已送达但异常：占位行保留等投影/对账，执行器按幂等键确认后不重下。
            await _reject_order(command, f"换月报单异常: {exc}", router.has_submitted(command))
            raise

    def _roll_price_validator(self, account_id: int, symbol: str, contract: str, price: Decimal) -> bool | None:
        """保护单价差迁移的交易所范围兜底（无涨跌停字段时用昨结 ±20%）。

        必须按 plan 的账号/新合约读取执行源行情；无报价返回 None（延后），
        不能返回 False（会误判为价格非法 → 裸仓转人工）。
        """
        snapshot = self._read_quote(symbol, contract, account_id)
        if not snapshot.available:
            return None
        base = snapshot.pre_settlement or snapshot.last
        if base is None or base <= ZERO:
            return None
        band = base * ROLL_PRICE_LIMIT_BAND
        return base - band <= price <= base + band

    async def _account_profiles(self, account_ids: list[int]) -> dict[int, str]:
        """账号 CTP 服务窗口 profile（执行时段门控）；查询失败按默认 STANDARD。"""
        if not account_ids:
            return {}
        try:
            async with database.session() as session:
                rows = (
                    await session.execute(
                        select(TradeAccount.id, TradeAccount.ctp_session_profile).where(
                            TradeAccount.id.in_(account_ids)
                        )
                    )
                ).all()
            return {int(account_id): str(profile or "STANDARD") for account_id, profile in rows}
        except Exception as exc:  # noqa: BLE001 - 默认窗口 + 行情门禁 fail-closed
            self.logger.warning("换月账号 profile 查询失败，按 STANDARD 处理: %s", exc)
            return {}

    async def _fill_snapshot_loop(self, sessions: dict[int, GatewaySession]) -> None:
        """订阅成交回报，成交后即时刷新该账号柜台持仓快照（INV-F10-22）。

        只做展示权威快照：与 60s 周期对账共用 Redis 键，按账号合并 +
        ``manual_close_fill_snapshot_min_interval_seconds`` 节流，确保最后一次
        成交后仍会刷新（不是简单丢事件）。慢查询在独立 task 内执行，不阻塞
        订单消费。
        """
        bus = self._bus
        if bus is None:
            return
        async for channel, payload in bus.subscribe("trade.fill"):
            if channel != "trade.fill":
                continue
            raw = payload.get("account_id")
            try:
                account_id = int(cast("int | float | str", raw))
            except (TypeError, ValueError):
                continue
            self._schedule_fill_snapshot(account_id, sessions)

    async def _on_manual_close_filled(self, account_id: int, sessions: dict[int, GatewaySession]) -> None:
        """任务解析到成交后立即调度快照（成交事件丢失时的兜底）。"""
        self._schedule_fill_snapshot(int(account_id), sessions)

    def _schedule_fill_snapshot(self, account_id: int, sessions: dict[int, GatewaySession]) -> None:
        """按账号合并即时快照：窗口内多次成交只保留一个尾部 task。"""
        existing = self._fill_snapshot_tasks.get(account_id)
        if existing is not None and not existing.done():
            return
        loop = asyncio.get_running_loop()
        self._fill_snapshot_tasks[account_id] = loop.create_task(
            self._fill_snapshot_after(account_id, sessions),
            name=f"fill-snapshot-{account_id}",
        )

    async def _fill_snapshot_after(self, account_id: int, sessions: dict[int, GatewaySession]) -> None:
        try:
            interval = max(float(settings.manual_close_fill_snapshot_min_interval_seconds), 0.0)
            last = self._fill_snapshot_last.get(account_id, 0.0)
            delay = max(0.0, interval - (time.monotonic() - last))
            if delay > 0:
                await asyncio.sleep(delay)
            self._fill_snapshot_last[account_id] = time.monotonic()
            await self._refresh_position_snapshot(account_id, sessions)
        finally:
            self._fill_snapshot_tasks.pop(account_id, None)

    async def _refresh_position_snapshot(self, account_id: int, sessions: Mapping[int, GatewaySession]) -> None:
        """实时查询柜台持仓并写 Redis；失败保留旧快照 + 风险事件。"""
        session = sessions.get(account_id)
        gateway = getattr(session, "gateway", None) if session is not None else None
        if gateway is None or not getattr(gateway, "ready", False):
            await self._note_snapshot_stale(account_id, "session_not_ready")
            return
        try:
            rows = await asyncio.to_thread(gateway.position_snapshot)
        except Exception as exc:  # noqa: BLE001 - 失败不得伪造/清空持仓
            await self._note_snapshot_stale(account_id, f"position_query: {exc}")
            return
        if not isinstance(rows, list):
            # None/非 list 不是“空持仓”；按快照失败处理，不写 Redis、不 sweep。
            await self._note_snapshot_stale(account_id, f"position_snapshot_invalid: {type(rows).__name__}")
            return
        try:
            account = await asyncio.to_thread(gateway.account_snapshot)
        except Exception:  # noqa: BLE001 - 资金快照失败时保留旧值
            account = await self._cached_broker_account(account_id)
        # 即时快照只刷新持仓，不重跑全量对账；ok 取会话当前对账状态，
        # 让前端 broker_ok 正确反映（对账失败时仍显示持仓，但不宣称一致）。
        report = SimpleNamespace(ok=bool(getattr(session, "reconciled", False)))
        try:
            await reconciliation_service.write_broker_positions(account_id, list(rows), report, account)
        except Exception as exc:  # noqa: BLE001 - Redis 失败保留旧快照
            await self._note_snapshot_stale(account_id, f"redis_write: {exc}")
        # 快照成功（rows 已拿到）后统一 sweep 归零 scope 的 ARMED
        # 保护单；Redis 写失败不影响 DB 侧安全收敛。sweep 失败只告警。
        await self._converge_protectives(
            account_id,
            rows,
            source=AUTO_CANCEL_SOURCE_FILL_SNAPSHOT,
            gateway_session=session,
        )

    async def _converge_protectives(
        self,
        account_id: int,
        rows: Iterable[Mapping[str, Any]],
        *,
        source: str,
        gateway_session: GatewaySession | None = None,
    ) -> None:
        """按成功柜台快照收敛 ARMED 保护单（失败只告警，下一轮重试）。

        仅在调用方已拿到权威持仓快照后调用；会话未就绪/查询失败绝不进来，
        因此不会把“查不到”误当 flat。先 flat sweep（scope 归零 → CANCELLED），
        再在**同一事务**内按剩余持仓缩量；顺序保证不会先缩后撤。

        ``gateway_session`` 用于策略实例口径：实例持仓来自本地 trades 投影，
        会话未完成 resync 时不可信，该策略组 deferred（不缩），下一轮再试。
        单账号路径没有会话对象，策略行同样按不可得处理。
        """
        snapshot_at = datetime.now(UTC)
        snapshot_rows = list(rows)
        scope_totals = broker_scope_totals(snapshot_rows)
        active_scopes = {key for key, total in scope_totals.items() if total > ZERO}

        async def _resolve_instance_total(instance_id: str, contract: str, direction: str) -> Decimal | None:
            if gateway_session is None or not self._session_resynced(gateway_session):
                return None
            total, _today, _yesterday = await _instance_position(instance_id, contract, direction)
            return Decimal(total)

        try:
            async with database.session() as session:
                result = await cancel_flat_armed_protectives(
                    session,
                    account_id=int(account_id),
                    active_scopes=active_scopes,
                    source=source,
                    now=snapshot_at,
                    snapshot_at=snapshot_at,
                )
                quantity_result = await sync_armed_protective_quantities(
                    session,
                    account_id=int(account_id),
                    scope_totals=scope_totals,
                    resolve_instance_total=_resolve_instance_total,
                    source=source,
                    now=snapshot_at,
                    snapshot_at=snapshot_at,
                )
        except Exception as exc:  # noqa: BLE001 - sweep 失败不得拖垮成交/对账/保护单
            self.logger.warning(
                "账号 %s 柜台持仓归零/数量收敛保护单 sweep 失败（%s，下一轮重试）: %s",
                account_id,
                source,
                exc,
            )
            return
        cancelled = result["cancelled"]
        skipped = result["skipped"]
        updated = quantity_result["updated"]
        deferred = quantity_result["deferred"]
        if cancelled:
            self.logger.info(
                "账号 %s 柜台持仓归零撤销 ARMED 保护单（%s）：cancelled=%s skipped=%s",
                account_id,
                source,
                [item["protective_id"] for item in cancelled],
                [item["protective_id"] for item in skipped],
            )
        elif skipped:
            self.logger.info(
                "账号 %s 保护单 sweep 跳过换月 scope（%s）：skipped=%s",
                account_id,
                source,
                [{"id": item["protective_id"], "reason": item["reason"]} for item in skipped],
            )
        if updated:
            self.logger.info(
                "账号 %s 部分持仓后保护单缩量（%s）：updated=%s",
                account_id,
                source,
                [
                    {
                        "id": item["protective_id"],
                        "before": item["before_quantity"],
                        "after": item["after_quantity"],
                    }
                    for item in updated
                ],
            )
        if deferred:
            self.logger.warning(
                "账号 %s 保护单数量收敛 deferred（%s）：%s",
                account_id,
                source,
                [{"id": item["protective_id"], "reason": item.get("reason")} for item in deferred],
            )

def main() -> None:
    parser = argparse.ArgumentParser(description="交易出口（订阅 trade.order 统一执行）")
    parser.add_argument("--symbols", default="", help="兼容旧参数；品种改按订单动态订阅")
    parser.add_argument("--dry-run", action="store_true", help="不连 CTP，只消费指令并打印（调试/验证总线）")
    args = parser.parse_args()
    symbols = [s.strip() for s in args.symbols.split(",") if s.strip()]
    TradeGateway(symbols, dry_run=args.dry_run).run()

if __name__ == "__main__":
    main()
