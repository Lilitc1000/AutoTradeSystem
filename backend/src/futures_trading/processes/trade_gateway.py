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
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast
from uuid import uuid4

import redis as redis_sync
import redis.asyncio as redis_async
from sqlalchemy import inspect, select, text
from sqlalchemy.exc import NoSuchTableError
from sqlalchemy.ext.asyncio import AsyncSession

from ..common.beijing_time import CST, now_cst, to_cst
from ..common.contract_key import contract_key
from ..common.errors import ValidationError
from ..common.instrument_registry import get_instrument, known_symbols
from ..common.settings import settings
from ..common.types import ZERO, Price, Quantity
from ..trading.application.account_environment import (
    ENVIRONMENT_LIVE,
    ENVIRONMENT_SIM,
    ENVIRONMENT_UNKNOWN,
    effective_environment,
    environment_warning,
    normalize_environment,
)
from ..trading.application.broker_sync import (
    apply_broker_snapshot,
    apply_cancelled_orders_from_snapshot,
)
from ..trading.application.dtos import OrderCommand, Tick
from ..trading.application.lock_guard import ensure_no_locked_position
from ..trading.application.manual_close_runner import ManualCloseRunner
from ..trading.application.margin_risk import (
    MARGIN_DRIFT_AUDIT_ACTION,
    MARGIN_ESTIMATE_DRIFT,
    R10_AUDIT_ACTION,
    MarginDenial,
    RiskDataUnavailable,
    data_unavailable_denial,
    evaluate_funds_precheck,
    evaluate_open_margin,
)
from ..trading.application.order_outbox import (
    SUBMITTED_ORDER_STATUSES,
)
from ..trading.application.order_outbox import (
    TERMINAL_STATUSES as OUTBOX_TERMINAL_STATUSES,
)
from ..trading.application.order_outbox import (
    get as get_outbox,
)
from ..trading.application.order_outbox import (
    mark_ack as mark_outbox_ack,
)
from ..trading.application.order_outbox import (
    mark_dead as mark_outbox_dead,
)
from ..trading.application.order_outbox import (
    mark_reject as mark_outbox_reject,
)
from ..trading.application.order_outbox_dispatch import outbox_dispatch_loop
from ..trading.application.order_projection import (
    RESERVATION_REASON,
    claim_order_idempotency,
    command_reservation_record,
    persist_order_record,
    reject_order_reservation,
)
from ..trading.application.projections import project_trades, trading_day_start
from ..trading.application.protective_order_service import (
    AUTO_CANCEL_SOURCE_FILL_SNAPSHOT,
    AUTO_CANCEL_SOURCE_RECONCILE_SNAPSHOT,
    advance_trailing_stop,
    cancel_armed_protective_without_position,
    cancel_flat_armed_protectives,
    claim_triggered,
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
from ..trading.application.reconcile_status import (
    PREFLIGHT_RETRY_SECONDS,
    REQUIRED_SCHEMA_COLUMNS,
    ReconcileFailureClass,
    ReconcileStatusTracker,
    SchemaMismatchError,
    build_reconcile_payload,
    classify_reconcile_error,
    classify_reconcile_outcome,
)
from ..trading.application.reconciliation import (
    ReconciliationReport,
    broker_order,
    broker_position,
    broker_trade,
    reconcile,
)
from ..trading.application.settlement import (
    SettlementPosition,
    build_document,
    import_settlement,
    should_snapshot,
)
from ..trading.application.strategy_service import (
    PERMISSION_ACCOUNT_ENV_UNKNOWN,
    PERMISSION_LIVE_DISABLED,
    PERMISSION_OWNER_MISSING,
    PERMISSION_REVOKED_RULE,
    PERMISSION_USER_DISABLED,
)
from ..trading.domain.model.instrument import SHFE_LIKE_EXCHANGES
from ..trading.domain.model.order import Direction, Offset, PriceType
from ..trading.infrastructure.ctp.ctp_session_profile import (
    CtpSessionProfile,
    ctp_session_profile_or_default,
    next_ctp_service_open,
    trade_connection_allowed,
)
from ..trading.infrastructure.ctp.field_limits import validate_ctp_config
from ..trading.infrastructure.ctp.mapping import ctp_to_order_status
from ..trading.infrastructure.market_data.quote_reader import (
    QuotePurpose,
    QuoteQuality,
    QuoteSnapshot,
    QuoteSnapshotReader,
    QuoteUnavailableReason,
)
from ..trading.infrastructure.messaging.bus import MessageBus
from ..trading.infrastructure.persistence.database import database
from ..trading.infrastructure.persistence.models import (
    AuditLog,
    Order,
    OrderOutbox,
    RiskEvent,
    StrategyInstance,
    StrategyLog,
    StrategyOrderIntent,
    Trade,
    TradeAccount,
    WebUser,
)
from .base import ProcessBase

ORDER_CHANNEL = "trade.order"
CANCEL_CHANNEL = "trade.order.cancel"
# 换月执行循环间隔：低频扫描非终态计划；执行时点由品种 session/行情门控，
# 不靠本循环精度（设计 §4.3）。
ROLL_LOOP_INTERVAL_SECONDS = 30.0
# 无交易所涨跌停字段时的保护单价差兜底带宽（昨结/最新价 ±20%）。
ROLL_PRICE_LIMIT_BAND = Decimal("0.2")
STATUS_CHANNEL = "trade.order.status"
logger = logging.getLogger(__name__)

RECONCILE_KEY = f"{settings.redis_key_prefix}:trade:reconcile"
BROKER_POSITIONS_KEY = f"{settings.redis_key_prefix}:trade:broker_positions"
# S3-A：结算单拉取的网关只读通道。请求由独立 fetcher（B 批）发布；网关只
# 复用现有 td 会话执行查询并回传短 TTL 结果，不落库、不建新会话、不降级直连。
SETTLEMENT_FETCH_REQUEST_CHANNEL = "settlement.fetch.request"
SETTLEMENT_FETCH_DONE_CHANNEL = "settlement.fetch.done"
SETTLEMENT_FETCH_RESULT_KEY = f"{settings.redis_key_prefix}:settlement.fetch.result"
SETTLEMENT_FETCH_TIMEOUT_SECONDS = 30.0
SETTLEMENT_FETCH_RESULT_TTL_SECONDS = 120
# 单进程串行处理（worker cmd_q 本身串行）；慢查询只排队，不影响订单消费。
SETTLEMENT_FETCH_MAX_INFLIGHT = 1
# 只读通道异常（Redis 断连/订阅失败）后的重试间隔，避免任务退出拖垮 gateway。
SETTLEMENT_FETCH_RETRY_SECONDS = 5.0
# 账号停用后保留旧会话一段时间，用于接收切换前挂单的延迟成交回报；
# 期间 Router 拒绝该账号的新订单，到点后再断连。
INACTIVE_DRAIN_SECONDS = 300.0
RECONCILE_BLOCK_KEY = f"{settings.redis_key_prefix}:trade:reconcile:block"
# F10-B：成交后即时持仓快照失败的风险事件（P2；用户可见持仓短暂滞后）。
# 同一账号按 PROTECTIVE_LOG_INTERVAL_SECONDS 限频，不刷屏。
MANUAL_CLOSE_SNAPSHOT_STALE = "MANUAL_CLOSE_SNAPSHOT_STALE"
# RC-D：缓存资金摘要只用于偏差披露；超过该时长（与 Redis 快照 TTL 一致）
# 视为陈旧，不参与 MARGIN_ESTIMATE_DRIFT 判断（柜台实时值才是权威）。
BROKER_ACCOUNT_MAX_AGE_SECONDS = 180.0


def reconcile_key(account_id: int) -> str:
    """账号级对账状态键（W2-09）；旧全局键只做兼容读取。"""
    return f"{RECONCILE_KEY}:{int(account_id)}"


def reconcile_block_key(account_id: int) -> str:
    """账号级报单阻断键；A 失败不得阻断 B。"""
    return f"{RECONCILE_BLOCK_KEY}:{int(account_id)}"


# 对账元数据（last_sync_at/last_success_at/retry_count/next_retry_at）只在
# 进程内维护；Redis 里的 payload 是快照，进程重启后由首轮对账重建。
_RECONCILE_TRACKER = ReconcileStatusTracker()

# P2-13：周期对账间隔与 _reconcile_all_loop 的 sleep 同源，保证 payload 的
# next_retry_at 与真实调度一致（不再是默认 2s 退避）。
RECONCILE_PERIOD_SECONDS = 60.0

# P2-13：Redis 写失败补偿。key=None 表示旧全局键；value=None 表示恢复后删除
# （启动预检恢复需要删掉全局 degraded），dict 表示重写该 payload。
_RECONCILE_PENDING: dict[int | None, dict[str, Any] | None] = {}
# 最近一次写入的 payload（调度变化时只改 next_retry_at，保留其余字段）。
_RECONCILE_LAST: dict[int | None, dict[str, Any]] = {}


def _status_key(account_id: int | None) -> int | None:
    return None if account_id is None else int(account_id)


def _reset_reconcile_status_state() -> None:
    """清空进程内对账状态（测试用；生产仅进程启动时天然为空）。"""
    _RECONCILE_TRACKER.reset()
    _RECONCILE_PENDING.clear()
    _RECONCILE_LAST.clear()


def _resync_retry_delay(retry_count: int) -> float:
    """resync 退避：2/4/8/16/30s（与 _resync_done 实际 sleep 同源）。"""
    count = max(int(retry_count), 1)
    return min(30.0, RESYNC_BACKOFF_SECONDS * float(2 ** min(count - 1, 4)))


# P1-6：保护单触发必须使用触发判断时的 tick；行情快照超过该时长视为
# 过期（如午休/收盘后残留），此时不发单（继续 ARMED），避免执行链路
# 取不到参考价而把 MARKET 直发成 LimitPrice=0。
PROTECTIVE_TICK_MAX_AGE_SECONDS = 120.0
# CTP-D（设计 §8.1）：MD 不健康时 TQ 回退保护单的最大行情年龄。TQ 不是
# 执行源，只允许“新鲜到可视为当前价”的 reduce-only 回退；超过即 P0 保持 ARMED。
PROTECTIVE_TQ_FALLBACK_MAX_AGE_SECONDS = 5.0
# 保护单触发行情来源（与 migration CHECK 的允许集合一致）。
PROTECTIVE_QUOTE_SOURCE_CTP = "ctp"
PROTECTIVE_QUOTE_SOURCE_TQ_FALLBACK = "tq_fallback"
# CTP-D：TQ 回退“有快照但不可用”的原因集合——写 P1 PROTECTIVE_FALLBACK_REJECTED，
# 与完全无行情（TQ_NO_SNAPSHOT/REDIS_UNAVAILABLE → P0）区分，便于告警分流。
PROTECTIVE_FALLBACK_REJECTED_REASONS = frozenset(
    {
        QuoteUnavailableReason.TQ_STALE,
        QuoteUnavailableReason.MARKET_CLOSED,
        QuoteUnavailableReason.CONTRACT_MISMATCH,
        QuoteUnavailableReason.INVALID_PAYLOAD,
    }
)
# P0-1：resync 失败退避基数（秒）；指数退避上限 30s。
RESYNC_BACKOFF_SECONDS = 2.0
# P1-1：resync 持续失败超过该时长必须写风险事件/告警（保护单被无限延后）。
RESYNC_STALL_ALERT_SECONDS = 300.0
# 保护单等待/过期类日志限频（秒），避免每单每秒刷 info。
PROTECTIVE_LOG_INTERVAL_SECONDS = 60.0
# P0-B：执行完成后等待成交投影（api_dashboard FillWriter）落库的最长时间。
# DB 成交投影是“本单已平量”的唯一权威来源，不能用账户总持仓差代替。
PROTECTIVE_FILL_PROJECTION_WAIT_SECONDS = 1.0
# P0-C：重新武装前撤残留活动订单的确认窗口；确认不了就不自动 rearm。
PROTECTIVE_CANCEL_CONFIRM_SECONDS = 2.0
# P0-C：rearm 失败退避（指数增长，上限 60s）与最大连续失败次数，
# 避免零成交/撤单未确认时每秒重复发单。
PROTECTIVE_REARM_COOLDOWN_SECONDS = 5.0
PROTECTIVE_REARM_MAX_ATTEMPTS = 3
FINISHED_ORDER_STATUSES = frozenset({"FILLED", "CANCELLED", "REJECTED"})


def _symbol_of(contract: str) -> str:
    """合约代码 → 品种符号（rb2601 → rb）。"""
    return "".join(ch for ch in contract if not ch.isdigit())


def _normalize_contract(contract: str) -> str:
    """合约归一化：tq_stream 形如 ``SHFE.rb2701``，执行侧只认 ``rb2701``。"""
    value = str(contract).strip()
    return value.split(".")[-1] if "." in value else value


def _current_main_contract(symbol: str) -> str:
    """当前主力合约（TQ 快照 → 本地配置 → 交易所规则）；无法确认时返回空串。

    不能用 ``get_instrument(symbol).contract``：注册表的 contract 是
    ``{symbol}9999`` 静态占位，恒不等于真实合约，会把无 contract 的
    payload 全部误判为非主力。``resolve()`` 的兜底占位同样不视为主力。
    """
    if not symbol:
        return ""
    try:
        # 延迟导入：main_contract_service 依赖 pandas，避免进程启动即加载。
        from ..trading.application.main_contract_service import resolve as resolve_main

        resolved = _normalize_contract(resolve_main(symbol))
    except Exception:  # noqa: BLE001 - 解析失败按“合约不可确认”降级
        return ""
    if not resolved or resolved == f"{symbol}9999":
        return ""
    return resolved


def _tick_from_payload(payload: dict[str, Any], contract: str) -> Tick | None:
    """md 快照 payload → Tick；字段缺失/非法/价格为 0 返回 None。"""
    try:
        ts = datetime.fromisoformat(str(payload["ts"]))
        last = Decimal(str(payload.get("last", "0")))
        if last <= 0:
            return None
        return Tick(
            symbol=contract,
            ts=ts,
            last_price=Price(last),
            volume=Quantity(Decimal(str(payload.get("volume", "0") or 0))),
            open_interest=Quantity(Decimal(str(payload.get("open_interest", "0") or 0))),
            bid_price=Price(Decimal(str(payload["bid1"]))) if payload.get("bid1") else None,
            ask_price=Price(Decimal(str(payload["ask1"]))) if payload.get("ask1") else None,
        )
    except (KeyError, ValueError, ArithmeticError, TypeError):
        return None


def _quote_ts_for_storage(tick: Tick) -> datetime | None:
    """触发报价时间按北京时间落库（naive 视为容器本地时间，aware 转 CST）。

    只用于 ``protective_orders.trigger_quote_ts``；不改变 tick 本身的比较口径
    （``_tick_stale`` 另行处理 naive/aware），禁止在别处自行 +8。
    """
    ts = tick.ts
    if ts is None:  # pragma: no cover - Tick.ts 必填，防御旧回放源
        return None
    return to_cst(ts)


def _payload_to_command(payload: dict[str, object]) -> OrderCommand:
    """总线 JSON → OrderCommand（协议见 bus.py：trade.order）。"""

    def optional_decimal(key: str) -> Decimal | None:
        raw = payload.get(key)
        return Decimal(str(raw)) if raw not in (None, "") else None

    limit = optional_decimal("limit_price")
    stop_loss = optional_decimal("stop_loss_price")
    take_profit = optional_decimal("take_profit_price")
    trail_distance = optional_decimal("trail_distance")
    command = OrderCommand(
        instance_id=str(payload.get("instance_id", "")),
        contract=str(payload.get("contract", "")),
        symbol=str(payload.get("symbol", "")) or _symbol_of(str(payload.get("contract", ""))),
        direction=Direction(str(payload.get("direction", "LONG"))),
        offset=Offset(str(payload.get("offset", "OPEN"))),
        quantity=Quantity(Decimal(str(payload.get("quantity", "0")))),
        price_type=PriceType(str(payload.get("price_type", "LIMIT"))),
        limit_price=Price(limit) if limit is not None else None,
        signal_id=(str(payload["signal_id"]) if payload.get("signal_id") else None),
        account_id=(int(str(payload["account_id"])) if payload.get("account_id") else None),
        # P0-1：保护单字段必须在总线往返中保留，否则 trade.fill 不带止损止盈，
        # FillWriter 不会建保护单。
        stop_loss_price=Price(stop_loss) if stop_loss is not None else None,
        take_profit_price=Price(take_profit) if take_profit is not None else None,
        trailing_mode=str(payload.get("trailing_mode") or "NONE"),
        trail_distance=trail_distance,
        round_id=(str(payload["round_id"]) if payload.get("round_id") else None),
    )
    # F-82：发送端生成幂等键，接收端校验一致；缺失按计算值兼容旧发送端，
    # 不一致说明协议/状态被篡改，直接丢弃（fail-closed，不带病下单）。
    sent_key = payload.get("idempotency_key")
    if sent_key not in (None, "") and str(sent_key) != command.idempotency_key:
        raise ValueError(
            f"idempotency_key 不一致: payload={sent_key} 计算={command.idempotency_key}"
        )
    return command


async def _reserve_order(command: OrderCommand) -> bool:
    """生产路径：以 idempotency_key 原子占位，重复返回 False。"""
    return await claim_order_idempotency(command_reservation_record(command))


async def _reject_order(
    command: OrderCommand, reason: str, submitted: bool
) -> None:
    """未下发柜台即失败：把占位行置 REJECTED，避免对账把它当活动委托。

    ``submitted=True`` 表示订单已经交给 OrderPort（提交后的等待/撤单阶段
    异常）——必须保留 PENDING 等投影/对账，不能误置为废单；此时占位行
    仍受 ``compare_orders`` 的占位标记保护，不会阻断账号。
    """
    if submitted:
        logger.warning(
            "订单已交柜台、执行期异常，保留占位行等投影/对账: "
            "idempotency_key=%s contract=%s reason=%s",
            command.idempotency_key,
            command.contract,
            reason,
        )
        return
    order_id = f"{command.instance_id}-{command.idempotency_key}"
    try:
        rejected = await reject_order_reservation(order_id, reason)
    except Exception as exc:  # noqa: BLE001 - 终态失败不得拖垮出口；对账按占位标记跳过
        logger.error(
            "占位行置 REJECTED 失败（对账将按占位标记跳过）order_id=%s: %s",
            order_id,
            exc,
        )
        return
    if not rejected:
        logger.warning(
            "占位行已推进或不存在，未置 REJECTED: order_id=%s contract=%s",
            order_id,
            command.contract,
        )


@dataclass(frozen=True)
class OrderPermissionDenial:
    """出口权限拒绝（B-014）：原因码 + 用户可读文案 + 审计 detail 扩展。"""

    reason_code: str
    reason: str
    detail: dict[str, Any] = field(default_factory=dict)


def _permission_detail(
    command: OrderCommand,
    *,
    order_kind: str,
    reason_code: str,
    reason: str,
    account: TradeAccount | None = None,
    user: WebUser | None = None,
    instance_bound_account_id: int | None = None,
    owner_id: int | None = None,
) -> dict[str, Any]:
    """拒绝事件 detail（INV-87-14/15：环境原始值、判定值、broker 提示与权限依据）。"""
    raw_environment = account.environment if account is not None else None
    broker_id = account.broker_id if account is not None else None
    return {
        "order_kind": order_kind,
        "instance_id": command.instance_id,
        "account_id": command.account_id,
        "owner_id": owner_id,
        "account_environment": raw_environment,
        "effective_environment": (
            effective_environment(raw_environment) if account is not None else None
        ),
        "broker_id": broker_id,
        "environment_warning": (
            environment_warning(raw_environment, broker_id) if account is not None else None
        ),
        "live_enabled": bool(user.live_enabled) if user is not None else None,
        "instance_bound_account_id": instance_bound_account_id,
        "reason_code": reason_code,
        "reason": reason,
        "contract": command.contract,
        "signal_id": command.signal_id,
        "source": ORDER_CHANNEL,
    }


async def _order_permission_denied(
    command: OrderCommand,
) -> OrderPermissionDenial | None:
    """F-87 INV-87-3/7 + B-014/B-016：报单出口前的权限校验。

    - 策略单：instance → owner → user，要求 status=active；订单 ``account_id``
      必须非空且等于实例启动绑定账号，账号归属必须等于实例 owner；执行环境
      按绑定账号 ``effective_environment`` 实时重算，LIVE 要求 live_enabled
      （INV-16-5/6/7）；
    - 手动单（instance_id 为 ``manual``/空）：account → owner → user →
      effective_environment；只有显式 SIM 跳过 live_enabled，其余（LIVE/
      UNKNOWN/缺失/非法）按 LIVE 处理（INV-87-9/10/11）；
    - ``broker_id`` 仅生成 environment_warning，不参与判定、不降级（INV-87-18）；
    - owner_id 为空、实例无绑定账号一律拒绝（fail-closed，不视为管理员实例）。

    返回拒绝原因；``None`` 表示放行。查库异常向上抛，由调用方按
    DB 不可用 fail-closed 拒绝报单（不缓存“允许”结论）。
    """
    async with database.session() as session:
        if command.instance_id in ("", "manual"):
            if command.account_id is None:
                reason_code = "PERMISSION_ACCOUNT_MISSING"
                reason = "手动单缺少交易账号"
                return OrderPermissionDenial(
                    reason_code,
                    reason,
                    _permission_detail(
                        command,
                        order_kind="MANUAL",
                        reason_code=reason_code,
                        reason=reason,
                    ),
                )
            account = await session.get(TradeAccount, command.account_id)
            if account is None or account.owner_id is None:
                reason_code = "PERMISSION_OWNER_MISSING"
                reason = PERMISSION_OWNER_MISSING
                return OrderPermissionDenial(
                    reason_code,
                    reason,
                    _permission_detail(
                        command,
                        order_kind="MANUAL",
                        reason_code=reason_code,
                        reason=reason,
                        account=account,
                    ),
                )
            user = await session.get(WebUser, int(account.owner_id))
            if user is None or user.status != "active":
                reason_code = "PERMISSION_USER_DISABLED"
                reason = PERMISSION_USER_DISABLED
                return OrderPermissionDenial(
                    reason_code,
                    reason,
                    _permission_detail(
                        command,
                        order_kind="MANUAL",
                        reason_code=reason_code,
                        reason=reason,
                        account=account,
                        user=user,
                        owner_id=int(account.owner_id),
                    ),
                )
            warning = environment_warning(account.environment, account.broker_id)
            if warning is not None:
                logger.warning(
                    "手动单账号声明 SIM 但 broker 不在仿真提示集合"
                    "（仅警告，不改变判定）account_id=%s broker_id=%s environment_warning=%s",
                    command.account_id,
                    account.broker_id,
                    warning,
                )
            if effective_environment(account.environment) == ENVIRONMENT_SIM:
                return None
            if bool(user.live_enabled):
                return None
            if normalize_environment(account.environment) == ENVIRONMENT_UNKNOWN:
                reason_code = "PERMISSION_ACCOUNT_ENV_UNKNOWN"
                reason = PERMISSION_ACCOUNT_ENV_UNKNOWN
            else:
                reason_code = "PERMISSION_LIVE_DISABLED"
                reason = PERMISSION_LIVE_DISABLED
            return OrderPermissionDenial(
                reason_code,
                reason,
                _permission_detail(
                    command,
                    order_kind="MANUAL",
                    reason_code=reason_code,
                    reason=reason,
                    account=account,
                    user=user,
                    owner_id=int(account.owner_id),
                ),
            )
        instance = (
            await session.execute(
                select(StrategyInstance).where(
                    StrategyInstance.instance_id == command.instance_id
                )
            )
        ).scalar_one_or_none()
        if instance is None or instance.owner_id is None:
            reason_code = "PERMISSION_OWNER_MISSING"
            reason = PERMISSION_OWNER_MISSING
            return OrderPermissionDenial(
                reason_code,
                reason,
                _permission_detail(
                    command,
                    order_kind="STRATEGY",
                    reason_code=reason_code,
                    reason=reason,
                    instance_bound_account_id=(
                        int(instance.account_id)
                        if instance is not None and instance.account_id is not None
                        else None
                    ),
                ),
            )
        user = await session.get(WebUser, int(instance.owner_id))
        if user is None or user.status != "active":
            reason_code = "PERMISSION_USER_DISABLED"
            reason = PERMISSION_USER_DISABLED
            return OrderPermissionDenial(
                reason_code,
                reason,
                _permission_detail(
                    command,
                    order_kind="STRATEGY",
                    reason_code=reason_code,
                    reason=reason,
                    user=user,
                    instance_bound_account_id=(
                        int(instance.account_id)
                        if instance.account_id is not None
                        else None
                    ),
                    owner_id=int(instance.owner_id),
                ),
            )
        # INV-16-7：策略订单账号必须非空、等于实例启动绑定账号，且账号归属
        # 与实例 owner 一致；任一不满足即拒绝，不下发柜台。
        if command.account_id is None:
            reason_code = "PERMISSION_ACCOUNT_MISSING"
            reason = "策略订单缺少交易账号"
            return OrderPermissionDenial(
                reason_code,
                reason,
                _permission_detail(
                    command,
                    order_kind="STRATEGY",
                    reason_code=reason_code,
                    reason=reason,
                    user=user,
                    instance_bound_account_id=(
                        int(instance.account_id)
                        if instance.account_id is not None
                        else None
                    ),
                    owner_id=int(instance.owner_id),
                ),
            )
        if instance.account_id is None:
            reason_code = "PERMISSION_ACCOUNT_MISSING"
            reason = "策略实例缺少启动绑定的交易账号"
            return OrderPermissionDenial(
                reason_code,
                reason,
                _permission_detail(
                    command,
                    order_kind="STRATEGY",
                    reason_code=reason_code,
                    reason=reason,
                    user=user,
                    owner_id=int(instance.owner_id),
                ),
            )
        bound_account_id = int(instance.account_id)
        if int(command.account_id) != bound_account_id:
            reason_code = "PERMISSION_ACCOUNT_BINDING_MISMATCH"
            reason = "策略订单账号与实例绑定账号不一致"
            return OrderPermissionDenial(
                reason_code,
                reason,
                _permission_detail(
                    command,
                    order_kind="STRATEGY",
                    reason_code=reason_code,
                    reason=reason,
                    user=user,
                    instance_bound_account_id=bound_account_id,
                    owner_id=int(instance.owner_id),
                ),
            )
        account = await session.get(TradeAccount, bound_account_id)
        if (
            account is None
            or account.owner_id is None
            or int(account.owner_id) != int(instance.owner_id)
        ):
            reason_code = "PERMISSION_ACCOUNT_BINDING_MISMATCH"
            reason = "策略实例绑定账号不存在或不属于实例归属用户"
            return OrderPermissionDenial(
                reason_code,
                reason,
                _permission_detail(
                    command,
                    order_kind="STRATEGY",
                    reason_code=reason_code,
                    reason=reason,
                    account=account,
                    user=user,
                    instance_bound_account_id=bound_account_id,
                    owner_id=int(instance.owner_id),
                ),
            )
        warning = environment_warning(account.environment, account.broker_id)
        if warning is not None:
            logger.warning(
                "策略单绑定账号声明 SIM 但 broker 不在仿真提示集合"
                "（仅警告，不改变判定）instance_id=%s account_id=%s broker_id=%s "
                "environment_warning=%s",
                command.instance_id,
                bound_account_id,
                account.broker_id,
                warning,
            )
        if effective_environment(account.environment) == ENVIRONMENT_SIM:
            return None
        if bool(user.live_enabled):
            return None
        reason_code = "PERMISSION_LIVE_DISABLED"
        reason = PERMISSION_LIVE_DISABLED
        return OrderPermissionDenial(
            reason_code,
            reason,
            _permission_detail(
                command,
                order_kind="STRATEGY",
                reason_code=reason_code,
                reason=reason,
                account=account,
                user=user,
                instance_bound_account_id=bound_account_id,
                owner_id=int(instance.owner_id),
            ),
        )
        return None


async def _deny_order_by_permission(
    bus: MessageBus,
    command: OrderCommand,
    denial: OrderPermissionDenial,
    logger: object,
) -> None:
    """权限拒绝：不下柜台，写 P0 风险事件/审计并回 ERROR 回执（INV-87-3/5/14）。"""
    detail = dict(denial.detail)
    detail.setdefault("instance_id", command.instance_id)
    detail.setdefault("account_id", command.account_id)
    detail.setdefault("contract", command.contract)
    detail.setdefault("signal_id", command.signal_id)
    detail.setdefault("source", ORDER_CHANNEL)
    try:
        async with database.session() as session:
            session.add(
                RiskEvent(
                    rule=PERMISSION_REVOKED_RULE,
                    severity="P0",
                    instance_id=command.instance_id or None,
                    detail=detail,
                )
            )
            session.add(
                AuditLog(
                    action="trade.order.permission_revoked",
                    actor="trade_gateway",
                    detail=detail,
                )
            )
    except Exception as exc:  # noqa: BLE001 - 拒绝结果优先，审计失败只告警
        logger.warning(  # type: ignore[attr-defined]
            "权限拒绝事件落库失败 instance_id=%s: %s", command.instance_id, exc
        )
    # 回执失败只影响通知，不得让权限拒绝分支抛出并拖垮消费循环（S1）。
    await _safe_publish_status(
        bus,
        {
            "contract": command.contract,
            "symbol": command.symbol,
            "instance_id": command.instance_id,
            "signal_id": command.signal_id,
            "account_id": command.account_id,
            "status": "ERROR",
            "msg": f"拒绝报单: 权限已撤销（{denial.reason}）",
        },
        logger,
    )


async def _deny_order_by_margin(
    bus: MessageBus,
    command: OrderCommand,
    denial: MarginDenial,
    logger: object,
) -> None:
    """R-10 拒绝：不投递 CTP、不占幂等键；写风险事件/审计/策略日志并回 ERROR。

    INV-R10-12：每次拒绝必须同时落 ``risk_events`` 与 ``audit_log``；落库失败
    只告警，拒绝结果不回退（§8.2.9）。
    """
    detail = dict(denial.detail)
    detail.setdefault("instance_id", command.instance_id)
    detail.setdefault("account_id", command.account_id)
    detail.setdefault("contract", command.contract)
    detail.setdefault("signal_id", command.signal_id)
    detail.setdefault("source", ORDER_CHANNEL)
    try:
        async with database.session() as session:
            session.add(
                RiskEvent(
                    rule=denial.error_code,
                    severity="P1",
                    instance_id=command.instance_id or None,
                    detail=detail,
                )
            )
            session.add(
                AuditLog(
                    action=R10_AUDIT_ACTION,
                    actor="trade_gateway",
                    detail=detail,
                )
            )
            if command.instance_id:
                session.add(
                    StrategyLog(
                        instance_id=command.instance_id,
                        level="WARNING",
                        message=denial.message,
                    )
                )
    except Exception as exc:  # noqa: BLE001 - 拒绝结果优先，审计失败只告警
        logger.warning(  # type: ignore[attr-defined]
            "R-10 拒绝事件落库失败 instance_id=%s: %s", command.instance_id, exc
        )
    try:
        await _publish_status(
            bus,
            {
                "contract": command.contract,
                "symbol": command.symbol,
                "instance_id": command.instance_id,
                "signal_id": command.signal_id,
                "account_id": command.account_id,
                "idempotency_key": command.idempotency_key,
                "status": "ERROR",
                "error_code": denial.error_code,
                "risk_rule": denial.error_code,
                "risk_detail": detail,
                "msg": denial.message,
            },
        )
    except Exception as exc:  # noqa: BLE001 - 发布失败不得退出订单消费循环
        logger.warning(  # type: ignore[attr-defined]
            "R-10 拒绝状态发布失败 instance_id=%s: %s", command.instance_id, exc
        )


QUOTE_UNAVAILABLE = "QUOTE_UNAVAILABLE"
QUOTE_AUDIT_ACTION = "trade.order.quote_rejected"


@dataclass(frozen=True)
class ExecutionQuoteDenial:
    """执行行情门拒绝（F80 §10.1）：只允许本账号执行源，不可用即 fail-closed。"""

    reason_code: str
    message: str
    detail: dict[str, Any]


def _execution_quality(environment: str) -> QuoteQuality:
    """LIVE 只认 ``executable``，SIM 只认 ``sim_executable``（设计 §7.3）。"""
    return (
        QuoteQuality.SIM_EXECUTABLE
        if environment == ENVIRONMENT_SIM
        else QuoteQuality.EXECUTABLE
    )


async def _order_quote_check(
    command: OrderCommand,
    *,
    read_quote: Callable[[str, str | None, int | None], QuoteSnapshot],
    environment_for: Callable[[int | None], str],
    ensure_symbol: Callable[[str, int | None], Awaitable[None]] | None = None,
) -> ExecutionQuoteDenial | None:
    """所有 OPEN（含手工单/未开 R-10 的策略单）的 LIVE 执行行情门。

    - LIVE：必须是本账号 CTP ``executable`` 快照；TQ/日线/旧 tick 永不替代
      （INV-80-5/6）；``session_down`` 即使快照仍在 TTL 内也会被 reader 置为
      unavailable；
    - SIM：``sim_executable``（TQ 主、必要时整体切 CTP）；
    - 平仓/撤单不依赖行情，不阻断（设计 §10.1）；行情读取异常同样拒绝。
    """
    if _is_reduce_only(command):
        return None
    environment = environment_for(command.account_id)
    # SIM 首单可能尚未订阅 TQ：沿用原有按需订阅等待后再判定；LIVE 的
    # ensure_symbol 直接返回（LIVE 只由 md_gateway 动态订阅 CTP）。
    if environment == ENVIRONMENT_SIM and ensure_symbol is not None:
        try:
            await ensure_symbol(command.symbol, command.account_id)
        except Exception as exc:  # noqa: BLE001 - 订阅失败仍需 fail-closed 判定行情
            logger.warning(
                "SIM 执行前行情订阅失败 symbol=%s account_id=%s: %s",
                command.symbol,
                command.account_id,
                exc,
            )
    try:
        snapshot = read_quote(command.symbol, command.contract, command.account_id)
    except Exception as exc:  # noqa: BLE001 - 行情读取异常必须拒绝报单
        # 显式标注：两个分支的 detail 值类型不同（int/str/None/float），
        # 不能由第一处赋值把变量窄化成 str | int | None。
        detail: dict[str, Any] = {
            "reason": QuoteUnavailableReason.REDIS_UNAVAILABLE.value,
            "environment": environment,
            "account_id": command.account_id,
            "contract": command.contract,
            "error": str(exc),
        }
        return ExecutionQuoteDenial(
            QUOTE_UNAVAILABLE,
            f"执行行情不可用：{detail['reason']}",
            detail,
        )
    expected = _execution_quality(environment)
    if snapshot.quality is expected:
        return None
    reason = (
        snapshot.reason.value if snapshot.reason is not None else "QUOTE_UNAVAILABLE"
    )
    detail = {
        "reason": reason,
        "environment": environment,
        "account_id": command.account_id,
        "contract": command.contract,
        "symbol": command.symbol,
        "source": snapshot.source,
        "quality": snapshot.quality.value,
        "capability": snapshot.capability,
        "age_seconds": snapshot.age_seconds,
        "expected_quality": expected.value,
    }
    return ExecutionQuoteDenial(
        QUOTE_UNAVAILABLE,
        f"执行行情不可用（{reason}）：{command.contract} 需要 {expected.value}，实际 {snapshot.quality.value}",
        detail,
    )


async def _deny_order_by_quote(
    bus: MessageBus,
    command: OrderCommand,
    denial: ExecutionQuoteDenial,
    logger: object,
) -> None:
    """执行行情门拒绝：不下柜台、不占幂等键；写 risk_events/audit_log 并回 ERROR。"""
    detail = dict(denial.detail)
    detail.setdefault("instance_id", command.instance_id)
    detail.setdefault("account_id", command.account_id)
    detail.setdefault("contract", command.contract)
    detail.setdefault("signal_id", command.signal_id)
    detail.setdefault("source", ORDER_CHANNEL)
    try:
        async with database.session() as session:
            session.add(
                RiskEvent(
                    rule=QUOTE_UNAVAILABLE,
                    severity="P1",
                    instance_id=command.instance_id or None,
                    detail=detail,
                )
            )
            session.add(
                AuditLog(
                    action=QUOTE_AUDIT_ACTION,
                    actor="trade_gateway",
                    detail=detail,
                )
            )
            if command.instance_id and command.instance_id not in ("", "manual"):
                session.add(
                    StrategyLog(
                        instance_id=command.instance_id,
                        level="WARNING",
                        message=denial.message,
                    )
                )
    except Exception as exc:  # noqa: BLE001 - 拒绝结果优先，审计失败只告警
        logger.warning(  # type: ignore[attr-defined]
            "执行行情拒绝事件落库失败 instance_id=%s: %s", command.instance_id, exc
        )
    try:
        await _publish_status(
            bus,
            {
                "contract": command.contract,
                "symbol": command.symbol,
                "instance_id": command.instance_id,
                "signal_id": command.signal_id,
                "account_id": command.account_id,
                "idempotency_key": command.idempotency_key,
                "status": "ERROR",
                "error_code": denial.reason_code,
                "risk_rule": denial.reason_code,
                "risk_detail": detail,
                "msg": denial.message,
            },
        )
    except Exception as exc:  # noqa: BLE001 - 发布失败不得退出订单消费循环
        logger.warning(  # type: ignore[attr-defined]
            "执行行情拒绝状态发布失败 instance_id=%s: %s", command.instance_id, exc
        )


async def _warn_margin_drift(
    command: OrderCommand,
    session: AsyncSession,
    *,
    quote_payload: Callable[[str, str], dict[str, Any] | None],
    main_contract: Callable[[str], str],
    account_funds: Callable[[int], Awaitable[dict[str, Any] | None]] | None,
) -> None:
    """RC-D 出口资金预检：本地 profile 估算 vs 柜台资金，偏差只告警 P1。

    柜台 ``Available``/``CurrMargin`` 为权威；本函数**不阻断**已通过 R-10 的
    报单（设计 §6/§11），任何预检/落库异常都只告警。
    """
    account_id = getattr(command, "account_id", None)
    if account_id is None or account_funds is None:
        return
    try:
        broker_account = await account_funds(int(account_id))
        if not broker_account:
            return
        precheck = await evaluate_funds_precheck(
            command,
            session,
            broker_account=broker_account,
            quote_payload=quote_payload,
            main_contract=main_contract,
        )
    except Exception as exc:  # noqa: BLE001 - 预检只告警，不得影响已放行报单
        logger.warning(
            "出口资金预检异常（只告警） instance_id=%s account_id=%s: %s",
            command.instance_id,
            account_id,
            exc,
        )
        return
    if precheck is None or precheck.drift_detail is None:
        return
    detail = dict(precheck.drift_detail)
    detail.setdefault("source", ORDER_CHANNEL)
    # RC-D P0：告警必须用独立事务。共用 R-10 的只读会话时，告警 add/commit
    # 的异常会被外层 R-10 except 捕获并转成 R10_DATA_UNAVAILABLE，误拒已放行
    # 的报单。这里任何失败都只记日志，绝不影响 R-10 结论。
    try:
        async with database.session() as alert_session:
            alert_session.add(
                RiskEvent(
                    rule=MARGIN_ESTIMATE_DRIFT,
                    severity="P1",
                    instance_id=command.instance_id or None,
                    detail=detail,
                )
            )
            alert_session.add(
                AuditLog(
                    action=MARGIN_DRIFT_AUDIT_ACTION,
                    actor="trade_gateway",
                    detail=detail,
                )
            )
    except Exception as exc:  # noqa: BLE001 - 告警失败不得阻断报单
        logger.warning(
            "保证金偏差告警落库失败（独立事务，不影响 R-10）instance_id=%s: %s",
            command.instance_id,
            exc,
        )


async def _order_margin_check(
    command: OrderCommand,
    *,
    quote_payload: Callable[[str, str, int | None], dict[str, Any] | None],
    main_contract: Callable[[str], str],
    account_funds: Callable[[int], Awaitable[dict[str, Any] | None]] | None = None,
) -> MarginDenial | None:
    """生产 R-10 守卫：只评估策略 OPEN；手工单/平仓单直接放行（§8.4.2）。"""
    if command.instance_id in ("", "manual"):
        return None
    if str(command.offset) != "OPEN":
        return None
    # F80-B：R-10 行情必须绑定委托账号（INV-80-2）。账号不注入时 reader 在
    # LIVE 只会返回 NO_ACTIVE_ACCOUNT，等于所有市价单 fail-closed；这里只补
    # 账号维度，不改变 reader 的选源/不回退 TQ 语义。
    account_id = getattr(command, "account_id", None)

    def _quote_for_account(
        symbol: str, contract: str
    ) -> dict[str, Any] | None:
        return quote_payload(symbol, contract, account_id)

    try:
        async with database.session() as session:
            denial = await evaluate_open_margin(
                command,
                session,
                quote_payload=_quote_for_account,
                main_contract=main_contract,
            )
            if denial is not None:
                return denial
            # RC-D：R-10 通过后做出口资金预检（柜台权威，偏差只告警）。
            await _warn_margin_drift(
                command,
                session,
                quote_payload=_quote_for_account,
                main_contract=main_contract,
                account_funds=account_funds,
            )
            return None
    except RiskDataUnavailable as exc:
        return data_unavailable_denial(command, exc.reason)
    except Exception as exc:  # noqa: BLE001 - DB/查询异常必须 fail-closed
        logger.warning(
            "R-10 评估异常，拒绝报单 instance_id=%s contract=%s: %s",
            command.instance_id,
            command.contract,
            exc,
        )
        return data_unavailable_denial(command, "风控查询异常")


def _outbox_id_from_payload(payload: dict[str, object]) -> str | None:
    """识别 outbox 信封；无 outbox_id 返回 None（O4-D 后视为非法并丢弃）。"""
    raw = payload.get("outbox_id")
    if raw in (None, ""):
        return None
    return str(raw)


# 订单已交柜台/已终态：重复投递只能 ACKED，不得再次下发。
# 与 order_outbox.SUBMITTED_ORDER_STATUSES 同源，避免两处状态集合漂移。
_SUBMITTED_ORDER_STATUSES = SUBMITTED_ORDER_STATUSES
# 权限校验里的基础设施暂态：不写 outbox 终态，等 dispatcher 重发。
_OUTBOX_TRANSIENT_PERMISSION_CODES = frozenset({"PERMISSION_DB_UNAVAILABLE"})

# O2-B（INV-O2-7）：策略单执行前的 intent 活动门控。outbox ``signal_id`` 即
# ``strategy_order_intents.intent_id``（``build_order_payload`` 同源）。
STRATEGY_OUTBOX_SOURCE = "STRATEGY"
OUTBOX_INTENT_NOT_ACTIVE = "INTENT_NOT_ACTIVE"
OUTBOX_STRATEGY_ACTIVE_INTENTS = frozenset({"EXECUTING", "UNKNOWN"})
AUDIT_OUTBOX_INTENT_NOT_ACTIVE = "trade.outbox_intent_not_active"


def _outbox_status_payload(row: OrderOutbox, command: OrderCommand) -> dict[str, Any]:
    """outbox 回执（trade.order.status）；不伪造成交状态，只暴露投递语义。"""
    return {
        "contract": command.contract,
        "symbol": command.symbol,
        "instance_id": command.instance_id,
        "signal_id": command.signal_id,
        "account_id": command.account_id,
        "idempotency_key": command.idempotency_key,
        "order_id": row.order_id,
        "outbox_id": row.outbox_id,
        "batch_id": row.batch_id,
        "outbox_status": row.status,
        "result_code": row.result_code,
        "status": row.status,
        "replay": True,
    }


async def _safe_publish_status(
    bus: Any, payload: dict[str, Any], logger: object
) -> None:
    """状态回执失败不得影响 outbox/orders（前端由查询接口补偿）。"""
    try:
        await _publish_status(bus, payload)
    except Exception as exc:  # noqa: BLE001 - 回执失败不得拖垮出口
        logger.warning(  # type: ignore[attr-defined]
            "outbox 状态回执发布失败 outbox_id=%s: %s",
            payload.get("outbox_id"),
            exc,
        )


async def _write_outbox_state(
    outbox_id: str,
    writer: Callable[..., Awaitable[bool]],
    *,
    logger: object,
    **kwargs: Any,
) -> bool:
    """条件更新 outbox 状态；写失败只告警（ack 失败不能回滚已执行订单）。"""
    try:
        return bool(await writer(outbox_id, **kwargs))
    except Exception as exc:  # noqa: BLE001 - 状态写失败由重发幂等收敛
        logger.error(  # type: ignore[attr-defined]
            "outbox 状态写回失败 outbox_id=%s writer=%s result_code=%s: %s",
            outbox_id,
            getattr(writer, "__name__", writer),
            kwargs.get("result_code"),
            exc,
        )
        return False


async def _outbox_order_state(command: OrderCommand) -> str:
    """占位失败时查 orders：``submitted`` / ``orphan`` / ``unknown``。

    - ``submitted``：已下发（有 OrderRef）或已进入柜台终态，可安全 ACK；
    - ``orphan``：仍有占位标记（``RESERVATION_REASON``）且无 OrderRef，
      即占位成功但未下发；
    - ``unknown``：行不可见或状态无法判定——保持 PUBLISHED 等重发，绝不
      凭猜测写 DEAD（S2：执行中被重发的占位行不得被误判孤儿）。
    """
    async with database.session() as session:
        row = (
            await session.execute(
                select(Order).where(Order.idempotency_key == command.idempotency_key)
            )
        ).scalar_one_or_none()
    if row is None:
        # 占位返回 False 必有行；行被删/不可见时没有“占位未下发”的证据。
        return "unknown"
    if row.order_ref not in (None, "") or str(row.status).upper() in _SUBMITTED_ORDER_STATUSES:
        return "submitted"
    if (
        str(row.status).upper() == "PENDING"
        and row.reject_reason == RESERVATION_REASON
    ):
        return "orphan"
    return "unknown"


async def _strategy_outbox_intent_state(row: OrderOutbox) -> str:
    """策略 outbox 关联 intent 的活动态（INV-O2-7，三态判定）。

    - ``active``：intent 存在、实例/账号匹配且 ``EXECUTING/UNKNOWN``；
    - ``inactive``：intent 不存在、已终态或归属不一致 → 拒绝执行；
    - ``unknown``：查询异常（DB 不可用）→ fail-closed：不执行，也**不写
      终态**，保持 PUBLISHED 等 dispatcher 重发（DB 不可用 ≠ intent 已取消）。
    """
    signal_id = str(row.signal_id or "").strip()
    if not signal_id:
        return "inactive"
    try:
        async with database.session() as session:
            intent = (
                await session.execute(
                    select(StrategyOrderIntent).where(
                        StrategyOrderIntent.intent_id == signal_id
                    )
                )
            ).scalar_one_or_none()
    except Exception as exc:  # noqa: BLE001 - DB 不可用绝不放行策略单
        logger.error(
            "P0 策略 outbox intent 门控查询失败（保持 PUBLISHED 等重发）"
            " outbox_id=%s signal_id=%s: %s",
            row.outbox_id,
            signal_id,
            exc,
        )
        return "unknown"
    if intent is None:
        return "inactive"
    if str(intent.instance_id) != str(row.instance_id):
        return "inactive"
    # 归属必须精确一致：intent 缺账号（历史行）或与 outbox 行账号不同都
    # fail-closed，避免把 A 账号的策略意图发到 B 账号柜台。
    if row.account_id is None or intent.account_id is None:
        return "inactive"
    if int(intent.account_id) != int(row.account_id):
        return "inactive"
    if str(intent.status).upper() not in OUTBOX_STRATEGY_ACTIVE_INTENTS:
        return "inactive"
    return "active"


async def _record_intent_not_active(
    row: OrderOutbox, command: OrderCommand, logger: object
) -> None:
    """intent 非活动拒绝证据（audit + P1 risk）；失败不得阻断拒绝落终态。"""
    detail = {
        "outbox_id": row.outbox_id,
        "intent_id": row.signal_id,
        "instance_id": row.instance_id,
        "account_id": row.account_id,
        "contract": command.contract,
        "idempotency_key": command.idempotency_key,
        "result_code": OUTBOX_INTENT_NOT_ACTIVE,
    }
    try:
        async with database.session() as session:
            session.add(
                AuditLog(
                    action=AUDIT_OUTBOX_INTENT_NOT_ACTIVE,
                    actor="system",
                    detail=detail,
                )
            )
            session.add(
                RiskEvent(
                    rule=OUTBOX_INTENT_NOT_ACTIVE,
                    severity="P1",
                    instance_id=row.instance_id,
                    detail=detail,
                )
            )
    except Exception as exc:  # noqa: BLE001 - 证据失败不阻断 outbox 终止
        logger.warning(  # type: ignore[attr-defined]
            "策略 outbox intent 非活动证据写入失败 outbox_id=%s: %s",
            row.outbox_id,
            exc,
        )


async def _consume_outbox_order(
    *,
    row: OrderOutbox,
    command: OrderCommand,
    executor: object,
    bus: MessageBus,
    logger: object,
    allowed: Callable[[], bool] | None,
    prepare: Callable[[str, int | None], Awaitable[None]] | None,
    reserve: Callable[[OrderCommand], Awaitable[bool]] | None,
    reject: Callable[[OrderCommand, str, bool], Awaitable[None]] | None,
    permission_check: Callable[[OrderCommand], Awaitable[OrderPermissionDenial | None]]
    | None,
    quote_check: Callable[[OrderCommand], Awaitable[ExecutionQuoteDenial | None]] | None,
    margin_check: Callable[[OrderCommand], Awaitable[MarginDenial | None]] | None,
    ready_check: Callable[[OrderCommand], None] | None,
) -> None:
    """消费带 outbox_id 的指令：保持现有门控顺序，并把结论写回 outbox 状态。

    状态口径（设计 §7.1/§7.2/§7.3）：
    - 终态行只重发回执，不执行；
    - 账号不一致/过期/出口前业务拒绝 → REJECTED（终态不重发）；
    - 基础设施/出口未就绪（DB、占位存储、CTP 未连接、对账/resync）→ 不写
      终态，保持 PUBLISHED 由 dispatcher 超时重发；
    - 占位失败：订单已下发/终态 → ACKED(DUPLICATE_SUPPRESSED)；占位孤儿 →
      DEAD(RESERVATION_ORPHAN)+P0，不自动接管；
    - 执行成功/已交柜台异常 → ACKED；未交柜台异常 → REJECTED。
    """
    if row.status in OUTBOX_TERMINAL_STATUSES:
        logger.info(  # type: ignore[attr-defined]
            "outbox 终态行重复投递，仅回执 outbox_id=%s status=%s result_code=%s",
            row.outbox_id,
            row.status,
            row.result_code,
        )
        await _safe_publish_status(bus, _outbox_status_payload(row, command), logger)
        return

    # INV-O7/O14：payload.account_id 必须等于行 account_id；不一致绝不执行。
    if (
        row.account_id is None
        or command.account_id is None
        or int(row.account_id) != int(command.account_id)
    ):
        logger.error(  # type: ignore[attr-defined]
            "P0 outbox 账号不一致，拒绝执行 outbox_id=%s row_account=%s payload_account=%s",
            row.outbox_id,
            row.account_id,
            command.account_id,
        )
        await _write_outbox_state(
            row.outbox_id,
            mark_outbox_reject,
            logger=logger,
            result_code="ACCOUNT_MISMATCH",
            error="payload.account_id 与 outbox 行不一致",
        )
        await _safe_publish_status(
            bus,
            {
                **_outbox_status_payload(row, command),
                "outbox_status": "REJECTED",
                "result_code": "ACCOUNT_MISMATCH",
                "status": "REJECTED",
                "msg": "拒绝执行：指令账号与 outbox 行不一致",
            },
            logger,
        )
        return

    # INV-O6：过期判定只用 DB 行权威 aware datetime，禁止比较 payload 字符串。
    if row.expires_at <= datetime.now(UTC):
        logger.error(  # type: ignore[attr-defined]
            "P0 outbox 指令已过期，拒绝执行 outbox_id=%s expires_at=%s",
            row.outbox_id,
            row.expires_at.isoformat(),
        )
        await _write_outbox_state(
            row.outbox_id,
            mark_outbox_reject,
            logger=logger,
            result_code="ORDER_EXPIRED",
            error="指令已超过 expires_at",
        )
        await _safe_publish_status(
            bus,
            {
                **_outbox_status_payload(row, command),
                "outbox_status": "REJECTED",
                "result_code": "ORDER_EXPIRED",
                "status": "REJECTED",
                "msg": "拒绝执行：指令已过期",
            },
            logger,
        )
        return

    # INV-O2-7：策略单（source=STRATEGY）执行前必须确认关联 intent 仍活动。
    # 门控 fail-closed：查询异常不执行、不写终态（等重发）；非活动 →
    # REJECTED(INTENT_NOT_ACTIVE)，绝不报单。手动单不受影响。
    if str(row.source).upper() == STRATEGY_OUTBOX_SOURCE:
        intent_state = await _strategy_outbox_intent_state(row)
        if intent_state == "unknown":
            return
        if intent_state != "active":
            logger.warning(  # type: ignore[attr-defined]
                "拒绝 outbox 报单: INTENT_NOT_ACTIVE outbox_id=%s signal_id=%s"
                " instance_id=%s",
                row.outbox_id,
                row.signal_id,
                row.instance_id,
            )
            await _record_intent_not_active(row, command, logger)
            await _write_outbox_state(
                row.outbox_id,
                mark_outbox_reject,
                logger=logger,
                result_code=OUTBOX_INTENT_NOT_ACTIVE,
                error="关联策略 intent 不存在或已非活动",
            )
            await _safe_publish_status(
                bus,
                {
                    **_outbox_status_payload(row, command),
                    "outbox_status": "REJECTED",
                    "result_code": OUTBOX_INTENT_NOT_ACTIVE,
                    "status": "REJECTED",
                    "msg": "拒绝执行：策略意图已取消/失效",
                },
                logger,
            )
            return

    # F-09 决策 B：对账未通过只阻断新开仓；outbox 下属出口暂态（不写终态）。
    if allowed is not None and not _is_reduce_only(command) and not allowed():
        logger.warning(  # type: ignore[attr-defined]
            "outbox 指令暂缓：本地与柜台对账未通过，保持 PUBLISHED 等重发"
            " outbox_id=%s contract=%s",
            row.outbox_id,
            command.contract,
        )
        return

    # 出口暂态（账号未激活/未连接/对账/resync）：不占位、不写终态。
    if ready_check is not None:
        try:
            ready_check(command)
        except Exception as exc:  # noqa: BLE001 - 出口未就绪属暂态，禁止写终态
            logger.warning(  # type: ignore[attr-defined]
                "outbox 出口未就绪，保持 PUBLISHED 等重发 outbox_id=%s account_id=%s: %s",
                row.outbox_id,
                command.account_id,
                exc,
            )
            return

    if permission_check is not None:
        try:
            denied = await permission_check(command)
        except Exception as exc:  # noqa: BLE001 - DB 不可用属暂态，禁止写终态
            logger.error(  # type: ignore[attr-defined]
                "outbox 权限校验异常（暂态，保持 PUBLISHED）outbox_id=%s: %s",
                row.outbox_id,
                exc,
            )
            return
        if denied is not None:
            if denied.reason_code in _OUTBOX_TRANSIENT_PERMISSION_CODES:
                logger.error(  # type: ignore[attr-defined]
                    "outbox 权限校验暂态失败（保持 PUBLISHED）outbox_id=%s reason=%s",
                    row.outbox_id,
                    denied.reason_code,
                )
                return
            logger.warning(  # type: ignore[attr-defined]
                "拒绝 outbox 报单: 权限已撤销 outbox_id=%s account_id=%s reason=%s",
                row.outbox_id,
                command.account_id,
                denied.reason,
            )
            try:
                await _deny_order_by_permission(bus, command, denied, logger)
            except Exception as exc:  # noqa: BLE001 - 拒绝回执不得退出消费循环
                logger.error(  # type: ignore[attr-defined]
                    "outbox 权限拒绝回执异常 outbox_id=%s: %s", row.outbox_id, exc
                )
            await _write_outbox_state(
                row.outbox_id,
                mark_outbox_reject,
                logger=logger,
                result_code=denied.reason_code,
                error=denied.reason,
            )
            return

    if quote_check is not None:
        try:
            quote_denied = await quote_check(command)
        except Exception as exc:  # noqa: BLE001 - 行情门异常按现有 fail-closed 拒绝
            logger.error(  # type: ignore[attr-defined]
                "outbox 执行行情门异常，按 QUOTE_UNAVAILABLE 拒绝 outbox_id=%s: %s",
                row.outbox_id,
                exc,
            )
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
            # 首批口径：行情不可用仍按现有 fail-closed 终态 REJECTED，
            # 不做 expires_at 窗口内的延迟重试（禁止“晚到执行”）。
            logger.warning(  # type: ignore[attr-defined]
                "拒绝 outbox 报单: QUOTE_UNAVAILABLE outbox_id=%s contract=%s reason=%s",
                row.outbox_id,
                command.contract,
                quote_denied.detail.get("reason"),
            )
            try:
                await _deny_order_by_quote(bus, command, quote_denied, logger)
            except Exception as exc:  # noqa: BLE001 - 拒绝回执不得退出消费循环
                logger.error(  # type: ignore[attr-defined]
                    "outbox 行情拒绝回执异常 outbox_id=%s: %s", row.outbox_id, exc
                )
            await _write_outbox_state(
                row.outbox_id,
                mark_outbox_reject,
                logger=logger,
                result_code=quote_denied.reason_code,
                error=quote_denied.message,
            )
            return

    if margin_check is not None:
        try:
            margin_denied = await margin_check(command)
        except Exception as exc:  # noqa: BLE001 - R-10 守卫异常按现有 fail-closed 拒绝
            logger.error(  # type: ignore[attr-defined]
                "outbox R-10 守卫异常，拒绝报单 outbox_id=%s: %s", row.outbox_id, exc
            )
            margin_denied = data_unavailable_denial(command, f"风控评估异常: {exc}")
        if margin_denied is not None:
            logger.warning(  # type: ignore[attr-defined]
                "拒绝 outbox 报单: R-10 %s outbox_id=%s account_id=%s",
                margin_denied.error_code,
                row.outbox_id,
                command.account_id,
            )
            try:
                await _deny_order_by_margin(bus, command, margin_denied, logger)
            except Exception as exc:  # noqa: BLE001 - 拒绝回执不得退出消费循环
                logger.error(  # type: ignore[attr-defined]
                    "outbox R-10 拒绝回执异常 outbox_id=%s: %s", row.outbox_id, exc
                )
            await _write_outbox_state(
                row.outbox_id,
                mark_outbox_reject,
                logger=logger,
                result_code=margin_denied.error_code,
                error=margin_denied.message,
            )
            return

    if reserve is not None:
        try:
            claimed = await reserve(command)
        except Exception as exc:  # noqa: BLE001 - DB 不可用属基础设施暂态，保持 PUBLISHED
            logger.error(  # type: ignore[attr-defined]
                "outbox 幂等占位失败（暂态，保持 PUBLISHED）outbox_id=%s: %s",
                row.outbox_id,
                exc,
            )
            return
        if not claimed:
            try:
                outcome = await _outbox_order_state(command)
            except Exception as exc:  # noqa: BLE001 - 查询失败按暂态处理，禁止贸然写终态
                logger.error(  # type: ignore[attr-defined]
                    "outbox 重复投递订单状态查询失败（暂态）outbox_id=%s: %s",
                    row.outbox_id,
                    exc,
                )
                return
            if outcome == "submitted":
                logger.warning(  # type: ignore[attr-defined]
                    "outbox 重复投递已抑制（订单已下发/终态）outbox_id=%s key=%s",
                    row.outbox_id,
                    command.idempotency_key,
                )
                await _write_outbox_state(
                    row.outbox_id,
                    mark_outbox_ack,
                    logger=logger,
                    result_code="DUPLICATE_SUPPRESSED",
                )
                await _safe_publish_status(
                    bus,
                    {
                        **_outbox_status_payload(row, command),
                        "outbox_status": "ACKED",
                        "result_code": "DUPLICATE_SUPPRESSED",
                        "status": "ACKED",
                        "msg": "重复投递已抑制：订单已下发，不重复报单",
                    },
                    logger,
                )
                return
            if outcome == "orphan":
                logger.error(  # type: ignore[attr-defined]
                    "P0 outbox 占位孤儿（占位成功未下发），转 DEAD 人工处理 outbox_id=%s"
                    " order_id=%s",
                    row.outbox_id,
                    row.order_id,
                )
                await _write_outbox_state(
                    row.outbox_id,
                    mark_outbox_dead,
                    logger=logger,
                    result_code="RESERVATION_ORPHAN",
                    error="占位成功但未下发柜台，拒绝自动接管",
                )
                return
            # unknown：没有“占位未下发”的硬证据（行不可见/状态未定）。
            # 保持 PUBLISHED 由 dispatcher 超时/年龄上限收敛，不凭猜测写终态。
            logger.warning(  # type: ignore[attr-defined]
                "outbox 重复投递但订单状态未定（保持 PUBLISHED 等重发）outbox_id=%s key=%s",
                row.outbox_id,
                command.idempotency_key,
            )
            return

    try:
        if prepare is not None:
            await prepare(command.symbol, command.account_id)
        result = await executor.execute(command)  # type: ignore[attr-defined]
    except Exception as exc:  # noqa: BLE001 - 单笔失败不拖垮出口
        logger.exception("outbox 指令执行异常 outbox_id=%s: %s", row.outbox_id, exc)  # type: ignore[attr-defined]
        probe = getattr(executor, "has_submitted", None)
        submitted = bool(probe(command)) if callable(probe) else False
        if reserve is not None and reject is not None:
            try:
                await reject(command, str(exc), submitted)
            except Exception as reject_exc:  # noqa: BLE001 - 终态失败不得拖垮出口
                logger.error(  # type: ignore[attr-defined]
                    "outbox 占位行终态写入异常 outbox_id=%s: %s",
                    row.outbox_id,
                    reject_exc,
                )
        if submitted:
            await _write_outbox_state(
                row.outbox_id,
                mark_outbox_ack,
                logger=logger,
                result_code="EXECUTION_ERROR_SUBMITTED",
            )
        else:
            await _write_outbox_state(
                row.outbox_id,
                mark_outbox_reject,
                logger=logger,
                result_code="EXECUTION_FAILED_BEFORE_SUBMIT",
                error=str(exc)[:500],
            )
        await _safe_publish_status(
            bus,
            {
                **_outbox_status_payload(row, command),
                "outbox_status": "ACKED" if submitted else "REJECTED",
                "status": "ERROR",
                "msg": str(exc),
            },
            logger,
        )
        return

    await _write_outbox_state(
        row.outbox_id, mark_outbox_ack, logger=logger, result_code="EXECUTED"
    )
    await _safe_publish_status(
        bus,
        {
            "contract": command.contract,
            "symbol": command.symbol,
            "instance_id": command.instance_id,
            "signal_id": command.signal_id,
            "account_id": command.account_id,
            "status": "FILLED" if result.completed else "PARTIAL",
            "requested": str(result.requested),
            "filled": str(result.filled),
            "remaining": str(result.remaining),
            "avg_price": str(result.avg_price) if result.avg_price else None,
            "attempts": result.attempts,
        },
        logger,
    )
    logger.info(  # type: ignore[attr-defined]
        "outbox 指令完成 outbox_id=%s filled=%s/%s avg=%s attempts=%s",
        row.outbox_id,
        result.filled,
        result.requested,
        result.avg_price,
        result.attempts,
    )


async def _consume_orders(
    executor: object,
    bus: MessageBus,
    logger: object,
    *,
    dry_run: bool = False,
    allowed: Callable[[], bool] | None = None,
    prepare: Callable[[str, int | None], Awaitable[None]] | None = None,
    reserve: Callable[[OrderCommand], Awaitable[bool]] | None = None,
    reject: Callable[[OrderCommand, str, bool], Awaitable[None]] | None = None,
    permission_check: Callable[[OrderCommand], Awaitable[OrderPermissionDenial | None]]
    | None = None,
    quote_check: Callable[[OrderCommand], Awaitable[ExecutionQuoteDenial | None]]
    | None = None,
    margin_check: Callable[[OrderCommand], Awaitable[MarginDenial | None]]
    | None = None,
    ready_check: Callable[[OrderCommand], None] | None = None,
) -> None:
    """订阅 trade.order → 执行 → 结果发 trade.order.status。

    ``permission_check``（F-87）：报单前校验实例/账号 owner 的用户权限；
    返回拒绝原因即不下柜台，写 P0 风险事件/审计并回 ERROR 回执。查库异常
    按 DB 不可用 fail-closed 拒绝（INV-87-3）。

    ``margin_check``（W12-C2 R-10）：权限校验之后、幂等占位之前评估策略
    OPEN 的保证金占用；拒绝不占幂等键（INV-R10-11），写 risk_events/audit_log
    并回 ERROR（含 error_code/risk_rule/risk_detail）。异常按 fail-closed 拒绝。

    ``quote_check``（F80 §10.1）：所有 OPEN（含手工单、未开 R-10 的策略单）
    必须先拿到本账号执行源快照；LIVE 必须是 CTP ``executable``，SIM 必须是
    ``sim_executable``，否则不下柜台、写 ``risk_events(rule=QUOTE_UNAVAILABLE)``
    并回 ERROR。平仓/撤单不依赖行情，不在此拦截。

    ``reserve``（F-82）：下单前按 ``idempotency_key`` 做 DB 原子占位。
    返回 False 表示重复指令——不下发柜台，回执 ``DUPLICATE_ORDER:`` 并写
    风险事件/审计（由占位实现完成）；占位抛异常表示 DB 不可用——fail-closed
    拒绝报单，回执 ``IDEMPOTENCY_STORE_UNAVAILABLE:``。

    ``reject``（F-82 严重级修复）：占位成功但未下发柜台即失败（Router
    未连接/对账失败/账号停用、lock 拒绝、CTP 未就绪、执行器异常）时把
    占位行置 REJECTED，避免 PENDING+无 OrderRef 行永久污染对账。第三个
    参数表示是否已提交到 OrderPort（已提交的异常不得置终态）。

    ``allowed``（遗留可选门控）：F-09 决策 B 起只用于新开仓（OPEN）；
    平仓/撤单等只减仓动作不受它拦截，与 ``_AccountRouter._session_for`` 一致。

    O4-D 硬切：只接受 ``outbox_id`` 信封并转 ``_consume_outbox_order``
    （保持门控顺序并写回 outbox 状态）；无 ``outbox_id`` 的旧消息一律丢弃，
    不再走 legacy 直接执行分支。
    ``ready_check`` 是出口暂态门控（账号未激活/未连接/对账/resync），抛异常
    时 outbox 分支不写终态、等 dispatcher 重发。
    """
    if not dry_run:
        assert hasattr(executor, "execute")
    async for _channel, payload in bus.subscribe(ORDER_CHANNEL):
        try:  # S1：单条消息异常不得退出消费循环
            try:
                command = _payload_to_command(payload)
            except (ValueError, ArithmeticError) as exc:
                logger.warning("指令解析失败，丢弃: %s payload=%s", exc, payload)  # type: ignore[attr-defined]
                continue
            logger.info(  # type: ignore[attr-defined]
                "执行指令: contract=%s dir=%s offset=%s qty=%s type=%s",
                command.contract, command.direction.value, command.offset.value,
                command.quantity, command.price_type.value,
            )
            if dry_run:
                logger.info("[dry-run] 不下单：%s", command.contract)  # type: ignore[attr-defined]
                continue
            outbox_id = _outbox_id_from_payload(payload)
            if outbox_id is None:
                logger.error(  # type: ignore[attr-defined]
                    "P0 收到无 outbox_id 的旧交易指令（O4-D 已退役 legacy 路径），"
                    "丢弃不执行 payload=%s",
                    payload,
                )
                continue
            try:
                row = await get_outbox(outbox_id)
            except Exception as exc:  # noqa: BLE001 - 读 outbox 失败属暂态，交由重发
                logger.error(  # type: ignore[attr-defined]
                    "outbox 行读取失败（本消息丢弃，等重发）outbox_id=%s: %s",
                    outbox_id,
                    exc,
                )
                continue
            if row is None:
                logger.error(  # type: ignore[attr-defined]
                    "P0 收到 outbox_id 但行不存在，丢弃不猜 outbox_id=%s", outbox_id
                )
                continue
            await _consume_outbox_order(
                row=row,
                command=command,
                executor=executor,
                bus=bus,
                logger=logger,
                allowed=allowed,
                prepare=prepare,
                reserve=reserve,
                reject=reject,
                permission_check=permission_check,
                quote_check=quote_check,
                margin_check=margin_check,
                ready_check=ready_check,
            )
        except Exception as exc:  # noqa: BLE001 - 单条消息异常不得退出消费循环
            logger.error(  # type: ignore[attr-defined]
                "处理交易指令异常（继续消费）: %s", exc, exc_info=True
            )


async def _record_cancel_result(detail: dict[str, Any], logger: object) -> None:
    """撤单结果审计（append-only）；落库失败只告警，不影响撤单链路。"""
    try:
        async with database.session() as session:
            session.add(
                AuditLog(action="order.cancel.result", actor="trade_gateway", detail=detail)
            )
    except Exception as exc:  # noqa: BLE001 - 审计失败不得影响交易
        logger.warning("撤单结果审计落库失败 order_id=%s: %s", detail.get("order_id"), exc)  # type: ignore[attr-defined]


# O4-A：撤单 outbox 消费分支（设计 §23.5）。ACK 时机 = 撤单请求已交给
# ``_AccountRouter.cancel``（含 already_terminal），不等待订单终态。
CANCEL_COMMAND_TYPE = "CANCEL"
CANCEL_TARGET_INVALID = "CANCEL_TARGET_INVALID"
CANCEL_TRIPLE_MISSING = "CANCEL_TRIPLE_MISSING"
CANCEL_RESULT_ALREADY_TERMINAL = "ALREADY_TERMINAL"
CANCEL_RESULT_REQUESTED = "CANCEL_REQUESTED"


def _cancel_outbox_status_payload(
    row: OrderOutbox,
    *,
    outbox_status: str,
    status: str,
    result_code: str,
    msg: str,
    already_terminal: bool = False,
    replay: bool = False,
) -> dict[str, Any]:
    """撤单 outbox 回执（trade.order.status）；不伪造成交/终态。

    ``outbox_status`` 是 outbox 行状态（ACKED/REJECTED/…），``status`` 是撤单
    业务回执（CANCEL_REQUESTED/目标订单终态/REJECTED）。二者口径分离，与
    ORDER 的 ``_outbox_status_payload`` 一致；不得把业务状态写进
    ``outbox_status``。
    """
    return {
        "order_id": row.target_order_id,
        "account_id": row.account_id,
        "outbox_id": row.outbox_id,
        "command_type": CANCEL_COMMAND_TYPE,
        "outbox_status": outbox_status,
        "result_code": result_code,
        "status": status,
        "already_terminal": already_terminal,
        "replay": replay,
        "msg": msg,
    }


async def _load_cancel_target(row: OrderOutbox, account_id: int) -> tuple[str, Order | None]:
    """预检目标订单（DB 权威）：not_found/account_mismatch/terminal/triple_missing/ok。

    查询异常不在此吞掉：调用方按“出口暂态”处理，不写终态（C9）。
    """
    async with database.session() as session:
        order = (
            await session.execute(select(Order).where(Order.order_id == row.target_order_id))
        ).scalar_one_or_none()
    if order is None:
        return "not_found", None
    if order.account_id is None or int(order.account_id) != int(account_id):
        return "account_mismatch", order
    if str(order.status).upper() in FINISHED_ORDER_STATUSES:
        return "terminal", order
    if (
        order.order_ref in (None, "")
        or order.front_id is None
        or order.session_id is None
    ):
        return "triple_missing", order
    return "ok", order


async def _consume_cancel_outbox(
    *,
    row: OrderOutbox,
    router: object,
    bus: MessageBus,
    logger: object,
    account_id: int,
    actor: str,
    reason: str | None,
) -> None:
    """带 outbox_id 的撤单：预检判业务终态，router 异常一律暂态（§23.5）。

    分类（INV-O4A-4/8/9）：
    - 行终态 → 只回执，不执行；
    - payload/行账号不一致 → REJECTED(ACCOUNT_MISMATCH) + P0；
    - 过期 → REJECTED(ORDER_EXPIRED)，不执行；
    - 目标不存在/账号不符/三件套缺失 → REJECTED（不重试）；
    - 目标已终态 → ACKED(ALREADY_TERMINAL)，不调 router；
    - ``router.cancel`` 返回（含 already_terminal）→ ACKED；
    - ``router.cancel`` 抛异常（会话未就绪/未激活/resync/网络）→ 不写终态，
      保持 PUBLISHED 等 dispatcher 重发。
    """
    if row.status in OUTBOX_TERMINAL_STATUSES:
        logger.info(  # type: ignore[attr-defined]
            "撤单 outbox 终态行重复投递，仅回执 outbox_id=%s status=%s result_code=%s",
            row.outbox_id,
            row.status,
            row.result_code,
        )
        await _safe_publish_status(
            bus,
            _cancel_outbox_status_payload(
                row,
                outbox_status=str(row.status),
                # 终态行重复投递：``status`` 是撤单业务回执，绝不能回放
                # outbox 行状态（ACKED/REJECTED）。缺业务结果码时用
                # ``REPLAYED`` 明确“仅回执”，避免前端把行状态当订单状态。
                status=str(row.result_code or "REPLAYED"),
                result_code=str(row.result_code or row.status),
                msg="撤单指令已是终态，仅回执",
                replay=True,
            ),
            logger,
        )
        return

    if row.account_id is None or int(row.account_id) != int(account_id):
        logger.error(  # type: ignore[attr-defined]
            "P0 撤单 outbox 账号不一致，拒绝执行 outbox_id=%s row_account=%s payload_account=%s",
            row.outbox_id,
            row.account_id,
            account_id,
        )
        await _write_outbox_state(
            row.outbox_id,
            mark_outbox_reject,
            logger=logger,
            result_code="ACCOUNT_MISMATCH",
            error="payload.account_id 与 outbox 行不一致",
        )
        await _safe_publish_status(
            bus,
            _cancel_outbox_status_payload(
                row,
                outbox_status="REJECTED",
                status="REJECTED",
                result_code="ACCOUNT_MISMATCH",
                msg="拒绝撤单：指令账号与 outbox 行不一致",
            ),
            logger,
        )
        return

    if row.expires_at <= datetime.now(UTC):
        logger.error(  # type: ignore[attr-defined]
            "P0 撤单 outbox 已过期，拒绝执行 outbox_id=%s target_order_id=%s"
            " expires_at=%s",
            row.outbox_id,
            row.target_order_id,
            row.expires_at.isoformat(),
        )
        await _write_outbox_state(
            row.outbox_id,
            mark_outbox_reject,
            logger=logger,
            result_code="ORDER_EXPIRED",
            error="撤单指令已超过 expires_at",
        )
        await _safe_publish_status(
            bus,
            _cancel_outbox_status_payload(
                row,
                outbox_status="REJECTED",
                status="REJECTED",
                result_code="ORDER_EXPIRED",
                msg="拒绝撤单：指令已过期",
            ),
            logger,
        )
        return

    try:
        verdict, order = await _load_cancel_target(row, int(row.account_id))
    except Exception as exc:  # noqa: BLE001 - DB 不可用属暂态，不写终态
        logger.error(  # type: ignore[attr-defined]
            "撤单 outbox 目标预检查询失败（暂态，保持 PUBLISHED 等重发）"
            " outbox_id=%s: %s",
            row.outbox_id,
            exc,
        )
        return

    if verdict == "not_found":
        logger.error(  # type: ignore[attr-defined]
            "P0 撤单 outbox 目标订单不存在，拒绝 outbox_id=%s target_order_id=%s",
            row.outbox_id,
            row.target_order_id,
        )
        await _write_outbox_state(
            row.outbox_id,
            mark_outbox_reject,
            logger=logger,
            result_code=CANCEL_TARGET_INVALID,
            error="撤单目标订单不存在",
        )
        await _safe_publish_status(
            bus,
            _cancel_outbox_status_payload(
                row,
                outbox_status="REJECTED",
                status="REJECTED",
                result_code=CANCEL_TARGET_INVALID,
                msg="拒绝撤单：目标订单不存在",
            ),
            logger,
        )
        return
    if verdict == "account_mismatch":
        logger.error(  # type: ignore[attr-defined]
            "P0 撤单 outbox 目标订单账号不一致，拒绝 outbox_id=%s target=%s",
            row.outbox_id,
            row.target_order_id,
        )
        await _write_outbox_state(
            row.outbox_id,
            mark_outbox_reject,
            logger=logger,
            result_code="ACCOUNT_MISMATCH",
            error="目标订单账号与 outbox 行不一致",
        )
        await _safe_publish_status(
            bus,
            _cancel_outbox_status_payload(
                row,
                outbox_status="REJECTED",
                status="REJECTED",
                result_code="ACCOUNT_MISMATCH",
                msg="拒绝撤单：目标订单账号不一致",
            ),
            logger,
        )
        return
    if verdict == "terminal":
        terminal_status = (
            str(order.status).upper() if order is not None else "TERMINAL"
        )
        logger.info(  # type: ignore[attr-defined]
            "撤单 outbox 目标已终态 %s，ACKED(ALREADY_TERMINAL) outbox_id=%s",
            terminal_status,
            row.outbox_id,
        )
        await _write_outbox_state(
            row.outbox_id,
            mark_outbox_ack,
            logger=logger,
            result_code=CANCEL_RESULT_ALREADY_TERMINAL,
        )
        await _record_cancel_result(
            {
                "order_id": row.target_order_id,
                "account_id": row.account_id,
                "result": "already_terminal",
                "status": terminal_status,
                "actor": actor,
                "reason": reason,
                "outbox_id": row.outbox_id,
                "source": "trade.order.cancel.outbox",
            },
            logger,
        )
        await _safe_publish_status(
            bus,
            _cancel_outbox_status_payload(
                row,
                outbox_status="ACKED",
                status=terminal_status,
                result_code=CANCEL_RESULT_ALREADY_TERMINAL,
                msg=f"订单已是终态 {terminal_status}，无需撤单",
                already_terminal=True,
            ),
            logger,
        )
        return
    if verdict == "triple_missing":
        logger.error(  # type: ignore[attr-defined]
            "撤单 outbox 目标缺 CTP 三件套，拒绝（人工/对账处理）outbox_id=%s"
            " target_order_id=%s",
            row.outbox_id,
            row.target_order_id,
        )
        await _write_outbox_state(
            row.outbox_id,
            mark_outbox_reject,
            logger=logger,
            result_code=CANCEL_TRIPLE_MISSING,
            error="目标订单缺少 order_ref/front_id/session_id",
        )
        await _safe_publish_status(
            bus,
            _cancel_outbox_status_payload(
                row,
                outbox_status="REJECTED",
                status="REJECTED",
                result_code=CANCEL_TRIPLE_MISSING,
                msg="拒绝撤单：目标订单缺少 CTP 三件套",
            ),
            logger,
        )
        return

    # 预检通过：交给账号路由（reduce-only 门控在 _AccountRouter.cancel 内部）。
    try:
        result = await router.cancel(  # type: ignore[attr-defined]
            row.target_order_id, int(row.account_id), actor=actor, reason=reason
        )
    except Exception as exc:  # noqa: BLE001 - 会话/账号/resync/网络一律暂态
        logger.warning(  # type: ignore[attr-defined]
            "撤单 outbox 路由异常（暂态，保持 PUBLISHED 等重发）outbox_id=%s"
            " target_order_id=%s: %s",
            row.outbox_id,
            row.target_order_id,
            exc,
        )
        return

    terminal = bool(result.get("already_terminal"))
    status = str(
        result.get("status")
        or (CANCEL_RESULT_ALREADY_TERMINAL if terminal else CANCEL_RESULT_REQUESTED)
    )
    result_code = (
        CANCEL_RESULT_ALREADY_TERMINAL if terminal else CANCEL_RESULT_REQUESTED
    )
    await _write_outbox_state(
        row.outbox_id,
        mark_outbox_ack,
        logger=logger,
        result_code=result_code,
    )
    await _record_cancel_result(
        {
            "order_id": row.target_order_id,
            "account_id": int(row.account_id),
            "result": "already_terminal" if terminal else "accepted",
            "status": status,
            "order_ref": result.get("order_ref"),
            "front_id": result.get("front_id"),
            "session_id": result.get("session_id"),
            "actor": actor,
            "reason": reason,
            "outbox_id": row.outbox_id,
            "source": "trade.order.cancel.outbox",
        },
        logger,
    )
    await _safe_publish_status(
        bus,
        _cancel_outbox_status_payload(
            row,
            outbox_status="ACKED",
            status=status,
            result_code=result_code,
            msg=(
                f"订单已是终态 {status}，无需撤单"
                if terminal
                else "撤单请求已下发，等待柜台终态 CANCELLED"
            ),
            already_terminal=terminal,
        ),
        logger,
    )
    logger.info(  # type: ignore[attr-defined]
        "撤单 outbox 已处理 outbox_id=%s target_order_id=%s status=%s",
        row.outbox_id,
        row.target_order_id,
        status,
    )


async def _consume_cancels(
    router: object,
    bus: MessageBus,
    logger: object,
    *,
    dry_run: bool = False,
) -> None:
    """订阅 `trade.order.cancel` → 只接受 outbox 信封 → 三件套撤单。

    O4-D 硬切：无 ``outbox_id`` 的旧消息一律丢弃；``command_type=CANCEL``
    的消息转 ``_consume_cancel_outbox``，由 DB 行状态机承载 ack/重试/过期。
    失败/未激活/未对账一律 fail-closed：不调用 CTP，写审计/回执。成功只表示
    撤单请求已下发；订单终态 CANCELLED 由 OnRtnOrder 回报 / ReqQryOrder
    对账投影落库。
    """
    async for channel, payload in bus.subscribe(CANCEL_CHANNEL):
        if channel != CANCEL_CHANNEL:
            continue  # FakeBus 等替身可能把其它频道一并喂入
        raw_account = payload.get("account_id")
        try:
            account_id = int(raw_account) if raw_account not in (None, "") else None
        except (TypeError, ValueError):
            logger.warning("撤单请求账号非法，已拒绝: %s payload=%s", raw_account, payload)  # type: ignore[attr-defined]
            continue
        actor = str(payload.get("actor") or "api")
        reason = str(payload["reason"]) if payload.get("reason") else None

        outbox_id = _outbox_id_from_payload(payload)
        if outbox_id is None:
            logger.error(  # type: ignore[attr-defined]
                "P0 收到无 outbox_id 的旧撤单指令（O4-D 已退役 legacy 路径），"
                "丢弃不执行 payload=%s",
                payload,
            )
            continue
        if str(payload.get("command_type") or "") != CANCEL_COMMAND_TYPE:
            logger.error(  # type: ignore[attr-defined]
                "P0 撤单消息带 outbox_id 但 command_type 非 CANCEL，丢弃"
                " outbox_id=%s",
                outbox_id,
            )
            continue
        if dry_run:
            logger.info(  # type: ignore[attr-defined]
                "[dry-run] 不下发撤单 outbox: outbox_id=%s", outbox_id
            )
            continue
        try:
            row = await get_outbox(outbox_id)
        except Exception as exc:  # noqa: BLE001 - 读行失败属暂态，等重发
            logger.error(  # type: ignore[attr-defined]
                "撤单 outbox 行读取失败（本消息丢弃，等重发）outbox_id=%s: %s",
                outbox_id,
                exc,
            )
            continue
        if row is None:
            logger.error(  # type: ignore[attr-defined]
                "P0 收到撤单 outbox_id 但行不存在，丢弃不猜 outbox_id=%s",
                outbox_id,
            )
            continue
        # 一般项 #2（防误路由）：payload.command_type 可伪造/与 DB 行不一致，
        # 读到行后必须以 DB ``command_type`` 为准；ORDER 行进入撤单分支会被
        # ``_consume_cancel_outbox`` 误置 REJECTED，故按毒消息丢弃，不改行状态。
        if str(row.command_type or "") != CANCEL_COMMAND_TYPE:
            logger.error(  # type: ignore[attr-defined]
                "P0 撤单消息 outbox 行 command_type 非 CANCEL，丢弃不执行"
                " outbox_id=%s row_command_type=%s",
                outbox_id,
                row.command_type,
            )
            continue
        if account_id is None:
            logger.warning(  # type: ignore[attr-defined]
                "撤单 outbox 缺少 account_id，已拒绝 outbox_id=%s", outbox_id
            )
            continue
        await _consume_cancel_outbox(
            row=row,
            router=router,
            bus=bus,
            logger=logger,
            account_id=int(account_id),
            actor=actor,
            reason=reason,
        )


def _first_broker_trade_date(rows: list[dict[str, Any]]) -> str | None:
    """柜台成交快照的首个非空 TradeDate（P0-3 回退路径）。

    7x24 SimNow 返回的 TradeDate 可能是虚拟交易日（如 20261102），与本地
    自然日不同；对账必须以柜台交易日为准，不能再用 ``datetime.now()``
    的自然日过滤本地成交（否则本地当日成交恒为 0，trade_diffs 永久非空）。

    注意：单个成交的 TradeDate 不代表“柜台当前交易日”。331 事件（2026-11-11）
    中 09:20 的成交快照仍返回 11-10 夜盘成交（TradeDate=20261110），若据此
    过滤会连 11-10 日盘成交一起纳入，而柜台不返回它们 → 对账永久失败。
    因此仅在 ``_reconcile_trade_date`` 拿不到资金快照 TradingDay 时回退。
    """
    for row in rows:
        text = str(row.get("TradeDate") or "").strip()
        if text:
            return text
    return None


def _reconcile_trade_date(
    snapshot: dict[str, Any], broker_trade_rows: list[dict[str, Any]]
) -> str | None:
    """成交对账的柜台交易日口径：资金快照 TradingDay 优先（P0-3 修正）。

    柜台资金快照的 ``TradingDay`` 才是“当前交易日”；成交快照的
    ``TradeDate`` 是单笔成交所属日，可能停留在上一交易日（SimNow）。
    拿不到 TradingDay 时保持旧回退（成交快照首个 TradeDate），
    绝不因缺字段而缩小对账范围（fail-closed）。
    """
    trading_day = str(snapshot.get("trading_day") or "").strip()
    if trading_day:
        return trading_day
    return _first_broker_trade_date(broker_trade_rows)


async def _local_snapshot(
    account_id: int | None = None,
    *,
    trade_date: str | None = None,
) -> tuple[
    list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], int
]:
    """读取指定账号的本地委托/成交，并从成交投影持仓。

    ``trade_date`` 非空（柜台当前交易日 TradingDay）时返回全部可识别成交，
    交由 ``compare_trades`` 按柜台交易日过滤；为空时回退旧行为（本地自然日
    过滤）。不能用成交快照的 TradeDate 当口径：那只是单笔成交所属日。

    返回值第 4 项是“无 trade_date/trade_id 的历史成交”跳过条数。这里只统计
    不打印：日志由调用方按账号/交易日节流输出，避免 60s 周期重复刷屏。
    """
    async with database.session() as session:
        trade_stmt = select(Trade, Order).join(Order, Trade.order_pk == Order.id).order_by(Trade.ts)
        order_stmt = select(Order)
        if account_id is not None:
            trade_stmt = trade_stmt.where(Order.account_id == account_id)
            order_stmt = order_stmt.where(Order.account_id == account_id)
        trade_rows = (await session.execute(trade_stmt)).all()
        order_rows = (await session.execute(order_stmt)).scalars().all()
    orders: list[dict[str, Any]] = [
        {
            "order_id": row.order_id,
            "contract": row.contract,
            "status": row.status,
            "quantity": str(row.quantity),
            "filled_quantity": str(row.filled_quantity),
            # Wave 1-A M3：对账/撤单必须按三件套，不能用 order_id 尾号
            "order_ref": row.order_ref,
            "front_id": row.front_id,
            "session_id": row.session_id,
            # P0-4：legacy_duplicate 标记行不参与活动委托对账。
            "reject_reason": row.reject_reason,
        }
        for row in order_rows
    ]
    trades: list[dict[str, Any]] = [
        {
            "instance_id": order.instance_id,
            "contract": order.contract,
            "direction": order.direction,
            "offset": order.offset,
            "quantity": str(trade.quantity),
            "price": str(trade.price),
            # P0-3：本地 trade_date 来自 CTP 成交 TradeDate，用于匹配柜台交易日；
            # 空值由 compare_trades 回退交易日起点。
            "trade_date": trade.trade_date,
            # 历史成交的 trade_id/trade_date 都为空时无法与柜台成交做任何
            # 归属判断（Wave 1-A 之前的旧数据），不计入柜台交易日对账。
            "trade_id": trade.trade_id,
            "ts": trade.ts.isoformat() if trade.ts else "",
        }
        for trade, order in trade_rows
    ]
    # 账户级对账必须跨策略实例聚合：保护单平仓的 instance_id 是
    # "protective"/父实例，不能和开仓实例分组后再比较（否则本地持仓虚高）。
    projection = project_trades([{**trade, "instance_id": "__account__"} for trade in trades])
    positions: list[dict[str, Any]] = [
        {
            "contract": row.contract,
            "direction": row.direction,
            "quantity": str(row.quantity),
            "today_quantity": str(row.today_quantity),
            "yesterday_quantity": str(row.yesterday_quantity),
        }
        for row in projection.positions
    ]
    if trade_date:
        # 柜台交易日已知：不在本地按自然日截断，compare_trades 统一过滤。
        # 完全无标识（trade_date/trade_id 都空）的历史成交无法对账定位，
        # 排除并显式告警，避免旧数据永久阻断当日对账。
        identifiable = [
            trade
            for trade in trades
            if str(trade.get("trade_date") or "").strip()
            or str(trade.get("trade_id") or "").strip()
        ]
        skipped = len(trades) - len(identifiable)
        return positions, orders, identifiable, skipped
    day_start = trading_day_start(datetime.now(UTC))
    today_trades = [
        trade
        for trade in trades
        if trade["ts"] and datetime.fromisoformat(str(trade["ts"])) >= day_start
    ]
    return positions, orders, today_trades, 0


