"""strategy_live_runtime 的共享常量与数据类。

从 ``strategy_live_runtime`` 原样搬出，函数/字段定义不改；只供运行时各 mixin
与 intent book 共享，避免把类型定义留在 facade。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any

from .....common.types import ZERO
from ....domain.strategy_contract import TIMEFRAME_MINUTES
from .strategy_ir_types import IrEvent, IrIntent

LIVE_KIND_IR = "IR"
LIVE_KIND_CODE = "CODE"
LIVE_KIND_LEGACY = "LEGACY"
LIVE_RUNTIME_KINDS: tuple[str, ...] = (LIVE_KIND_IR, LIVE_KIND_CODE)

# 行情拒绝原因（C1 不产生事件，只计数；见模块 docstring）。
BAR_REJECT_FINAL_MISSING = "final_missing"
BAR_REJECT_PROVISIONAL = "provisional"
BAR_REJECT_PARTIAL = "partial"

# 活动 intent 状态：与 ``uq_strategy_intent_active`` 部分唯一索引及
# ``strategy_intent_service.INTENT_ACTIVE_STATUSES`` 一致。CLOSE 去重必须按
# 这组状态判断，UNKNOWN 也占活动唯一键，漏判会在落库/柜面重复平仓。
ACTIVE_INTENT_STATUSES: tuple[str, ...] = ("PENDING", "EXECUTING", "UNKNOWN")
# CTP-C：运行时保留的 bar 来源条目上限（够覆盖一次重连重放窗口）。
_MAX_BAR_SOURCES = 4096
# CTP-C：LIVE 活动 OPEN intent 必须带 bar_source（设计 §7.2）；缺失即拒绝
# 创建，不允许 NULL 落库（活动行来源缺失会让审计无法区分 CTP/TQ 回退）。
BAR_SOURCE_MISSING = "BAR_SOURCE_MISSING"

# 同 (instance, symbol, action=CLOSE, account) 已有活动 intent 时的阻断事件/原因码。
CLOSE_IN_FLIGHT = "CLOSE_IN_FLIGHT"
# 该品种的 ownership 正处于换月计划中（roll_plans 非终态）；策略的
# OPEN/CLOSE 一律拒绝，避免与移仓腿重复开/平（INV-ROLL-10）。
ROLL_IN_PROGRESS = "ROLL_IN_PROGRESS"
# R-10：``risk`` 是版本级系统保留参数（JSON Schema 风格，含 properties），
# 不属于 IR 参数白名单。启动时只把 IR 可识别参数交给 validate_ir，risk 原样保留在
# LiveRuntimeSpec.params/params_schema 供风控冻结/展示；否则真实版本快照启动会 422。
LIVE_IR_RESERVED_PARAM_SCHEMA_KEYS = frozenset({"risk"})

_TF_BY_MINUTES: dict[int, str] = {minutes: tf for tf, minutes in TIMEFRAME_MINUTES.items()}
# R-23.4：外部平仓成交去重账本容量。进程内有界；重启后由对账收敛，
# 不把去重水位写进运行态快照（避免恢复后误跳过历史成交）。
EXTERNAL_CLOSE_APPLIED_LIMIT = 1024


class _ExternalCloseLedger:
    """外部/手工平仓成交去重（进程内有界）。

    ``trade.fill.filled_quantity`` 是订单累计量：同一 ``order_id`` 的重复/
    累计回执只应用增量（0.4→1 只扣 0.6），回退/乱序不重复扣。累计量缺失时
    按 ``trade_id``（缺失退回 ``order_id``）去重，防同一笔成交重复应用。
    容量超限淘汰最旧记录，避免长时间运行无限增长。
    """

    def __init__(self, limit: int = EXTERNAL_CLOSE_APPLIED_LIMIT) -> None:
        self._limit = max(1, int(limit))
        self._applied: dict[str, Decimal] = {}
        self._seen_trades: dict[str, None] = {}

    def next_delta(
        self,
        *,
        order_id: str,
        quantity: Decimal,
        filled_quantity: Decimal | None,
        trade_id: str | None,
    ) -> Decimal:
        """返回本次应扣减的增量；重复/回退/缺失成交返回 ``ZERO``。"""
        if filled_quantity is not None:
            previous = self._applied.get(order_id, ZERO)
            cumulative = Decimal(filled_quantity)
            delta = cumulative - previous
            if delta <= ZERO:
                return ZERO
            self._applied[order_id] = cumulative
            self._trim(self._applied)
            return delta
        key = trade_id or order_id
        if key in self._seen_trades:
            return ZERO
        self._seen_trades[key] = None
        self._trim(self._seen_trades)
        return Decimal(quantity)

    def _trim(self, store: dict[str, Any]) -> None:
        while len(store) > self._limit:
            store.pop(next(iter(store)))


@dataclass(frozen=True)
class LiveRuntimeSpec:
    """一次 replay/sandbox 运行所需的不可变快照。

    字段来自 ``strategy_versions`` / ``strategy_instances`` 的冻结快照，
    不在运行期重新读取策略最新版本或解析 PLAN 产生信号（INV-PLAN-03/
    INV-MIG-02）。
    """

    instance_id: str
    kind: str
    plan: dict[str, object]
    plan_hash: str
    runtime_config: dict[str, object]
    ir: dict[str, object] | None = None
    ir_schema_version: int | None = None
    compiled_hash: str | None = None
    code: str | None = None
    code_hash: str | None = None
    code_entrypoints: Mapping[str, str] = field(default_factory=dict)
    params: Mapping[str, object] = field(default_factory=dict)
    params_schema: Mapping[str, object] = field(default_factory=dict)
    account_id: int | None = None
    initial_capital: Decimal = Decimal("1000000")
    risk_per_trade_pct: Decimal = Decimal("0.01")


@dataclass(frozen=True)
class OwnershipView:
    """ownership 只读投影（对外不暴露可写对象）。"""

    symbol: str
    contract: str
    rule_id: str
    direction: str
    opened_qty: Decimal
    remaining_qty: Decimal
    acquired_at: datetime


@dataclass(frozen=True)
class LiveIntent:
    """可持久化的 OrderIntent 快照（字段对齐 ``strategy_order_intents``）。"""

    intent_id: str
    intent_key: str
    instance_id: str
    account_id: int | None
    rule_id: str
    symbol: str
    contract: str
    action: str
    direction: str
    quantity: Decimal
    quantity_mode: str
    requested_lots: int | None
    signal_bar_close_ts: datetime
    signal_bar_close: Decimal
    signal_timeframe: str
    execution_timeframe: str
    execution_open_ts: datetime
    status: str
    cancel_reason: str | None = None
    reason: str | None = None
    error_code: str | None = None
    order_ids: str | None = None
    # CODE ``ctx.open`` 的绝对止损/止盈价；随 intent 落库后由
    # ``build_order_payload`` 写入 OrderCommand，成交时 FillWriter 建保护单。
    # IR 的 stop/take 是相对距离（在回测/本地保护单内生效），不写到这里。
    stop_loss_price: Decimal | None = None
    take_profit_price: Decimal | None = None
    # CTP-C：本次评估所用 bar 的来源（LIVE=ctp/tq_fallback；SIM=tq）；
    # 迟到源不回改已落库 intent，故只在创建时写入。
    bar_source: str | None = None
    # B-02 P2：resting LIMIT 生命周期。默认 NEXT_OPEN 保持旧意图语义；
    # RESTING_LIMIT 的 limit_price/ttl_bars/ttl_remaining/client_order_id 必填，
    # PENDING=未提交，EXECUTING=已挂/部分成交，终态复用 EXECUTED/CANCELLED/REJECTED。
    order_kind: str = "NEXT_OPEN"
    limit_price: Decimal | None = None
    ttl_bars: int | None = None
    ttl_remaining: int | None = None
    client_order_id: str | None = None
    cancel_requested_at: datetime | None = None
    # C 批：撤单请求原因（resting 撤单 outbox 的 reason，如 UNIVERSE_REMOVED/UNIVERSE_ENTRY_BLOCKED）。
    cancel_request_reason: str | None = None

    @classmethod
    def from_ir(
        cls,
        intent: IrIntent,
        *,
        instance_id: str,
        account_id: int | None,
        cancel_reason: str | None = None,
        error_code: str | None = None,
        order_ids: str | None = None,
    ) -> LiveIntent:
        """IrRuntime 内存 intent → 持久化快照。"""
        return cls(
            intent_id=intent.intent_id,
            intent_key=intent.intent_key,
            instance_id=instance_id,
            account_id=account_id,
            rule_id=intent.rule_id,
            symbol=intent.symbol,
            contract=intent.contract,
            action=intent.action,
            direction=intent.direction,
            quantity=Decimal(intent.quantity),
            # C1 只持有 IrRuntime 裁决后的数量：OPEN 记 RISK（风险预算口径，
            # 含固定手数最终也只以裁决结果存在），CLOSE 为全平。原始 lots 模式
            # 由 IR 规则本身保留，不在此快照重复。
            quantity_mode="RISK" if intent.action == "OPEN" else "ALL",
            requested_lots=None,
            signal_bar_close_ts=intent.signal_bar_close_ts,
            signal_bar_close=Decimal(intent.signal_bar_close),
            signal_timeframe=intent.signal_timeframe,
            execution_timeframe=intent.execution_timeframe,
            execution_open_ts=intent.execution_open_ts,
            status=intent.status,
            cancel_reason=cancel_reason,
            reason=intent.reason,
            error_code=error_code,
            order_ids=order_ids,
            bar_source=intent.bar_source,
        )


TERMINAL_INTENT_STATUSES: tuple[str, ...] = (
    "EXECUTED",
    "CANCELLED",
    "REJECTED",
    "SUPERSEDED",
)


@dataclass(frozen=True)
class LateFill:
    """intent 终态后按 order_id 回填的迟到成交（审计/风险证据）。

    ``delta`` 是本次实际新增成交量（已按订单累计量去重），``cumulative``
    是该订单的最新累计量。调用方 drain 后写 ``audit_log`` 与 ``risk_events``，
    同一回执重复投递不会再产生记录。
    """

    intent_key: str
    order_id: str | None
    action: str
    symbol: str
    delta: Decimal
    cumulative: Decimal
    ts: datetime


@dataclass
class _OrderLegs:
    """一个 intent 已下发订单腿的累计成交与终态（C2 多腿回执）。

    ``filled`` 按订单累计量取最大值（重复/乱序回执幂等）；``terminal`` 记录
    每腿终态。单腿终态不能代表整个 intent 终结——SHFE 平仓会拆平昨+平今，
    只有**所有已下发腿**都有终态时才允许聚合终结。
    """

    orders: list[str] = field(default_factory=list)
    filled: dict[str, Decimal] = field(default_factory=dict)
    terminal: dict[str, str] = field(default_factory=dict)

    def attach(self, order_id: str) -> bool:
        """登记一条已下发腿；重复登记返回 False（不重复追加）。"""
        if not order_id or order_id in self.orders:
            return False
        self.orders.append(order_id)
        return True

    def set_filled(self, order_id: str, cumulative: Decimal) -> bool:
        """按订单累计量单调更新；返回是否新增成交量。"""
        if order_id not in self.orders:
            return False
        value = Decimal(cumulative)
        previous = self.filled.get(order_id, ZERO)
        if value <= previous:
            return False
        self.filled[order_id] = value
        return True

    def total(self) -> Decimal:
        return sum((self.filled.get(order, ZERO) for order in self.orders), ZERO)

    def mark_terminal(self, order_id: str, status: str) -> None:
        """记录单腿终态；已有终态不覆盖（先到先得，重复回执幂等）。"""
        if order_id in self.orders and order_id not in self.terminal:
            self.terminal[order_id] = status

    def all_terminal(self) -> bool:
        return bool(self.orders) and all(order in self.terminal for order in self.orders)

    def all_rejected(self) -> bool:
        return self.all_terminal() and all(self.terminal[order] == "REJECTED" for order in self.orders)


@dataclass(frozen=True)
class DecidedBar:
    """已决策 bar 水位（``(symbol, timeframe, rule_id, bar_ts)``）。"""

    symbol: str
    timeframe: str
    rule_id: str
    bar_ts: datetime


@dataclass(frozen=True)
class SymbolStateSnapshot:
    """per-(symbol, rule) 状态快照；字段与 ``strategy_symbol_states`` 对齐。"""

    symbol: str
    rule_id: str
    machine_state: str | None = None
    phase: str | None = None
    reason: str | None = None
    last_bars: Mapping[str, datetime] = field(default_factory=dict)
    cooldown: Mapping[str, int] = field(default_factory=dict)
    data_gap: bool = False
    error_state: str = "NORMAL"
    last_condition: str | None = None
    last_evaluated_by_tf: Mapping[str, datetime] = field(default_factory=dict)
    user_state: Mapping[str, object] = field(default_factory=dict)
    # CTP-E：实例面板只读观测——最近一根进入评估的 bar 来源/时间，以及
    # 该品种 bar 源阻断原因（``BAR_SOURCE_UNAVAILABLE`` 等）。只作展示，
    # 不参与任何交易判定；无值保持 None（不伪造来源）。
    last_bar_source: str | None = None
    last_bar_ts: datetime | None = None
    bar_blocked_reason: str | None = None


@dataclass(frozen=True)
class LiveRuntimeSnapshot:
    """重启恢复边界：只含状态/ownership/水位，不含 PENDING intent 与指标缓存。"""

    instance_id: str
    kind: str
    last_event_seq: int
    watermark: datetime | None
    states: tuple[SymbolStateSnapshot, ...]
    decided: tuple[DecidedBar, ...]
    ownership: tuple[OwnershipView, ...]
    recovering: bool = True


@dataclass
class LiveReplayResult:
    """CODE replay 产出（IR 复用 ``IrBacktestResult``）。"""

    runtime_kind: str
    bars_processed: int = 0
    events: tuple[IrEvent, ...] = ()
    intents: tuple[LiveIntent, ...] = ()
    intent_cancelled_reason: Mapping[str, int] = field(default_factory=dict)


@dataclass
class _BookEntry:
    """intent 内部记录：``handed_at`` 标记是否已交给执行窗口。"""

    intent: LiveIntent
    handed_at: datetime | None = None


@dataclass
class _OwnershipState:
    symbol: str
    contract: str
    rule_id: str
    direction: str
    opened_qty: Decimal
    remaining_qty: Decimal
    acquired_at: datetime
