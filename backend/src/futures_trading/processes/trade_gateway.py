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
from typing import Any
from uuid import uuid4

import redis as redis_sync
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from ..common.instrument_registry import get_instrument, known_symbols
from ..common.market_data_dto import Tick
from ..common.settings import settings
from ..trading.application.execution.manual_close_runner import ManualCloseRunner
from ..trading.application.execution.order_outbox_consumer import (
    consume_cancels,
    consume_orders,
)
from ..trading.application.execution.order_outbox_dispatch import outbox_dispatch_loop
from ..trading.application.execution.outbox_consumer_support import (
    CANCEL_CHANNEL,
    ORDER_CHANNEL,
)
from ..trading.application.execution.reconcile_status import ReconcileFailureClass
from ..trading.infrastructure.market_data.quote_reader import QuoteSnapshotReader
from ..trading.infrastructure.messaging.bus import MessageBus
from ..trading.infrastructure.persistence.database import database
from .base import ProcessBase
from .trade_gateway_events import EventsMixin
from .trade_gateway_fill_snapshot import FillSnapshotMixin
from .trade_gateway_guards import (
    _order_permission_denied,
    _order_quote_check,
    _reject_order,
    _reserve_order,
)
from .trade_gateway_helpers import SETTLEMENT_FETCH_MAX_INFLIGHT, _current_main_contract
from .trade_gateway_margin import _order_margin_check
from .trade_gateway_protective_execute import ProtectiveExecuteMixin
from .trade_gateway_protective_recovery import ProtectiveRecoveryMixin
from .trade_gateway_protective_trigger import ProtectiveTriggerMixin
from .trade_gateway_quotes import QuotesMixin
from .trade_gateway_reconcile import ReconcileMixin
from .trade_gateway_roll import RollMixin
from .trade_gateway_session_resync import SessionResyncMixin
from .trade_gateway_session_sync import SessionSyncMixin
from .trade_gateway_settlement_fetch import SettlementFetchMixin
from .trade_gateway_support import (
    GatewaySession,
    _AccountRouter,
    _ensure_not_locked,
)

logger = logging.getLogger(__name__)


class TradeGateway(
    SettlementFetchMixin,
    ReconcileMixin,
    SessionResyncMixin,
    SessionSyncMixin,
    EventsMixin,
    FillSnapshotMixin,
    RollMixin,
    QuotesMixin,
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
        # 已处理过的真实柜台拒单 order_id（同进程去重，重启后可重发一次）。
        self._broker_reject_notified: set[str] = set()
        self._cancel_notified: set[str] = set()
        self._resync_tasks: dict[int, asyncio.Task] = {}
        # resync 失败/作废的退避重试状态。
        # - pending：同步期间又收到 READY，旧任务作废后必须立即重跑；
        # - retries：失败次数，用于指数退避（2/4/8/16/30s）。
        self._resync_pending: set[int] = set()
        self._resync_retries: dict[int, int] = {}
        # resync 完成后后台单飞刷新 CTP 合约主数据（不阻塞保护单恢复）：
        # tasks 持有引用；owners 记录 (session, epoch) 用于去重/旧会话取消。
        self._contract_refresh_tasks: dict[int, asyncio.Task[None]] = {}
        self._contract_refresh_owners: dict[int, tuple[GatewaySession, int]] = {}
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

    async def _heartbeat_dependencies_ok(self) -> bool:
        """trade_gateway 的关键依赖：PostgreSQL 可读（2s 硬超时，避免拖住心跳循环）。"""

        async def _ping() -> None:
            async with database.session() as session:
                await session.execute(text("SELECT 1"))

        try:
            await asyncio.wait_for(_ping(), timeout=2.0)
        except (SQLAlchemyError, OSError, RuntimeError, TimeoutError):
            return False
        return True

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
                        notify_expired=self._notify_expired_outbox,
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
            # P2：resync 与后台合约刷新任务独立于主任务列表，必须统一取消并
            # 清空状态，否则 gateway.stop 后仍可能残留后台任务/再次调度。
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


def main() -> None:
    parser = argparse.ArgumentParser(description="交易出口（订阅 trade.order 统一执行）")
    parser.add_argument("--symbols", default="", help="兼容旧参数；品种改按订单动态订阅")
    parser.add_argument("--dry-run", action="store_true", help="不连 CTP，只消费指令并打印（调试/验证总线）")
    args = parser.parse_args()
    symbols = [s.strip() for s in args.symbols.split(",") if s.strip()]
    TradeGateway(symbols, dry_run=args.dry_run).run()


if __name__ == "__main__":
    main()