def _position_direction(payload: dict[str, Any]) -> str:
    """CTP 持仓方向：2=多、3=空；兼容测试/旧快照的 LONG/SHORT。"""
    raw = str(payload.get("PosiDirection") or payload.get("Direction") or "2").upper()
    return "SHORT" if raw in {"3", "SHORT", "SELL", "S"} else "LONG"


def _broker_scope_totals(
    rows: Iterable[Mapping[str, Any]],
) -> dict[tuple[str, str], Decimal]:
    """成功柜台持仓快照 → ``(contract_key, direction) → 累计持仓``（含 0）。

    同一 (contract, direction) 的多行（今/昨仓或分笔持仓）按 ``Position``
    累加；查询失败不走此函数（调用方只在拿到成功快照后调用），绝不把不可用
    当成 flat。金额口径只用于 B-020 缩量，不替代订单级保护量计算。
    """
    totals: dict[tuple[str, str], Decimal] = {}
    for raw in rows:
        position = broker_position(dict(raw))
        if not position.contract:
            continue
        key = (contract_key(position.contract), position.direction)
        totals[key] = totals.get(key, ZERO) + position.quantity
    return totals


async def _instance_position(
    instance_id: str, contract: str, direction: str
) -> tuple[Decimal, Decimal, Decimal]:
    """策略实例在指定合约上的 (total, today, yesterday) 持仓。"""
    async with database.session() as session:
        rows = (
            await session.execute(
                select(Trade, Order)
                .join(Order, Trade.order_pk == Order.id)
                .where(Order.instance_id == instance_id)
                .order_by(Trade.ts)
            )
        ).all()
    trades: list[dict[str, object]] = [
        {
            "instance_id": order.instance_id,
            "contract": order.contract,
            "symbol": order.symbol,
            "direction": order.direction,
            "offset": order.offset,
            "quantity": str(trade.quantity),
            "price": str(trade.price),
            "ts": trade.ts.isoformat(),
        }
        for trade, order in rows
    ]
    positions = [
        p
        for p in project_trades(trades).positions
        if p.contract == contract and str(p.direction) == direction
    ]
    total = sum((Decimal(str(p.quantity)) for p in positions), Decimal("0"))
    today = sum((Decimal(str(p.today_quantity)) for p in positions), Decimal("0"))
    yesterday = sum((Decimal(str(p.yesterday_quantity)) for p in positions), Decimal("0"))
    return total, today, yesterday


