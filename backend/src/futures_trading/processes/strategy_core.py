"""strategy_core：策略引擎进程。

作为 supervisor 从 PG 加载活动 StrategyInstance，只接受 IR/CODE（B8-E）：
冻结快照/持仓/状态预热后订阅 Redis md.bar.*；CODE 每实例一个 bwrap
``live_sandbox_worker``，IR 在父进程按冻结快照求值。崩溃由 compose 重启后
自动恢复（只恢复，不要求用户重配）；LEGACY/NULL 只读并停止。

B-015：用户实例只支持 SIM/LIVE；BACKTEST 仅回测内部使用，不写入用户实例。
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import NAMESPACE_URL, uuid4, uuid5

from sqlalchemy.ext.asyncio import AsyncSession

from ..common.errors import ValidationError
from ..common.settings import settings
from ..common.trading_calendar import TradingCalendarError, trading_day_of
from ..common.types import Price, Quantity
from ..strategy_sdk import SdkPrivateAccessError
from ..trading.application.account_runtime import AccountRuntimeRegistry
from ..trading.application.broker_position_snapshot import (
    SNAPSHOT_OK,
    read_broker_positions,
)
from ..trading.application.day_roll import rollover_daily_pnl
from ..trading.application.dtos import Bar
from ..trading.application.order_outbox import (
    cancel_outbox_for_terminal_intents,
)
from ..trading.application.order_outbox import enqueue as enqueue_order_outbox
from ..trading.application.projections import DerivedPosition
from ..trading.application.roll import RollBook
from ..trading.application.strategy_intent_service import (
    CANCEL_OUTBOX_NOT_DELIVERED,
    converge_intents_for_terminal_outbox_in_session,
)
from ..trading.application.strategy_live_bar_source import (
    BAR_SOURCE_CTP,
    BAR_SOURCE_TQ,
    BAR_SOURCE_TQ_FALLBACK,
    LIVE_CTP_BAR_GRACE_SECONDS,
    BarSelection,
    LateSourceDrop,
    LiveBarSelector,
    PendingGrace,
)
from ..trading.application.strategy_live_execution import (
    STATUS_CANCELLED,
    STATUS_FILLED,
    STATUS_PARTIAL,
    STATUS_REJECTED,
    build_order_payload,
    is_shfe_like_contract,
    order_id_for_payload,
    parse_order_status,
    split_close_plans_for_intent,
)
from ..trading.application.strategy_live_gate import (
    BLOCK_BAR_SOURCE_UNAVAILABLE,
    BLOCK_QUOTE_UNAVAILABLE,
    BLOCK_TRADE_SESSION_UNAVAILABLE,
    evaluate_live_gate,
    live_execution_price,
    live_quote_unavailable_reason,
    live_trade_session_blocked,
)
from ..trading.application.strategy_live_recovery import (
    AUDIT_INTENT_RECOVERY,
    AUDIT_RECOVERY_CONSISTENCY,
    evaluate_ownership_consistency,
    recover_instance_intents,
    recovery_audit_payload,
)
from ..trading.application.strategy_live_runtime import (
    CodeLiveRuntime,
    IrEvent,
    IrLiveRuntime,
    LiveIntent,
    LiveRollAdjuster,
    LiveRuntimeSnapshot,
    create_live_runtime,
)
from ..trading.application.strategy_live_service import (
    LIVE_DISABLED_CODE,
    LIVE_DISABLED_MESSAGE,
    LiveInstance,
    load_live_instance,
)
from ..trading.application.strategy_live_store import (
    OWNERSHIP_CONFLICT_REASON,
    OwnershipReservation,
    load_runtime_snapshot,
    persist_events,
    persist_intents,
    persist_ownership,
    persist_runtime_progress,
    persist_symbol_states,
    reserve_open_ownership,
    rolling_symbols,
)
from ..trading.application.strategy_runtime import HISTORY_LIMIT
from ..trading.application.strategy_runtime_state import (
    delete_runtime_state,
    write_runtime_state,
)
from ..trading.application.strategy_runtime_state import (
    symbols_payload as runtime_symbols_payload,
)
from ..trading.application.strategy_service import (
    DRAINING_STATUS,
    append_state_event,
    get_active_instances,
    get_instance_status,
    heartbeat,
    list_permission_revoked_owners,
    load_runtime_payload,
    log_message,
    record_audit,
    record_risk_event,
    set_instance_status,
    stop_instances_by_owner,
)
from ..trading.domain.strategy_contract import (
    TIMEFRAME_MINUTES,
    StrategyContractViolation,
)
from ..trading.infrastructure.messaging.bus import MessageBus
from ..trading.infrastructure.parquet_store import DATA_ROOT, load_bars
from ..trading.infrastructure.persistence.database import database
from ..trading.infrastructure.persistence.models import AuditLog, RiskEvent
from ..trading.infrastructure.trading_sessions import in_trading_window
from .base import ProcessBase

logger = logging.getLogger(__name__)

_TF_BY_MINUTES: dict[int, str] = {
    minutes: timeframe for timeframe, minutes in TIMEFRAME_MINUTES.items()
}
LIVE_ACTIVE_STATUSES = {"STARTING", "RECOVERING", "RUNNING", DRAINING_STATUS}
# CTP-C：LIVE 策略消费的源频道（canonical ``md.bar.*`` 由 tq_stream 发布，
# 策略侧必须保留 source 才能区分 CTP/TQ 回退）。
CTP_SOURCE_CHANNEL_PREFIX = "md.bar.ctp"
TQ_SOURCE_CHANNEL_PREFIX = "md.bar.tq"
# 无可用 final 超过「宽限 + 2s」即暂停该品种新 OPEN（设计 §7.2）。
# 不能按 2 个执行周期等待：单根 final 缺失必须立即止血，而不是顺延一根。
BAR_AVAILABILITY_TIMEOUT_SECONDS = LIVE_CTP_BAR_GRACE_SECONDS + 2.0
AUDIT_BAR_LATE_SOURCE = "strategy.bar_late_source_dropped"
# C2：LIMIT 未立即成交时 trade_gateway 返回 PARTIAL 并保留挂单；超过该时限
# 仍无成交/终态回执（trade.fill / status）的 EXECUTING 置 UNKNOWN，禁止
# 永久 EXECUTING。5 分钟覆盖跨小节/开盘集合竞价后的迟到回报；UNKNOWN 仍
# 阻止重复开仓，迟到成交仍可回填。
LIVE_ORDER_ACK_TIMEOUT_SECONDS = 300.0
# B8-C4：恢复保护期每 30s 复核订单/柜台一致性；Redis 当前态每 10s 续写
# （TTL 90s，覆盖无 bar 的收盘/夜盘间隔）。
LIVE_RECOVERY_RETRY_SECONDS = 30.0
LIVE_STATE_HEARTBEAT_SECONDS = 10.0
LiveRuntime = IrLiveRuntime | CodeLiveRuntime

# C2：intent 因活动唯一索引冲突未落库时必须取消并禁止发单，避免“DB 无行、
# 柜台有单”导致成交无法回写；风险事件由 persist_intents 同事务的
# INTENT_ACTIVE_CONFLICT 记录，这里只补运行期取消原因/审计。
ACTIVE_CLOSE_CONFLICT = "ACTIVE_CLOSE_CONFLICT"
ACTIVE_INTENT_CONFLICT = "ACTIVE_INTENT_CONFLICT"

# O2-A：策略单走 DB outbox 时的 source/证据口径（docs/agents/order-outbox-design.md
# §22）。outbox 行与 intent/ownership 必须同一事务提交；提交后不再 direct publish。
STRATEGY_OUTBOX_SOURCE = "STRATEGY"
# S3/O2-B：ownership 预检 DB 异常的 fail-closed 证据必须在业务事务内提交，
# 不能只靠提交后 suppress 的独立审计。
AUDIT_OWNERSHIP_PRECHECK_FAILED = "strategy.ownership_precheck_failed"
RISK_OWNERSHIP_PRECHECK_FAILED = "OWNERSHIP_PRECHECK_FAILED"
OWNERSHIP_PRECHECK_FAILED_REASON = "PRECHECK_FAILED"


@dataclass(frozen=True)
class LiveOutboxLeg:
    """一条策略报单腿：payload 与 outbox 行字段同源（O2-A）。

    ``batch_id`` 仅在同一 intent 拆成多腿（SHFE 平今/平昨）时非空，由
    ``intent_key`` 派生；单腿与手动单一致为 None。
    """

    payload: dict[str, object]
    intent_key: str
    batch_id: str | None
    leg_no: int
    leg_count: int


@dataclass(frozen=True)
class LiveOutboxPlan:
    """策略单同事务写 outbox 的输入：报单腿 + OPEN ownership 预占请求。"""

    legs: tuple[LiveOutboxLeg, ...]
    reservations: tuple[OwnershipReservation, ...]


def _build_live_outbox_legs(
    payloads: Sequence[tuple[dict[str, object], str]],
) -> tuple[LiveOutboxLeg, ...]:
    """按 payload 顺序补 leg 元数据；同一 intent 多腿共享 ``batch_id``。

    不预写未来腿：只对本次实际构造出的 payload 生成行（与 §22.4 一致）。
    """
    counts = Counter(intent_key for _payload, intent_key in payloads)
    seen: Counter[str] = Counter()
    legs: list[LiveOutboxLeg] = []
    for payload, intent_key in payloads:
        leg_count = counts[intent_key]
        leg_no = seen[intent_key]
        seen[intent_key] += 1
        batch_id = (
            str(uuid5(NAMESPACE_URL, intent_key)) if leg_count > 1 else None
        )
        legs.append(
            LiveOutboxLeg(
                payload=payload,
                intent_key=intent_key,
                batch_id=batch_id,
                leg_no=leg_no,
                leg_count=leg_count,
            )
        )
    return tuple(legs)


# P0 运行期账号绑定：下单/执行窗口前校验订阅账号未离线。
ACCOUNT_BINDING_CHANGED_RULE = "STRATEGY_ACCOUNT_BINDING_CHANGED"


class NoActiveAccountError(RuntimeError):
    """用户实例没有启动绑定账号（fail-closed：拒绝启动，不查/不猜当前 active）。"""


class AccountBindingChanged(RuntimeError):
    """绑定账号已离线（非 active 且无 retained 敞口）：停止实例，禁止跨账号发单。"""

    def __init__(
        self,
        instance_id: str,
        bound_account_id: int | None,
        current_account_id: int | None,
    ) -> None:
        self.instance_id = instance_id
        self.bound_account_id = bound_account_id
        self.current_account_id = current_account_id
        super().__init__(
            f"策略实例 {instance_id} 的绑定账号 {bound_account_id} 已不在线"
            f"（当前 active={current_account_id}，且无 retained 敞口），已停止实例"
        )


async def resolve_runtime_account(
    *, instance_id: str, bound_account_id: int | None
) -> int:
    """启动时读取实例持久绑定账号（B-016：不再重新解析 owner 当前 active）。

    绑定由 ``start_instance`` 事务写入；supervisor 只读取该绑定。为 NULL
    说明历史/异常数据，按 fail-closed 抛 ``NoActiveAccountError`` 并停止实例。
    """
    if bound_account_id is None:
        raise NoActiveAccountError(
            f"策略实例 {instance_id} 缺少启动绑定的交易账号，拒绝启动；"
            "请先停止后在网页重新启动以绑定当前激活账号"
        )
    return int(bound_account_id)


async def ensure_runtime_account(
    *, instance_id: str, runtime_account_id: int | None
) -> int:
    """运行期校验绑定账号仍在线（active ∪ retained）；离线抛 AccountBindingChanged。

    W-MA-D：账号切换不再等于“立刻停实例”。旧实例转 DRAINING 后，只要绑定账号
    仍有持仓/保护单/减仓 PENDING（retained），就继续供减仓/保护使用。
    运行态判定失败时保守继续（INV-MA-5），不误停正在保护仓位的实例。
    """
    if runtime_account_id is None:
        raise AccountBindingChanged(instance_id, None, None)
    try:
        snapshot = await AccountRuntimeRegistry().snapshot(force=True)
    except Exception as exc:  # noqa: BLE001 - 判定失败不得误停保护中的实例
        logger.warning("实例 %s 运行态判定失败，保守继续：%s", instance_id, exc)
        return int(runtime_account_id)
    if not snapshot.accounts_available:
        logger.warning("实例 %s 账号清单不可用，保守继续", instance_id)
        return int(runtime_account_id)
    account_id = int(runtime_account_id)
    if not snapshot.is_retained(account_id):
        raise AccountBindingChanged(instance_id, account_id, None)
    return account_id


def _decimal(value: object) -> Decimal | None:
    """总线 JSON 数值 → Decimal；空/非法返回 None（调用方按缺失处理）。"""
    if value in (None, ""):
        return None
    try:
        return Decimal(str(value))
    except ArithmeticError:
        return None


def _is_close_fill(payload: Mapping[str, object]) -> bool:
    """trade.fill 是否为平仓（含 SHFE 平今/平昨）；无 offset 视为未知。"""
    offset = str(payload.get("offset") or "").strip().upper()
    return offset.startswith("CLOSE")


_CONTRACT_SYMBOL_RE = re.compile(r"^[A-Za-z]+")


def _symbol_from_contract(contract: object) -> str:
    """合约代码去数字派生品种（rb2701→rb）；无法识别返回空串。

    统一小写以匹配注册表/ownership key（郑商所合约如 SR601 的 CTP
    InstrumentID 为大写）。
    """
    text = str(contract or "").strip().rsplit(".", 1)[-1]
    match = _CONTRACT_SYMBOL_RE.match(text)
    return match.group(0).lower() if match else ""


def _int_or_none(value: object) -> int | None:
    """总线值 → int；缺失/非法返回 None（调用方按缺失 fail-closed）。"""
    if value in (None, ""):
        return None
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None


def _payload_to_bar(payload: dict) -> Bar:
    # F-82：三态透传。缺字段/非 bool → None（fail-closed 非终态），
    # 不能默认 True，否则旧发布端的 forming bar 会被当成定稿驱动决策。
    raw_final = payload.get("final")
    return Bar(
        symbol=str(payload["symbol"]),
        interval_minutes=int(payload["interval_minutes"]),
        ts=datetime.fromisoformat(str(payload["ts"])),
        open=Price(Decimal(str(payload["open"]))),
        high=Price(Decimal(str(payload["high"]))),
        low=Price(Decimal(str(payload["low"]))),
        close=Price(Decimal(str(payload["close"]))),
        volume=Quantity(Decimal(str(payload["volume"]))),
        open_interest=Quantity(Decimal(str(payload.get("open_interest", 0)))),
        contract=str(payload.get("contract", "")),
        final=raw_final if isinstance(raw_final, bool) else None,
        # tick 兜底的暂定终态：透传后在 runtime 侧忽略，等 TQ final
        provisional=bool(payload.get("provisional", False)),
        # day 缺首根的 partial forming：同样只展示、不决策/不写历史
        partial=bool(payload.get("partial", False)),
    )


def _parse_live_bar(raw: object, allowed: set[str]) -> Bar | None:
    """源频道 payload → 可用于决策的 final bar；否则 None（静默跳过）。"""
    if not isinstance(raw, dict):
        return None
    try:
        bar = _payload_to_bar(raw)
    except (KeyError, ValueError, ArithmeticError, TypeError):
        return None
    timeframe = _TF_BY_MINUTES.get(bar.interval_minutes)
    if timeframe is None or timeframe not in allowed:
        return None
    # final/provisional/partial 门禁在 runtime 内统一执行；forming 只更新
    # 展示缓存，不允许推进水位/执行/信号。
    if bar.final is not True or bar.provisional or bar.partial:
        return None
    return bar


class StrategySupervisor(ProcessBase):
    """从 PG 加载全部活动 IR/CODE 实例（CODE 每实例一个 bwrap worker）。"""

    name = "strategy_core"

    def __init__(self) -> None:
        super().__init__()
        # C2：同一实例的 bar/回执/monitor 协程会并发 flush；每实例一把锁
        # 串行化“drain + 快照 + 落库”，避免旧快照后写覆盖新状态/复活 FLAT。
        self._live_flush_locks: dict[str, asyncio.Lock] = {}
        # B8-C4：Redis 当前态必须反映 DB 权威状态（DRAINING/STOPPED），
        # 由 monitor 每 5s 刷新；没有 bar 的时段也靠它续 90s TTL。
        self._live_status: dict[str, str] = {}
        # 绑定账号仅 retained（非 active）时只减仓；monitor 的 DB 状态是
        # RUNNING，不能被它覆盖成可开仓。
        self._live_retained_only: dict[str, bool] = {}
        # CTP-C：每实例的 LIVE bar 选源器；monitor 用它判定无 bar 暂停。
        self._live_bar_selectors: dict[str, LiveBarSelector] = {}
        # 路 A（Q3③/Q4）：实盘指标窗口后复权。事件文件是唯一事实源，因子
        # 不持久化；文件缺失/损坏 fail-closed 为「不平移 + WARNING」，
        # 禁止静默用原始价装作已复权。
        self._live_roll_book: RollBook | None = None
        self._live_roll_book_loaded = False
        self._live_roll_adjusters: dict[str, dict[str, LiveRollAdjuster]] = {}

    async def _rollover_loop(self) -> None:
        while not self.stopped:
            try:
                result = await rollover_daily_pnl()
                if result["rolled"]:
                    self.logger.info("日切完成：%s 个实例写入 DailyPnl", result["rolled"])
                if result.get("ambiguous"):
                    # P1-5：跨账号歧义实例已在日切侧停止 + 写 P0 风险事件，
                    # 不再只是“跳过写但运行期继续清零”。
                    self.logger.error(
                        "日切账号歧义实例已停止（P0）：%s",
                        ", ".join(result["ambiguous"]),
                    )
            except Exception as exc:  # noqa: BLE001 - 日切失败不杀 supervisor
                self.logger.warning("日切失败，60 秒后重试: %s", exc)
            await asyncio.sleep(60)

    async def _run(self) -> None:
        self.logger.info("策略 supervisor 就绪（--from-db，多实例）")
        rollover_task = asyncio.create_task(self._rollover_loop(), name="day-roll")
        tasks: dict[str, asyncio.Task] = {}
        failures: dict[str, int] = {}
        retry_at: dict[str, float] = {}
        loop = asyncio.get_running_loop()
        try:
            while not self.stopped:
                # F-87：先巡检权限（DB 直改兜底），再加载活动实例；同轮即可
                # 取消失权实例任务，无需额外调度器。
                try:
                    await self._enforce_active_permissions()
                except Exception as exc:  # noqa: BLE001 - 巡检失败不杀 supervisor
                    self.logger.warning("活动实例权限巡检失败：%s", exc)
                active = await get_active_instances()
                active_ids = {str(row["instance_id"]) for row in active}
                for instance_id, task in list(tasks.items()):
                    if instance_id not in active_ids:
                        task.cancel()
                        tasks.pop(instance_id, None)
                        failures.pop(instance_id, None)
                        retry_at.pop(instance_id, None)
                for instance_id in active_ids:
                    existing = tasks.get(instance_id)
                    if existing is not None:
                        if existing.done():
                            tasks.pop(instance_id, None)
                        continue
                    if loop.time() < retry_at.get(instance_id, 0):
                        continue
                    tasks[instance_id] = asyncio.create_task(
                        self._run_instance_guarded(instance_id, failures, retry_at),
                        name=f"instance-{instance_id}",
                    )
                await asyncio.sleep(2)
        finally:
            for task in tasks.values():
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks.values(), return_exceptions=True)
            rollover_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await rollover_task

    async def _enforce_active_permissions(self) -> None:
        """F-87 巡检：活动实例 owner 失权（含 DB 直改）→ 走唯一写点停实例。

        每 2s 轮询一次，单条 JOIN 查询；``stop_instances_by_owner`` 幂等，
        已 STOPPED 的实例不会重复写审计（INV-87-5）。
        """
        revoked = await list_permission_revoked_owners()
        for item in revoked:
            # 单个 owner 失败不得阻断同轮其他 owner；下一轮 2s 后重试。
            try:
                stopped = await stop_instances_by_owner(
                    item["owner_id"],
                    reason=str(item["reason"]),
                    last_error=str(item["reason"]),
                    live_only=bool(item["live_only"]),
                    actor="system",
                )
            except Exception as exc:  # noqa: BLE001 - 单 owner 隔离
                self.logger.error(
                    "权限巡检停止实例失败 owner=%s reason=%s: %s",
                    item["owner_id"],
                    item["reason"],
                    exc,
                )
                continue
            if stopped:
                self.logger.warning(
                    "权限巡检停止实例 owner=%s reason=%s instances=%s",
                    item["owner_id"],
                    item["reason"],
                    ",".join(stopped),
                )

    async def _run_instance_guarded(
        self,
        instance_id: str,
        failures: dict[str, int],
        retry_at: dict[str, float],
    ) -> None:
        """单实例任务兜底：异常置 RECOVERING + 退避，不拖垮其它实例。"""
        try:
            await self._run_instance(instance_id)
            failures.pop(instance_id, None)
            retry_at.pop(instance_id, None)
        except AccountBindingChanged as exc:
            # P0：实例绑定账号已离线，实例已置 STOPPED 并写审计/风险事件；
            # 不进入 RECOVERING 重试，避免自动用新账号重启旧持仓策略。
            self.logger.error("策略实例 %s 因绑定账号离线已停止：%s", instance_id, exc)
            failures.pop(instance_id, None)
            retry_at.pop(instance_id, None)
            return
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 单实例隔离
            count = failures.get(instance_id, 0) + 1
            failures[instance_id] = count
            delay = min(30.0, 2.0 * (2 ** min(count, 4)))
            retry_at[instance_id] = asyncio.get_running_loop().time() + delay
            self.logger.exception("策略实例 %s 未处理异常: %s", instance_id, exc)
            with contextlib.suppress(Exception):
                await set_instance_status(instance_id, "RECOVERING", str(exc))
            with contextlib.suppress(Exception):
                await record_audit(
                    "strategy.crash",
                    "system",
                    {"instance_id": instance_id, "error": str(exc)},
                )
            self.logger.warning("策略实例 %s 将在 %.1fs 后重试", instance_id, delay)

    async def _stop_private_access(
        self,
        live: LiveInstance,
        detail: str,
        *,
        owner_id: object = None,
    ) -> None:
        """SDK v2 运行时命中私有访问：终止实例并留事件/审计（不自动重启）。"""
        payload = {
            "instance_id": live.instance_id,
            "owner_id": owner_id,
            "account_id": live.account_id,
            "reason_code": "SDK_PRIVATE_ACCESS",
            "reason": detail,
        }
        self.logger.error("策略实例 %s 命中 SDK 私有访问，终止：%s", live.instance_id, detail)
        with contextlib.suppress(Exception):
            await log_message(live.instance_id, f"SDK 私有访问，实例已停止：{detail}", "ERROR")
        with contextlib.suppress(Exception):
            await record_audit("strategy.sdk_private_access", "system", payload)
        with contextlib.suppress(Exception):
            await record_risk_event(
                "SDK_PRIVATE_ACCESS", "P0", live.instance_id, payload
            )
        with contextlib.suppress(Exception):
            await append_state_event(
                live.instance_id,
                "STATE_INVALID",
                severity="ERROR",
                account_id=live.account_id,
                payload={"error": "SDK_PRIVATE_ACCESS"},
                reason=detail[:200],
            )
        with contextlib.suppress(Exception):
            await set_instance_status(live.instance_id, "STOPPED", detail)
        with contextlib.suppress(Exception):
            await delete_runtime_state(live.instance_id)

    async def _reject_live_instance(
        self,
        instance_id: str,
        code: str,
        message: str,
        payload: dict[str, object],
    ) -> None:
        """新 live 路径 fail-closed：停止实例并写审计/风险事件，不启动旧运行时。"""
        detail = {
            "instance_id": instance_id,
            "owner_id": payload.get("owner_id"),
            "runtime_kind": payload.get("runtime_kind"),
            "execution_environment": payload.get("execution_environment"),
            "reason_code": code,
            "reason": message,
        }
        self.logger.error("%s：%s", instance_id, message)
        with contextlib.suppress(Exception):
            await log_message(instance_id, message, "ERROR")
        with contextlib.suppress(Exception):
            await record_audit("strategy.live_rejected", "system", detail)
        with contextlib.suppress(Exception):
            await record_risk_event(code, "P1", instance_id, detail)
        with contextlib.suppress(Exception):
            await set_instance_status(instance_id, "STOPPED", message)

    async def _run_live_instance(
        self, instance_id: str, payload: dict[str, object]
    ) -> None:
        """IR/CODE 生产入口（LEGACY 不会进入本函数）。"""
        environment = str(payload.get("execution_environment") or "").upper()
        owner_id = payload.get("owner_id")
        raw_account_id = payload.get("account_id")
        bound_account_id = (
            raw_account_id if isinstance(raw_account_id, int) else None
        )
        try:
            runtime_account_id = await resolve_runtime_account(
                instance_id=instance_id, bound_account_id=bound_account_id
            )
        except NoActiveAccountError as exc:
            await self._reject_live_instance(
                instance_id, "NO_ACTIVE_ACCOUNT", str(exc), payload
            )
            return
        try:
            live = await load_live_instance(instance_id)
        except (StrategyContractViolation, ValidationError) as exc:
            code = str(getattr(exc, "code", "LIVE_INSTANCE_INVALID"))
            await self._reject_live_instance(instance_id, code, str(exc), payload)
            return
        if live is None:
            return
        if live.account_id != runtime_account_id:
            await self._reject_live_instance(
                instance_id,
                "ACCOUNT_BINDING_CHANGED",
                "实例绑定账号与运行期账号不一致，拒绝启动",
                payload,
            )
            return
        if live.status not in LIVE_ACTIVE_STATUSES:
            return
        # B8-C4：SIM/LIVE 共用同一 runtime/OrderCommand/trade_gateway，只在
        # 启动门禁与执行前门禁按账号环境分开关；LIVE 任何一项不满足都
        # fail-closed（不降级 SIM、不回退旧运行时）。
        gate = await evaluate_live_gate(live)
        if not gate.allowed:
            await self._reject_live_instance(
                instance_id,
                gate.reason_code or LIVE_DISABLED_CODE,
                gate.reason or LIVE_DISABLED_MESSAGE,
                {**payload, **gate.detail, "gate": "startup"},
            )
            return
        if environment and environment != gate.environment:
            await self._reject_live_instance(
                instance_id,
                "EXECUTION_ENV_MISMATCH",
                "实例启动快照环境与绑定账号实际环境不一致，拒绝启动",
                {
                    **payload,
                    **gate.detail,
                    "payload_environment": environment,
                },
            )
            return
        live = replace(live, environment=gate.environment)
        raw_positions = payload.get("positions")
        external_positions = (
            {
                str(item["symbol"])
                for item in raw_positions
                if isinstance(item, dict) and item.get("symbol")
            }
            if isinstance(raw_positions, list)
            else set()
        )
        await self._run_live_loop(
            live,
            owner_id=owner_id,
            external_positions=external_positions,
            retained_only=gate.retained_only,
        )

    @staticmethod
    def _load_live_history(live: LiveInstance) -> dict[tuple[str, str], list[Bar]]:
        """加载实例品种/周期的历史闭合 bar（只预热指标，不产生信号）。"""
        timeframes = sorted(
            set(live.evaluation_timeframes) | {live.execution_timeframe}
        )
        history: dict[tuple[str, str], list[Bar]] = {}
        for symbol in live.symbols:
            for timeframe in timeframes:
                try:
                    bars = load_bars(symbol, timeframe)
                except Exception as exc:  # noqa: BLE001 - 单品种历史失败不阻断启动
                    logger.warning(
                        "加载历史失败 %s %s：%s", symbol, timeframe, exc
                    )
                    continue
                if bars:
                    history[(symbol, timeframe)] = list(bars[-HISTORY_LIMIT:])
        return history

    async def _run_live_loop(
        self,
        live: LiveInstance,
        *,
        owner_id: object = None,
        external_positions: set[str] | None = None,
        retained_only: bool = False,
    ) -> None:
        """单实例 live 主循环：bar → runtime → 落库 → trade.order → 回执。

        SIM/LIVE 共用本循环；环境差异只在 ``strategy_live_gate`` 的启动/
        执行前门禁。``retained_only``（绑定账号已非 active）或恢复对账
        未完成时进入只减仓模式。
        """
        bus = MessageBus()
        tasks: list[asyncio.Task] = []
        runtime: LiveRuntime | None = None
        # C2：记录本任务是否创建了 flush 锁。旧任务结束时若同实例已被新任务
        # 接管（新锁已写入），finally 不得按实例 id 直接 pop 删掉新锁。
        owned_flush_lock = live.instance_id not in self._live_flush_locks
        flush_lock = self._live_flush_locks.setdefault(
            live.instance_id, asyncio.Lock()
        )
        self._live_status[live.instance_id] = live.status
        self._live_retained_only[live.instance_id] = retained_only
        try:
            history = self._load_live_history(live)
            self._prepare_live_roll_adjustment(live, history)
            runtime = create_live_runtime(live.spec, bars=history)
            runtime.enable_live()
            runtime.set_external_positions(external_positions or set())
            runtime.seed_history(history)
            # B8-C4：先收敛活动 intent（PENDING 不复活；EXECUTING/UNKNOWN
            # 查订单/撤单/收敛），再加载状态/ownership；恢复保护期由
            # 对账结论决定，不无条件解除。
            async with database.session() as session:
                recovery = await recover_instance_intents(
                    session,
                    instance_id=live.instance_id,
                    account_id=live.account_id,
                )
                snapshot = await load_runtime_snapshot(
                    session,
                    instance_id=live.instance_id,
                    kind=live.spec.kind,
                    account_id=live.account_id,
                )
            runtime.restore_snapshot(snapshot)
            diffs = await self._recovery_ownership_diffs(live)
            can_trade = recovery.can_trade and not diffs
            with contextlib.suppress(Exception):
                await record_audit(
                    AUDIT_INTENT_RECOVERY,
                    "system",
                    recovery_audit_payload(
                        live.instance_id, recovery, ownership_diffs=diffs
                    ),
                )
            if diffs:
                with contextlib.suppress(Exception):
                    await record_audit(
                        AUDIT_RECOVERY_CONSISTENCY,
                        "system",
                        {
                            "instance_id": live.instance_id,
                            "account_id": live.account_id,
                            "environment": live.environment,
                            "diffs": list(diffs),
                        },
                    )
                with contextlib.suppress(Exception):
                    await log_message(
                        live.instance_id,
                        "重启恢复：ownership 与柜台持仓不一致，仅允许减仓/保护",
                        "WARNING",
                    )
            if can_trade:
                # 启动阶段已用历史闭合 bar 预热、并从 DB 恢复状态/ownership/
                # 水位；不重放历史信号（会重复开仓），此处结束恢复保护期。
                runtime.complete_recovery()
            elif runtime.recovering:
                with contextlib.suppress(Exception):
                    await log_message(
                        live.instance_id,
                        "重启恢复：存在未收敛订单或柜台不一致，保持只减仓",
                        "WARNING",
                    )
            if live.status == DRAINING_STATUS or retained_only:
                runtime.set_draining(True)
            if live.spec.kind == "CODE":
                # B8-C3：CODE 必须在每实例 bwrap worker 内执行；启动失败
                # fail-closed（抛 SandboxUnavailable/SandboxError → supervisor 退避重试），
                # 绝不在父进程补执行用户代码。
                await runtime.start_code_sandbox()
            await self._flush_live(runtime, live)
            self.logger.info(
                "策略实例 %s 进入 live runtime（%s/%s，品种=%s）",
                live.instance_id,
                live.spec.kind,
                live.environment,
                ",".join(live.symbols),
            )
            with contextlib.suppress(Exception):
                await log_message(
                    live.instance_id,
                    f"已加载 {live.spec.kind} live runtime（{live.environment}），等待闭合 bar",
                    "INFO",
                )
            with contextlib.suppress(Exception):
                await record_audit(
                    "strategy.live_started",
                    "system",
                    {
                        "instance_id": live.instance_id,
                        "owner_id": owner_id,
                        "runtime_kind": live.spec.kind,
                        "environment": live.environment,
                        "symbols": list(live.symbols),
                        "last_event_seq": snapshot.last_event_seq,
                    },
                )
            with contextlib.suppress(Exception):
                await set_instance_status(live.instance_id, "RUNNING")
            tasks = [
                asyncio.create_task(
                    self._consume_live_bars(runtime, live, bus),
                    name=f"live-bars-{live.instance_id}",
                ),
                asyncio.create_task(
                    self._consume_live_order_status(runtime, live, bus),
                    name=f"live-status-{live.instance_id}",
                ),
                asyncio.create_task(
                    self._monitor_live(runtime, live),
                    name=f"live-monitor-{live.instance_id}",
                ),
            ]
            done, _pending = await asyncio.wait(
                tasks, return_when=asyncio.FIRST_COMPLETED
            )
            for task in done:
                task_error = task.exception()
                if task_error is not None:
                    if isinstance(task_error, SdkPrivateAccessError):
                        # INV-SDK-04：运行时命中私有属性访问 → 终止实例，
                        # 不进入 RECOVERING 自动重启（用户代码需重写）。
                        await self._stop_private_access(
                            live, str(task_error), owner_id=owner_id
                        )
                        return
                    raise task_error
        finally:
            if runtime is not None:
                await runtime.stop_code_sandbox()
            # B8-C3：实例退出（停止/崩溃/respawn）清理当前态缓存；重启后由
            # 下一次 flush 从 DB 快照回填，不产生交易事件。
            with contextlib.suppress(Exception):
                await delete_runtime_state(live.instance_id)
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            self._drop_flush_lock(
                live.instance_id, owned=owned_flush_lock, lock=flush_lock
            )
            self._live_status.pop(live.instance_id, None)
            self._live_retained_only.pop(live.instance_id, None)
            self._live_bar_selectors.pop(live.instance_id, None)
            self._live_roll_adjusters.pop(live.instance_id, None)
            await bus.close()

    async def _recovery_ownership_diffs(self, live: LiveInstance) -> list[str]:
        """重启恢复必须与柜台持仓一致（SIM/LIVE 同一口径，C5 P0）。

        不能因为非 LIVE 就跳过：2026-11-18 C5 事故中 SIM 下柜台 2 手、
        ownership 只有 1 条，重启审计仍报 ``ownership_diffs=[]``。SIM 同样
        读本账号柜台快照，快照不可用/查询失败/数量差异都返回差异
        （fail-closed → 保持只减仓，由 monitor 周期复核）。
        """
        try:
            async with database.session() as session:
                return await evaluate_ownership_consistency(
                    session,
                    instance_id=live.instance_id,
                    account_id=live.account_id,
                )
        except Exception as exc:  # noqa: BLE001 - 恢复对账失败必须只减仓
            logger.warning(
                "实例 %s 恢复 ownership 对账失败：%s", live.instance_id, exc
            )
            return [f"RECOVERY_CHECK_FAILED:{exc}"]

    def _drop_flush_lock(
        self, instance_id: str, *, owned: bool, lock: asyncio.Lock
    ) -> None:
        """身份校验：只删除本任务创建且仍是最新引用的锁。

        旧 task 结束时同实例可能已被新 task 接管并写入新锁；按实例 id 直接
        pop 会删掉新锁，破坏并发 flush 串行化。
        """
        if owned and self._live_flush_locks.get(instance_id) is lock:
            self._live_flush_locks.pop(instance_id, None)

    @staticmethod
    def _live_bar_channels(
        live: LiveInstance, *, is_live: bool
    ) -> list[str]:
        """本实例订阅的 bar 源频道。

        LIVE：本账号 ``md.bar.ctp.*`` + ``md.bar.tq.*``（选源在策略侧完成）；
        SIM：只 ``md.bar.tq.*``（TQ 是主源，不消费 CTP bar）。
        """
        prefixes = (
            (CTP_SOURCE_CHANNEL_PREFIX, TQ_SOURCE_CHANNEL_PREFIX)
            if is_live
            else (TQ_SOURCE_CHANNEL_PREFIX,)
        )
        return [
            f"{prefix}.{symbol}" for symbol in live.symbols for prefix in prefixes
        ]

    async def _consume_live_bars(
        self,
        runtime: LiveRuntime,
        live: LiveInstance,
        bus: MessageBus,
    ) -> None:
        """消费 bar 源频道；LIVE 先选源（CTP 优先/宽限 TQ 回退）再驱动 runtime。"""
        allowed = set(live.evaluation_timeframes) | {live.execution_timeframe}
        is_live = live.environment == "LIVE"
        channels = self._live_bar_channels(live, is_live=is_live)
        if not channels:
            return
        if not is_live:
            await self._consume_sim_bars(runtime, live, bus, allowed)
            return
        selector = LiveBarSelector(account_id=live.account_id)
        self._live_bar_selectors[live.instance_id] = selector
        queue: asyncio.Queue[object] = asyncio.Queue()
        _done = object()
        grace_tasks: set[asyncio.Task[None]] = set()

        async def _grace_wait(due_at: datetime) -> None:
            delay = max(0.0, (due_at - datetime.now()).total_seconds())
            await asyncio.sleep(delay)
            for selection in selector.poll(datetime.now()):
                queue.put_nowait(selection)

        async def _feed() -> None:
            try:
                async for channel, raw in bus.subscribe(*channels):
                    offer = self._offer_live_bar(selector, channel, raw, allowed)
                    if offer is None:
                        continue
                    if isinstance(offer, PendingGrace):
                        task = asyncio.create_task(_grace_wait(offer.due_at))
                        grace_tasks.add(task)
                        task.add_done_callback(grace_tasks.discard)
                        continue
                    queue.put_nowait(offer)
            finally:
                queue.put_nowait(_done)

        feed_task = asyncio.create_task(
            _feed(), name=f"live-bars-feed-{live.instance_id}"
        )
        last_hb = 0.0
        loop = asyncio.get_running_loop()
        try:
            while True:
                item = await queue.get()
                if item is _done:
                    return
                if isinstance(item, LateSourceDrop):
                    await self._record_late_source_drop(live, item)
                    continue
                if isinstance(item, BarSelection):
                    await self._process_live_bar(runtime, live, bus, item)
                now = loop.time()
                if now - last_hb > 10:
                    last_hb = now
                    await heartbeat(live.instance_id)
        finally:
            feed_task.cancel()
            for task in list(grace_tasks):
                task.cancel()
            await asyncio.gather(feed_task, *grace_tasks, return_exceptions=True)
            if self._live_bar_selectors.get(live.instance_id) is selector:
                self._live_bar_selectors.pop(live.instance_id, None)

    async def _consume_sim_bars(
        self,
        runtime: LiveRuntime,
        live: LiveInstance,
        bus: MessageBus,
        allowed: set[str],
    ) -> None:
        """SIM：只消费 TQ final（不选源、不感知 CTP 频道）。"""
        last_hb = 0.0
        loop = asyncio.get_running_loop()
        channels = self._live_bar_channels(live, is_live=False)
        async for channel, raw in bus.subscribe(*channels):
            if channel.startswith(f"{CTP_SOURCE_CHANNEL_PREFIX}."):
                continue
            bar = _parse_live_bar(raw, allowed)
            if bar is None:
                continue
            await self._process_live_bar(
                runtime,
                live,
                bus,
                BarSelection(bar=bar, source=BAR_SOURCE_TQ),
            )
            now = loop.time()
            if now - last_hb > 10:
                last_hb = now
                await heartbeat(live.instance_id)

    def _offer_live_bar(
        self,
        selector: LiveBarSelector,
        channel: str,
        raw: object,
        allowed: set[str],
    ) -> BarSelection | LateSourceDrop | PendingGrace | None:
        """源频道消息 → 选源结论（立即决策/迟到/待宽限）。"""
        if not isinstance(raw, dict):
            return None
        bar = _parse_live_bar(raw, allowed)
        if bar is None:
            return None
        timeframe = _TF_BY_MINUTES[bar.interval_minutes]
        if channel.startswith(f"{CTP_SOURCE_CHANNEL_PREFIX}."):
            raw_account = raw.get("account_id")
            account_id = (
                int(raw_account)
                if isinstance(raw_account, int) and not isinstance(raw_account, bool)
                else None
            )
            return selector.offer(
                bar=bar,
                timeframe=timeframe,
                source=BAR_SOURCE_CTP,
                account_id=account_id,
            )
        if channel.startswith(f"{TQ_SOURCE_CHANNEL_PREFIX}."):
            return selector.offer(
                bar=bar,
                timeframe=timeframe,
                source=BAR_SOURCE_TQ,
                account_id=None,
            )
        return None

    async def _record_late_source_drop(
        self, live: LiveInstance, drop: LateSourceDrop
    ) -> None:
        """迟到 CTP 源只观测：不重评、不改已落库 intent。"""
        payload = {
            "instance_id": live.instance_id,
            "account_id": live.account_id,
            "environment": live.environment,
            "event": "BAR_LATE_SOURCE_DROPPED",
            "symbol": drop.bar.symbol,
            "contract": drop.bar.contract,
            "bar_ts": drop.bar.ts.isoformat(),
            "timeframe": _TF_BY_MINUTES.get(drop.bar.interval_minutes),
            "late_source": drop.source,
            "selected_source": drop.selected_source,
        }
        with contextlib.suppress(Exception):
            await record_audit(AUDIT_BAR_LATE_SOURCE, "system", payload)
        with contextlib.suppress(Exception):
            await log_message(
                live.instance_id,
                f"bar 迟到源丢弃：{drop.bar.symbol} {drop.bar.ts:%H:%M} "
                f"{drop.source}（已用 {drop.selected_source} 决策）",
                "WARNING",
            )

    async def _process_live_bar(
        self,
        runtime: LiveRuntime,
        live: LiveInstance,
        bus: MessageBus,
        selection: BarSelection,
    ) -> None:
        """单根已选源 final bar：执行窗口 → 信号评估 → 落库 → 报单。"""
        bar = selection.bar
        source = selection.source
        timeframe = _TF_BY_MINUTES.get(bar.interval_minutes)
        if timeframe is None:
            return
        close_ts = bar.ts + timedelta(minutes=bar.interval_minutes)
        # 来源只用于标注 intent/观测，不改变执行价格（执行仍走 CTP 报价）。
        runtime.note_bar_source(bar, source)
        blocked_changed = False
        if live.environment == "LIVE" and runtime.set_bar_source_blocked(
            bar.symbol, None, ts=close_ts
        ):
            blocked_changed = True
        intents_before = [
            (intent.intent_key, intent.status) for intent in runtime.intents
        ]
        runtime.advance_to(close_ts)
        # 路 A（Q3③）：换月交易日首根 bar 到达时平移已注册指标窗口（空仓
        # 照做，与 roll_executor/门控无关）；必须在 register_bar 之前，触发
        # 根本身不平移（其交易日 >= 事件交易日）。
        await self._apply_live_roll_shift(runtime, live, bar)
        accepted = runtime.register_bar(bar)
        if not accepted:
            if blocked_changed:
                await self._flush_live(runtime, live)
            return
        handed: tuple[LiveIntent, ...] = ()
        if timeframe == live.execution_timeframe:
            # RC-G2：换月期间（ownership.rolling_plan_id 非空）拒绝该
            # 品种的 OPEN/CLOSE，避免与移仓腿重复开/平（INV-ROLL-10）。
            await self._refresh_roll_gate(runtime, live)
            # B8-C4：LIVE 执行窗口前先过行情/交易会话门禁；不可用时
            # runtime 取消 PENDING OPEN（CLOSE 保留），恢复后下一根重评。
            blocked_changed = (
                await self._apply_live_execution_gate(runtime, live, bar, bus=bus)
            ) or blocked_changed
            # 执行窗口必须先于同 close_ts 的信号评估（backtest 同排序）。
            handed = runtime.execution_window(bar)
        rule_ids = runtime.rules_for_timeframe(timeframe)
        for rule_id in rule_ids:
            # C3：CODE 在 bwrap worker 内执行；IR 同方法内同步求值。
            await runtime.evaluate_signal_bar(bar, rule_id)
        intents_after = [
            (intent.intent_key, intent.status) for intent in runtime.intents
        ]
        skipped: set[str] = set()
        if handed or rule_ids or intents_after != intents_before or blocked_changed:
            skipped = await self._flush_live(runtime, live)
        if handed:
            # CTP-C：TQ 回退 bar 只决定信号/时点，普通开仓的执行价格必须取
            # 本账号 CTP 报价；取不到即 fail-closed，取消本批执行（不发 TQ 价单）。
            limit_price = Decimal(bar.open)
            if live.environment == "LIVE" and source == BAR_SOURCE_TQ_FALLBACK:
                ctp_price = await live_execution_price(
                    environment=live.environment,
                    account_id=live.account_id,
                    symbol=bar.symbol,
                    contract=bar.contract,
                    bus=bus,
                )
                if ctp_price is None:
                    now = datetime.now()
                    kept_close = 0
                    for intent in handed:
                        if intent.action == "CLOSE":
                            # 平仓/保护性减仓不得因 TQ 回退价不可用被取消：
                            # 保留 intent（不发 TQ 价单），等待下一根执行
                            # bar / 恢复后的 CTP 报价；保护单不受影响。
                            kept_close += 1
                            continue
                        runtime.cancel_execution(
                            intent.intent_key, BLOCK_QUOTE_UNAVAILABLE, ts=now
                        )
                    await self._flush_live(runtime, live)
                    with contextlib.suppress(Exception):
                        await log_message(
                            live.instance_id,
                            f"{bar.symbol}: TQ 回退 bar 但本账号 CTP 报价不可用，"
                            f"取消本批 OPEN 执行（保留 CLOSE {kept_close} 笔，"
                            "不用 TQ 价格报单）",
                            "WARNING",
                        )
                    return
                limit_price = ctp_price
            await self._ensure_account_unchanged(
                live.instance_id, live.owner_id, live.account_id
            )
            await self._publish_live_intents(
                runtime, live, handed, limit_price, skipped=skipped
            )

    async def _watch_live_bar_sources(
        self, runtime: LiveRuntime, live: LiveInstance
    ) -> None:
        """预期 close 后「宽限 + 2s」仍无 final → 暂停该品种新 OPEN（CTP-C）。

        - 只在交易时段判定（休市/节假日不是数据缺口）；
        - 判据是「上一根 final 收盘 + 执行周期 + BAR_AVAILABILITY_TIMEOUT_
          SECONDS」：单根 final 缺失立即触发，不按 2 个执行周期顺延；
        - CLOSE/保护单不受影响；任一来源恢复并决策 final 后清除阻断，
          下一根 bar 重新评估（旧 intent 不复活）。
        """
        selector = self._live_bar_selectors.get(live.instance_id)
        if selector is None:
            return
        minutes = TIMEFRAME_MINUTES.get(live.execution_timeframe)
        if not minutes:
            return
        now = datetime.now()
        timeout = timedelta(seconds=BAR_AVAILABILITY_TIMEOUT_SECONDS)
        changed = False
        for symbol in live.symbols:
            if not in_trading_window([symbol], now):
                continue
            baseline = selector.last_final_close(
                symbol, live.execution_timeframe
            ) or selector.started_at
            expected_close = baseline + timedelta(minutes=minutes)
            stale = now > expected_close + timeout
            detail = (
                f"{symbol}/{live.execution_timeframe}: 预期 "
                f"{expected_close:%Y-%m-%d %H:%M} 收盘仍无可用 final bar"
                if stale
                else None
            )
            if runtime.set_bar_source_blocked(
                symbol,
                BLOCK_BAR_SOURCE_UNAVAILABLE if stale else None,
                detail=detail,
                ts=now,
            ):
                changed = True
        if changed:
            await self._flush_live(runtime, live)

    def _load_live_roll_book(self) -> RollBook | None:
        """加载换月事件文件（进程内缓存一次；Q4：唯一事实源，因子不持久化）。"""
        if self._live_roll_book_loaded:
            return self._live_roll_book
        self._live_roll_book_loaded = True
        validated_path = DATA_ROOT / "roll_events_validated.json"
        events_path = (
            validated_path if validated_path.exists() else DATA_ROOT / "roll_events.json"
        )
        try:
            self._live_roll_book = RollBook.load(events_path)
        except ValidationError as exc:
            # fail-closed（Q4）：不平移 + WARNING，绝不静默装作已复权。
            logger.warning("换月事件文件不可用，实盘指标序列不做复权平移: %s", exc)
            self._live_roll_book = None
        return self._live_roll_book

    def _prepare_live_roll_adjustment(
        self, live: LiveInstance, history: dict[tuple[str, str], list[Bar]]
    ) -> None:
        """seed 前对历史窗口做精确后复权，并为每品种建增量平移器（路 A Q3③）。

        - seed 段只应用「事件交易日 <= seed 最新交易日」的事件（per-bar 精确，
          与回测 ``adjust_bars`` 逐位一致，INV-ADJ-3）；更晚的事件延迟到
          ``_apply_live_roll_shift`` 触发时对整个窗口平移（seed 段 + live 段
          同时平移，序列保持连续）；
        - 事件文件缺失/品种无事件/日历不可用 → 不平移 + WARNING（Q4
          fail-closed），空仓与否无关。
        """
        self._live_roll_adjusters.pop(live.instance_id, None)
        book = self._load_live_roll_book()
        if book is None:
            return
        adjusters: dict[str, LiveRollAdjuster] = {}
        for symbol in live.symbols:
            events = book.events(symbol)
            if not events:
                logger.warning(
                    "实例 %s 品种 %s 无换月事件数据，指标序列不做复权（fail-closed）",
                    live.instance_id,
                    symbol,
                )
                continue
            try:
                adjuster = LiveRollAdjuster(symbol, events)
            except TradingCalendarError as exc:
                logger.warning(
                    "实例 %s 品种 %s 换月事件交易日判定失败，不做复权: %s",
                    live.instance_id,
                    symbol,
                    exc,
                )
                continue
            newest_td: date | None = None
            calendar_ok = True
            for key, bars in history.items():
                if key[0] != symbol or not bars:
                    continue
                try:
                    td = trading_day_of(bars[-1].ts)
                except TradingCalendarError as exc:
                    logger.warning(
                        "实例 %s 品种 %s 交易日历不可用，seed 不复权（fail-closed）: %s",
                        live.instance_id,
                        symbol,
                        exc,
                    )
                    calendar_ok = False
                    break
                if newest_td is None or td > newest_td:
                    newest_td = td
            if not calendar_ok:
                continue
            if newest_td is not None:
                try:
                    scoped_events = [
                        event
                        for event in events
                        if trading_day_of(event.ts) <= newest_td
                    ]
                except TradingCalendarError as exc:
                    logger.warning(
                        "实例 %s 品种 %s 换月事件交易日判定失败，不做复权: %s",
                        live.instance_id,
                        symbol,
                        exc,
                    )
                    continue
                scoped = RollBook({symbol: scoped_events}, source_present=True)
                for key in list(history):
                    if key[0] != symbol:
                        continue
                    history[key] = scoped.adjust_bars(history[key])
            adjuster.mark_seeded(newest_td)
            adjusters[symbol] = adjuster
        if adjusters:
            self._live_roll_adjusters[live.instance_id] = adjusters

    async def _apply_live_roll_shift(
        self, runtime: LiveRuntime, live: LiveInstance, bar: Bar
    ) -> None:
        """换月交易日的首根 bar 到达时，平移该品种已注册指标窗口（路 A Q3③）。

        与 ``_refresh_roll_gate`` 同级但**独立**：空仓照做，roll_executor
        完成与否不影响（设计 §1 Q3：不用 roll_executor/门控做触发源）。
        平移在 ``register_bar`` 之前执行，触发根本身不平移（其交易日 >=
        事件交易日，INV-ADJ-2）。日历不可用跳过并 WARNING（fail-closed：
        宁可不平移也不误移）。
        """
        adjuster = self._live_roll_adjusters.get(live.instance_id, {}).get(bar.symbol)
        if adjuster is None:
            return
        try:
            bar_td = trading_day_of(bar.ts)
        except TradingCalendarError as exc:
            logger.warning(
                "实例 %s 品种 %s 交易日历不可用，跳过本次复权平移判定: %s",
                live.instance_id,
                bar.symbol,
                exc,
            )
            return
        for event, kwargs in adjuster.on_bar_trading_day(bar_td):
            offset = kwargs.get("offset")
            factor = kwargs.get("factor")
            shifted = runtime.shift_symbol_history(
                bar.symbol, offset=offset, factor=factor
            )
            detail = (
                f"指标窗口后复权平移 {bar.symbol} "
                f"{event.old_contract}->{event.new_contract} "
                f"gap={event.gap} bars={shifted}（空仓照做，与 roll_executor 无关）"
            )
            logger.info("%s %s", live.instance_id, detail)
            with contextlib.suppress(Exception):
                await log_message(live.instance_id, detail, "INFO")
            with contextlib.suppress(Exception):
                await record_audit(
                    "strategy.roll_series_shifted",
                    "system",
                    {
                        "instance_id": live.instance_id,
                        "symbol": bar.symbol,
                        "event_ts": event.ts.isoformat(),
                        "old_contract": event.old_contract,
                        "new_contract": event.new_contract,
                        "gap": str(event.gap),
                        "shifted_bars": shifted,
                        "mode": adjuster.mode,
                    },
                )

    async def _refresh_roll_gate(
        self, runtime: LiveRuntime, live: LiveInstance
    ) -> None:
        """按 DB ownership 刷新换月门控；查询失败保持上一次值（fail-closed）。"""
        try:
            async with database.session() as session:
                symbols = await rolling_symbols(
                    session, live.instance_id, live.account_id
                )
        except Exception as exc:  # noqa: BLE001 - 门控查询失败不得放行新开仓
            self.logger.warning(
                "实例 %s 换月门控查询失败，保持上一次门控: %s",
                live.instance_id,
                exc,
            )
            return
        runtime.set_rolling_symbols(symbols)

    async def _apply_live_execution_gate(
        self,
        runtime: LiveRuntime,
        live: LiveInstance,
        bar: Bar,
        *,
        bus: MessageBus | None = None,
    ) -> bool:
        """LIVE 执行前行情/交易会话门禁；返回阻断状态是否变化。

        - 交易会话/对账（账号级）：``trade:reconcile:<account_id>`` 缺失/
          block 按 ``DATA_GAP`` 阻断**实例**新开仓；
        - 行情（按 ``(symbol, contract)`` 隔离）：只用本账号 CTP 快照且必须
          ``executable``；缺失/过期/未就绪/``session_down`` 只阻断该合约，
          **不得取消或阻断其它品种**；
        - 阻断时 runtime 取消对应 PENDING OPEN，CLOSE/保护意图继续交给
          trade_gateway（只减仓）；恢复后下一根 bar 重新评估（不复活旧 intent）。
        SIM 不读取这两类门禁（受控验证路径由 runtime 的 replay/SIM 语义保证）。
        """
        if live.environment != "LIVE":
            return False
        event_ts = bar.ts + timedelta(minutes=bar.interval_minutes)
        changed = False

        # P0：账号级会话必须优先判断；会话不可用时实例级阻断（DATA_GAP），
        # 不再继续逐品种评估，防止半会话状态放行。
        session_reason: str | None = None
        try:
            session_reason = await live_trade_session_blocked(
                environment=live.environment,
                account_id=live.account_id,
            )
        except Exception as exc:  # noqa: BLE001 - 门禁异常必须 fail-closed
            session_reason = f"RECONCILE_STATUS_UNAVAILABLE:{exc}"
        if session_reason is not None:
            detail = f"交易会话不可用: {session_reason}"
            if runtime.set_live_blocked(
                BLOCK_TRADE_SESSION_UNAVAILABLE, detail=detail, ts=event_ts
            ):
                await self._record_live_gate_change(
                    live,
                    bar,
                    scope="trade_session",
                    reason=BLOCK_TRADE_SESSION_UNAVAILABLE,
                    detail=detail,
                )
                changed = True
            return changed
        if runtime.set_live_blocked(None, ts=event_ts):
            await self._record_live_gate_change(
                live, bar, scope="trade_session", reason=None, detail=None
            )
            changed = True

        # P0：行情按 (symbol, contract) 隔离；capability_client 用于让
        # ``session_down`` 优先于快照 TTL（断线旧快照不得 executable）。
        contract = str(bar.contract or "")
        quote_reason: str | None = None
        try:
            quote_reason = await live_quote_unavailable_reason(
                environment=live.environment,
                account_id=live.account_id,
                symbol=bar.symbol,
                contract=bar.contract,
                bus=bus,
            )
        except Exception as exc:  # noqa: BLE001 - 行情不可判定按该合约不可用
            quote_reason = f"quote_gate_error:{exc}"
        quote_detail = (
            None
            if quote_reason is None
            else f"{bar.symbol}/{bar.contract}: {quote_reason}"
        )
        if runtime.set_quote_blocked(
            bar.symbol,
            contract,
            BLOCK_QUOTE_UNAVAILABLE if quote_reason is not None else None,
            detail=quote_detail,
            ts=event_ts,
        ):
            await self._record_live_gate_change(
                live,
                bar,
                scope="quote",
                reason=BLOCK_QUOTE_UNAVAILABLE if quote_reason is not None else None,
                detail=quote_detail,
            )
            changed = True
        return changed

    async def _record_live_gate_change(
        self,
        live: LiveInstance,
        bar: Bar,
        *,
        scope: str,
        reason: str | None,
        detail: str | None,
    ) -> None:
        """门禁状态变化审计/日志（每次真实变化一次，避免每根 bar 写放大）。"""
        payload = {
            "instance_id": live.instance_id,
            "account_id": live.account_id,
            "environment": live.environment,
            "symbol": bar.symbol,
            "contract": bar.contract,
            "scope": scope,
            "reason_code": reason,
            "detail": detail,
        }
        with contextlib.suppress(Exception):
            await record_audit(
                "strategy.live_feed_blocked"
                if reason is not None
                else "strategy.live_feed_recovered",
                "system",
                payload,
            )
        with contextlib.suppress(Exception):
            label = "交易会话" if scope == "trade_session" else "该合约行情"
            await log_message(
                live.instance_id,
                (
                    f"{label}不可用，停止新开仓（{detail}）"
                    if reason is not None
                    else f"{label}恢复，重新评估信号"
                ),
                "WARNING" if reason is not None else "INFO",
            )

    async def _publish_live_intents(
        self,
        runtime: LiveRuntime,
        live: LiveInstance,
        handed: tuple[LiveIntent, ...],
        limit_price: Decimal,
        *,
        skipped: set[str] | None = None,
    ) -> None:
        """把执行窗口交出的 intent 转成报单：SHFE 平仓先拆今昨，再写 outbox。

        - 非 SHFE 平仓/开仓：一条 payload；
        - SHFE/INE 平仓：读柜台持仓快照，按今昨拆 ``CLOSE_YESTERDAY`` +
          ``CLOSE_TODAY``；快照不可用/可平量不足时 **取消 intent 且不下单**
          （不发固定 ``CLOSE``，避免柜台按持仓不足拒单/误平昨仓）；
        - ``skipped`` 是上一次 flush 因活动唯一索引冲突未落库的 intent：
          **取消执行并写审计，绝不 attach/发单**（DB 无行时发单会导致
          成交无法回写）；风险事件由 ``persist_intents`` 同事务记录；
        - O4-D 硬切：同一事务内预占 ownership、写 intent 与
          ``order_outbox(source=STRATEGY)``，提交后**不** publish，由
          dispatcher 投递；skipped/占位冲突的 intent 不写 outbox。
        """
        now = datetime.now()
        payloads: list[tuple[dict[str, object], str]] = []
        snapshot_loaded = False
        positions: list[DerivedPosition] = []
        snapshot_state = ""
        for intent in handed:
            if intent.action != "CLOSE" or not is_shfe_like_contract(
                intent.symbol, intent.contract
            ):
                payloads.append(
                    (
                        build_order_payload(
                            intent,
                            account_id=live.account_id,
                            limit_price=limit_price,
                        ),
                        intent.intent_key,
                    )
                )
                continue
            if not snapshot_loaded:
                snapshot = await read_broker_positions(live.account_id)
                positions = list(snapshot.positions)
                snapshot_state = snapshot.state
                snapshot_loaded = True
            if snapshot_state != SNAPSHOT_OK:
                runtime.cancel_execution(
                    intent.intent_key,
                    f"CLOSE_POSITION_SNAPSHOT_{snapshot_state.upper()}",
                    ts=now,
                )
                continue
            plans = split_close_plans_for_intent(intent, positions, is_shfe=True)
            if not plans:
                runtime.cancel_execution(
                    intent.intent_key,
                    "CLOSE_POSITION_INSUFFICIENT",
                    ts=now,
                )
                continue
            for plan in plans:
                payloads.append(
                    (
                        build_order_payload(
                            intent,
                            account_id=live.account_id,
                            limit_price=limit_price,
                            offset=plan.offset,
                            quantity=plan.quantity,
                        ),
                        intent.intent_key,
                    )
                )
        # 先落库确认哪些 intent 被活动唯一索引跳过（DB 已有同键活动行）。
        # 这些 intent 在 DB 里不存在，attach/发单会造成成交无法回写，必须剔除。
        blocked = set(skipped or ())
        if blocked:
            actions = {intent.intent_key: intent.action for intent in runtime.intents}
            actions.update(
                {intent.intent_key: intent.action for intent in handed}
            )
            for intent_key in sorted(blocked):
                reason = (
                    ACTIVE_CLOSE_CONFLICT
                    if actions.get(intent_key) == "CLOSE"
                    else ACTIVE_INTENT_CONFLICT
                )
                runtime.cancel_execution(intent_key, reason, ts=now)
                await self._record_live_intent_skipped(live, intent_key, reason)
            payloads = [
                (payload, intent_key)
                for payload, intent_key in payloads
                if intent_key not in blocked
            ]
        # C5 P0：剩余 OPEN 必须先按 DB 活动 ownership（account+symbol）原子
        # 占位，冲突的 intent 直接取消、不报单——否则两个实例的成交会争用
        # uq_strategy_ownership_active，后到者柜台有仓但 ownership 缺失。
        #
        # O4-D 硬切：ownership 预占、intent 落库、outbox 入队与
        # 状态/ownership/progress 落库必须在**同一事务**完成，提交后不 publish。
        await self._flush_live(
            runtime,
            live,
            outbox=LiveOutboxPlan(
                legs=_build_live_outbox_legs(payloads),
                reservations=self._ownership_reservations(payloads, handed, live),
            ),
        )

    def _ownership_reservations(
        self,
        payloads: Sequence[tuple[dict[str, object], str]],
        handed: tuple[LiveIntent, ...],
        live: LiveInstance,
    ) -> tuple[OwnershipReservation, ...]:
        """本次实际发单 OPEN 的 ownership 预占请求（O4-D 后唯一路径）。"""
        by_key = {intent_key for _payload, intent_key in payloads}
        return tuple(
            OwnershipReservation(
                intent_key=intent.intent_key,
                instance_id=live.instance_id,
                account_id=live.account_id,
                symbol=str(intent.symbol),
                contract=str(intent.contract),
                direction=str(intent.direction).upper(),
                rule_id=str(intent.rule_id),
                quantity=Decimal(intent.quantity),
            )
            for intent in handed
            if intent.action == "OPEN" and intent.intent_key in by_key
        )

    async def _record_live_intent_skipped(
        self, live: LiveInstance, intent_key: str, reason: str
    ) -> None:
        """活动索引冲突未发单的运行期审计（风险事件已在 persist_intents 写）。"""
        detail = {
            "instance_id": live.instance_id,
            "account_id": live.account_id,
            "intent_key": intent_key,
            "cancel_reason": reason,
            "published": False,
        }
        with contextlib.suppress(Exception):
            await record_audit(
                "strategy.live_intent_conflict_skipped", "system", detail
            )

    async def _consume_live_order_status(
        self,
        runtime: LiveRuntime,
        live: LiveInstance,
        bus: MessageBus,
    ) -> None:
        """订阅订单状态与成交：按 order_id/signal_id 回写 intent 与 ownership。

        - ``trade.order.status``：ERROR→只标记对应订单腿 REJECTED（多腿由
          runtime 按 ``_OrderLegs`` 收敛）；无 order_id 的 ERROR 不累计、
          不终结，EXECUTING→UNKNOWN 等 ``trade.fill``/对账/超时；
          PARTIAL/FILLED→按累计量回填；CANCELLED→回填已成交部分后终结；
          撤单回执没有 ``instance_id``，按本地已登记的 ``order_id`` 精确
          匹配（不猜）。
        - ``trade.fill``：订单累计成交量（``filled_quantity``）按 order_id
          回填；FILLED/CANCELLED/REJECTED 终态推进 intent，迟到成交不丢。
        """
        async for channel, payload in bus.subscribe(
            "trade.order.status", "trade.fill"
        ):
            instance_id = str(payload.get("instance_id") or "")
            # 手动单等未登记 order_id 的平仓成交不带本实例 id；只放行平仓用于
            # 释放归属，其它实例成交与外部开仓不接管。
            if (
                instance_id
                and instance_id != live.instance_id
                and not (
                    channel == "trade.fill"
                    and instance_id == "manual"
                    and _is_close_fill(payload)
                )
            ):
                continue
            now = datetime.now()
            if channel == "trade.fill":
                changed = await self._apply_trade_fill(
                    runtime, live, dict(payload), now
                )
            else:
                changed = self._apply_order_status(runtime, live, dict(payload), now)
            # 终态后的迟到成交：runtime 已按 order_id 去重回填 ownership，
            # 这里落审计/风险（drain 后清空，重复回执不会重复写）。
            await self._record_late_fills(runtime, live)
            if changed:
                await self._flush_live(runtime, live)

    async def _record_late_fills(
        self, runtime: LiveRuntime, live: LiveInstance
    ) -> None:
        """把迟到成交回填写入 audit + risk（开放格式，调用方去重由 runtime 保证）。"""
        drain = getattr(runtime, "drain_late_fills", None)
        if drain is None:
            return
        for item in drain():
            detail = {
                "intent_key": item.intent_key,
                "order_id": item.order_id,
                "action": item.action,
                "symbol": item.symbol,
                "delta": str(item.delta),
                "cumulative": str(item.cumulative),
                "ts": item.ts.isoformat(),
                "instance_id": live.instance_id,
                "account_id": live.account_id,
            }
            with contextlib.suppress(Exception):
                await record_audit("strategy.late_fill_applied", "system", detail)
            with contextlib.suppress(Exception):
                await record_risk_event(
                    "LATE_FILL_AFTER_INTENT_TERMINAL",
                    "P1",
                    live.instance_id,
                    detail,
                )

    def _apply_order_status(
        self,
        runtime: LiveRuntime,
        live: LiveInstance,
        payload: dict[str, object],
        now: datetime,
    ) -> bool:
        """``trade.order.status`` 回执 → intent 状态/成交。返回是否有变化。"""
        ack = parse_order_status(payload)
        if ack is None:
            return False
        intent_key = (
            runtime.order_intent_key(ack.order_id) if ack.order_id else None
        ) or self._intent_key_for_signal(runtime, ack.signal_id)
        if intent_key is None:
            # 撤单回执不带 instance_id/signal_id：属于其它实例时静默跳过。
            if payload.get("instance_id") or ack.signal_id:
                self.logger.warning(
                    "忽略无法匹配 intent 的订单状态 instance=%s order_id=%s signal_id=%s status=%s",
                    live.instance_id,
                    ack.order_id,
                    ack.signal_id,
                    ack.status,
                )
            return False
        if ack.is_reject:
            # C2-P0：ERROR 只标记该腿终态，由 runtime 按 _OrderLegs 收敛；
            # 不能直接 apply_execution_reject 终结整个 intent——SHFE 平仓
            # 可能一腿报错、另一腿在途/成交。无 order_id 时无法确认是哪条
            # 腿（重启前订单/撤单回报），不累计成交，EXECUTING→UNKNOWN
            # 等 trade.fill/对账/超时，避免重复平仓。
            reason = ack.error_code or ack.message or "ORDER_REJECTED"
            runtime.apply_order_terminal(
                intent_key,
                status=STATUS_REJECTED,
                cumulative=ack.filled if ack.order_id else Decimal("0"),
                ts=now,
                order_id=ack.order_id,
                reason=reason,
            )
            return True
        if ack.status in {STATUS_FILLED, STATUS_PARTIAL}:
            if ack.filled <= 0 and ack.status == STATUS_FILLED:
                # 缺少累计成交量的 FILLED 不虚构成交；留待 trade.fill/超时处理。
                self.logger.warning(
                    "FILLED 回执缺少 filled，保持原状态 instance=%s order_id=%s signal_id=%s",
                    live.instance_id,
                    ack.order_id,
                    ack.signal_id,
                )
                return False
            # 单腿 FILLED 不等于整个 intent 完成（SHFE 平仓可能拆两腿）；
            # 是否终结由 runtime 按聚合累计量判断。
            if ack.order_id:
                runtime.apply_order_fill(
                    intent_key,
                    order_id=ack.order_id,
                    cumulative=ack.filled,
                    ts=now,
                    complete=False,
                )
            else:
                # C2：无 order_id 的状态回执不得按 intent 累计成交；只把
                # EXECUTING 标 UNKNOWN，等待 trade.fill 或对账确认。
                runtime.apply_order_terminal(
                    intent_key,
                    status=ack.status,
                    cumulative=Decimal("0"),
                    ts=now,
                    order_id=None,
                )
            return True
        if ack.status == STATUS_CANCELLED:
            runtime.apply_order_terminal(
                intent_key,
                status=STATUS_CANCELLED,
                cumulative=ack.filled,
                ts=now,
                order_id=ack.order_id,
            )
            return True
        return False

    async def _apply_trade_fill(
        self,
        runtime: LiveRuntime,
        live: LiveInstance,
        payload: dict[str, object],
        now: datetime,
    ) -> bool:
        """``trade.fill`` → 按订单累计成交量回填；未知 order_id 不猜。

        例外：手动/外部平仓成交没有本实例登记的 order_id，按 symbol 扣减归属
        （平到 0 释放）；未知开仓不接管，避免把别人的持仓算到自己头上。
        """
        order_id = str(payload.get("order_id") or "").strip()
        if not order_id:
            return False
        intent_key = runtime.order_intent_key(order_id)
        if intent_key is None:
            if await self._apply_external_close_fill(
                runtime, live, payload, order_id, now
            ):
                return True
            self.logger.warning(
                "忽略未登记订单的成交 instance=%s order_id=%s（重启前订单由对账处理）",
                live.instance_id,
                order_id,
            )
            return False
        status = str(payload.get("status") or "").upper()
        cumulative = _decimal(payload.get("filled_quantity")) or Decimal("0")
        if status in {STATUS_FILLED, STATUS_CANCELLED, STATUS_REJECTED}:
            runtime.apply_order_terminal(
                intent_key,
                status=status,
                cumulative=cumulative,
                ts=now,
                order_id=order_id,
            )
            return True
        runtime.apply_order_fill(
            intent_key,
            order_id=order_id,
            cumulative=cumulative,
            ts=now,
            complete=False,
        )
        return True

    async def _apply_external_close_fill(
        self,
        runtime: LiveRuntime,
        live: LiveInstance,
        payload: Mapping[str, object],
        order_id: str,
        now: datetime,
    ) -> bool:
        """未知 order_id 的平仓成交 → runtime 按 symbol 扣减归属。

        payload 必须带 ``offset=CLOSE*``；品种优先取 ``symbol``，缺失时从
        ``contract`` 去数字派生（rb2701→rb），**不得直接用合约当品种**。
        ``account_id`` 缺失或与实例绑定不一致时 fail-closed：不释放归属，
        写 ``audit_log`` + ``RiskEvent``（多账号共用全局 trade.fill，不能把
        别人的手动平仓算到本实例头上）。数量/累计量/成交号原样交给 runtime，
        由它按 ``order_id`` 累计量去重，重复/累计回执只应用增量。
        """
        if not _is_close_fill(payload):
            return False
        account_id = _int_or_none(payload.get("account_id"))
        if live.account_id is None or account_id is None:
            await self._reject_external_close_fill(
                live,
                payload,
                order_id,
                reason="ACCOUNT_MISSING",
                account_id=account_id,
            )
            return False
        if account_id != int(live.account_id):
            await self._reject_external_close_fill(
                live,
                payload,
                order_id,
                reason="ACCOUNT_MISMATCH",
                account_id=account_id,
            )
            return False
        symbol = str(payload.get("symbol") or "").strip()
        if not symbol:
            symbol = _symbol_from_contract(payload.get("contract"))
        quantity = _decimal(payload.get("quantity"))
        if not symbol or quantity is None or quantity <= Decimal("0"):
            return False
        changed = runtime.apply_external_close_fill(
            symbol,
            quantity,
            ts=now,
            order_id=order_id,
            filled_quantity=_decimal(payload.get("filled_quantity")),
            trade_id=str(payload.get("trade_id") or "") or None,
            account_id=account_id,
        )
        if changed:
            self.logger.info(
                "外部平仓成交已扣减归属 instance=%s order_id=%s symbol=%s quantity=%s",
                live.instance_id,
                order_id,
                symbol,
                quantity,
            )
        return changed

    async def _reject_external_close_fill(
        self,
        live: LiveInstance,
        payload: Mapping[str, object],
        order_id: str,
        *,
        reason: str,
        account_id: int | None,
    ) -> None:
        """外部平仓因账号不可信被拒绝：写审计 + 风险事件（fail-closed）。"""
        detail = {
            "instance_id": live.instance_id,
            "expected_account_id": live.account_id,
            "actual_account_id": account_id,
            "order_id": order_id,
            "trade_id": payload.get("trade_id"),
            "contract": payload.get("contract"),
            "symbol": payload.get("symbol"),
            "offset": payload.get("offset"),
            "quantity": payload.get("quantity"),
            "filled_quantity": payload.get("filled_quantity"),
            "reason": reason,
        }
        # 审计/风险写失败不能反向放行；释放已在上层 fail-closed 拒绝。
        with contextlib.suppress(Exception):
            await record_audit("strategy.external_close_rejected", "system", detail)
        with contextlib.suppress(Exception):
            await record_risk_event(
                f"EXTERNAL_CLOSE_{reason}",
                "P1",
                live.instance_id,
                detail,
            )

    @staticmethod
    def _intent_key_for_signal(runtime: LiveRuntime, signal_id: str) -> str:
        """trade.order.status 的 signal_id 是 intent_id；回写动作使用 intent_key。"""
        for intent in runtime.intents:
            if intent.intent_id == signal_id:
                return intent.intent_key
        return signal_id

    async def _monitor_live(
        self, runtime: LiveRuntime, live: LiveInstance
    ) -> None:
        """DRAINING 门控、订单 ack 超时、恢复重试与 Redis 心跳（无 bar 也续 TTL）。"""
        loop = asyncio.get_running_loop()
        last_recovery_check = loop.time() - LIVE_RECOVERY_RETRY_SECONDS
        last_state_refresh = -LIVE_STATE_HEARTBEAT_SECONDS
        last_draining: bool | None = None
        while not self.stopped:
            status = await get_instance_status(live.instance_id)
            if status not in LIVE_ACTIVE_STATUSES:
                return
            self._live_status[live.instance_id] = status
            draining = status == DRAINING_STATUS or self._live_retained_only.get(
                live.instance_id, False
            )
            drainage_changed = draining != last_draining
            last_draining = draining
            runtime.set_draining(draining)
            expired = runtime.expire_order_acks(
                datetime.now(), LIVE_ORDER_ACK_TIMEOUT_SECONDS
            )
            if expired or drainage_changed:
                # DRAINING 进入时 set_draining 会取消 PENDING OPEN，必须立即
                # 落库终态/事件，不能等下一根 bar。
                await self._flush_live(runtime, live)
            now = loop.time()
            if runtime.recovering and now - last_recovery_check >= LIVE_RECOVERY_RETRY_SECONDS:
                last_recovery_check = now
                await self._retry_live_recovery(runtime, live)
            if now - last_state_refresh >= LIVE_STATE_HEARTBEAT_SECONDS:
                last_state_refresh = now
                # INV-O2-8：outbox 终态回灌 intent；收敛后立即 flush（终态/
                # 事件落库 + 占位释放），不等下一根 bar。
                if await self._converge_live_outbox_terminal(runtime, live):
                    await self._flush_live(runtime, live)
                snapshot = runtime.export_snapshot()
                await self._write_live_runtime_state(runtime, live, snapshot)
                with contextlib.suppress(Exception):
                    await heartbeat(live.instance_id)
            # CTP-C：LIVE 无任何 final 超过 N 个执行周期 → 暂停该品种新 OPEN。
            await self._watch_live_bar_sources(runtime, live)
            await asyncio.sleep(5)

    async def _converge_live_outbox_terminal(
        self, runtime: LiveRuntime, live: LiveInstance
    ) -> list[dict[str, object]]:
        """outbox 进入 ``EXPIRED/REJECTED/DEAD`` 时收敛 intent（INV-O2-8）。

        - 仅当 intent 无 ``order_ids`` 且 orders 表无对应行时收敛为
          ``CANCELLED/OUTBOX_NOT_DELIVERED``（同事务写 audit + P1 risk）；
          已有订单的 intent 绝不改成 CANCELLED（交给订单投影/恢复收敛）；
        - DB 异常只告警，下一轮重试；不得据此取消/复活 intent（fail-closed）；
        - 收敛后由调用方 flush：``persist_ownership`` 按“无活动 OPEN intent”
          释放占位（§22.6）。
        """
        try:
            async with database.session() as session:
                converged = await converge_intents_for_terminal_outbox_in_session(
                    session, instance_id=live.instance_id, account_id=live.account_id
                )
        except Exception as exc:  # noqa: BLE001 - 下一轮重试，不得拖垮监控
            logger.warning(
                "实例 %s outbox 终态回灌 intent 失败（下轮重试）：%s",
                live.instance_id,
                exc,
            )
            return []
        if not converged:
            return []
        now = datetime.now()
        for item in converged:
            intent_key = self._intent_key_for_signal(runtime, str(item["intent_id"]))
            runtime.cancel_execution(intent_key, CANCEL_OUTBOX_NOT_DELIVERED, ts=now)
        logger.warning(
            "实例 %s 策略单未送达，已收敛 %d 条 intent（OUTBOX_NOT_DELIVERED）",
            live.instance_id,
            len(converged),
        )
        with contextlib.suppress(Exception):
            await log_message(
                live.instance_id,
                f"策略单未送达/被拒绝：已取消 {len(converged)} 条 intent",
                "WARNING",
            )
        return converged

    async def _retry_live_recovery(
        self, runtime: LiveRuntime, live: LiveInstance
    ) -> None:
        """恢复保护期周期复核：订单收敛 + ownership/柜台一致才解除。

        SIM/LIVE 同一口径（C5 P0）：快照不可用或数量不一致时保持恢复保护期
        （只减仓），本函数每 30s 复核，绝不放行新开仓。
        失败不解除、也不新开仓；成功只写一次审计（``RECOVERY_COMPLETED``
        事件由 runtime 产生）。
        """
        try:
            async with database.session() as session:
                report = await recover_instance_intents(
                    session,
                    instance_id=live.instance_id,
                    account_id=live.account_id,
                )
            diffs = await self._recovery_ownership_diffs(live)
        except Exception as exc:  # noqa: BLE001 - 恢复复核失败保持只减仓
            logger.warning(
                "实例 %s 恢复复核失败，继续只减仓：%s", live.instance_id, exc
            )
            return
        if not report.can_trade or diffs:
            return
        runtime.complete_recovery()
        await self._flush_live(runtime, live)
        with contextlib.suppress(Exception):
            await record_audit(
                "strategy.recovery_completed",
                "system",
                recovery_audit_payload(
                    live.instance_id, report, ownership_diffs=diffs
                ),
            )
        with contextlib.suppress(Exception):
            await log_message(
                live.instance_id, "重启恢复完成：订单与柜台对账一致，恢复开仓", "INFO"
            )

    async def _flush_live(
        self,
        runtime: LiveRuntime,
        live: LiveInstance,
        *,
        outbox: LiveOutboxPlan | None = None,
    ) -> set[str]:
        """先把事件/intent/状态/归属落库；报单由 order_outbox 承载。

        每实例一把锁串行化 drain+snapshot+写库：并发协程若在锁外采集快照，
        旧快照可能后写覆盖新状态或把已释放 ownership 复活。

        ``outbox`` 非空（策略报单）时，ownership 预占、intent 落库、outbox
        入队与状态/ownership/progress 落库在**同一 DB 事务**完成；提交后
        由 dispatcher 投递，调用方不得再 publish。任何失败由
        ``database.session`` 整体回滚，不留下“ownership 已占、outbox 未写”
        或“intent EXECUTING、outbox 缺失”。``outbox`` 为 None 时只做运行态
        落库（信号 bar/恢复完成），不产生报单。

        返回因活动唯一索引冲突而 **未落库** 的 ``intent_key`` 集合：调用方
        必须在发单前剔除这些 intent（DB 无行就发单会导致成交无法回写）。
        其余 ``IntegrityError``（非活动索引）由 ``persist_intents`` 抛出，
        不在这里吞掉。
        """
        lock = self._live_flush_locks.setdefault(
            live.instance_id, asyncio.Lock()
        )
        skipped: set[str] = set()
        async with lock:
            if outbox is None:
                events = runtime.drain_events()
                intents = runtime.drain_intents()
                snapshot = runtime.export_snapshot()
                async with database.session() as session:
                    skipped = await self._persist_live_rows(
                        session,
                        live,
                        events=events,
                        intents=intents,
                        snapshot=snapshot,
                    )
            else:
                skipped, snapshot = await self._flush_live_outbox(
                    runtime, live, outbox
                )
            # B8-C3：DB 落库后再刷新 Redis 当前态；缓存失败不影响交易。
            await self._write_live_runtime_state(runtime, live, snapshot)
            with contextlib.suppress(Exception):
                await heartbeat(live.instance_id)
        return skipped

    async def _persist_live_rows(
        self,
        session: AsyncSession,
        live: LiveInstance,
        *,
        events: Sequence[IrEvent],
        intents: Sequence[LiveIntent],
        snapshot: LiveRuntimeSnapshot,
    ) -> set[str]:
        """落库事件/intent/状态/ownership/progress；返回活动冲突跳过键。"""
        skipped: set[str] = set()
        if events:
            await persist_events(
                session,
                instance_id=live.instance_id,
                events=events,
                account_id=live.account_id,
            )
        if intents:
            result = await persist_intents(session, intents)
            skipped = set(result["skipped_keys"])
        # INV-O2-6：运行期已取消的 intent（DRAINING/账号切换/跳过等）
        # 不得让其未投递策略 outbox 继续被 dispatcher 投递。
        await cancel_outbox_for_terminal_intents(
            session, instance_id=live.instance_id
        )
        if snapshot.states:
            await persist_symbol_states(
                session,
                instance_id=live.instance_id,
                states=snapshot.states,
                version=snapshot.last_event_seq,
            )
        await persist_ownership(
            session,
            instance_id=live.instance_id,
            account_id=live.account_id,
            active=snapshot.ownership,
            version=snapshot.last_event_seq,
        )
        await persist_runtime_progress(
            session,
            instance_id=live.instance_id,
            last_event_seq=snapshot.last_event_seq,
            watermark=snapshot.watermark,
        )
        return skipped

    async def _flush_live_outbox(
        self,
        runtime: LiveRuntime,
        live: LiveInstance,
        plan: LiveOutboxPlan,
    ) -> tuple[set[str], LiveRuntimeSnapshot]:
        """O2-A：同一事务完成 ownership 预占 + intent + outbox + 状态落库。

        - ownership 冲突 / 活动唯一索引冲突的 intent 只取消（同事务落终态），
          **不写 outbox、不发布**；
        - 每条实际 payload 写一行 outbox（``source=STRATEGY``），使用
          ``enqueue`` 返回行（幂等冲突不覆盖终态）；
        - 事务提交后不调用 ``bus.publish_order_command``，由 dispatcher 投递。
        """
        # O2-B 一般项：TTL 必须 > 0；否则 expires_at 立即过期，dispatcher
        # 永远不投递，且 intent 会一直停在 EXECUTING。事务前 fail-closed。
        ttl_seconds = int(settings.outbox_strategy_ttl_seconds)
        if ttl_seconds <= 0:
            raise ValueError(
                "OUTBOX_STRATEGY_TTL_SECONDS 必须大于 0（当前 "
                f"{ttl_seconds}）；策略单拒绝入队"
            )
        now = datetime.now()
        clock = datetime.now(UTC)
        skipped: set[str] = set()
        blocked: set[str] = set()
        async with database.session() as session:
            blocked, _ = await self._reserve_ownership_in_session(
                session, plan.reservations, runtime, live, now
            )
            legs = [leg for leg in plan.legs if leg.intent_key not in blocked]
            for leg in legs:
                order_id = order_id_for_payload(leg.payload)
                if order_id:
                    runtime.attach_order(leg.intent_key, order_id, ts=now)
            events = runtime.drain_events()
            intents = runtime.drain_intents()
            snapshot = runtime.export_snapshot()
            if events:
                await persist_events(
                    session,
                    instance_id=live.instance_id,
                    events=events,
                    account_id=live.account_id,
                )
            if intents:
                result = await persist_intents(session, intents)
                skipped = set(result["skipped_keys"])
            if skipped:
                # 并发竞态下另一活动 intent 已占唯一索引：取消并同事务落终态，
                # 这些 intent 不得写 outbox（INV-O2-2）。
                actions = {
                    intent.intent_key: intent.action for intent in runtime.intents
                }
                for intent_key in sorted(skipped):
                    reason = (
                        ACTIVE_CLOSE_CONFLICT
                        if actions.get(intent_key) == "CLOSE"
                        else ACTIVE_INTENT_CONFLICT
                    )
                    runtime.cancel_execution(intent_key, reason, ts=now)
                extra_events = runtime.drain_events()
                if extra_events:
                    await persist_events(
                        session,
                        instance_id=live.instance_id,
                        events=extra_events,
                        account_id=live.account_id,
                    )
                changed = runtime.drain_intents()
                if changed:
                    await persist_intents(session, changed)
                legs = [leg for leg in legs if leg.intent_key not in skipped]
                snapshot = runtime.export_snapshot()
            await self._enqueue_live_outbox(
                session,
                live,
                legs,
                expires_at=clock + timedelta(seconds=ttl_seconds),
                now=clock,
            )
            # INV-O2-6：同事务收敛本实例“intent 已终态”的未投递 outbox。
            await cancel_outbox_for_terminal_intents(
                session, instance_id=live.instance_id
            )
            if snapshot.states:
                await persist_symbol_states(
                    session,
                    instance_id=live.instance_id,
                    states=snapshot.states,
                    version=snapshot.last_event_seq,
                )
            await persist_ownership(
                session,
                instance_id=live.instance_id,
                account_id=live.account_id,
                active=snapshot.ownership,
                version=snapshot.last_event_seq,
            )
            await persist_runtime_progress(
                session,
                instance_id=live.instance_id,
                last_event_seq=snapshot.last_event_seq,
                watermark=snapshot.watermark,
            )
        # 冲突/跳过命令的运行期证据在事务提交后补写；ownership 预检异常的
        # 证据已在业务事务内提交（不能只依赖 suppress 的独立审计）。
        for intent_key in sorted(blocked):
            with contextlib.suppress(Exception):
                await record_audit(
                    "strategy.ownership_conflict_skipped",
                    "system",
                    {
                        "instance_id": live.instance_id,
                        "account_id": live.account_id,
                        "intent_key": intent_key,
                        "cancel_reason": OWNERSHIP_CONFLICT_REASON,
                        "published": False,
                    },
                )
        if skipped:
            actions = {
                intent.intent_key: intent.action for intent in runtime.intents
            }
            for intent_key in sorted(skipped):
                reason = (
                    ACTIVE_CLOSE_CONFLICT
                    if actions.get(intent_key) == "CLOSE"
                    else ACTIVE_INTENT_CONFLICT
                )
                await self._record_live_intent_skipped(live, intent_key, reason)
        return skipped, snapshot

    async def _reserve_ownership_in_session(
        self,
        session: AsyncSession,
        reservations: Sequence[OwnershipReservation],
        runtime: LiveRuntime,
        live: LiveInstance,
        now: datetime,
    ) -> tuple[set[str], str | None]:
        """同事务 ownership 预占；返回 (冲突 intent_key, 预检异常原因)。

        预检自身 DB 异常在 savepoint 内回滚后 fail-closed：本批 OPEN 全部
        取消（同事务落终态），并在**同一事务**写 audit + P1 risk 证据
        （S3，reason=``PRECHECK_FAILED``）。证据写失败只告警：后续 intent
        落库失败会让整个事务回滚，仍然不会发单（fail-closed）。
        """
        if not reservations:
            return set(), None
        precheck_error: str | None = None
        try:
            async with session.begin_nested():
                blocked = await reserve_open_ownership(session, reservations)
        except Exception as exc:  # noqa: BLE001 - 预检失败必须 fail-closed
            logger.error(
                "实例 %s ownership 发单前预检失败，本批 OPEN 不发单：%s",
                live.instance_id,
                exc,
            )
            blocked = {item.intent_key for item in reservations}
            precheck_error = str(exc)
            detail = {
                "instance_id": live.instance_id,
                "account_id": live.account_id,
                "intent_keys": sorted(blocked),
                "error": precheck_error[:500],
                "reason": OWNERSHIP_PRECHECK_FAILED_REASON,
                "published": False,
            }
            try:
                async with session.begin_nested():
                    session.add(
                        AuditLog(
                            action=AUDIT_OWNERSHIP_PRECHECK_FAILED,
                            actor="system",
                            detail=detail,
                        )
                    )
                    session.add(
                        RiskEvent(
                            rule=RISK_OWNERSHIP_PRECHECK_FAILED,
                            severity="P1",
                            instance_id=live.instance_id,
                            detail=detail,
                        )
                    )
            except Exception as evidence_exc:  # noqa: BLE001 - 证据失败仍 fail-closed
                logger.error(
                    "实例 %s ownership 预检失败证据写入失败（事务仍取消本批 OPEN）：%s",
                    live.instance_id,
                    evidence_exc,
                )
        for intent_key in sorted(blocked):
            runtime.cancel_execution(intent_key, OWNERSHIP_CONFLICT_REASON, ts=now)
        return blocked, precheck_error

    async def _enqueue_live_outbox(
        self,
        session: AsyncSession,
        live: LiveInstance,
        legs: Sequence[LiveOutboxLeg],
        *,
        expires_at: datetime,
        now: datetime,
    ) -> None:
        """每条实际 payload 写一行 outbox；行字段与 payload 同源（INV-O7）。"""
        for leg in legs:
            payload = leg.payload
            signal_id = payload.get("signal_id")
            requested_id = str(uuid4())
            row = await enqueue_order_outbox(
                outbox_id=requested_id,
                source=STRATEGY_OUTBOX_SOURCE,
                account_id=live.account_id,
                instance_id=live.instance_id,
                idempotency_key=str(payload["idempotency_key"]),
                contract=str(payload["contract"]),
                symbol=str(payload["symbol"]),
                direction=str(payload["direction"]),
                offset=str(payload["offset"]),
                quantity=Decimal(str(payload["quantity"])),
                payload=dict(payload),  # type: ignore[arg-type]
                expires_at=expires_at,
                signal_id=str(signal_id) if signal_id else None,
                batch_id=leg.batch_id,
                leg_no=leg.leg_no,
                leg_count=leg.leg_count,
                now=now,
                session=session,
            )
            if row.outbox_id != requested_id:
                # 幂等命中既有行：以返回行为准（不覆盖其状态/过期时间）。
                logger.info(
                    "策略单 outbox 幂等命中既有行 instance=%s key=%s outbox_id=%s status=%s",
                    live.instance_id,
                    row.idempotency_key,
                    row.outbox_id,
                    row.status,
                )

    async def _write_live_runtime_state(
        self, runtime: LiveRuntime, live: LiveInstance, snapshot: object
    ) -> None:
        """Redis 当前态与 DB 权威状态一致（DRAINING/阻断原因/事件 seq）。

        ``snapshot`` 为 ``LiveRuntimeSnapshot``；监控心跳与 flush 共用，
        避免两套 payload 结构漂移（状态 API ``source=redis`` 直接消费）。
        """
        from ..trading.application.strategy_live_runtime import (  # noqa: PLC0415
            LiveRuntimeSnapshot,
        )

        if not isinstance(snapshot, LiveRuntimeSnapshot):
            return
        symbols = sorted(
            set(live.symbols)
            | {item.symbol for item in snapshot.ownership}
            | {item.symbol for item in snapshot.states}
        )
        raw_plan_source = live.spec.plan.get("source")
        plan_source: str | None = (
            raw_plan_source if isinstance(raw_plan_source, str) else None
        )
        await write_runtime_state(
            instance_id=live.instance_id,
            status=self._live_status.get(live.instance_id, "RUNNING"),
            runtime_kind=live.spec.kind,
            plan_source=plan_source,
            last_event_seq=snapshot.last_event_seq,
            account_id=live.account_id,
            last_error=getattr(runtime, "live_block_reason", None),
            symbols=runtime_symbols_payload(
                snapshot,
                symbols=symbols,
                rule_ids=getattr(runtime, "rule_ids", ()),
                account_id=live.account_id,
            ),
        )

    async def _run_instance(self, instance_id: str) -> None:
        payload = await load_runtime_payload(instance_id)
        if payload is None:
            return
        status = str(payload.get("status", "STOPPED"))
        if status not in LIVE_ACTIVE_STATUSES:
            return
        runtime_kind = str(payload.get("runtime_kind") or "").strip().upper()
        if runtime_kind in {"IR", "CODE"}:
            # B8-C2：IR/CODE 一律走新 live 运行时；旧 sandbox 不再承接。
            await self._run_live_instance(instance_id, payload)
            return
        # B8-E：LEGACY / NULL（迁移前历史行）一律只读；旧 sandbox supervisor
        # 已删除，不得回退旧运行时，也不得加载旧 pending。
        await self._reject_live_instance(
            instance_id,
            "LEGACY_STRATEGY_RETIRED",
            "历史策略实例只读，不能启动；请迁移为 IR/CODE 版本与实例",
            payload,
        )

    async def _ensure_account_unchanged(
        self,
        instance_id: str,
        owner_id: int | None,
        runtime_account_id: int | None,
    ) -> None:
        """绑定账号离线（既非 active 也无 retained 敞口）→ 停止实例并写 P0。"""
        try:
            await ensure_runtime_account(
                instance_id=instance_id,
                runtime_account_id=runtime_account_id,
            )
        except AccountBindingChanged as exc:
            detail = {
                "instance_id": instance_id,
                "owner_id": owner_id,
                "bound_account_id": runtime_account_id,
                "current_account_id": exc.current_account_id,
            }
            self.logger.error("%s", exc)
            await log_message(instance_id, str(exc), "ERROR")
            await record_audit("strategy.account_binding_changed", "system", detail)
            await record_risk_event(
                ACCOUNT_BINDING_CHANGED_RULE, "P0", instance_id, detail
            )
            await set_instance_status(instance_id, "STOPPED", str(exc))
            raise


def main() -> None:
    """运行 supervisor（唯一运行模式：从 PG 加载 SIM/LIVE 用户实例）。"""
    parser = argparse.ArgumentParser(description="策略引擎 supervisor")
    parser.add_argument(
        "--from-db", action="store_true", help="从 PG 加载活动策略实例（部署兼容参数）"
    )
    parser.parse_args()
    StrategySupervisor().run()


if __name__ == "__main__":
    main()
