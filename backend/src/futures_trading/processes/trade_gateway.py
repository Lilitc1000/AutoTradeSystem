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
import json
import logging
import time
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast
from uuid import uuid4

import redis as redis_sync
import redis.asyncio as redis_async
from sqlalchemy import select

from ..common.account_environment import ENVIRONMENT_LIVE, ENVIRONMENT_SIM
from ..common.beijing_time import CST, now_cst, to_cst
from ..common.errors import ValidationError
from ..common.instrument import SHFE_LIKE_EXCHANGES
from ..common.instrument_registry import get_instrument, known_symbols
from ..common.market_data_dto import Tick
from ..common.order_contract import Direction, Offset, PriceType
from ..common.order_dto import OrderCommand
from ..common.risk_severity import RiskSeverity
from ..common.settings import settings
from ..common.types import ZERO, Quantity
from ..trading.application.account import effective_environment
from ..trading.application.execution import reconcile_status_store, reconciliation_service
from ..trading.application.execution.broker_sync import apply_broker_snapshot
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
    FINISHED_ORDER_STATUSES,
    ORDER_CHANNEL,
    QUOTE_UNAVAILABLE,
    ExecutionQuoteDenial,
    deny_order_by_margin,
    deny_order_by_permission,
    deny_order_by_quote,
    symbol_of,
)
from ..trading.application.execution.reconcile_status import (
    PREFLIGHT_RETRY_SECONDS,
    ReconcileFailureClass,
    classify_reconcile_error,
)
from ..trading.application.execution.reconciliation import (
    broker_position,
    broker_scope_totals,
    position_direction,
)
from ..trading.application.risk_protection import (
    AUTO_CANCEL_SOURCE_FILL_SNAPSHOT,
    advance_trailing_stop,
    cancel_armed_protective_without_position,
    cancel_flat_armed_protectives,
    claim_triggered,
    data_unavailable_denial,
    list_armed_protective_orders,
    list_residual_protective_orders,
    list_stuck_protective_orders,
    mark_triggered_result,
    protective_closed_quantity,
    protective_order_statuses,
    protective_parent_remaining,
    rearm_protective,
    sync_armed_protective_quantities,
)
from ..trading.application.settlement import (
    SettlementPosition,
    build_document,
    import_settlement,
    should_snapshot,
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
    MANUAL_CLOSE_SNAPSHOT_STALE,
    PROTECTIVE_CANCEL_CONFIRM_SECONDS,
    PROTECTIVE_FALLBACK_REJECTED_REASONS,
    PROTECTIVE_FILL_PROJECTION_WAIT_SECONDS,
    PROTECTIVE_LOG_INTERVAL_SECONDS,
    PROTECTIVE_QUOTE_SOURCE_CTP,
    PROTECTIVE_QUOTE_SOURCE_TQ_FALLBACK,
    PROTECTIVE_REARM_COOLDOWN_SECONDS,
    PROTECTIVE_REARM_MAX_ATTEMPTS,
    PROTECTIVE_TICK_MAX_AGE_SECONDS,
    PROTECTIVE_TQ_FALLBACK_MAX_AGE_SECONDS,
    RESYNC_STALL_ALERT_SECONDS,
    ROLL_LOOP_INTERVAL_SECONDS,
    ROLL_PRICE_LIMIT_BAND,
    SETTLEMENT_FETCH_DONE_CHANNEL,
    SETTLEMENT_FETCH_MAX_INFLIGHT,
    SETTLEMENT_FETCH_REQUEST_CHANNEL,
    SETTLEMENT_FETCH_RESULT_KEY,
    SETTLEMENT_FETCH_RESULT_TTL_SECONDS,
    SETTLEMENT_FETCH_RETRY_SECONDS,
    SETTLEMENT_FETCH_TIMEOUT_SECONDS,
    _broker_snapshot_fresh,
    _current_main_contract,
    _normalize_contract,
    _quote_ts_for_storage,
    _resync_retry_delay,
    _run_startup_preflight,
    _tick_from_payload,
)
from .trade_gateway_margin import _instance_position, _order_margin_check
from .trade_gateway_support import (
    GatewaySession,
    _AccountRouter,
    _ensure_not_locked,
    _ScopedBus,
)

logger = logging.getLogger(__name__)