def _coerce_failure_class(value: ReconcileFailureClass | str) -> ReconcileFailureClass:
    """字符串/枚举 → 稳定分类；未知字符串不猜测、归 UNKNOWN。"""
    try:
        return ReconcileFailureClass(str(value))
    except ValueError:
        return ReconcileFailureClass.UNKNOWN


def _report_checked_at(value: object, fallback: datetime) -> datetime:
    """解析 report 的 checked_at（ISO）；缺失/非法回退当前时间。"""
    if isinstance(value, datetime):
        return value
    if isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return fallback
        return parsed
    return fallback


async def _store_reconcile_payload(
    account_id: int | None, payload: dict[str, Any] | None
) -> bool:
    """写/删对账键；返回是否成功（失败由调用方记 pending，不抛出）。

    Redis 故障不得拖垮对账循环：门控在内存 ``session.reconciled``，读取方
    读不到 ``ok=true`` 本来就会 fail-closed。
    """
    client = redis_async.from_url(settings.redis_url, decode_responses=True)
    try:
        if payload is None:
            # 删除全局 degraded/block（预检恢复），不能留下旧的阻断状态。
            await client.delete(RECONCILE_KEY, RECONCILE_BLOCK_KEY)
            return True
        if account_id is None:
            await client.set(RECONCILE_KEY, json.dumps(payload, ensure_ascii=False), ex=120)
            await client.set(RECONCILE_BLOCK_KEY, "0" if payload.get("ok") else "1", ex=120)
        else:
            stored = dict(payload)
            stored["account_id"] = int(account_id)
            await client.set(
                reconcile_key(account_id), json.dumps(stored, ensure_ascii=False), ex=120
            )
            await client.set(
                reconcile_block_key(account_id),
                "0" if payload.get("ok") else "1",
                ex=120,
            )
        return True
    except Exception as exc:  # noqa: BLE001 - Redis 故障由 pending 补偿
        logger.error(
            "对账状态写入 Redis 失败（error_class=LOCAL_REDIS，account_id=%s）：%s",
            account_id,
            exc,
        )
        return False
    finally:
        with contextlib.suppress(Exception):
            await client.aclose()


async def _flush_pending_reconcile_status() -> None:
    """Redis 恢复后立即补写 pending（每轮对账/预检开头调用，不等 60s）。"""
    for account_id, payload in list(_RECONCILE_PENDING.items()):
        if await _store_reconcile_payload(account_id, payload):
            _RECONCILE_PENDING.pop(account_id, None)
            logger.info(
                "对账状态 Redis 已恢复，补写 pending（account_id=%s）", account_id
            )


async def _remember_reconcile_status(
    account_id: int | None, payload: dict[str, Any] | None
) -> None:
    """落 Redis 并维护 dirty：写失败记 pending，写成功顺带补写其它 pending。"""
    key = _status_key(account_id)
    if payload is not None:
        _RECONCILE_LAST[key] = payload
    if await _store_reconcile_payload(account_id, payload):
        _RECONCILE_PENDING.pop(key, None)
        await _flush_pending_reconcile_status()
    else:
        _RECONCILE_PENDING[key] = payload


async def _rewrite_reconcile_schedule(
    account_id: int | None, *, retry_delay_seconds: float | None
) -> None:
    """调度真正变化时纠正 ``next_retry_at``（保留其余 payload 字段）。

    ``retry_delay_seconds=None`` 表示“立即重跑/无下次重试”，写 None。
    """
    key = _status_key(account_id)
    payload = _RECONCILE_LAST.get(key)
    meta = _RECONCILE_TRACKER.get(account_id)
    if payload is None or meta is None:
        return
    next_retry_at = (
        None
        if retry_delay_seconds is None
        else datetime.now(UTC) + timedelta(seconds=float(retry_delay_seconds))
    )
    meta.next_retry_at = next_retry_at.isoformat() if next_retry_at is not None else None
    await _remember_reconcile_status(
        account_id, {**payload, "next_retry_at": meta.next_retry_at}
    )