class TradeGateway(ProcessBase):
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

    async def _reconcile_loop(self, gateway: object, *, account_id: int | None = None) -> None:
        while not self._stopping:
            await asyncio.sleep(reconcile_status_store.RECONCILE_PERIOD_SECONDS)
            self._reconciled = await reconciliation_service.reconcile_once(
                gateway,
                account_id=account_id,
                logger=self.logger,
                converge_protectives=self._converge_protectives,
                database=database,
            )

    async def _settlement_once(
        self,
        gateway: object,
        *,
        force: bool = False,
        now: datetime | None = None,
        account_id: int,
    ) -> dict[str, object]:
        """抓一次 CTP 日终持仓/权益，写结算快照（每日一次）。"""
        now = now or now_cst()
        if not force and not should_snapshot(now):
            return {"ok": False, "reason": "before 15:30"}
        day_key = now.date().isoformat()
        if not force and self._settlement_day == day_key:
            return {"ok": True, "reason": "already_snapshotted", "date": day_key}
        snapshot = await cast("Any", gateway).reconciliation_snapshot()
        positions = [
            SettlementPosition(
                contract=row.contract,
                direction=row.direction,
                quantity=row.quantity,
            )
            for row in (broker_position(item) for item in snapshot["positions"])
            if row.quantity > 0
        ]
        equity = await asyncio.to_thread(cast("Any", gateway).balance_snapshot)
        result = await import_settlement(
            date=datetime(now.year, now.month, now.day, tzinfo=CST),
            source=f"ctp:{account_id}"[:32],
            account_id=account_id,
            positions=positions,
            equity=Decimal(str(equity)),
            document=build_document(
                positions=positions,
                equity=Decimal(str(equity)),
                parse_status="snapshot_only",
            ),
        )
        self._settlement_day = day_key
        self.logger.info(
            "日终结算快照 %s：持仓 %d，ok=%s",
            day_key,
            len(positions),
            result["ok"],
        )
        return result

    async def _settlement_loop(self, gateway: object, *, account_id: int) -> None:
        while not self._stopping:
            try:
                await self._settlement_once(gateway, account_id=account_id)
            except Exception as exc:  # noqa: BLE001 - 快照失败不阻断交易
                self.logger.warning("日终结算快照失败: %s", exc)
            await asyncio.sleep(60)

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
        task = asyncio.create_task(self._delayed_resync(session, delay), name=f"resync-{account_id}")
        self._resync_tasks[account_id] = task

        def _on_resync_done(
            t: asyncio.Task[Any],
            aid: int = account_id,
            table: dict[int, GatewaySession] = sessions,
        ) -> None:
            self._resync_done(aid, table, t)

        task.add_done_callback(_on_resync_done)

    async def _delayed_resync(self, session: GatewaySession, delay: float) -> bool:
        if delay > 0:
            await asyncio.sleep(delay)
        return await self._resync_session(session)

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

    async def _resync_session(self, session: GatewaySession) -> bool:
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
        if int(getattr(gateway, "session_epoch", target_epoch)) != target_epoch:
            # 同步期间又重启/断线：本轮快照可能过期，作废等待下一次 READY
            session.reconciled = False
            session.resync_complete = False
            self.logger.warning(
                "账号 %s 同步期间会话再次变化（epoch=%s→%s），本轮作废",
                session.account_id,
                target_epoch,
                gateway.session_epoch,
            )
            return False
        # 快照已对应新会话：先对齐 epoch，再从 resync 路径对账；
        # 普通周期对账不会自行推进 epoch（否则会绕过 resync 门控）。
        session.epoch = target_epoch
        # d. 同步完成后重新对账，只有对账通过才恢复 reconciled=True
        await self._reconcile_session(session, from_resync=True, backfill_stats=stats)
        if int(getattr(gateway, "session_epoch", target_epoch)) != target_epoch:
            session.reconciled = False
            session.resync_complete = False
            return False
        # 订单/成交/持仓已补拉并应用修复。reconciled 仍可能为 False
        # （对账差异），但本地投影已可信——保护单必须继续生效。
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

    async def _recover_protective_orders(self, session: GatewaySession) -> None:
        """恢复崩溃后停在 TRIGGERED/EXECUTING 的保护单。

        触发抢占（ARMED→TRIGGERED）或置 EXECUTING 后进程崩溃时，保护单不再
        出现在 ARMED 扫描中。resync 完成后按**本单口径**恢复：
        - 无持仓 → FILLED（明确终态，记录 error）；
        - 本单剩余 = 父单累计成交量 - 本单已平量，再与当前持仓取小；
        - 无父单/查询不可信/成交投影不完整 → 保持原状态 + P0 风险事件，
          绝不按账户/实例总持仓直接 rearm（多组订单会超量）；
        - rearm 前清理残留活动订单，撤单确认不了同样不自动 rearm。
        """
        try:
            rows = await list_stuck_protective_orders(session.account_id)
        except Exception as exc:  # noqa: BLE001 - 恢复失败不阻断已完成的 resync
            self.logger.warning("账号 %s 恢复保护单查询失败: %s", session.account_id, exc)
            return
        for row in rows:
            try:
                position = await self._protective_position(session, row)
                if position is None:
                    await self._persist_risk_event(
                        "PROTECTIVE_RECOVERY_UNVERIFIED",
                        {
                            "protective_id": row.protective_id,
                            "account_id": session.account_id,
                            "contract": row.contract,
                            "status": row.status,
                            "reason": "持仓/成交查询不可信，保持原状态，不自动 rearm",
                        },
                        severity=RiskSeverity.CRITICAL,
                        instance_id=row.instance_id,
                    )
                    self.logger.error(
                        "保护单 %s 崩溃恢复：持仓数据不可信，保持 %s，不自动 rearm",
                        row.protective_id,
                        row.status,
                    )
                    continue
                total = position[0]
                if total <= 0:
                    await mark_triggered_result(
                        row.id,
                        status="FILLED",
                        error=f"重启恢复：保护单曾处于 {row.status}，对账后无持仓",
                    )
                    self.logger.warning(
                        "保护单 %s 崩溃恢复：无持仓，置 FILLED（原状态 %s）",
                        row.protective_id,
                        row.status,
                    )
                    continue
                remaining, reason = await protective_parent_remaining(row.protective_id, row.parent_order_id)
                if remaining is None:
                    await self._persist_risk_event(
                        "PROTECTIVE_RECOVERY_UNVERIFIED",
                        {
                            "protective_id": row.protective_id,
                            "account_id": session.account_id,
                            "contract": row.contract,
                            "status": row.status,
                            "parent_order_id": row.parent_order_id,
                            "reason": reason or "无法确认本单成交量",
                        },
                        severity=RiskSeverity.CRITICAL,
                        instance_id=row.instance_id,
                    )
                    self.logger.error(
                        "保护单 %s 崩溃恢复：本单剩余量不可信（%s），保持 %s 不自动 rearm",
                        row.protective_id,
                        reason,
                        row.status,
                    )
                    continue
                if remaining <= 0:
                    # 父单已全部平仓：若仍有残留活动订单，必须先撤掉，避免
                    # 它继续成交误平其它保护单。确认不了则不终结保护单。
                    cleared, why = await self._cancel_residual_protective_orders(session, row)
                    if not cleared:
                        await self._persist_risk_event(
                            "PROTECTIVE_RECOVERY_BLOCKED",
                            {
                                "protective_id": row.protective_id,
                                "account_id": session.account_id,
                                "contract": row.contract,
                                "status": row.status,
                                "reason": why,
                            },
                            severity=RiskSeverity.CRITICAL,
                            instance_id=row.instance_id,
                        )
                        self.logger.error(
                            "保护单 %s 崩溃恢复：本单已无剩余量但%s，保持 %s",
                            row.protective_id,
                            why,
                            row.status,
                        )
                        continue
                    await mark_triggered_result(
                        row.id,
                        status="FILLED",
                        error=(f"重启恢复：父单累计成交量已全部平仓（原状态 {row.status}）"),
                    )
                    self.logger.warning(
                        "保护单 %s 崩溃恢复：本单已无剩余量，置 FILLED（原状态 %s）",
                        row.protective_id,
                        row.status,
                    )
                    continue
                cleared, why = await self._cancel_residual_protective_orders(session, row)
                if not cleared:
                    await self._persist_risk_event(
                        "PROTECTIVE_RECOVERY_BLOCKED",
                        {
                            "protective_id": row.protective_id,
                            "account_id": session.account_id,
                            "contract": row.contract,
                            "status": row.status,
                            "reason": why,
                        },
                        severity=RiskSeverity.CRITICAL,
                        instance_id=row.instance_id,
                    )
                    self.logger.error(
                        "保护单 %s 崩溃恢复：%s，保持 %s 不自动 rearm",
                        row.protective_id,
                        why,
                        row.status,
                    )
                    continue
                # 撤单确认期间可能产生迟到成交：重新按本单口径计算并复核持仓。
                latest, latest_reason = await protective_parent_remaining(row.protective_id, row.parent_order_id)
                position_after = await self._protective_position(session, row)
                if latest is None or position_after is None:
                    await self._persist_risk_event(
                        "PROTECTIVE_RECOVERY_UNVERIFIED",
                        {
                            "protective_id": row.protective_id,
                            "account_id": session.account_id,
                            "contract": row.contract,
                            "status": row.status,
                            "reason": latest_reason or "撤单后持仓/成交复核查询失败",
                        },
                        severity=RiskSeverity.CRITICAL,
                        instance_id=row.instance_id,
                    )
                    continue
                total_after = position_after[0]
                if total_after <= 0:
                    await mark_triggered_result(
                        row.id,
                        status="FILLED",
                        error=f"重启恢复：撤单确认后已无持仓（原状态 {row.status}）",
                    )
                    continue
                if latest <= 0:
                    await mark_triggered_result(
                        row.id,
                        status="FILLED",
                        error=f"重启恢复：父单累计成交量已全部平仓（原状态 {row.status}）",
                    )
                    continue
                rearmed = latest if latest < total_after else total_after
                await rearm_protective(
                    row.id,
                    quantity=rearmed,
                    error=(
                        f"重启恢复：原状态 {row.status}，父单剩余 {latest} 手，"
                        f"当前持仓 {total_after} 手，重新武装 {rearmed} 手"
                    ),
                )
                self._note_protective_rearm(row.id, success=True)
                self.logger.warning(
                    "保护单 %s 崩溃恢复：原状态 %s，本单剩余 %s 手，持仓 %s 手，重新 ARMED %s 手",
                    row.protective_id,
                    row.status,
                    latest,
                    total_after,
                    rearmed,
                )
            except Exception as exc:  # noqa: BLE001 - 单条失败不影响其它
                self.logger.warning("保护单 %s 崩溃恢复失败: %s", row.protective_id, exc)
                await self._persist_risk_event(
                    "PROTECTIVE_RECOVERY_FAILED",
                    {"protective_id": row.protective_id, "error": str(exc)},
                    severity=RiskSeverity.CRITICAL,
                    instance_id=row.instance_id,
                )

    def _protective_rearm_allowed(self, row_id: int) -> bool:
        until = self._protective_rearm_after.get(row_id)
        return until is None or time.monotonic() >= until

    def _note_protective_rearm(self, row_id: int, *, success: bool) -> int:
        """记录 rearm 成败；失败时指数退避，避免每秒重复触发。"""
        if success:
            self._protective_rearm_attempts.pop(row_id, None)
            self._protective_rearm_after.pop(row_id, None)
            return 0
        count = self._protective_rearm_attempts.get(row_id, 0) + 1
        self._protective_rearm_attempts[row_id] = count
        delay = min(PROTECTIVE_REARM_COOLDOWN_SECONDS * (2 ** (count - 1)), 60.0)
        self._protective_rearm_after[row_id] = time.monotonic() + delay
        return count

    async def _cancel_residual_protective_orders(self, session: GatewaySession, row: Any) -> tuple[bool, str]:
        """撤掉本保护单残留活动订单并等待终态；返回 (是否可安全 rearm, 原因)。"""
        try:
            residual = await list_residual_protective_orders(row.protective_id)
        except Exception as exc:  # noqa: BLE001 - 查询失败不得继续 rearm
            return False, f"残留活动订单查询失败: {exc}"
        if not residual:
            return True, ""
        cancel = getattr(session.executor, "cancel", None)
        if cancel is None:
            return False, f"执行器不支持撤单，残留活动订单 {len(residual)} 笔"
        for order in residual:
            if not order.order_ref:
                return False, f"残留订单 {order.order_id} 缺少 OrderRef，无法撤单"
            try:
                cancel(order.order_id)
            except Exception as exc:  # noqa: BLE001 - 撤单失败即不能确认
                return False, f"撤单失败 {order.order_id}: {exc}"
        pending = {str(order.order_id) for order in residual}
        query = getattr(session.executor, "query", None)
        deadline = time.monotonic() + PROTECTIVE_CANCEL_CONFIRM_SECONDS
        while pending:
            try:
                statuses = await protective_order_statuses(sorted(pending))
            except Exception as exc:  # noqa: BLE001 - 无法确认撤单结果
                return False, f"撤单状态确认失败: {exc}"
            for order_id in list(pending):
                status = statuses.get(order_id)
                if query is not None:
                    try:
                        current = query(order_id)
                    except Exception:  # noqa: BLE001 - 以 DB 投影为准
                        current = None
                    if current is not None:
                        status = str(current.status)
                if status in FINISHED_ORDER_STATUSES:
                    pending.discard(order_id)
            if not pending:
                return True, ""
            if time.monotonic() >= deadline:
                break
            await asyncio.sleep(0.1)
        return False, f"撤单未确认，残留活动订单 {sorted(pending)}"

    async def _wait_protective_closed_quantity(
        self,
        protective_id: str,
        *,
        before: Decimal,
        minimum: Decimal,
    ) -> Decimal | None:
        """等待成交投影落库到至少 ``minimum`` 增量；返回最新已平量。

        返回 None 表示查询失败，调用方不得自行猜测成交量。
        """
        deadline = time.monotonic() + PROTECTIVE_FILL_PROJECTION_WAIT_SECONDS
        while True:
            try:
                closed = await protective_closed_quantity(protective_id)
            except Exception as exc:  # noqa: BLE001 - 查询失败必须上抛给调用方
                self.logger.warning("保护单 %s 成交投影查询失败: %s", protective_id, exc)
                return None
            if closed - before >= minimum:
                return closed
            if time.monotonic() >= deadline:
                return closed
            await asyncio.sleep(0.05)

    async def _reconcile_session(
        self,
        session: GatewaySession,
        *,
        from_resync: bool = False,
        backfill_stats: Mapping[str, int] | None = None,
    ) -> None:
        """会话级对账薄壳：主体在 application.execution.reconciliation_service。

        epoch/阻断/reconciled/日志节流语义由 service 保持；本方法只负责把
        processes 的会话、logger、保护单收敛回调与 database 注入 service。
        """
        reconciled = await reconciliation_service.reconcile_session(
            session,
            logger=self.logger,
            converge_protectives=self._converge_protectives,
            database=database,
            from_resync=from_resync,
            backfill_stats=backfill_stats,
        )
        # 与原实现一致：早退（resync 未完成/epoch 失效）不更新进程级 _reconciled。
        if reconciled is not None:
            self._reconciled = reconciled

    async def _reconcile_all_loop(self, sessions: dict[int, GatewaySession]) -> None:
        while not self._stopping:
            await asyncio.sleep(reconcile_status_store.RECONCILE_PERIOD_SECONDS)
            self._reconciled = await reconciliation_service.reconcile_all(
                sessions,
                reconcile_session_fn=self._reconcile_session,
            )

    async def _settlement_session(self, session: GatewaySession) -> None:
        now = now_cst()
        if not should_snapshot(now):
            return
        day_key = now.date().isoformat()
        if session.settlement_day == day_key:
            return
        snapshot = await session.gateway.reconciliation_snapshot()
        positions = [
            SettlementPosition(
                contract=row.contract,
                direction=row.direction,
                quantity=row.quantity,
            )
            for row in (broker_position(item) for item in snapshot["positions"])
            if row.quantity > 0
        ]
        equity = await asyncio.to_thread(session.gateway.balance_snapshot)
        result = await import_settlement(
            date=datetime(now.year, now.month, now.day, tzinfo=CST),
            source=f"ctp:{session.account_id}"[:32],
            account_id=session.account_id,
            positions=positions,
            equity=Decimal(str(equity)),
            document=build_document(
                positions=positions,
                equity=Decimal(str(equity)),
                parse_status="snapshot_only",
            ),
        )
        session.settlement_day = day_key
        self.logger.info(
            "账号 %s 日终结算快照 %s：持仓 %d，ok=%s",
            session.account_id,
            day_key,
            len(positions),
            result["ok"],
        )

    async def _settlement_all_loop(self, sessions: dict[int, GatewaySession]) -> None:
        while not self._stopping:
            for session in list(sessions.values()):
                # INV-MA-12：retained 会话照常做日终快照，不因切换跳过。
                if not session.active and not session.retained:
                    continue
                try:
                    await self._settlement_session(session)
                except Exception as exc:  # noqa: BLE001 - 单账号日终快照失败只告警，不拖垮结算轮询循环
                    self.logger.warning("账号 %s 日终快照失败: %s", session.account_id, exc)
            await asyncio.sleep(60)

    async def _settlement_fetch_loop(self, sessions: dict[int, GatewaySession]) -> None:
        """结算单拉取只读通道（独立 task，异常隔离）。

        只消费 ``settlement.fetch.request``：有会话 → 复用该账号 worker
        查询结算单 → 结果写短 TTL key + publish 完成；会话不存在 → ``NO_SESSION``，
        会话存在但 worker 未就绪（drain/重连中）→ ``SESSION_NOT_READY``。
        **不落库、不建会话、不降级直连**；任何异常都在本循环内吞掉并重订阅，
        不得影响订单消费/对账/快照（INV-S3-02 的反面）。
        """
        while not self._stopping and not self._stop.is_set():
            bus = self._bus
            if bus is None:
                return
            client = self._settlement_fetch_redis or redis_async.from_url(settings.redis_url, decode_responses=True)
            own_client = self._settlement_fetch_redis is None
            try:
                self.logger.info("结算单拉取只读通道已启动（复用现有交易会话）")
                async for _channel, payload in bus.subscribe(SETTLEMENT_FETCH_REQUEST_CHANNEL):
                    if self._stopping or self._stop.is_set():
                        break
                    try:
                        await self._handle_settlement_fetch_request(sessions, payload, bus=bus, client=client)
                    except Exception as exc:  # noqa: BLE001 - 单请求隔离，不拖垮 gateway
                        self.logger.warning(
                            "结算单拉取请求处理失败（已隔离，不影响订单/对账）：%s",
                            exc,
                        )
                # 订阅流正常结束（Redis 关闭/测试替身耗尽）：退出，避免空转重订阅。
                return
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - Redis/订阅异常：退避重连
                self.logger.warning(
                    "结算单拉取只读通道异常，%.0fs 后重试：%s",
                    SETTLEMENT_FETCH_RETRY_SECONDS,
                    exc,
                )
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=SETTLEMENT_FETCH_RETRY_SECONDS)
                except TimeoutError:
                    continue
            finally:
                if own_client:
                    await client.aclose()

    async def _handle_settlement_fetch_request(
        self,
        sessions: dict[int, GatewaySession],
        payload: Mapping[str, Any],
        *,
        bus: Any,
        client: Any,
    ) -> None:
        """处理一次只读结算单拉取请求；成功/失败都写结果 key + 完成通知。"""
        job_id = str(payload.get("job_id") or "").strip()
        request_id = payload.get("request_id")
        trading_day = str(payload.get("trading_day") or "").strip()
        try:
            raw_account = payload.get("account_id")
            if raw_account in (None, "") or not job_id:
                raise ValueError("缺少 job_id/account_id")
            account_id = int(str(raw_account))
        except (TypeError, ValueError):
            # 缺 job_id 时没有结果 key，但仍发布 INVALID_REQUEST 完成通知，
            # 不能让 fetcher 只能超时（INV-S3-15 失败不静默）。
            await self._finish_settlement_fetch(
                job_id=job_id,
                account_id=None,
                trading_day=trading_day,
                request_id=request_id,
                error_code="INVALID_REQUEST",
                bus=bus,
                client=client,
            )
            return
        # job 的 DATE/ISO 不得原样进 char[9]：网关入口只接受 YYYYMMDD。
        if trading_day and (len(trading_day) != 8 or not trading_day.isdigit()):
            await self._finish_settlement_fetch(
                job_id=job_id,
                account_id=account_id,
                trading_day=trading_day,
                request_id=request_id,
                error_code="INVALID_REQUEST",
                bus=bus,
                client=client,
            )
            return
        session = sessions.get(account_id)
        # 会话不存在才是 NO_SESSION（fetcher 据此判定可否降级直连）。
        if session is None:
            await self._finish_settlement_fetch(
                job_id=job_id,
                account_id=account_id,
                trading_day=trading_day,
                request_id=request_id,
                error_code="NO_SESSION",
                bus=bus,
                client=client,
            )
            return
        # 会话存在但 worker 未就绪（drain/重连中）必须与 NO_SESSION 区分：
        # 否则 fetcher 会误判“无会话”而降级 D，20s 内二次登录互踢。
        if not bool(getattr(session.gateway, "ready", True)):
            await self._finish_settlement_fetch(
                job_id=job_id,
                account_id=account_id,
                trading_day=trading_day,
                request_id=request_id,
                error_code="SESSION_NOT_READY",
                bus=bus,
                client=client,
            )
            return

        self._settlement_fetch_inflight += 1
        try:
            async with self._settlement_fetch_semaphore:
                result = await asyncio.wait_for(
                    self._query_settlement(session, trading_day),
                    timeout=SETTLEMENT_FETCH_TIMEOUT_SECONDS,
                )
        except TimeoutError:
            await self._finish_settlement_fetch(
                job_id=job_id,
                account_id=account_id,
                trading_day=trading_day,
                request_id=request_id,
                error_code="TIMEOUT",
                bus=bus,
                client=client,
            )
            return
        except Exception as exc:  # noqa: BLE001 - 查询失败只影响本次请求
            self.logger.warning(
                "账号 %s 结算单查询失败 job=%s：%s（不重建 worker、不影响订单路径）",
                account_id,
                job_id,
                exc,
            )
            await self._finish_settlement_fetch(
                job_id=job_id,
                account_id=account_id,
                trading_day=trading_day,
                request_id=request_id,
                error_code="QUERY_FAILED",
                bus=bus,
                client=client,
            )
            return
        finally:
            self._settlement_fetch_inflight -= 1

        status = str(result.get("status") or "ok")
        if status != "ok":
            await self._finish_settlement_fetch(
                job_id=job_id,
                account_id=account_id,
                trading_day=trading_day,
                request_id=request_id,
                error_code={
                    "empty": "EMPTY",
                    "too_large": "TOO_LARGE",
                    "decode_failed": "DECODE_FAILED",
                }.get(status, "QUERY_FAILED"),
                bus=bus,
                client=client,
            )
            return
        raw_b64 = str(result.get("raw_b64") or "")
        if not raw_b64:
            await self._finish_settlement_fetch(
                job_id=job_id,
                account_id=account_id,
                trading_day=trading_day,
                request_id=request_id,
                error_code="QUERY_FAILED",
                bus=bus,
                client=client,
            )
            return
        broker_trading_day = str(result.get("trading_day") or "").strip()
        target_day = trading_day or str(result.get("requested_trading_day") or "").strip() or broker_trading_day
        await self._finish_settlement_fetch(
            job_id=job_id,
            account_id=account_id,
            trading_day=target_day,
            request_id=request_id,
            error_code=None,
            bus=bus,
            client=client,
            extra={
                "broker_trading_day": broker_trading_day,
                "packets": int(result.get("packets") or 0),
                "raw_b64": raw_b64,
            },
        )

    async def _query_settlement(self, session: GatewaySession, trading_day: str) -> dict[str, Any]:
        """在会话现有 worker 上执行只读查询；不可用即失败（不建新会话）。"""
        query = getattr(getattr(session, "gateway", None), "query_settlement", None)
        if not callable(query):
            raise RuntimeError("账号会话不支持结算单查询")
        result = query(trading_day or None)
        if asyncio.iscoroutine(result):
            return cast(dict[str, Any], await result)
        return cast(dict[str, Any], result)

    async def _finish_settlement_fetch(
        self,
        *,
        job_id: str,
        account_id: int | None,
        trading_day: str,
        request_id: Any,
        error_code: str | None,
        bus: Any,
        client: Any,
        extra: Mapping[str, Any] | None = None,
    ) -> None:
        """写短 TTL 结果 key 并发布完成通知；只含分类/原文编码，不含凭证。"""
        result_key = f"{SETTLEMENT_FETCH_RESULT_KEY}:{job_id}" if job_id else ""
        result: dict[str, Any] = {
            "job_id": job_id,
            "account_id": account_id,
            "trading_day": trading_day,
            "request_id": request_id,
            "ok": error_code is None,
        }
        if error_code is None:
            result.update(dict(extra or {}))
        else:
            result["error_code"] = error_code
        if job_id:
            await client.set(
                result_key,
                json.dumps(result, ensure_ascii=False, default=str),
                ex=SETTLEMENT_FETCH_RESULT_TTL_SECONDS,
            )
        await bus.publish(
            SETTLEMENT_FETCH_DONE_CHANNEL,
            {
                "job_id": job_id,
                "account_id": account_id,
                "trading_day": trading_day,
                "request_id": request_id,
                "ok": error_code is None,
                "error_code": error_code,
                "result_key": result_key,
            },
        )
        self.logger.info(
            "结算单拉取结果 job=%s account=%s day=%s ok=%s code=%s bytes=%s",
            job_id,
            account_id,
            trading_day or "-",
            error_code is None,
            error_code or "-",
            len(str((extra or {}).get("raw_b64") or "")),
        )

    async def _protective_loop(self, sessions: dict[int, GatewaySession]) -> None:
        while not self._stopping:
            try:
                await self._check_protectives(sessions)
            except Exception as exc:
                self.logger.exception("保护单检查异常: %s", exc)
            await asyncio.sleep(1)

    # ------------------------------------------------------------ 人工平仓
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

    async def _cached_broker_account(self, account_id: int) -> dict[str, Any]:
        """读取旧快照中的资金摘要，避免即时刷新把资金字段覆盖成空。"""
        client = redis_async.from_url(settings.redis_url, decode_responses=True)
        try:
            raw = await client.get(f"{reconciliation_service.BROKER_POSITIONS_KEY}:{account_id}")
            if not raw:
                return {}
            payload = json.loads(raw)
            if not isinstance(payload, dict):
                return {}
            # RC-D P1：陈旧快照不参与偏差判断（避免旧资金摘要冒充柜台现值）。
            if not _broker_snapshot_fresh(payload.get("checked_at")):
                return {}
            account = payload.get("account")
            return dict(account) if isinstance(account, dict) else {}
        except Exception:  # noqa: BLE001 - 资金摘要不可得时降级为空
            return {}
        finally:
            await client.aclose()

    async def _note_snapshot_stale(self, account_id: int, reason: str) -> None:
        now = time.monotonic()
        last = self._snapshot_stale_at.get(account_id, 0.0)
        if now - last < PROTECTIVE_LOG_INTERVAL_SECONDS:
            return
        self._snapshot_stale_at[account_id] = now
        self.logger.warning("账号 %s 成交后即时持仓快照失败，保留旧快照: %s", account_id, reason)
        await self._persist_risk_event(
            MANUAL_CLOSE_SNAPSHOT_STALE,
            {"account_id": account_id, "reason": reason},
            severity=RiskSeverity.MEDIUM,
        )

    def _session_resynced(self, session: GatewaySession) -> bool:
        """会话代数已对齐且重连同步已完成（保护单可使用本地投影）。"""
        gateway = session.gateway
        gateway_epoch = getattr(gateway, "session_epoch", None)
        if gateway_epoch is not None and int(session.epoch) != int(gateway_epoch):
            return False
        return bool(getattr(session, "resync_complete", False))

    async def _note_resync_wait(self, session: GatewaySession, row: Any) -> None:
        """保护单等待 resync：日志限频；超过阈值写 P0 风险事件（P1）。"""
        now = time.monotonic()
        if now >= session.next_resync_wait_log_at:
            session.next_resync_wait_log_at = now + PROTECTIVE_LOG_INTERVAL_SECONDS
            self.logger.info(
                "保护单 %s 等待会话同步完成（instance=%s），本轮延后",
                row.protective_id,
                row.instance_id,
            )
        failed_since = session.resync_failed_since
        if failed_since is None or now - failed_since < RESYNC_STALL_ALERT_SECONDS:
            return
        if now < session.resync_stall_alert_at:
            return
        session.resync_stall_alert_at = now + RESYNC_STALL_ALERT_SECONDS
        self.logger.error(
            "账号 %s 重启同步持续失败 %.0fs，保护单 %s 一直被延后（剩余仓位无保护）",
            session.account_id,
            now - failed_since,
            row.protective_id,
        )
        await self._persist_risk_event(
            "RESYNC_STALLED",
            {
                "account_id": session.account_id,
                "protective_id": row.protective_id,
                "stalled_seconds": round(now - failed_since, 0),
                "retries": self._resync_retries.get(session.account_id, 0),
            },
            severity=RiskSeverity.CRITICAL,
            instance_id=row.instance_id,
        )

    async def _protective_position(self, session: GatewaySession, row: Any) -> tuple[Decimal, Decimal, Decimal] | None:
        """判定保护单对应持仓；None 表示数据不可信，本轮延后（不得标 REJECTED）。"""
        if row.instance_id:
            # 策略实例保护单依赖本地 trades 投影：重连后先等 resync 补拉完成，
            # 否则本地 0 持仓会把 ARMED 误标 REJECTED（P0）。
            if not self._session_resynced(session):
                await self._note_resync_wait(session, row)
                return None
            try:
                return await _instance_position(row.instance_id, row.contract, row.position_direction)
            except Exception as exc:  # noqa: BLE001 - 查询失败延后，不误判无持仓
                self.logger.warning("保护单 %s 本地持仓读取失败，本轮延后: %s", row.protective_id, exc)
                return None
        # 手动保护单以柜台持仓快照为准；CTP 持仓查询可能短暂滞后（TickTrader
        # 也会先显示 0），重试几次再判定无持仓。查询异常则延后。
        wanted = "LONG" if row.position_direction == "LONG" else "SHORT"
        for attempt in range(3):
            try:
                positions = await asyncio.to_thread(session.gateway.position_snapshot)
            except Exception as exc:  # noqa: BLE001 - 查询失败延后，不误判无持仓
                self.logger.warning(
                    "保护单 %s 柜台持仓查询失败（第 %d 次），本轮延后: %s",
                    row.protective_id,
                    attempt + 1,
                    exc,
                )
                if attempt < 2:
                    await asyncio.sleep(0.5)
                continue
            relevant = [
                item
                for item in positions
                if str(item.get("InstrumentID", "")) == row.contract and position_direction(item) == wanted
            ]
            total = sum((Decimal(str(item.get("Position", "0") or 0)) for item in relevant), Decimal("0"))
            today = sum(
                (Decimal(str(item.get("TodayPosition", "0") or 0)) for item in relevant),
                Decimal("0"),
            )
            yesterday = sum(
                (Decimal(str(item.get("YdPosition", "0") or 0)) for item in relevant),
                Decimal("0"),
            )
            if total > 0 or attempt == 2:
                return total, today, yesterday
            await asyncio.sleep(0.5)
        return None

    async def _check_protectives(self, sessions: dict[int, GatewaySession]) -> None:
        rows = await list_armed_protective_orders()
        for row in rows:
            # 失败 rearm 后必须有冷却/最大重试，避免每秒重复发单。
            if not self._protective_rearm_allowed(row.id):
                continue
            session = sessions.get(row.account_id)
            # 保护单是只减仓，不能被对账状态门控（对账失败时止损/止盈
            # 仍必须生效）。普通开仓仍由 _AccountRouter 的 reconciled 检查拒绝。
            # CTP-D（设计 §8.2）：TD 健康（会话存在 && ready）与 MD 完全独立；
            # retained 会话 active=False 但仍可 reduce-only，必须能触发保护单。
            # TD 不可用时保持 ARMED + P0，限频重试，绝不在无交易链路时报单。
            if not self._protective_td_healthy(session):
                await self._note_protective_alert(
                    row,
                    "PROTECTIVE_TD_UNAVAILABLE",
                    severity=RiskSeverity.CRITICAL,
                    reason=("TD 会话不存在" if session is None else "TD 会话未 Ready"),
                )
                continue
            if session is None:  # pragma: no cover - _protective_td_healthy 已排除
                continue
            quote = self._protective_quote(row)
            if quote is None:
                # 已由 _protective_quote 写 P0/P1 或限频日志并保持 ARMED；
                # 每个检查周期都会重试，不静默跳过。
                continue
            source, tick = quote
            is_fallback = source == PROTECTIVE_QUOTE_SOURCE_TQ_FALLBACK
            last = Decimal(str(tick.last_price))
            trigger_price = row.trigger_price
            if row.trailing_mode != "NONE":
                if is_fallback:
                    # TQ 回退只用于“当前价触发”，不推进移动止损参考价：
                    # 用非执行源价格上移/下移 trail 会永久改变保护位。
                    self._log_throttled(
                        f"trail-skip-tq:{row.protective_id}",
                        "保护单 %s TQ 回退触发，跳过移动止损推进",
                        row.protective_id,
                        level=logging.WARNING,
                    )
                else:
                    instrument = get_instrument(row.symbol)
                    advanced = await advance_trailing_stop(
                        row.id,
                        last_price=last,
                        tick_size=Decimal(str(instrument.tick_size)),
                    )
                    if advanced is not None:
                        trigger_price = Decimal(str(advanced["trigger_price"]))
            if row.trigger_when == "LTE" and last > trigger_price:
                continue
            if row.trigger_when == "GTE" and last < trigger_price:
                continue
            # 先确认持仓数据可信再抢占 ARMED→TRIGGERED：查询失败/同步未完成时
            # 本轮直接延后，保护单保持 ARMED，下一 tick 继续尝试。
            position = await self._protective_position(session, row)
            if position is None:
                continue
            if position[0] <= ZERO:
                # 触价但触发前已确认无持仓：不再 claim→execute→REJECTED，
                # 直接把当前 ARMED 行取消（只动本行，策略行持仓是实例级的，
                # 不能按账号 flat sweep 批量撤）。幂等：状态已变则 no-op。
                cancelled = await cancel_armed_protective_without_position(row.id)
                if cancelled is not None:
                    self.logger.info(
                        "保护单 %s 触发前确认无持仓（account=%s contract=%s %s），自动取消为 CANCELLED",
                        row.protective_id,
                        row.account_id,
                        row.contract,
                        row.position_direction,
                    )
                continue
            # 设计 §8.2：claim 前来源与 TD 健康都必须已满足；claim 时把来源
            # 与报价时间一起落库（trigger_quote_source/ts），不允许事后补写。
            if not await claim_triggered(
                row.id,
                quote_source=source,
                quote_ts=_quote_ts_for_storage(tick) if source else None,
                reduce_only=is_fallback,
            ):
                continue
            if is_fallback:
                # 只在真正抢占成功（即将报单）时写 P1：供告警/人工复核
                # “这笔止损用的是 TQ 回退价”，未触价期间不刷事件。
                self._note_protective_fallback(row, tick)
            await self._execute_protective(
                session,
                row,
                position,
                tick,
                quote_source=source,
                reduce_only=is_fallback,
            )

    def _protective_td_healthy(self, session: GatewaySession | None) -> bool:
        """TD 健康：会话存在且 worker READY（与 MD 完全独立）。

        P0：不得用 ``session.active`` 判 TD——retained 会话（active=False）
        仍在线且只允许减仓/保护，若按 active 判会把有敞口账号的保护单永久
        卡在 ARMED。会话正在重连（worker 未 READY）时保护单不得触发：执行
        必然失败，触发会把 ARMED 误标 REJECTED，等于丢失止损。
        """
        if session is None:
            return False
        return bool(getattr(session.gateway, "ready", False))

    def _protective_quote(self, row: Any) -> tuple[str | None, Tick] | None:
        """按 CTP-D 状态机取触发行情；不可用时写 P0/限频告警并返回 None。

        - SIM：保持原行为（TQ 品种级快照，合约/时效校验不变），来源返回
          ``None``（不伪装成 CTP，也不占用 ``tq_fallback`` 语义）；
        - LIVE：CTP MD 健康（health.session_up + 本账号合约 tick ≤120s 且
          capability 非 session_down）→ ``ctp``；
          否则 TQ 快照 ≤5s + 同合约 + last>0 + 非 closed → ``tq_fallback``；
          有快照但被拒（过期/合约不符/closed/无价）→ P1
          ``PROTECTIVE_FALLBACK_REJECTED``；完全无行情 → P0
          ``PROTECTIVE_QUOTE_UNAVAILABLE``；均保持 ARMED 下轮重试。
        """
        normalized = _normalize_contract(str(row.contract))
        symbol = symbol_of(normalized)
        environment = self._account_environments.get(int(row.account_id))
        if environment is None:
            # 环境未同步时不得默认 LIVE 走 TQ 回退——SIM 保护单会被
            # 误标 tq_fallback/reduce-only。保持 ARMED，等 _sync_sessions 填环境。
            self._log_throttled(
                f"env-unknown:{row.protective_id}",
                "保护单 %s 账号环境未同步，本轮延后（不按 LIVE 走 TQ 回退）",
                row.protective_id,
                level=logging.WARNING,
            )
            return None
        if environment != ENVIRONMENT_LIVE:
            tick = self._protective_tick(row)
            if tick is None:
                return None
            if self._tick_stale(tick):
                self._log_throttled(
                    f"tick-stale:{row.contract}",
                    "保护单 %s 行情快照过期（%s），本轮延后",
                    row.protective_id,
                    tick.ts,
                    level=logging.WARNING,
                )
                return None
            return None, tick

        health = self._quote_reader.read_md_health_sync(int(row.account_id))
        session_up = bool(health.get("session_up")) if isinstance(health, Mapping) else False
        if session_up:
            snapshot = self._quote_reader.read_ctp_sync(
                account_id=int(row.account_id),
                symbol=symbol,
                contract=normalized,
                max_age_seconds=PROTECTIVE_TICK_MAX_AGE_SECONDS,
            )
            payload = dict(snapshot.raw_payload) if snapshot.raw_payload is not None else None
            tick = _tick_from_payload(payload, normalized) if payload else None
            if snapshot.executable and tick is not None and not self._tick_stale(tick):
                return PROTECTIVE_QUOTE_SOURCE_CTP, tick
        # MD 不健康（或该合约 tick 过期/不可执行）：只允许 TQ reduce-only 回退。
        fallback = self._quote_reader.read_tq_fallback_sync(
            symbol=symbol,
            contract=normalized,
            max_age_seconds=PROTECTIVE_TQ_FALLBACK_MAX_AGE_SECONDS,
        )
        payload = dict(fallback.raw_payload) if fallback.raw_payload is not None else None
        tick = _tick_from_payload(payload, normalized) if payload else None
        if tick is not None and not self._tick_stale(tick):
            return PROTECTIVE_QUOTE_SOURCE_TQ_FALLBACK, tick
        reason = fallback.reason.value if fallback.reason is not None else "QUOTE_UNAVAILABLE"
        if fallback.reason in PROTECTIVE_FALLBACK_REJECTED_REASONS:
            # 有 TQ 快照但过期/合约不符/closed/无价：P1 便于区分“回退被拒”。
            self._note_protective_fallback_rejected(row, reason)
        else:
            # 完全无行情（key 缺失/Redis 不可用）：P0。
            self._alert_protective_quote_unavailable(row, reason)
        return None

    def _note_protective_fallback(self, row: Any, tick: Tick) -> None:
        """P1：TQ 回退触发（限频 + 风险事件 + 日志），供告警分流复核。"""
        key = f"PROTECTIVE_QUOTE_FALLBACK:{row.protective_id}"
        now = time.monotonic()
        if now - self._protective_alert_at.get(key, 0.0) < PROTECTIVE_LOG_INTERVAL_SECONDS:
            return
        self._protective_alert_at[key] = now
        self.logger.warning(
            "保护单 %s CTP MD 不健康，使用 TQ 回退触发（%s，reduce-only）",
            row.protective_id,
            tick.ts,
        )
        self._spawn_risk_event(
            "PROTECTIVE_QUOTE_FALLBACK",
            {
                "protective_id": row.protective_id,
                "account_id": row.account_id,
                "contract": row.contract,
                "quote_source": "tq_fallback",
                "quote_ts": tick.ts.isoformat(),
                "reason": "CTP MD 不健康，TQ 快照新鲜（≤5s）",
            },
            severity=RiskSeverity.HIGH,
            instance_id=row.instance_id,
        )

    def _note_protective_fallback_rejected(self, row: Any, reason: str) -> None:
        """P1：TQ 有快照但被拒（过期/合约不符/closed/无价），与无行情区分。"""
        key = f"PROTECTIVE_FALLBACK_REJECTED:{row.protective_id}"
        now = time.monotonic()
        if now - self._protective_alert_at.get(key, 0.0) < PROTECTIVE_LOG_INTERVAL_SECONDS:
            return
        self._protective_alert_at[key] = now
        self.logger.warning(
            "保护单 %s 有 TQ 快照但回退不可用（%s），保持 ARMED 下轮重试",
            row.protective_id,
            reason,
        )
        self._spawn_risk_event(
            "PROTECTIVE_FALLBACK_REJECTED",
            {
                "protective_id": row.protective_id,
                "account_id": row.account_id,
                "contract": row.contract,
                "quote_source": "tq_fallback",
                "quote_ts": "",
                "reason": reason,
            },
            severity=RiskSeverity.HIGH,
            instance_id=row.instance_id,
        )

    def _alert_protective_quote_unavailable(self, row: Any, reason: str) -> None:
        """P0：TD 健康但 CTP/TQ 都无法提供可信报价；保持 ARMED 持续重试。"""
        self._log_throttled(
            f"quote-unavailable:{row.protective_id}",
            "保护单 %s 行情不可用（%s），保持 ARMED 下轮重试",
            row.protective_id,
            reason,
            level=logging.WARNING,
        )
        key = f"PROTECTIVE_QUOTE_UNAVAILABLE:{row.protective_id}"
        now = time.monotonic()
        if now - self._protective_alert_at.get(key, 0.0) < PROTECTIVE_LOG_INTERVAL_SECONDS:
            return
        self._protective_alert_at[key] = now
        self._spawn_risk_event(
            "PROTECTIVE_QUOTE_UNAVAILABLE",
            {
                "protective_id": row.protective_id,
                "account_id": row.account_id,
                "contract": row.contract,
                "quote_source": "",
                "quote_ts": "",
                "reason": reason,
            },
            severity=RiskSeverity.CRITICAL,
            instance_id=row.instance_id,
        )

    async def _note_protective_alert(
        self,
        row: Any,
        rule: str,
        *,
        severity: RiskSeverity,
        reason: str,
    ) -> None:
        """TD 不可用等 P0 告警：限频写 risk_events，但每轮仍继续尝试触发。"""
        self._log_throttled(
            f"{rule}:{row.protective_id}",
            "保护单 %s %s（%s），保持 ARMED 下轮重试",
            row.protective_id,
            rule,
            reason,
            level=logging.WARNING,
        )
        key = f"{rule}:{row.protective_id}"
        now = time.monotonic()
        if now - self._protective_alert_at.get(key, 0.0) < PROTECTIVE_LOG_INTERVAL_SECONDS:
            return
        self._protective_alert_at[key] = now
        await self._persist_risk_event(
            rule,
            {
                "protective_id": row.protective_id,
                "account_id": row.account_id,
                "contract": row.contract,
                "quote_source": "",
                "quote_ts": "",
                "reason": reason,
            },
            severity=severity,
            instance_id=row.instance_id,
        )

    def _spawn_risk_event(
        self,
        rule: str,
        detail: dict[str, Any],
        *,
        severity: RiskSeverity,
        instance_id: str | None,
    ) -> None:
        """从同步行情路径发风险事件（无事件循环时退化为仅日志）。"""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # pragma: no cover - 仅在无事件循环的同步调试路径
            return
        loop.create_task(self._persist_risk_event(rule, detail, severity=severity, instance_id=instance_id))

    def _tick_stale(self, tick: Tick) -> bool:
        """行情快照是否过期（保护单不得拿旧价格/缺失参考价直接发单）。

        生产 tick（CTP mapping / tq_stream）是 **naive 北京时间**。
        不得把 naive 时间当作 UTC（那会固定差 8 小时，所有保护单永远判过期）。
        naive 一律按容器本地时间（TZ=Asia/Shanghai）比较；aware 时间先转到
        本地时区再比较，禁止自行 +8。
        """
        try:
            ts = tick.ts
            if ts.tzinfo is not None:
                ts = to_cst(ts).replace(tzinfo=None)
            return abs((datetime.now() - ts).total_seconds()) > PROTECTIVE_TICK_MAX_AGE_SECONDS
        except (TypeError, ValueError, OverflowError):
            return True

    async def _execute_protective(
        self,
        session: GatewaySession,
        row: Any,
        position: tuple[Decimal, Decimal, Decimal],
        tick: Tick | None,
        *,
        quote_source: str | None = None,
        reduce_only: bool = False,
    ) -> None:
        """执行保护单平仓；按本单成交投影/剩余量分状态。

        - 全部成交（本单已平量达到计划量/对账后无持仓）→ FILLED；
        - 部分成交/撤单未确认 → 清理残留活动订单后，剩余量重新 ARMED；
        - **仅柜台明确拒单**（执行结果 rejected=True 且零成交）→ REJECTED。
        本单成交量只认 ``_protective_closed_quantity`` 的执行前后增量；
        账户/实例总持仓差仅做 sanity check（异常只告警，不直接改数量），
        避免同合约同方向其它操作开/平仓污染本单剩余量。
        rearm 前必须清理 ``signal_id=protective-{id}`` 的残留活动订单；
        撤单确认不了时保持 EXECUTING + P0 风险事件，且失败退避/限次。
        CTP-D：``quote_source=tq_fallback`` 时 ``reduce_only=True``，订单命令
        显式携带来源/只减仓标记（审计可查，执行链仍只允许 CLOSE/CLOSE_*）。
        """
        original: Decimal = Decimal(str(row.quantity))
        total_before: Decimal = position[0]
        target = Decimal("0")
        filled = Decimal("0")
        closed_before: Decimal | None = None
        signal_id = f"protective-{row.protective_id}"
        try:
            total, today, yesterday = position
            if total <= 0:
                await mark_triggered_result(row.id, status="REJECTED", error="触发时无持仓")
                return
            remaining: Decimal = original
            if total < remaining:
                remaining = total
            instrument = get_instrument(row.symbol)
            plans: list[tuple[Offset, Decimal]] = []
            if instrument.exchange in SHFE_LIKE_EXCHANGES and today + yesterday > 0:
                if today > 0:
                    close_today: Decimal = today if today < remaining else remaining
                    plans.append((Offset.CLOSE_TODAY, close_today))
                    remaining -= close_today
                if remaining > 0 and yesterday > 0:
                    close_yesterday: Decimal = yesterday if yesterday < remaining else remaining
                    plans.append((Offset.CLOSE_YESTERDAY, close_yesterday))
            else:
                plans.append((Offset.CLOSE, remaining))
            if not plans:
                plans.append((Offset.CLOSE, remaining))
            target = sum((lots for _offset, lots in plans), Decimal("0"))
            await mark_triggered_result(row.id, status="EXECUTING")
            # 执行前记录本单已平量基数；之后所有成交量都用它的增量。
            try:
                closed_before = await protective_closed_quantity(row.protective_id)
            except Exception as exc:  # noqa: BLE001 - 无法确认基数即不得猜成交量
                await self._persist_risk_event(
                    "PROTECTIVE_ORDER_UNVERIFIED",
                    {
                        "protective_id": row.protective_id,
                        "account_id": row.account_id,
                        "contract": row.contract,
                        "target": target,
                        "reason": f"执行前成交投影查询失败: {exc}",
                    },
                    severity=RiskSeverity.CRITICAL,
                    instance_id=row.instance_id,
                )
                self.logger.error(
                    "保护单 %s 执行前成交投影查询失败，保持 EXECUTING 不 rearm: %s",
                    row.protective_id,
                    exc,
                )
                return
            # 只减仓放行路径：直接走执行器（不经 _AccountRouter），因此不会
            # 被 reconciled=False 二次拦截；orders 只允许 CLOSE/CLOSE_*。
            direction = Direction.SHORT if row.position_direction == "LONG" else Direction.LONG
            errors: list[str] = []
            submitted = 0
            all_rejected = True
            for offset, lots in plans:
                command = OrderCommand(
                    instance_id=row.instance_id or "protective",
                    contract=row.contract,
                    symbol=row.symbol,
                    direction=direction,
                    offset=offset,
                    quantity=Quantity(lots),
                    price_type=PriceType.MARKET,
                    signal_id=signal_id,
                    account_id=row.account_id,
                    quote_source=quote_source,
                    reduce_only=reduce_only,
                )
                try:
                    # tick 使用触发判断时的快照：执行链路据此走 LIMIT 追价。
                    result = await session.executor.execute(command, tick=tick)
                except Exception as exc:  # noqa: BLE001 - 分批失败单独记录，继续下一批
                    errors.append(f"{offset.value}: {exc}")
                    all_rejected = False
                    self.logger.warning(
                        "保护单 %s 分批执行失败（%s，%s 手）: %s",
                        row.protective_id,
                        offset.value,
                        lots,
                        exc,
                    )
                    continue
                submitted += 1
                filled += Decimal(str(result.filled))
                if not bool(getattr(result, "rejected", False)):
                    all_rejected = False
                if not result.completed:
                    errors.append(f"{offset.value}: 未完全成交（剩余 {result.remaining} 手）")
            # 等待成交投影覆盖执行器报告的本单成交量；仍不足说明投影
            # 不完整，不能用持仓差补齐，也不自动 rearm（避免重复平仓）。
            closed_after = await self._wait_protective_closed_quantity(
                row.protective_id, before=closed_before, minimum=filled
            )
            if closed_after is None:
                await self._persist_risk_event(
                    "PROTECTIVE_ORDER_UNVERIFIED",
                    {
                        "protective_id": row.protective_id,
                        "account_id": row.account_id,
                        "contract": row.contract,
                        "target": target,
                        "result_filled": filled,
                        "reason": "执行后成交投影查询失败",
                    },
                    severity=RiskSeverity.CRITICAL,
                    instance_id=row.instance_id,
                )
                return
            closed_delta = closed_after - closed_before
            if closed_delta < 0 or closed_delta < filled:
                await self._persist_risk_event(
                    "PROTECTIVE_ORDER_UNVERIFIED",
                    {
                        "protective_id": row.protective_id,
                        "account_id": row.account_id,
                        "contract": row.contract,
                        "target": target,
                        "result_filled": filled,
                        "closed_delta": closed_delta,
                        "reason": "成交投影未覆盖执行器成交量，保持 EXECUTING 不 rearm",
                    },
                    severity=RiskSeverity.CRITICAL,
                    instance_id=row.instance_id,
                )
                self.logger.error(
                    "保护单 %s 成交投影不完整：执行器 %s 手，投影增量 %s 手；保持 EXECUTING 不自动 rearm",
                    row.protective_id,
                    filled,
                    closed_delta,
                )
                return
            if closed_delta > target:
                await self._persist_risk_event(
                    "PROTECTIVE_ORDER_OVERFILL",
                    {
                        "protective_id": row.protective_id,
                        "account_id": row.account_id,
                        "contract": row.contract,
                        "target": target,
                        "closed_delta": closed_delta,
                    },
                    severity=RiskSeverity.CRITICAL,
                    instance_id=row.instance_id,
                )
            actual_filled = closed_delta if closed_delta < target else target
            actual_remaining = max(target - actual_filled, Decimal("0"))
            position_after = await self._protective_position(session, row)
            if position_after is None:
                await self._persist_risk_event(
                    "PROTECTIVE_ORDER_UNVERIFIED",
                    {
                        "protective_id": row.protective_id,
                        "account_id": row.account_id,
                        "contract": row.contract,
                        "target": target,
                        "actual_filled": actual_filled,
                        "reason": "执行后持仓查询不可信，保持 EXECUTING 不 rearm",
                    },
                    severity=RiskSeverity.CRITICAL,
                    instance_id=row.instance_id,
                )
                return
            total_after = position_after[0]
            # 持仓差只做 sanity check：其它操作开/平仓会造成差额失真，
            # 这里只告警，绝不用差额覆盖本单成交量。
            if total_before - total_after != actual_filled:
                self.logger.warning(
                    "保护单 %s 持仓差 %s 与本单成交 %s 不一致（可能混入其它批次或"
                    "成交投影滞后），仅告警采用本单成交口径",
                    row.protective_id,
                    total_before - total_after,
                    actual_filled,
                )
            detail = "；".join(errors)
            if total_after <= 0 or actual_remaining <= 0:
                await mark_triggered_result(
                    row.id,
                    status="FILLED",
                    order_id=signal_id,
                    error=detail or None,
                )
                self._note_protective_rearm(row.id, success=True)
            elif submitted > 0 and all_rejected and closed_delta <= 0:
                # 柜台明确拒单（全部轮次 REJECTED 且零成交）才关闭保护单。
                await mark_triggered_result(
                    row.id,
                    status="REJECTED",
                    order_id=signal_id,
                    error=detail or "柜台明确拒单",
                )
                self._note_protective_rearm(row.id, success=True)
                await self._persist_risk_event(
                    "PROTECTIVE_ORDER_REJECTED",
                    {
                        "protective_id": row.protective_id,
                        "account_id": row.account_id,
                        "contract": row.contract,
                        "target": target,
                        "error": detail,
                    },
                    severity=RiskSeverity.CRITICAL,
                    instance_id=row.instance_id,
                )
            else:
                # 重新武装前先撤掉本保护单残留活动订单，否则新单会与
                # 旧单叠加成交。撤单确认不了则保持 EXECUTING + P0。
                cleared, why = await self._cancel_residual_protective_orders(session, row)
                if not cleared:
                    self._note_protective_rearm(row.id, success=False)
                    await self._persist_risk_event(
                        "PROTECTIVE_REARM_BLOCKED",
                        {
                            "protective_id": row.protective_id,
                            "account_id": row.account_id,
                            "contract": row.contract,
                            "target": target,
                            "reason": why,
                        },
                        severity=RiskSeverity.CRITICAL,
                        instance_id=row.instance_id,
                    )
                    self.logger.error(
                        "保护单 %s 撤单确认失败（%s），保持 EXECUTING 不 rearm",
                        row.protective_id,
                        why,
                    )
                    return
                # 撤单确认期间可能产生迟到成交，按本单投影重新计算剩余量。
                position_final = await self._protective_position(session, row)
                if position_final is None:
                    await self._persist_risk_event(
                        "PROTECTIVE_ORDER_UNVERIFIED",
                        {
                            "protective_id": row.protective_id,
                            "account_id": row.account_id,
                            "contract": row.contract,
                            "reason": "撤单确认后持仓查询不可信，保持 EXECUTING 不 rearm",
                        },
                        severity=RiskSeverity.CRITICAL,
                        instance_id=row.instance_id,
                    )
                    return
                total_after = position_final[0]
                try:
                    closed_final = await protective_closed_quantity(row.protective_id)
                except Exception as exc:  # noqa: BLE001 - 成交量查询失败必须置不可信并写风险事件，不能中断循环
                    await self._persist_risk_event(
                        "PROTECTIVE_ORDER_UNVERIFIED",
                        {
                            "protective_id": row.protective_id,
                            "account_id": row.account_id,
                            "contract": row.contract,
                            "reason": f"撤单后成交投影查询失败: {exc}",
                        },
                        severity=RiskSeverity.CRITICAL,
                        instance_id=row.instance_id,
                    )
                    return
                closed_delta_final = max(closed_final - closed_before, Decimal("0"))
                if closed_delta_final > target:
                    await self._persist_risk_event(
                        "PROTECTIVE_ORDER_OVERFILL",
                        {
                            "protective_id": row.protective_id,
                            "account_id": row.account_id,
                            "contract": row.contract,
                            "target": target,
                            "closed_delta": closed_delta_final,
                        },
                        severity=RiskSeverity.CRITICAL,
                        instance_id=row.instance_id,
                    )
                actual_filled = closed_delta_final if closed_delta_final < target else target
                actual_remaining = max(target - actual_filled, Decimal("0"))
                if closed_delta_final < filled:
                    await self._persist_risk_event(
                        "PROTECTIVE_ORDER_UNVERIFIED",
                        {
                            "protective_id": row.protective_id,
                            "account_id": row.account_id,
                            "contract": row.contract,
                            "result_filled": filled,
                            "closed_delta": closed_delta_final,
                            "reason": "撤单后成交投影仍不完整，保持 EXECUTING 不 rearm",
                        },
                        severity=RiskSeverity.CRITICAL,
                        instance_id=row.instance_id,
                    )
                    return
                if total_after <= 0 or actual_remaining > total_after:
                    actual_remaining = total_after
                if actual_remaining <= 0:
                    await mark_triggered_result(
                        row.id,
                        status="FILLED",
                        order_id=signal_id,
                        error=detail or None,
                    )
                    self._note_protective_rearm(row.id, success=True)
                    return
                # 未成交/撤单未确认：保护单重新 ARMED，剩余仓位继续有保护；
                # 只有零进度才计入失败退避/最大重试，正常部分成交立即续保。
                if actual_filled <= 0:
                    attempts = self._note_protective_rearm(row.id, success=False)
                    if attempts > PROTECTIVE_REARM_MAX_ATTEMPTS:
                        await self._persist_risk_event(
                            "PROTECTIVE_REARM_EXHAUSTED",
                            {
                                "protective_id": row.protective_id,
                                "account_id": row.account_id,
                                "contract": row.contract,
                                "target": target,
                                "attempts": attempts,
                                "reason": detail or "连续 rearm 失败达到上限",
                            },
                            severity=RiskSeverity.CRITICAL,
                            instance_id=row.instance_id,
                        )
                        self.logger.error(
                            "保护单 %s 连续 %s 次 rearm 无进展，保持 EXECUTING 等待人工/重启恢复",
                            row.protective_id,
                            attempts,
                        )
                        return
                else:
                    self._note_protective_rearm(row.id, success=True)
                reason = detail if detail else "撤单未确认或执行结果未完成"
                if actual_filled > 0:
                    message = f"部分成交，剩余 {actual_remaining} 手继续保护"
                else:
                    message = f"未确认成交，剩余 {actual_remaining} 手继续保护"
                await rearm_protective(
                    row.id,
                    quantity=actual_remaining,
                    error=message + (f"；{reason}" if reason else ""),
                )
                await self._persist_risk_event(
                    "PROTECTIVE_ORDER_UNCONFIRMED",
                    {
                        "protective_id": row.protective_id,
                        "account_id": row.account_id,
                        "contract": row.contract,
                        "target": target,
                        "result_filled": filled,
                        "actual_filled": actual_filled,
                        "remaining": actual_remaining,
                        "position_confirmed": position_after is not None,
                        "error": reason,
                    },
                    severity=RiskSeverity.HIGH,
                    instance_id=row.instance_id,
                )
                self.logger.error(
                    "保护单 %s 成交未确认：执行结果 %s/%s，按本单投影复核 %s，剩余 %s 手重新 ARMED（%s）",
                    row.protective_id,
                    filled,
                    target,
                    actual_filled,
                    actual_remaining,
                    reason,
                )
            self.logger.warning(
                "保护单触发 %s account=%s %s %s qty=%s filled=%s target=%s",
                row.protective_id,
                row.account_id,
                row.contract,
                row.kind,
                row.quantity,
                actual_filled,
                target,
            )
        except Exception as exc:
            self.logger.exception("保护单执行失败 %s: %s", row.protective_id, exc)
            await self._handle_protective_execution_exception(
                session,
                row,
                exc,
                original=original,
                total_before=total_before,
                closed_before=closed_before,
            )

    async def _handle_protective_execution_exception(
        self,
        session: GatewaySession,
        row: Any,
        exc: Exception,
        *,
        original: Decimal,
        total_before: Decimal,
        closed_before: Decimal | None,
    ) -> None:
        """执行异常：确认不了本单成交时保持 TRIGGERED/EXECUTING + P0。

        只有成交投影可查时才按“本单已平量”计算剩余量；持仓差仍只做
        sanity check。无进度时按冷却/最大重试退避，避免每秒重复发单。
        """
        if closed_before is None:
            await self._persist_risk_event(
                "PROTECTIVE_ORDER_UNVERIFIED",
                {
                    "protective_id": row.protective_id,
                    "account_id": row.account_id,
                    "contract": row.contract,
                    "reason": f"执行异常且无法确认成交基数: {exc}",
                },
                severity=RiskSeverity.CRITICAL,
                instance_id=row.instance_id,
            )
            return
        try:
            closed_after = await protective_closed_quantity(row.protective_id)
        except Exception as query_exc:  # noqa: BLE001 - 查询失败不得猜成交量
            await self._persist_risk_event(
                "PROTECTIVE_ORDER_UNVERIFIED",
                {
                    "protective_id": row.protective_id,
                    "account_id": row.account_id,
                    "contract": row.contract,
                    "reason": f"执行异常后成交投影查询失败: {query_exc}",
                },
                severity=RiskSeverity.CRITICAL,
                instance_id=row.instance_id,
            )
            return
        actual_filled = max(closed_after - closed_before, Decimal("0"))
        after = await self._protective_position(session, row)
        if after is None:
            await self._persist_risk_event(
                "PROTECTIVE_ORDER_UNVERIFIED",
                {
                    "protective_id": row.protective_id,
                    "account_id": row.account_id,
                    "contract": row.contract,
                    "actual_filled": actual_filled,
                    "reason": f"执行异常后持仓查询不可信: {exc}",
                },
                severity=RiskSeverity.CRITICAL,
                instance_id=row.instance_id,
            )
            return
        total_after = after[0]
        if total_after <= 0:
            with contextlib.suppress(Exception):
                await mark_triggered_result(row.id, status="FILLED", error=f"执行异常后对账无持仓: {exc}")
            self._note_protective_rearm(row.id, success=True)
            return
        target_cap = original if original < total_before else total_before
        remaining = max(target_cap - actual_filled, Decimal("0"))
        if remaining > total_after:
            remaining = total_after
        if remaining <= 0:
            with contextlib.suppress(Exception):
                await mark_triggered_result(
                    row.id,
                    status="FILLED",
                    error=f"执行异常后本单已平量达到计划量: {exc}",
                )
            self._note_protective_rearm(row.id, success=True)
            return
        cleared, why = await self._cancel_residual_protective_orders(session, row)
        if not cleared:
            self._note_protective_rearm(row.id, success=False)
            await self._persist_risk_event(
                "PROTECTIVE_REARM_BLOCKED",
                {
                    "protective_id": row.protective_id,
                    "account_id": row.account_id,
                    "contract": row.contract,
                    "reason": why,
                },
                severity=RiskSeverity.CRITICAL,
                instance_id=row.instance_id,
            )
            return
        if actual_filled <= 0:
            attempts = self._note_protective_rearm(row.id, success=False)
            if attempts > PROTECTIVE_REARM_MAX_ATTEMPTS:
                await self._persist_risk_event(
                    "PROTECTIVE_REARM_EXHAUSTED",
                    {
                        "protective_id": row.protective_id,
                        "account_id": row.account_id,
                        "contract": row.contract,
                        "attempts": attempts,
                        "reason": str(exc),
                    },
                    severity=RiskSeverity.CRITICAL,
                    instance_id=row.instance_id,
                )
                return
        else:
            self._note_protective_rearm(row.id, success=True)
        with contextlib.suppress(Exception):
            await rearm_protective(
                row.id,
                quantity=remaining,
                error=f"执行异常，剩余 {remaining} 手继续保护: {exc}",
            )
        await self._persist_risk_event(
            "PROTECTIVE_ORDER_UNCONFIRMED",
            {
                "protective_id": row.protective_id,
                "account_id": row.account_id,
                "contract": row.contract,
                "actual_filled": actual_filled,
                "remaining": remaining,
                "error": str(exc),
            },
            severity=RiskSeverity.HIGH,
            instance_id=row.instance_id,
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