async def _write_reconcile_status(
    report: object | None,
    error: str | None = None,
    *,
    account_id: int | None = None,
    error_class: ReconcileFailureClass | str | None = None,
    backfill_stats: Mapping[str, int] | None = None,
    retry_delay_seconds: float = RECONCILE_PERIOD_SECONDS,
) -> None:
    """写对账状态（含失败分类与重试元数据）。

    有 account_id 时只写 ``trade:reconcile:<account_id>`` /
    ``trade:reconcile:block:<account_id>``，A 的失败不会覆盖 B 的成功；
    account_id 为空时写旧全局键（仅兼容单账号/旧调用）。

    ``retry_delay_seconds`` 必须与真实调度一致（默认周期对账 60s；启动预检
    与 resync 各自传实际退避），写入 payload 的 ``next_retry_at``。

    Redis 写入失败记 pending dirty，不向调用方抛出；Redis 恢复后由下一轮
    对账/预检的 flush 立即补写，避免旧 ``ok=true`` 残留。
    """
    now = datetime.now(UTC)
    if report is None:
        checked_at = now
        ok = False
        payload = build_reconcile_payload(
            ok=False,
            checked_at=checked_at,
            error=error or "unknown",
            error_class=(
                _coerce_failure_class(error_class)
                if error_class is not None
                else classify_reconcile_error(error)
            ),
            meta=_RECONCILE_TRACKER.record(
                ok=False,
                checked_at=checked_at,
                account_id=account_id,
                retry_delay_seconds=retry_delay_seconds,
            ),
            backfill_stats=backfill_stats,
        )
    else:
        raw = report.to_dict()  # type: ignore[attr-defined]
        checked_at = _report_checked_at(raw.get("checked_at"), now)
        ok = bool(raw.get("ok"))
        payload = build_reconcile_payload(
            ok=ok,
            checked_at=checked_at,
            error=None,
            error_class=(
                _coerce_failure_class(error_class)
                if error_class is not None
                else classify_reconcile_outcome(ok=ok, backfill_stats=backfill_stats)
            ),
            position_diffs=raw.get("position_diffs") or (),
            order_diffs=raw.get("order_diffs") or (),
            trade_diffs=raw.get("trade_diffs") or (),
            warnings=raw.get("warnings") or (),
            meta=_RECONCILE_TRACKER.record(
                ok=ok,
                checked_at=checked_at,
                account_id=account_id,
                retry_delay_seconds=retry_delay_seconds,
            ),
            backfill_stats=backfill_stats,
        )
    await _remember_reconcile_status(account_id, payload)


@dataclass(frozen=True)
class StartupPreflight:
    """启动预检结果。

    预检失败不退出进程（避免容器 restart 循环），而是保持 degraded：不建立
    CTP 会话、不放行开仓，按退避周期重试；恢复后才进入正常交易链路。
    """

    ok: bool
    checked_at: datetime
    failures: tuple[tuple[ReconcileFailureClass, str], ...] = ()


async def _preflight_database() -> None:
    """DB 可用性：SELECT 1（连接失败/迁移未就绪都在这里暴露）。"""
    async with database.session() as session:
        await session.execute(text("SELECT 1"))


async def _preflight_redis() -> None:
    """Redis 可用性：ping（对账状态/总线/心跳都依赖它）。"""
    client = redis_async.from_url(settings.redis_url, decode_responses=True)
    try:
        await client.ping()
    finally:
        with contextlib.suppress(Exception):
            await client.aclose()


def _missing_schema_columns(existing: Mapping[str, set[str]]) -> list[str]:
    """按 ``REQUIRED_SCHEMA_COLUMNS`` 计算缺失列（纯函数，便于单测）。"""
    missing: list[str] = []
    for table, columns in REQUIRED_SCHEMA_COLUMNS.items():
        present = set(existing.get(table) or ())
        missing.extend(f"{table}.{column}" for column in columns if column not in present)
    return missing


async def _preflight_schema() -> None:
    """关键表/列 schema 检查；缺列时对账查询/写入不可信，必须阻断。"""
    async with database.engine.connect() as conn:

        def _load(sync_conn: Any) -> dict[str, set[str]]:
            inspector = inspect(sync_conn)
            columns: dict[str, set[str]] = {}
            for table in REQUIRED_SCHEMA_COLUMNS:
                try:
                    columns[table] = {
                        str(item["name"]) for item in inspector.get_columns(table)
                    }
                except NoSuchTableError:
                    columns[table] = set()
            return columns

        existing = await conn.run_sync(_load)
    missing = _missing_schema_columns(existing)
    if missing:
        raise SchemaMismatchError("本地库关键列缺失：" + "，".join(missing))


async def _run_startup_preflight() -> StartupPreflight:
    """执行 DB → schema → Redis 预检；失败项保留分类供日志/Redis 展示。"""
    checked_at = datetime.now(UTC)
    failures: list[tuple[ReconcileFailureClass, str]] = []
    db_ok = True
    try:
        await _preflight_database()
    except Exception as exc:  # noqa: BLE001 - 预检失败必须转为 degraded 状态
        db_ok = False
        failures.append((classify_reconcile_error(exc), f"DB SELECT 1 失败: {exc}"))
    if db_ok:
        try:
            await _preflight_schema()
        except Exception as exc:  # noqa: BLE001 - 缺列必须保持 fail-closed
            failures.append((classify_reconcile_error(exc), f"schema 检查失败: {exc}"))
    try:
        await _preflight_redis()
    except Exception as exc:  # noqa: BLE001 - Redis 故障必须转为 degraded 状态
        failures.append((classify_reconcile_error(exc), f"Redis ping 失败: {exc}"))
    return StartupPreflight(
        ok=not failures, checked_at=checked_at, failures=tuple(failures)
    )


async def _write_preflight_status(
    result: StartupPreflight,
    *,
    retry_delay_seconds: float | None = PREFLIGHT_RETRY_SECONDS,
) -> None:
    """把启动预检结果写到旧全局对账键（账号尚未加载，无法按账号写）。

    失败：status=degraded + block=1 + 实际重试间隔（10/20/30s）；
    成功：删除全局键/阻断键，避免假的“全局对账通过”掩盖账号级结论。
    写失败进 pending，Redis 恢复后由预检/对账下一轮 flush 立即补写。
    """
    if result.ok:
        await _remember_reconcile_status(None, None)
        return
    error_class = result.failures[0][0]
    payload = build_reconcile_payload(
        ok=False,
        status="degraded",
        checked_at=result.checked_at,
        error="；".join(message for _cls, message in result.failures),
        error_class=error_class,
        meta=_RECONCILE_TRACKER.record(
            ok=False,
            checked_at=result.checked_at,
            account_id=None,
            retry_delay_seconds=retry_delay_seconds,
        ),
    )
    payload["failures"] = [
        {"error_class": str(cls), "message": message}
        for cls, message in result.failures
    ]
    await _remember_reconcile_status(None, payload)


def _broker_snapshot_fresh(
    checked_at: object, *, now: datetime | None = None
) -> bool:
    """Redis 资金/持仓快照是否新鲜（缺失/非法/未来时间一律视为陈旧）。"""
    if not checked_at:
        return False
    try:
        moment = datetime.fromisoformat(str(checked_at))
    except (TypeError, ValueError):
        return False
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    age = ((now or datetime.now(UTC)) - moment).total_seconds()
    return 0 <= age <= BROKER_ACCOUNT_MAX_AGE_SECONDS


async def _write_broker_positions(
    account_id: int, positions: list[dict[str, Any]], report: Any, account: dict[str, Any] | None = None
) -> None:
    """把柜台持仓快照写 Redis（API 展示权威账户持仓；不直接查 CTP）。"""
    client = redis_async.from_url(settings.redis_url, decode_responses=True)
    try:
        payload = {
            "account_id": account_id,
            "checked_at": datetime.now(UTC).isoformat(),
            "ok": bool(report.ok),
            "positions": positions,
            "account": account or {},
        }
        await client.set(
            f"{BROKER_POSITIONS_KEY}:{account_id}",
            json.dumps(payload, ensure_ascii=False, default=str),
            ex=180,
        )
    finally:
        await client.aclose()


@dataclass
class GatewaySession:
    """一个执行账号的独立 CTP 交易会话（active 或 retained）。

    W-MA-B：``retained`` 会话虽不再是 active，仍必须在线执行减仓/撤单/保护/
    对账；只有运行态判定为 false（无任何敞口）后才进入 300s drain 窗口。
    """

    account_id: int
    owner_id: int | None
    user_id: str
    gateway: Any
    executor: Any
    reconciled: bool = False
    settlement_day: str | None = None
    requested_symbols: set[str] = field(default_factory=set)
    active: bool = True
    # 非 active 但有敞口：不接新开仓，减仓/撤单/保护/对账放行（INV-MA-2/3）。
    retained: bool = False
    retained_reasons: tuple[str, ...] = ()
    retained_since: float | None = None
    # 仅在 retained=false 后开始计时（无敞口账号的延迟成交回报窗口）。
    deactivated_at: float | None = None
    # 与 gateway.session_epoch 对齐的代数；不一致说明 worker 重启/断线，
    # 旧 reconciled=true 立即失效（W1-08）。
    epoch: int = 0
    # 重连后的柜台同步（订单/成交/持仓补拉 + 应用修复）是否完成。
    # 保护单依赖本地投影（有 instance_id）时必须等它为 True 才能判定持仓，
    # 否则重连窗口会把 ARMED 误标 REJECTED（P0-5）。
    resync_complete: bool = False
    # P1-1：本轮 resync 从何时开始失败（monotonic）；成功清零。用于在
    # 保护单被无限延后时按阈值写风险事件，而不是静默等待。
    resync_failed_since: float | None = None
    # 限频：等待同步日志 / 停滞告警（monotonic 时间戳）。
    next_resync_wait_log_at: float = 0.0
    resync_stall_alert_at: float = 0.0
    # 周期对账日志节流（只影响日志，不影响 reconciled/阻断/Redis/DB 写入）：
    # - reconcile_log_day：最近一次输出汇总的交易日（柜台 TradingDay 优先，
    #   缺失时回退北京自然日）；跨日重置全部日志状态；
    # - reconcile_log_ok：上一次对账日志状态（None=本交易日尚未输出），
    #   用于“成功只输出首轮 + 失败恢复时输出一次”；
    # - reconcile_fail_signature：上次已输出的失败签名（diff 稳定串），
    #   相同差异不重复；恢复成功或跨日清空；
    # - reconcile_warn_signature：上次已输出的今昨仓诊断签名；
    # - legacy_skip_logged：本交易日是否已提示过 legacy 历史成交跳过。
    reconcile_log_day: str = ""
    reconcile_log_ok: bool | None = None
    reconcile_fail_signature: str | None = None
    reconcile_warn_signature: str | None = None
    legacy_skip_logged: bool = False


def _reconcile_log_day(trading_day: str | None) -> str:
    """周期对账日志的交易日键：柜台资金快照 TradingDay 优先，缺失回退北京自然日。

    不复用 ``_reconcile_trade_date``：它缺失 TradingDay 时会回退到单笔成交的
    TradeDate（可能是上一交易日），不适合作为日志跨日重置的键。
    """
    text = str(trading_day or "").strip()
    if text:
        return text
    return now_cst().strftime("%Y%m%d")


def _reconcile_failure_signature(report: ReconciliationReport) -> str:
    """失败日志的稳定签名：只由差异内容构成，不含时间戳/检查时刻。"""
    return " ".join(
        [
            "position=" + "|".join(sorted(report.position_diffs)),
            "order=" + "|".join(sorted(report.order_diffs)),
            "trade=" + "|".join(sorted(report.trade_diffs)),
        ]
    )


def _reconcile_warning_signature(report: ReconciliationReport) -> str:
    """今昨仓诊断日志的稳定签名：诊断内容不变则不重复输出。"""
    return "|".join(sorted(report.position_warnings))


def _reset_reconcile_log_state(session: GatewaySession, day: str) -> None:
    """跨交易日重置对账日志节流状态（不动 reconciled/epoch 等业务状态）。"""
    if session.reconcile_log_day == day:
        return
    session.reconcile_log_day = day
    session.reconcile_log_ok = None
    session.reconcile_fail_signature = None
    session.reconcile_warn_signature = None
    session.legacy_skip_logged = False


class _ScopedBus:
    """给 CtpTradeGateway 的成交回报补 account_id（同进程多账号隔离）。

    F-11/W12-B1-C02：`trade.fill` 在发布全局频道（内部消费者：FillWriter、
    strategy_core 仍订阅全局）的同时，双写账号作用域频道
    `trade.fill.acct.<account_id>` 供 SSE 使用。不改全局频道语义。
    """

    def __init__(self, bus: MessageBus, account_id: int) -> None:
        self._bus = bus
        self._account_id = account_id

    async def publish(self, channel: str, payload: dict[str, Any]) -> None:
        if channel != "trade.fill":
            await self._bus.publish(channel, payload)
            return
        payload = {**payload, "account_id": self._account_id}
        await self._bus.publish(channel, payload)
        await self._bus.publish(f"{channel}.acct.{self._account_id}", payload)


async def _publish_status(bus: Any, payload: dict[str, Any]) -> None:
    """发布订单状态：全局频道 + 账号作用域频道双写（F-11/W12-B1-C02）。

    全局 `trade.order.status` 保留给内部消费者；SSE 只允许
    `trade.order.status.acct.<account_id>`。account_id 缺失时只发全局，
    不猜测账号（fail-closed）。
    """
    await bus.publish(STATUS_CHANNEL, payload)
    account_id = payload.get("account_id")
    if account_id in (None, ""):
        return
    try:
        scoped_account_id = int(account_id)
    except (TypeError, ValueError):
        # 非法账号只影响作用域频道的可见性，不能拖垮全局状态发布
        logger.warning("订单状态 account_id 非法，跳过作用域双写: %r", account_id)
        return
    await bus.publish(f"{STATUS_CHANNEL}.acct.{scoped_account_id}", payload)


async def _ensure_not_locked(command: Any) -> None:
    """策略单入口的锁仓拦截（决策 B；手动入口在 manual_order.py 单独拦）。"""
    await ensure_no_locked_position(
        account_id=getattr(command, "account_id", None),
        contract=str(getattr(command, "contract", "")),
        direction=getattr(command, "direction", ""),
        offset=getattr(command, "offset", ""),
    )


def _is_reduce_only(command: Any) -> bool:
    """F-09 决策 B：非 OPEN 的指令视为只减仓（平仓/平今/平昨）。

    对账未通过时只放行降风险动作；缺失/非法 offset 按开仓处理（fail-closed）。
    """
    return str(getattr(command, "offset", "")).upper() != "OPEN"


class _AccountRouter:
    """按 order.account_id 把指令路由到对应账号的 ExecutionService。"""

    def __init__(
        self,
        sessions: dict[int, GatewaySession],
        prepare: Callable[[str, int | None], Awaitable[None]],
        *,
        refresh: Callable[[GatewaySession], Awaitable[None]] | None = None,
        lock_check: Callable[[Any], Awaitable[None]] | None = None,
    ) -> None:
        self._sessions = sessions
        self._prepare = prepare
        self._refresh = refresh
        self._lock_check = lock_check

    def _session_for(self, account_id: Any, *, reduce_only: bool = False) -> GatewaySession:
        """撤单/报单共用的账号会话门控（未激活/同步未完成一律 fail-closed）。

        W-MA-B（INV-MA-2/3）：retained 会话只拒绝 OPEN；平仓/平今/平昨、撤单、
        保护单触发、人工平仓走 ``reduce_only=True`` 放行。主动停用（未 retained）
        的会话一律拒绝。

        F-09 决策 B：``reconciled=False`` 时只阻断新开仓；只减仓动作
        （平仓/平今/平昨、撤单）在 ``resync_complete=True`` 时放行，避免对账
        差异导致无法降风险。账号未激活、epoch 不一致、resync 未完成仍一律
        拒绝——不得借“只减仓”绕过同步与账号门控。
        """
        if account_id is None:
            raise RuntimeError("订单缺少 account_id，已拒绝（F-3 账号隔离）")
        session = self._sessions.get(int(account_id))
        if session is None:
            raise RuntimeError(f"交易账号 {account_id} 未激活或未连接")
        if not session.active:
            if not bool(getattr(session, "retained", False)):
                raise RuntimeError(f"交易账号 {account_id} 已停用，拒绝新报单")
            if not reduce_only:
                raise RuntimeError(
                    f"交易账号 {account_id} 已非激活账号，拒绝新开仓（retained）"
                )
        # W1-08：worker 重启/断线后 session.reconciled 不能沿用旧 true。
        # 先对齐会话代数，再检查对账结果（reconcile 完成前一律拒绝）。
        gateway = getattr(session, "gateway", None)
        gateway_epoch = getattr(gateway, "session_epoch", None)
        if gateway_epoch is not None and int(session.epoch) != int(gateway_epoch):
            session.reconciled = False
            session.resync_complete = False
            raise RuntimeError(
                f"交易账号 {account_id} 会话已重建（epoch {session.epoch}→{gateway_epoch}），"
                "等待重新对账"
            )
        if not session.reconciled and not reduce_only:
            raise RuntimeError(f"交易账号 {account_id} 对账未通过，拒绝报单")
        # P0-1：resync 未完成时即使残留/并发写入了 reconciled=True 也不得放行。
        # P2：字段缺失按 False（fail-closed），不得因旧对象/替身缺少字段而放行。
        # F-09：只减仓动作可以跳过 reconciled，但不能跳过 resync 门控。
        if not bool(getattr(session, "resync_complete", False)):
            raise RuntimeError(f"交易账号 {account_id} 重启同步未完成，拒绝报单")
        return session

    def ensure_ready(self, command: Any) -> None:
        """出口暂态门控（O1-C）：复用报单会话门控但不执行。

        抛异常表示账号未激活/未连接/对账/resync 未完成——outbox 分支据此
        保持 PUBLISHED 等 dispatcher 重发，不写 orders/outbox 终态。
        """
        self._session_for(
            getattr(command, "account_id", None),
            reduce_only=_is_reduce_only(command),
        )

    def has_submitted(self, command: Any) -> bool:
        """F-82：该指令是否已真正提交到 OrderPort（用于占位行终态判定）。"""
        account_id = getattr(command, "account_id", None)
        if account_id in (None, ""):
            return False
        session = self._sessions.get(int(account_id))
        if session is None:
            return False
        executor = getattr(session, "executor", None)
        checker = getattr(executor, "has_submitted", None)
        return bool(checker(command.idempotency_key)) if callable(checker) else False

    async def execute(self, command: Any) -> Any:
        session = self._session_for(
            getattr(command, "account_id", None),
            reduce_only=_is_reduce_only(command),
        )
        # 执行（含后续可能发生的撤单）前从 DB 刷新活动订单三件套，
        # 不依赖纯内存 _order_refs（重启后仍能撤单）。
        if self._refresh is not None:
            await self._refresh(session)
        if self._lock_check is not None:
            await self._lock_check(command)
        await self._prepare(command.symbol, getattr(command, "account_id", None))
        return await session.executor.execute(command)

    async def cancel(
        self,
        order_id: str,
        account_id: int | None,
        *,
        actor: str = "",
        reason: str | None = None,
    ) -> dict[str, Any]:
        """按订单账号路由撤单（W1-06）：只调 ExecutionService.cancel → 三件套撤单。"""
        async with database.session() as db_session:
            row = (
                await db_session.execute(select(Order).where(Order.order_id == order_id))
            ).scalar_one_or_none()
        if row is None:
            raise RuntimeError(f"订单 {order_id} 不存在")
        order_account = int(row.account_id) if row.account_id is not None else None
        if account_id is not None and order_account is not None and int(account_id) != order_account:
            raise RuntimeError(f"订单 {order_id} 不属于交易账号 {account_id}")
        if order_account is None:
            raise RuntimeError(f"订单 {order_id} 缺少 account_id，无法路由撤单")
        target = int(account_id) if account_id is not None else order_account
        # F-09 决策 B：撤单是降风险动作，对账未通过（但 resync 已完成）也放行。
        session = self._session_for(target, reduce_only=True)
        status = str(row.status).upper()
        if status in FINISHED_ORDER_STATUSES:
            # API 已做 409；消费侧竞态（下单/撤单期间成交）也明确返回终态，不报错。
            return {
                "status": status,
                "already_terminal": True,
                "order_id": order_id,
                "account_id": target,
            }
        # 撤单前从 DB 恢复该账号活动订单三件套（重启后仍能撤单）。
        if self._refresh is not None:
            await self._refresh(session)
        session.executor.cancel(order_id)
        return {
            "status": "CANCEL_REQUESTED",
            "already_terminal": False,
            "order_id": order_id,
            "account_id": target,
            "order_ref": row.order_ref,
            "front_id": row.front_id,
            "session_id": row.session_id,
            "actor": actor,
            "reason": reason,
        }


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
        # S3-A 只读通道：结果写短 TTL Redis key；测试可注入 fake client。
        self._settlement_fetch_redis: Any = None
        self._settlement_fetch_inflight = 0
        # 串行上限 = SETTLEMENT_FETCH_MAX_INFLIGHT（默认 1）：慢查询只排队，
        # 事件循环保持可调度，订单消费/对账/保护单不被阻塞。
        self._settlement_fetch_semaphore = asyncio.Semaphore(
            SETTLEMENT_FETCH_MAX_INFLIGHT
        )
        self._requested_symbols: set[str] = set()
        self._bus: MessageBus | None = None
        self._order_record_queue: asyncio.Queue[dict[str, Any]] | None = None
        self._resync_tasks: dict[int, asyncio.Task] = {}
        # P0-1：resync 失败/作废的退避重试状态。
        # - pending：同步期间又收到 READY，旧任务作废后必须立即重跑；
        # - retries：失败次数，用于指数退避（2/4/8/16/30s）。
        self._resync_pending: set[int] = set()
        self._resync_retries: dict[int, int] = {}
        # 保护单等待/行情过期日志限频（key -> monotonic 时间戳）。
        self._log_throttled_at: dict[str, float] = {}
        # W12-B1-C07：保护单行情合约不匹配的限频（日志 + risk_events）。
        self._contract_mismatch_logged_at: dict[str, float] = {}
        # CTP-D：保护单 TD/MD 不可用与 TQ 回退告警限频（rule:protective_id）。
        self._protective_alert_at: dict[str, float] = {}
        # P0-C：rearm 失败退避/最大重试（protective row.id -> 次数/下次允许时间）。
        self._protective_rearm_attempts: dict[int, int] = {}
        self._protective_rearm_after: dict[int, float] = {}
        # F10-B：成交后即时持仓快照（按账号合并 + 1s 节流）。独立 task，
        # 不阻塞订单消费/对账/保护单；失败保留旧快照并写风险事件。
        self._fill_snapshot_tasks: dict[int, asyncio.Task[None]] = {}
        self._fill_snapshot_last: dict[int, float] = {}
        self._snapshot_stale_at: dict[int, float] = {}
        self._quote_redis = redis_sync.Redis.from_url(
            settings.redis_url, decode_responses=True, socket_timeout=0.5
        )
        # F80-B/F80-C1：账号环境 + 统一 reader。环境由 _sync_sessions 每轮刷新；
        # 缺失按 LIVE fail-closed（禁止默认 SIM/回退 TQ）。capability 与快照
        # 共用同一同步连接：session_down 必须在执行链优先于快照新鲜度。
        self._account_environments: dict[int, str] = {}
        # W-MA 收口：最近一次 runtime_configs 附带的运行态快照（用于识别
        # owner disabled / 账号已删除并立即硬关闭 retained 会话）。
        self._runtime_snapshot: Any = None
        # F80-D：账号不在交易连接窗口时"未启动/不重连"日志去重（每段关闭期一条）。
        self._ctp_window_closed_logged: set[int] = set()
        self._quote_reader = QuoteSnapshotReader(
            sync_client=self._quote_redis, capability_client=self._quote_redis
        )

    async def _wait_for_preflight(
        self, *, base_delay: float = PREFLIGHT_RETRY_SECONDS
    ) -> bool:
        """启动预检直到通过或进程停止；失败期间保持 degraded（不建 CTP 会话）。"""
        attempt = 0
        while not self._stop.is_set():
            # Redis 恢复后立即补写上一轮失败状态（不等下个 10/20/30s 周期）。
            await _flush_pending_reconcile_status()
            result = await _run_startup_preflight()
            self._preflight_ok = result.ok
            self._preflight_failures = result.failures
            if result.ok:
                await _write_preflight_status(result)
                if attempt:
                    self.logger.info("启动预检恢复通过（此前失败 %d 次）", attempt)
                else:
                    self.logger.info("启动预检通过：DB/Redis/关键 schema 可用")
                return True
            attempt += 1
            delay = min(30.0, base_delay * float(2 ** min(attempt - 1, 4)))
            # next_retry_at 必须等于真实 sleep（10/20/30s），P2-13。
            await _write_preflight_status(result, retry_delay_seconds=delay)
            self.logger.error(
                "启动预检失败（第 %d 次，error_class=%s）：%s；%.0fs 后重试，"
                "期间不建立 CTP 会话、不放行开仓",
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

    async def _reconcile_once(
        self, gateway: object, *, account_id: int | None = None
    ) -> None:
        """对比本地 PG 投影与柜台快照；失败时 fail-closed 阻断报单。

        account_id 为空仅保留给单账号兼容调用；多账号必须逐会话传账号。
        """
        try:
            snapshot = await gateway.reconciliation_snapshot()  # type: ignore[attr-defined]
            # P0-3：对账口径 = 柜台资金快照 TradingDay；成交 TradeDate 仅作回退。
            broker_trade_rows = list(snapshot["trades"])
            trade_date = _reconcile_trade_date(snapshot, broker_trade_rows)
            if trade_date is None and broker_trade_rows:
                self.logger.warning("柜台成交快照缺少 TradeDate，回退本地自然日过滤")
            (
                local_positions,
                local_orders,
                local_trades,
                legacy_skipped,
            ) = await _local_snapshot(account_id, trade_date=trade_date)
            if legacy_skipped:
                self.logger.warning(
                    "对账跳过 %d 条无 trade_date/trade_id 的历史成交（无法定位柜台归属）",
                    legacy_skipped,
                )
            broker_positions = [broker_position(row) for row in snapshot["positions"]]
            broker_orders = [
                broker_order(
                    row,
                    str(
                        ctp_to_order_status(
                            str(row.get("OrderStatus", "")),
                            str(row.get("OrderSubmitStatus", "0")),
                            authoritative=True,
                        )
                    ),
                )
                for row in snapshot["orders"]
            ]
            broker_trades = [broker_trade(row) for row in broker_trade_rows]
            report = reconcile(
                local_positions=local_positions,
                broker_positions=broker_positions,
                local_orders=local_orders,
                broker_orders=broker_orders,
                local_trades=local_trades,
                broker_trades=broker_trades,
                trade_date=trade_date,
            )
            self._reconciled = report.ok
            await _write_reconcile_status(report, account_id=account_id)
            # F-10-P1-C：单账号兼容路径同样以成功柜台快照 sweep 归零保护单。
            if account_id is not None:
                await self._converge_protectives(
                    account_id,
                    snapshot["positions"],
                    source=AUTO_CANCEL_SOURCE_RECONCILE_SNAPSHOT,
                )
            if report.position_warnings:
                self.logger.warning(
                    "今昨仓诊断告警（不阻断报单）：%s",
                    "；".join(report.position_warnings),
                )
            if not report.ok:
                self.logger.warning(
                    "CTP 对账未通过：持仓 %d，委托 %d，成交 %d",
                    len(report.position_diffs),
                    len(report.order_diffs),
                    len(report.trade_diffs),
                )
            else:
                self.logger.info("CTP 对账通过：持仓/委托/成交一致")
        except Exception as exc:  # noqa: BLE001 - 对账失败必须 fail-closed
            self._reconciled = False
            await _write_reconcile_status(
                None,
                str(exc),
                account_id=account_id,
                error_class=classify_reconcile_error(exc),
            )
            self.logger.warning("CTP 对账异常，已阻断报单: %s", exc)

    async def _reconcile_loop(
        self, gateway: object, *, account_id: int | None = None
    ) -> None:
        while not self._stopping:
            await asyncio.sleep(RECONCILE_PERIOD_SECONDS)
            await self._reconcile_once(gateway, account_id=account_id)

    async def _settlement_once(
        self,
        gateway: object,
        *,
        force: bool = False,
        now: datetime | None = None,
        account_id: int | None = None,
    ) -> dict[str, object]:
        """抓一次 CTP 日终持仓/权益，写结算快照（每日一次）。"""
        now = now or now_cst()
        if not force and not should_snapshot(now):
            return {"ok": False, "reason": "before 15:30"}
        day_key = now.date().isoformat()
        if not force and self._settlement_day == day_key:
            return {"ok": True, "reason": "already_snapshotted", "date": day_key}
        snapshot = await gateway.reconciliation_snapshot()  # type: ignore[attr-defined]
        positions = [
            SettlementPosition(
                contract=row.contract,
                direction=row.direction,
                quantity=row.quantity,
            )
            for row in (broker_position(item) for item in snapshot["positions"])
            if row.quantity > 0
        ]
        equity = await asyncio.to_thread(gateway.balance_snapshot)  # type: ignore[attr-defined]
        if account_id is not None:
            source = f"ctp:{account_id}"
        else:
            user_id = str(getattr(getattr(gateway, "config", None), "user_id", "ctp"))
            source = f"ctp:{user_id}"
        result = await import_settlement(
            date=datetime(now.year, now.month, now.day, tzinfo=CST),
            source=source[:32],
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

    async def _settlement_loop(
        self, gateway: object, *, account_id: int | None = None
    ) -> None:
        while not self._stopping:
            try:
                await self._settlement_once(gateway, account_id=account_id)
            except Exception as exc:  # noqa: BLE001 - 快照失败不阻断交易
                self.logger.warning("日终结算快照失败: %s", exc)
            await asyncio.sleep(60)

    async def _ensure_symbol(
        self, symbol: str, account_id: int | None = None
    ) -> None:
        """按需请求 tq_stream 订阅品种（仅 SIM），并等待 reader 读到执行快照。

        LIVE 的 CTP 动态订阅属 F80-C1；本批不预订阅、也不等待 TQ（LIVE 永不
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

    def _read_quote(
        self, symbol: str, contract: str | None, account_id: int | None
    ) -> QuoteSnapshot:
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

    def _tick_from_snapshot(
        self, contract: str, account_id: int | None = None
    ) -> Tick | None:
        """执行定价 Tick：仅返回可执行快照（LIVE=CTP，SIM=TQ/整体切 CTP）。"""
        symbol = _symbol_of(contract)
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
        symbol = _symbol_of(normalized)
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
                severity="P1",
                instance_id=row.instance_id,
            )
        )

    async def _run(self) -> None:
        bus = MessageBus()
        self._bus = bus

        def tick_provider(contract: str, account_id: int | None = None) -> Tick | None:
            return self._tick_from_snapshot(contract, account_id)

        if self._dry_run:
            self.logger.info(
                "dry-run 模式：订阅 %s / %s（不连 CTP）", ORDER_CHANNEL, CANCEL_CHANNEL
            )
            await asyncio.gather(
                _consume_orders(None, bus, self.logger, dry_run=True),
                _consume_cancels(None, bus, self.logger, dry_run=True),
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
            # P1-2：先启动订单订阅/消费，再连接 CTP。首次连接/重连可能耗时
            # 30s+，期间 trade.order 的 pub/sub 没有订阅者就会永久丢单；
            # 消费任务只创建一次（_run 不重复调用），连接完成前收到的指令由
            # Router 明确拒绝（账号未激活/未对账），但不会被静默丢弃。
            tasks.append(
                asyncio.create_task(
                    _consume_orders(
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
            # W1-06：撤单与报单同源消费，连接完成前收到的撤单由 Router
            # fail-closed（未激活/未对账），不会直连 CTP 或开第二会话。
            tasks.append(
                asyncio.create_task(
                    _consume_cancels(router, bus, self.logger), name="order-cancels"
                )
            )
            tasks.append(
                asyncio.create_task(
                    self._consume_order_records(), name="order-projection"
                )
            )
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
                    asyncio.create_task(
                        self._reconcile_all_loop(sessions), name="reconcile"
                    ),
                    asyncio.create_task(
                        self._settlement_all_loop(sessions), name="settlement"
                    ),
                    # S3-A：正式结算单拉取只读通道（独立 task）。仅复用现有
                    # 会话查询，不落库、不建会话；异常/慢查询隔离于订单路径。
                    asyncio.create_task(
                        self._settlement_fetch_loop(sessions), name="settlement-fetch"
                    ),
                    asyncio.create_task(
                        self._protective_loop(sessions), name="protective-orders"
                    ),
                    # F10-B：人工平仓任务执行器与成交后即时快照各自独立协程，
                    # 任何异常都在循环内隔离，不阻塞订单消费/对账/保护单。
                    asyncio.create_task(
                        self._manual_close_loop(sessions), name="manual-close"
                    ),
                    asyncio.create_task(
                        self._fill_snapshot_loop(sessions), name="fill-snapshot"
                    ),
                    # RC-G2：低频换月执行器（默认 30s）；启动 resync 完成后
                    # 自动恢复非终态计划，未完成 resync/对账时延后。
                    asyncio.create_task(
                        self._roll_loop(sessions, router), name="roll"
                    ),
                ]
            )
            # O1-C/O4-D：outbox 投递器与订单消费并行；O4-D 硬切后永远启动。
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
            # F10-B：成交后即时快照的合并 task 同样必须取消（不进 tasks 列表）。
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
        from ..trading.application.account_service import AccountService  # noqa: PLC0415

        configs, self._runtime_snapshot = (
            await AccountService().runtime_configs_with_state()
        )
        if configs:
            return configs
        # 迁移期兼容：数据库没有激活账号时，沿用 .env 的 SimNow 配置。
        from ..trading.infrastructure.ctp.adapters import CtpConfig  # noqa: PLC0415

        fallback = CtpConfig.from_settings()
        if not fallback.user_id:
            return []
        return [
            {
                "account_id": 0,
                "owner_id": None,
                # .env 无账号归属：按 UNKNOWN → LIVE fail-closed（F80-B）。
                "environment": ENVIRONMENT_UNKNOWN,
                # .env 无账号级窗口配置：按 STANDARD，走通用交易宽窗口。
                "ctp_session_profile": CtpSessionProfile.STANDARD.value,
                "user_id": fallback.user_id,
                "broker_id": fallback.broker_id,
                "password": fallback.password,
                "app_id": fallback.app_id,
                "auth_code": fallback.auth_code,
                "md_front": fallback.md_front,
                "trade_front": fallback.trade_front,
                "is_active": True,
                "retained_reasons": [],
            }
        ]

    async def _sync_sessions(
        self,
        sessions: dict[int, GatewaySession],
        instruments: dict[str, Any],
        tick_provider: Callable[[str, int | None], Tick | None],
        bus: MessageBus,
    ) -> None:
        from ..trading.application.execution import ExecutionService  # noqa: PLC0415
        from ..trading.infrastructure.ctp.adapters import CtpConfig, CtpTradeGateway  # noqa: PLC0415

        self._runtime_snapshot = None
        try:
            configs = await self._active_configs()
        except Exception as exc:  # noqa: BLE001 - 判定失败必须保留现有会话
            # INV-MA-5：查询失败不得当成“无账号”关闭会话；下一轮（5s）重试。
            self.logger.warning("账号运行态判定失败，保留现有交易会话：%s", exc)
            return
        runtime_snapshot = self._runtime_snapshot
        active_ids = {
            int(item["account_id"])
            for item in configs
            if bool(item.get("is_active", True))
        }
        runtime_ids = {int(item["account_id"]) for item in configs}
        retained_reasons = {
            int(item["account_id"]): tuple(item.get("retained_reasons") or ())
            for item in configs
        }
        now = asyncio.get_running_loop().time()
        for account_id, session in list(sessions.items()):
            if account_id not in runtime_ids:
                # W-MA 收口：disabled owner / 已删除账号必须立即硬关闭，不能与
                # “无敞口 300s drain”共用（否则保护单在该窗口内失去执行通道）。
                hard_reason = self._hard_closed_reason(runtime_snapshot, account_id)
                if hard_reason is not None:
                    await self._hard_close_session(
                        sessions, account_id, session, hard_reason
                    )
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
                    # P1-6：停用期间柜台可能发生成交/撤单；重新激活必须作废旧
                    # 对账结论并重新做三类查询（W2-12），不得复用 resync_complete=True。
                    session.reconciled = False
                    session.resync_complete = False
                    session.resync_failed_since = None
                    self.logger.info(
                        "账号 %s 重新激活，作废旧对账结论并重新发起柜台同步", account_id
                    )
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
            # P0-1：同步失败/作废后无进行中任务时，由周期同步重新发起；
            # 不得永久停在 resync_complete=False 而让保护单一直延后。
            if not session.resync_complete and account_id not in self._resync_tasks:
                self.logger.warning(
                    "账号 %s 重启同步未完成且无进行中任务，重新发起 resync", account_id
                )
                self._schedule_resync(account_id, sessions, delay=0)
        for item in configs:
            account_id = int(item["account_id"])
            self._account_environments[account_id] = effective_environment(
                item.get("environment")
            )
            # F80-D：SIMNOW_7X24 账号只在 CTP 服务窗口（16:00–次日 09:00）内
            # 建连；STANDARD 走通用交易宽窗口（工作日 08:55–15:16、夜盘
            # 20:55–次日 02:35）。窗口外不启动、也不重连交易 worker：已有
            # 会话主动 stop，否则适配器 supervisor 会持续重建并刷 4097；
            # 窗口开启后由本循环（5s 周期）自动恢复。
            profile = ctp_session_profile_or_default(item.get("ctp_session_profile"))
            if not trade_connection_allowed(profile):
                stale_session = (
                    sessions.pop(account_id) if account_id in sessions else None
                )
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
                    "broker_id", "user_id", "password", "app_id", "auth_code",
                    "md_front", "trade_front",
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

            # 一个进程内多账号共享记录写点，必须补 account_id（M8/Wave 2
            # 读链路按账号隔离的前提；本批先保证新订单行带账号）。
            # 用具名闭包而非 lambda：默认参数在定义时绑定当前账号，
            # 同时可标注类型（mypy 无法推断带默认参数的 lambda）。
            def _record_sink(record: dict[str, Any], aid: int = account_id) -> None:
                self._record_order_projection({**record, "account_id": aid})

            # worker 重启/断线重连：立即 fail-closed 并触发柜台三类查询修复
            # （W1-08；W2-11 复用同一 _resync_session 入口）。
            def _on_session_reset(
                aid: int = account_id, table: dict[int, GatewaySession] = sessions
            ) -> None:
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
            # 网关进程重启也属于 W1-08「重启」：首次连接同样先查柜台
            # （ReqQryOrder+ReqQryTrade+ReqQryInvestorPosition）、应用订单/成交
            # 快照，再对账；否则停机期间的外部成交永远补不进本地。
            if not await self._resync_session(session):
                # P0-1：失败不永久停在 False；由 _resync_tasks/周期同步退避重试。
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
            severity="P1",
        )
        await self._audit_account_runtime(
            account_id,
            "account.hard_closed",
            {"reason": reason, "source": "trade_gateway"},
        )

    async def _cancel_account_pending(self, account_id: int) -> None:
        """取消该账号残余活动 intent；失败只告警（巡检兜底）。"""
        from ..trading.application.strategy_intent_service import (  # noqa: PLC0415
            CANCEL_ACCOUNT_INACTIVE,
            cancel_intents_for_account_in_session,
        )

        try:
            async with database.session() as db_session:
                await cancel_intents_for_account_in_session(
                    db_session,
                    account_id,
                    reason=f"{CANCEL_ACCOUNT_INACTIVE}（账号已禁用/删除）",
                    actor="trade_gateway",
                )
        except Exception as exc:  # noqa: BLE001 - 强制关闭已生效，intent 交巡检
            self.logger.warning(
                "账号 %s 硬关闭时取消 intent 失败（巡检兜底）：%s", account_id, exc
            )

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
                        severity="P0",
                        instance_id=str(detail.get("instance_id") or "") or None,
                        detail={key: str(value) for key, value in detail.items()},
                    )
                )
        except Exception as exc:  # noqa: BLE001 - 风险事件失败不影响交易
            self.logger.warning("执行超量风险事件落库失败: %s", exc)

    async def _audit_account_runtime(
        self, account_id: int, action: str, detail: dict[str, Any]
    ) -> None:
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
        severity: str = "P1",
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

    def _log_throttled(
        self, key: str, message: str, *args: Any, level: int = 20
    ) -> None:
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
                self.logger.warning(
                    "订单投影落库失败 order_id=%s: %s", record.get("order_id"), exc
                )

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
                "avg_fill_price": (
                    str(row.avg_fill_price) if row.avg_fill_price is not None else None
                ),
                "reject_reason": row.reject_reason,
                "order_ref": row.order_ref,
                "front_id": row.front_id,
                "session_id": row.session_id,
                # P0-2：保护单参数随活动订单一起恢复，重启后成交仍能建 OCO。
                "stop_loss_price": (
                    str(row.stop_loss_price) if row.stop_loss_price is not None else None
                ),
                "take_profit_price": (
                    str(row.take_profit_price) if row.take_profit_price is not None else None
                ),
                "trailing_mode": row.trailing_mode,
                "trail_distance": (
                    str(row.trail_distance) if row.trail_distance is not None else None
                ),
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

        P0-1：同步失败/作废后必须按退避重试，不能永久停在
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
        task = asyncio.create_task(
            self._delayed_resync(session, delay), name=f"resync-{account_id}"
        )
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
        self.logger.warning(
            "账号 %s 重启同步失败，%.0fs 后重试（第 %d 次）", account_id, delay, count
        )
        self._schedule_resync(account_id, sessions, delay=delay)

    def _reschedule_status_rewrite(
        self, account_id: int, *, retry_delay_seconds: float | None
    ) -> None:
        """调度变化时异步纠正 Redis 里的 next_retry_at（不阻塞回调）。"""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # pragma: no cover - 仅无事件循环的同步调试路径
            return
        loop.create_task(
            _rewrite_reconcile_schedule(
                account_id, retry_delay_seconds=retry_delay_seconds
            )
        )

    async def _resync_session(self, session: GatewaySession) -> bool:
        """W1-08 重启同步：fail-closed → 三类查询 → 应用修复 → 重新对账。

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
        # P2-13：Redis 恢复后，resync 立即补写 pending（不等下一轮对账）。
        await _flush_pending_reconcile_status()
        self.logger.warning(
            "账号 %s 会话重建（epoch=%s），开始柜台修复同步", session.account_id, target_epoch
        )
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
            await _write_reconcile_status(
                None,
                f"重启同步失败: {exc}",
                account_id=session.account_id,
                error_class=classify_reconcile_error(exc),
                retry_delay_seconds=_resync_retry_delay(count),
            )
            self.logger.warning(
                "账号 %s 重启同步失败，继续阻断报单: %s", session.account_id, exc
            )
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
        # （对账差异），但本地投影已可信——保护单必须继续生效（W1-09）。
        session.resync_complete = True
        session.resync_failed_since = None
        session.next_resync_wait_log_at = 0.0
        session.resync_stall_alert_at = 0.0
        # P1-4：进程可能在 ARMED→TRIGGERED/EXECUTING 后崩溃，重启同步完成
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
        """P1-4 / P0-A：恢复崩溃后停在 TRIGGERED/EXECUTING 的保护单。

        触发抢占（ARMED→TRIGGERED）或置 EXECUTING 后进程崩溃时，保护单不再
        出现在 ARMED 扫描中。resync 完成后按**本单口径**恢复：
        - 无持仓 → FILLED（明确终态，记录 error）；
        - 本单剩余 = 父单累计成交量 - 本单已平量，再与当前持仓取小；
        - 无父单/查询不可信/成交投影不完整 → 保持原状态 + P0 风险事件，
          绝不按账户/实例总持仓直接 rearm（多批次会超量）；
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
                        severity="P0",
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
                remaining, reason = await protective_parent_remaining(
                    row.protective_id, row.parent_order_id
                )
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
                        severity="P0",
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
                    # 它继续成交误平其它批次。确认不了则不终结保护单。
                    cleared, why = await self._cancel_residual_protective_orders(
                        session, row
                    )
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
                            severity="P0",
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
                        error=(
                            f"重启恢复：父单累计成交量已全部平仓"
                            f"（原状态 {row.status}）"
                        ),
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
                        severity="P0",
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
                latest, latest_reason = await protective_parent_remaining(
                    row.protective_id, row.parent_order_id
                )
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
                        severity="P0",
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
                    "保护单 %s 崩溃恢复：原状态 %s，本单剩余 %s 手，持仓 %s 手，"
                    "重新 ARMED %s 手",
                    row.protective_id,
                    row.status,
                    latest,
                    total_after,
                    rearmed,
                )
            except Exception as exc:  # noqa: BLE001 - 单条失败不影响其它
                self.logger.warning(
                    "保护单 %s 崩溃恢复失败: %s", row.protective_id, exc
                )
                await self._persist_risk_event(
                    "PROTECTIVE_RECOVERY_FAILED",
                    {"protective_id": row.protective_id, "error": str(exc)},
                    severity="P0",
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
        delay = min(
            PROTECTIVE_REARM_COOLDOWN_SECONDS * (2 ** (count - 1)), 60.0
        )
        self._protective_rearm_after[row_id] = time.monotonic() + delay
        return count

    async def _cancel_residual_protective_orders(
        self, session: GatewaySession, row: Any
    ) -> tuple[bool, str]:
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
                self.logger.warning(
                    "保护单 %s 成交投影查询失败: %s", protective_id, exc
                )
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
        """对账一次。

        ``backfill_stats`` 仅重启同步路径传入（apply_broker_snapshot 统计），
        用于在状态 payload 中区分外部补账（EXTERNAL_BACKFILL）与本地一致。

        P0-1：周期对账只能在 resync 已完成且 epoch 对齐的会话上放行；
        resync 未完成/会话重建时必须保持 fail-closed，绝不能把
        ``reconciled`` 置 True 或推进 epoch（否则 60s 后的成功对账会绕过
        重连同步，造成开仓放行但保护单仍延后）。
        """
        gateway = session.gateway
        start_epoch = int(getattr(gateway, "session_epoch", session.epoch))
        # P2-13：Redis 恢复后，本轮对账立即补写 pending dirty 状态。
        await _flush_pending_reconcile_status()
        if not from_resync:
            if not session.resync_complete:
                session.reconciled = False
                await _write_reconcile_status(
                    None,
                    "重启同步未完成，保持阻断",
                    account_id=session.account_id,
                    error_class=ReconcileFailureClass.QUERY_UNAVAILABLE,
                )
                return
            if start_epoch != int(session.epoch):
                session.reconciled = False
                session.resync_complete = False
                await _write_reconcile_status(
                    None,
                    "会话已重建，等待重启同步",
                    account_id=session.account_id,
                    error_class=ReconcileFailureClass.QUERY_UNAVAILABLE,
                )
                return
        try:
            snapshot = await session.gateway.reconciliation_snapshot()
            # B7：柜台快照明确撤单终态（OrderStatus=5 & OrderSubmitStatus=3）
            # 就地落 CANCELLED，不依赖 pending_cancel 内存标志；否则本地会
            # 长期停在 SUBMITTED，且与柜台同源映射形成对账盲区。
            async with database.session() as db_session:
                await apply_cancelled_orders_from_snapshot(
                    db_session,
                    snapshot,
                    account_id=session.account_id,
                )
            # P0-3：柜台资金快照 TradingDay 才是成交对账口径；成交 TradeDate
            # 只是单笔所属日（SimNow 快照可能保留上一交易日成交）。
            broker_trade_rows = list(snapshot["trades"])
            trade_date = _reconcile_trade_date(snapshot, broker_trade_rows)
            if trade_date is None and broker_trade_rows:
                self.logger.warning(
                    "账号 %s 柜台成交快照缺少 TradeDate，回退本地自然日过滤",
                    session.account_id,
                )
            (
                local_positions,
                local_orders,
                local_trades,
                legacy_skipped,
            ) = await _local_snapshot(session.account_id, trade_date=trade_date)
            report = reconcile(
                local_positions=local_positions,
                broker_positions=[broker_position(row) for row in snapshot["positions"]],
                local_orders=local_orders,
                broker_orders=[
                    broker_order(
                        row,
                        str(
                            ctp_to_order_status(
                                str(row.get("OrderStatus", "")),
                                str(row.get("OrderSubmitStatus", "0")),
                                authoritative=True,
                            )
                        ),
                    )
                    for row in snapshot["orders"]
                ],
                local_trades=local_trades,
                broker_trades=[broker_trade(row) for row in broker_trade_rows],
                trade_date=trade_date,
            )
            # 对账期间会话又变化：本轮快照属于旧会话，结论作废，不得放行。
            if int(getattr(gateway, "session_epoch", start_epoch)) != start_epoch:
                session.reconciled = False
                await _write_reconcile_status(
                    None,
                    "对账期间会话重建，结论作废",
                    account_id=session.account_id,
                    error_class=ReconcileFailureClass.QUERY_UNAVAILABLE,
                )
                return
            session.reconciled = report.ok
            await _write_reconcile_status(
                report,
                account_id=session.account_id,
                backfill_stats=backfill_stats,
            )
            try:
                account = await asyncio.to_thread(session.gateway.account_snapshot)
            except Exception:  # noqa: BLE001 - 资金快照失败不影响持仓展示
                account = {}
            await _write_broker_positions(session.account_id, snapshot["positions"], report, account)
            # F-10-P1-C：周期对账拿到成功柜台快照后，按归零 scope sweep 保护单。
            # 重新激活（retained→active）/断线重连走 _resync_session →
            # _reconcile_session(from_resync=True)，同样会到这里 sweep，故不另设
            # retained 周期轮询入口。
            await self._converge_protectives(
                session.account_id,
                snapshot["positions"],
                source=AUTO_CANCEL_SOURCE_RECONCILE_SNAPSHOT,
                gateway_session=session,
            )
            # 日志节流只影响输出，不改 reconciled/阻断/Redis/DB：
            # - 成功：每账号每交易日只输出一次首轮汇总（失败恢复时再输出一次）；
            # - 失败：进入失败或差异签名变化时输出，持续相同差异不重复；
            # - 今昨仓诊断：每交易日或诊断内容变化时输出一次；
            # - legacy 跳过：每账号每交易日最多提示一次。
            _reset_reconcile_log_state(
                session, _reconcile_log_day(str(snapshot.get("trading_day") or ""))
            )
            if legacy_skipped and not session.legacy_skip_logged:
                session.legacy_skip_logged = True
                self.logger.warning(
                    "账号 %s 对账跳过 %d 条无 trade_date/trade_id 的历史成交"
                    "（无法定位柜台归属）",
                    session.account_id,
                    legacy_skipped,
                )
            warning_signature = _reconcile_warning_signature(report)
            if report.position_warnings:
                # B8：今昨仓不一致仅诊断，不阻断；柜台快照是今昨仓权威。
                if warning_signature != session.reconcile_warn_signature:
                    session.reconcile_warn_signature = warning_signature
                    self.logger.warning(
                        "账号 %s 今昨仓诊断告警（不阻断报单）：%s",
                        session.account_id,
                        "；".join(report.position_warnings),
                    )
            else:
                session.reconcile_warn_signature = None
            if report.ok:
                if session.reconcile_log_ok is not True:
                    legacy_note = (
                        f"，legacy 跳过 {legacy_skipped} 条" if legacy_skipped else ""
                    )
                    if session.reconcile_log_ok is False:
                        self.logger.info(
                            "账号 %s CTP 对账恢复通过：持仓/委托/成交一致%s",
                            session.account_id,
                            legacy_note,
                        )
                    else:
                        self.logger.info(
                            "账号 %s CTP 对账通过：持仓/委托/成交一致%s",
                            session.account_id,
                            legacy_note,
                        )
                    session.reconcile_log_ok = True
                    session.reconcile_fail_signature = None
            else:
                signature = _reconcile_failure_signature(report)
                if (
                    session.reconcile_log_ok is not False
                    or signature != session.reconcile_fail_signature
                ):
                    self.logger.warning(
                        "账号 %s CTP 对账未通过：持仓 %d，委托 %d，成交 %d",
                        session.account_id,
                        len(report.position_diffs),
                        len(report.order_diffs),
                        len(report.trade_diffs),
                    )
                    session.reconcile_fail_signature = signature
                session.reconcile_log_ok = False
        except Exception as exc:  # noqa: BLE001 - fail-closed
            session.reconciled = False
            await _write_reconcile_status(
                None,
                str(exc),
                account_id=session.account_id,
                error_class=classify_reconcile_error(exc),
            )
            # 异常同样按状态变化节流：同一异常签名不每 60s 重复刷堆栈。
            # 异常时可能拿不到 TradingDay，按北京自然日作为日志跨日键。
            _reset_reconcile_log_state(session, _reconcile_log_day(None))
            signature = f"{type(exc).__name__}: {exc}"
            if (
                session.reconcile_log_ok is not False
                or signature != session.reconcile_fail_signature
            ):
                self.logger.warning(
                    "账号 %s 对账异常，已阻断报单: %s", session.account_id, exc
                )
                session.reconcile_fail_signature = signature
            session.reconcile_log_ok = False
        # 对账期间若又发生重启/断线，本轮结论过期：不推进 epoch，保持阻断。
        if int(getattr(session.gateway, "session_epoch", start_epoch)) != start_epoch:
            session.reconciled = False
        else:
            session.epoch = start_epoch
        self._reconciled = session.reconciled

    async def _reconcile_all_loop(self, sessions: dict[int, GatewaySession]) -> None:
        while not self._stopping:
            await asyncio.sleep(RECONCILE_PERIOD_SECONDS)
            # Redis 恢复后立即补写 pending，不等下一轮 60s。
            await _flush_pending_reconcile_status()
            for session in list(sessions.values()):
                if session.active:
                    await self._reconcile_session(session)
            self._reconciled = any(item.reconciled for item in sessions.values())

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
                except Exception as exc:  # noqa: BLE001
                    self.logger.warning("账号 %s 日终快照失败: %s", session.account_id, exc)
            await asyncio.sleep(60)


    async def _settlement_fetch_loop(self, sessions: dict[int, GatewaySession]) -> None:
        """S3-A：结算单拉取只读通道（独立 task，异常隔离）。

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
            client = self._settlement_fetch_redis or redis_async.from_url(
                settings.redis_url, decode_responses=True
            )
            own_client = self._settlement_fetch_redis is None
            try:
                self.logger.info("结算单拉取只读通道已启动（复用现有交易会话）")
                async for _channel, payload in bus.subscribe(
                    SETTLEMENT_FETCH_REQUEST_CHANNEL
                ):
                    if self._stopping or self._stop.is_set():
                        break
                    try:
                        await self._handle_settlement_fetch_request(
                            sessions, payload, bus=bus, client=client
                        )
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
                    await asyncio.wait_for(
                        self._stop.wait(), timeout=SETTLEMENT_FETCH_RETRY_SECONDS
                    )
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
        target_day = (
            trading_day
            or str(result.get("requested_trading_day") or "").strip()
            or broker_trading_day
        )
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

    async def _query_settlement(
        self, session: GatewaySession, trading_day: str
    ) -> dict[str, Any]:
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
            except Exception as exc:  # noqa: BLE001 - 保护单异常不能拖垮出口
                self.logger.exception("保护单检查异常: %s", exc)
            await asyncio.sleep(1)

    # ------------------------------------------------------------ F10-B 人工平仓
    async def _manual_close_loop(self, sessions: dict[int, GatewaySession]) -> None:
        """人工平仓任务执行器（独立协程；不阻塞订单消费/对账/保护单）。

        任务一旦经 ``/trading/close-tasks`` 创建，就必须有人推进，否则会
        永久停在 PENDING。
        """
        runner = ManualCloseRunner(
            sessions,
            tick_provider=self._tick_from_snapshot,
            on_filled=lambda account_id: self._on_manual_close_filled(
                account_id, sessions
            ),
            logger_=self.logger,
        )
        while not self._stopping:
            claimed = 0
            try:
                claimed = await runner.run_once()
            except Exception as exc:  # noqa: BLE001 - 单轮异常不能拖垮网关
                self.logger.exception("人工平仓任务循环异常: %s", exc)
            if claimed == 0:
                await asyncio.sleep(max(settings.manual_close_poll_seconds, 1))

    async def _roll_loop(
        self, sessions: dict[int, GatewaySession], router: _AccountRouter
    ) -> None:
        """低频换月执行循环（默认 30s，RC-G2）。

        只推进已落库的非终态 ``roll_plans``：不在 16:30 收盘后下单，等
        事件后第一个可交易执行 bar 的 open；所有订单仍经 ``_AccountRouter``
        （唯一交易出口）执行。单轮异常只记录，不拖垮订单消费/对账/保护单。
        """
        while not self._stopping:
            try:
                await self._roll_once(sessions, router)
            except Exception as exc:  # noqa: BLE001 - 换月异常不能拖垮交易出口
                self.logger.exception("换月执行循环异常: %s", exc)
            await asyncio.sleep(ROLL_LOOP_INTERVAL_SECONDS)

    async def _roll_once(
        self, sessions: dict[int, GatewaySession], router: _AccountRouter
    ) -> None:
        from ..trading.application.roll_executor import (  # noqa: PLC0415 - 仅此处需要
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

    async def _execute_roll_order(
        self, command: OrderCommand, router: _AccountRouter
    ) -> Any:
        """换月订单的唯一出口：复用普通订单的权限/行情/R-10/幂等占位门控。

        不能直接调 ``router.execute``：那会跳过 ``_consume_orders`` 的
        R-10 单品种限额、quote_check 与 DB 幂等占位（P0-2）。
        """
        from ..trading.application.roll_executor import (  # noqa: PLC0415 - 受控异常
            RollOrderBlocked,
        )

        bus = self._bus
        if bus is None:
            raise RollOrderBlocked("BUS_UNAVAILABLE", True)
        try:
            denied = await _order_permission_denied(command)
        except Exception as exc:  # noqa: BLE001 - DB 不可用必须拒绝报单
            raise RollOrderBlocked("PERMISSION_DB_UNAVAILABLE", False) from exc
        if denied is not None:
            with contextlib.suppress(Exception):
                await _deny_order_by_permission(bus, command, denied, self.logger)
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
                await _deny_order_by_quote(bus, command, quote_denied, self.logger)
            raise RollOrderBlocked(quote_denied.reason_code, True)

        try:
            margin_denied = await _order_margin_check(
                command,
                quote_payload=self._quote_payload,
                main_contract=_current_main_contract,
                account_funds=self._cached_broker_account,
            )
        except Exception as exc:  # noqa: BLE001 - 守卫异常 fail-closed
            margin_denied = data_unavailable_denial(
                command, f"风控评估异常: {exc}"
            )
        if margin_denied is not None:
            with contextlib.suppress(Exception):
                await _deny_order_by_margin(bus, command, margin_denied, self.logger)
            raise RollOrderBlocked(margin_denied.error_code, True)

        try:
            claimed = await _reserve_order(command)
        except Exception as exc:  # noqa: BLE001 - DB 不可用必须拒绝报单
            raise RollOrderBlocked("IDEMPOTENCY_STORE_UNAVAILABLE", True) from exc
        if not claimed:
            raise RollOrderBlocked("DUPLICATE", True)

        try:
            return await router.execute(command)
        except Exception as exc:
            # 已送达但异常：占位行保留等投影/对账，执行器按幂等键确认后不重下。
            await _reject_order(
                command, f"换月报单异常: {exc}", router.has_submitted(command)
            )
            raise

    def _roll_price_validator(
        self, account_id: int, symbol: str, contract: str, price: Decimal
    ) -> bool | None:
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
                        select(
                            TradeAccount.id, TradeAccount.ctp_session_profile
                        ).where(TradeAccount.id.in_(account_ids))
                    )
                ).all()
            return {
                int(account_id): str(profile or "STANDARD")
                for account_id, profile in rows
            }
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
                account_id = int(raw)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                continue
            self._schedule_fill_snapshot(account_id, sessions)

    async def _on_manual_close_filled(
        self, account_id: int, sessions: dict[int, GatewaySession]
    ) -> None:
        """任务解析到成交后立即调度快照（成交事件丢失时的兜底）。"""
        self._schedule_fill_snapshot(int(account_id), sessions)

    def _schedule_fill_snapshot(
        self, account_id: int, sessions: dict[int, GatewaySession]
    ) -> None:
        """按账号合并即时快照：窗口内多次成交只保留一个尾部 task。"""
        existing = self._fill_snapshot_tasks.get(account_id)
        if existing is not None and not existing.done():
            return
        loop = asyncio.get_running_loop()
        self._fill_snapshot_tasks[account_id] = loop.create_task(
            self._fill_snapshot_after(account_id, sessions),
            name=f"fill-snapshot-{account_id}",
        )

    async def _fill_snapshot_after(
        self, account_id: int, sessions: dict[int, GatewaySession]
    ) -> None:
        try:
            interval = max(
                float(settings.manual_close_fill_snapshot_min_interval_seconds), 0.0
            )
            last = self._fill_snapshot_last.get(account_id, 0.0)
            delay = max(0.0, interval - (time.monotonic() - last))
            if delay > 0:
                await asyncio.sleep(delay)
            self._fill_snapshot_last[account_id] = time.monotonic()
            await self._refresh_position_snapshot(account_id, sessions)
        finally:
            self._fill_snapshot_tasks.pop(account_id, None)

    async def _refresh_position_snapshot(
        self, account_id: int, sessions: Mapping[int, GatewaySession]
    ) -> None:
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
            await self._note_snapshot_stale(
                account_id, f"position_snapshot_invalid: {type(rows).__name__}"
            )
            return
        try:
            account = await asyncio.to_thread(gateway.account_snapshot)
        except Exception:  # noqa: BLE001 - 资金快照失败时保留旧值
            account = await self._cached_broker_account(account_id)
        # 即时快照只刷新持仓，不重跑全量对账；ok 取会话当前对账状态，
        # 让前端 broker_ok 正确反映（对账失败时仍显示持仓，但不宣称一致）。
        report = SimpleNamespace(ok=bool(getattr(session, "reconciled", False)))
        try:
            await _write_broker_positions(account_id, list(rows), report, account)
        except Exception as exc:  # noqa: BLE001 - Redis 失败保留旧快照
            await self._note_snapshot_stale(account_id, f"redis_write: {exc}")
        # F-10-P1-C：快照成功（rows 已拿到）后统一 sweep 归零 scope 的 ARMED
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
        单账号兼容路径没有会话对象，策略行同样按不可得处理。
        """
        snapshot_at = datetime.now(UTC)
        snapshot_rows = list(rows)
        scope_totals = _broker_scope_totals(snapshot_rows)
        active_scopes = {
            key for key, total in scope_totals.items() if total > ZERO
        }

        async def _resolve_instance_total(
            instance_id: str, contract: str, direction: str
        ) -> Decimal | None:
            if gateway_session is None or not self._session_resynced(gateway_session):
                return None
            total, _today, _yesterday = await _instance_position(
                instance_id, contract, direction
            )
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
                [
                    {"id": item["protective_id"], "reason": item.get("reason")}
                    for item in deferred
                ],
            )

    async def _cached_broker_account(self, account_id: int) -> dict[str, Any]:
        """读取旧快照中的资金摘要，避免即时刷新把资金字段覆盖成空。"""
        client = redis_async.from_url(settings.redis_url, decode_responses=True)
        try:
            raw = await client.get(f"{BROKER_POSITIONS_KEY}:{account_id}")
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
        self.logger.warning(
            "账号 %s 成交后即时持仓快照失败，保留旧快照: %s", account_id, reason
        )
        await self._persist_risk_event(
            MANUAL_CLOSE_SNAPSHOT_STALE,
            {"account_id": account_id, "reason": reason},
            severity="P2",
        )

    def _session_resynced(self, session: GatewaySession) -> bool:
        """会话代数已对齐且重连同步已完成（保护单可使用本地投影）。"""
        gateway = session.gateway
        gateway_epoch = getattr(gateway, "session_epoch", None)
        if gateway_epoch is not None and int(session.epoch) != int(gateway_epoch):
            return False
        return bool(getattr(session, "resync_complete", False))

    async def _note_resync_wait(self, session: GatewaySession, row: Any) -> None:
        """保护单等待 resync：日志限频；超过阈值写 P0 风险事件（P1-1）。"""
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
            severity="P0",
            instance_id=row.instance_id,
        )

    async def _protective_position(
        self, session: GatewaySession, row: Any
    ) -> tuple[Decimal, Decimal, Decimal] | None:
        """判定保护单对应持仓；None 表示数据不可信，本轮延后（不得标 REJECTED）。"""
        if row.instance_id:
            # 策略实例保护单依赖本地 trades 投影：重连后先等 resync 补拉完成，
            # 否则本地 0 持仓会把 ARMED 误标 REJECTED（P0-5）。
            if not self._session_resynced(session):
                await self._note_resync_wait(session, row)
                return None
            try:
                return await _instance_position(
                    row.instance_id, row.contract, row.position_direction
                )
            except Exception as exc:  # noqa: BLE001 - 查询失败延后，不误判无持仓
                self.logger.warning(
                    "保护单 %s 本地持仓读取失败，本轮延后: %s", row.protective_id, exc
                )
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
                if str(item.get("InstrumentID", "")) == row.contract
                and _position_direction(item) == wanted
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
            # P0-C：失败 rearm 后必须有冷却/最大重试，避免每秒重复发单。
            if not self._protective_rearm_allowed(row.id):
                continue
            session = sessions.get(row.account_id)
            # W1-09：保护单是只减仓，不能被对账状态门控（对账失败时止损/止盈
            # 仍必须生效）。普通开仓仍由 _AccountRouter 的 reconciled 检查拒绝。
            # CTP-D（设计 §8.2）：TD 健康（会话存在 && ready）与 MD 完全独立；
            # retained 会话 active=False 但仍可 reduce-only，必须能触发保护单。
            # TD 不可用时保持 ARMED + P0，限频重试，绝不在无交易链路时报单。
            if not self._protective_td_healthy(session):
                await self._note_protective_alert(
                    row,
                    "PROTECTIVE_TD_UNAVAILABLE",
                    severity="P0",
                    reason=(
                        "TD 会话不存在" if session is None
                        else "TD 会话未 Ready"
                    ),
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
                        "保护单 %s 触发前确认无持仓（account=%s contract=%s %s），"
                        "自动取消为 CANCELLED",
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
        symbol = _symbol_of(normalized)
        environment = self._account_environments.get(int(row.account_id))
        if environment is None:
            # P1-6：环境未同步时不得默认 LIVE 走 TQ 回退——SIM 保护单会被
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
            payload = (
                dict(snapshot.raw_payload) if snapshot.raw_payload is not None else None
            )
            tick = _tick_from_payload(payload, normalized) if payload else None
            if snapshot.executable and tick is not None and not self._tick_stale(tick):
                return PROTECTIVE_QUOTE_SOURCE_CTP, tick
        # MD 不健康（或该合约 tick 过期/不可执行）：只允许 TQ reduce-only 回退。
        fallback = self._quote_reader.read_tq_fallback_sync(
            symbol=symbol,
            contract=normalized,
            max_age_seconds=PROTECTIVE_TQ_FALLBACK_MAX_AGE_SECONDS,
        )
        payload = (
            dict(fallback.raw_payload) if fallback.raw_payload is not None else None
        )
        tick = _tick_from_payload(payload, normalized) if payload else None
        if tick is not None and not self._tick_stale(tick):
            return PROTECTIVE_QUOTE_SOURCE_TQ_FALLBACK, tick
        reason = (
            fallback.reason.value
            if fallback.reason is not None
            else "QUOTE_UNAVAILABLE"
        )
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
            severity="P1",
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
            severity="P1",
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
            severity="P0",
            instance_id=row.instance_id,
        )

    async def _note_protective_alert(
        self,
        row: Any,
        rule: str,
        *,
        severity: str,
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
        severity: str,
        instance_id: str | None,
    ) -> None:
        """从同步行情路径发风险事件（无事件循环时退化为仅日志）。"""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # pragma: no cover - 仅在无事件循环的同步调试路径
            return
        loop.create_task(
            self._persist_risk_event(
                rule, detail, severity=severity, instance_id=instance_id
            )
        )

    def _tick_stale(self, tick: Tick) -> bool:
        """行情快照是否过期（保护单不得拿旧价格/缺失参考价直接发单）。

        P0-1：生产 tick（CTP mapping / tq_stream）是 **naive 北京时间**。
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
        P0-B：本单成交量只认 ``_protective_closed_quantity`` 的执行前后增量；
        账户/实例总持仓差仅做 sanity check（异常只告警，不直接改数量），
        避免同合约同方向其它批次开/平仓污染本单剩余量。
        P0-C：rearm 前必须清理 ``signal_id=protective-{id}`` 的残留活动订单；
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
                await mark_triggered_result(
                    row.id, status="REJECTED", error="触发时无持仓"
                )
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
            # P0-B：执行前记录本单已平量基数；之后所有成交量都用它的增量。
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
                    severity="P0",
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
                    errors.append(
                        f"{offset.value}: 未完全成交（剩余 {result.remaining} 手）"
                    )
            # P0-B：等待成交投影覆盖执行器报告的本单成交量；仍不足说明投影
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
                    severity="P0",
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
                    severity="P0",
                    instance_id=row.instance_id,
                )
                self.logger.error(
                    "保护单 %s 成交投影不完整：执行器 %s 手，投影增量 %s 手；"
                    "保持 EXECUTING 不自动 rearm",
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
                    severity="P0",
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
                    severity="P0",
                    instance_id=row.instance_id,
                )
                return
            total_after = position_after[0]
            # 持仓差只做 sanity check：其它批次开/平仓会造成差额失真，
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
                    severity="P0",
                    instance_id=row.instance_id,
                )
            else:
                # P0-C：重新武装前先撤掉本保护单残留活动订单，否则新单会与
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
                        severity="P0",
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
                        severity="P0",
                        instance_id=row.instance_id,
                    )
                    return
                total_after = position_final[0]
                try:
                    closed_final = await protective_closed_quantity(row.protective_id)
                except Exception as exc:  # noqa: BLE001 - 无法确认成交量
                    await self._persist_risk_event(
                        "PROTECTIVE_ORDER_UNVERIFIED",
                        {
                            "protective_id": row.protective_id,
                            "account_id": row.account_id,
                            "contract": row.contract,
                            "reason": f"撤单后成交投影查询失败: {exc}",
                        },
                        severity="P0",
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
                        severity="P0",
                        instance_id=row.instance_id,
                    )
                actual_filled = (
                    closed_delta_final if closed_delta_final < target else target
                )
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
                        severity="P0",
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
                            severity="P0",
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
                    severity="P1",
                    instance_id=row.instance_id,
                )
                self.logger.error(
                    "保护单 %s 成交未确认：执行结果 %s/%s，按本单投影复核 %s，"
                    "剩余 %s 手重新 ARMED（%s）",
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
        except Exception as exc:  # noqa: BLE001 - 单保护单失败不拖垮其它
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
                severity="P0",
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
                severity="P0",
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
                severity="P0",
                instance_id=row.instance_id,
            )
            return
        total_after = after[0]
        if total_after <= 0:
            with contextlib.suppress(Exception):
                await mark_triggered_result(
                    row.id, status="FILLED", error=f"执行异常后对账无持仓: {exc}"
                )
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
                severity="P0",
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
                    severity="P0",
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
            severity="P1",
            instance_id=row.instance_id,
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="交易出口（订阅 trade.order 统一执行）")
    parser.add_argument("--symbols", default="", help="兼容旧参数；品种改按订单动态订阅")
    parser.add_argument(
        "--dry-run", action="store_true", help="不连 CTP，只消费指令并打印（调试/验证总线）"
    )
    args = parser.parse_args()
    symbols = [s.strip() for s in args.symbols.split(",") if s.strip()]
    TradeGateway(symbols, dry_run=args.dry_run).run()


if __name__ == "__main__":
    main()
