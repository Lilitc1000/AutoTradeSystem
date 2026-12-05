"""IR/CODE 实盘运行时的 replay/sandbox 驱动（B8-C1）。

本模块只服务 **replay / sandbox**，不启动生产 ``strategy_core``，不连接
Redis/CTP/trade_gateway，也不修改旧 ``StrategyRuntime`` 兼容路径。C1 的边界：

- **加载**：``load_live_spec`` 读取版本快照（PLAN + IR 或 PLAN + CODE）并做
  契约校验；``LEGACY`` 一律拒绝（``LEGACY_STRATEGY_RETIRED``），不回退旧运行时。
- **运行时**：IR 路径直接复用 B8-B ``IrRuntime`` 的事件时钟、闭合 bar/as-of、
  三值逻辑、per-(symbol,rule) 状态、单根执行窗口、ownership 与 FLAT 释放；
  CODE 路径复用同一事件/执行/归属语义，但只产生 OrderIntent，不撮合、不写网络。
- **行情门禁**：``provisional=True`` / ``partial=True`` / ``final is not True``
  的 bar 一律拒绝入缓存（fail-closed），与实盘 F-82 口径一致；被拒绝的 bar
  不产生事件（forming 高频，避免时间线写放大），只保留计数供观测/测试。
- **intent**：OPEN/CLOSE/CANCEL 的终态由运行时显式发出；``intent_key`` 幂等，
  重复信号不重复建 intent；PENDING 只活到紧邻下一根执行 bar 开盘。
- **重启边界**：``export_snapshot`` / ``restore_snapshot`` 只恢复状态、ownership
  （只读）与去重水位；**不恢复 PENDING intent、不恢复指标缓存/账户持仓**。
  恢复后进入 ``recovering``，只允许减仓，直到调用方完成历史重放并
  ``complete_recovery``。这与设计 §5.6「只从 DB 水位 + 历史重放恢复」一致。
- **时序口径**（C5）：运行时内部一律 naive 北京本地时间；入口 bar 与 DB
  timestamptz 恢复值都先换回本地 naive 再比较，禁止 aware/naive 混比或手写 +8。

安全说明（B8-C3）：
- 生产 SIM 的 CODE 由 ``start_code_sandbox`` 在每实例 bwrap worker 内执行，
  父进程只接收声明动作并独占 DB/Redis/CTP/文件 IO；bwrap 不可用 fail-closed；
- 同步 replay/受控测试可惰性在父进程加载（``_ensure_entrypoints``），不作为
  生产入口；
- SDK v2 私有属性静态校验（保存/启动）与运行时 ``CodeContext`` 防护双重生效，
  运行期命中由 ``strategy_core`` 终止实例并写事件。
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from bisect import bisect_left, bisect_right
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from decimal import ROUND_FLOOR, Decimal
from typing import Any
from zoneinfo import ZoneInfo

from ...common.errors import ValidationError
from ...common.instrument_registry import get_instrument
from ...common.trading_calendar import trading_day_of
from ...common.types import ZERO, Price
from ...sandbox import SandboxError, SandboxLimits, SandboxProcess
from ...sandbox_protocol import bar_to_payload
from ...strategy_sdk import (
    CodeContext,
    IndicatorValue,
    OrderView,
    PositionView,
    SdkPrivateAccessError,
    Strategy,
    load_code_entrypoints,
    strategy_class_names,
    validate_strategy_code,
)
from ..domain.model.instrument import SHFE_LIKE_EXCHANGES, Instrument
from ..domain.model.signal import Direction
from ..domain.strategy_contract import (
    TIMEFRAME_MINUTES,
    StrategyContractViolation,
    timeframe_minutes,
)
from ..domain.strategy_ir.indicators import compute_indicator
from ..domain.strategy_ir.validator import validate_ir
from ..domain.strategy_plan.validator import validate_plan
from ..infrastructure.bar_aggregation import next_interval_open
from . import protective_order_service as protective_service
from .dtos import Bar
from .roll import RollEvent
from .strategy_ir_backtest import IrBacktestEngine, IrBacktestResult
from .strategy_ir_runtime import (
    IrEvent,
    IrIntent,
    IrOwnership,
    IrRuntime,
    _bar_close_ts,
    _IndicatorSeries,
    _intent_key,
    _RuleState,
)

logger = logging.getLogger(__name__)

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
# RC-G2：该品种的 ownership 正处于换月计划中（roll_plans 非终态）；策略的
# OPEN/CLOSE 一律拒绝，避免与移仓腿重复开/平（INV-ROLL-10）。
ROLL_IN_PROGRESS = "ROLL_IN_PROGRESS"

# B8-C3：CODE 沙箱单事件超时（单根 bar 的用户代码）。超时即终止 worker，
# 由 supervisor 进入 RECOVERING 重建，不在父进程兜底执行用户代码。
LIVE_CODE_EVENT_TIMEOUT_SECONDS = 15.0
# 沙箱启动/ready 超时；bwrap 不可用时 overall fail-closed（不父进程执行）。
LIVE_CODE_START_TIMEOUT_SECONDS = 20.0
LIVE_CODE_SANDBOX_LIMITS = SandboxLimits()
# CODE 必须显式使用 live worker（SDK v2：旧 strategy_worker 已随 B8-E 删除，
# 沙箱构造不再提供旧 worker 默认值）。
LIVE_CODE_WORKER_MODULE = "futures_trading.processes.live_sandbox_worker"

# R-10：``risk`` 是版本级系统保留参数（JSON Schema 风格，含 properties），
# 不属于 IR 参数白名单。启动时只把 IR 可识别参数交给 validate_ir，risk 原样保留在
# LiveRuntimeSpec.params/params_schema 供风控冻结/展示；否则真实版本快照启动会 422。
LIVE_IR_RESERVED_PARAM_SCHEMA_KEYS = frozenset({"risk"})

_TF_BY_MINUTES: dict[int, str] = {minutes: tf for tf, minutes in TIMEFRAME_MINUTES.items()}

# 时序口径（C5）：live 运行时内部一律 naive 北京本地时间（AGENTS #1、K 线 START
# 约定）。生产 bar 来自 Parquet/tq_stream 本是 naive；测试或 DB timestamptz 来源
# 可能是 aware。入口统一换回本地 naive，保证 watermark / last_bar_ts / 执行 bar
# 的比较同口径；``restore_snapshot`` 对 DB 恢复字段再兜底一次。禁止手写 +8。
LOCAL_TZ = ZoneInfo("Asia/Shanghai")


def _local_naive(value: datetime) -> datetime:
    """aware → 本地 naive；naive 原样返回（视为已是本地时间）。"""
    if value.tzinfo is None:
        return value
    return value.astimezone(LOCAL_TZ).replace(tzinfo=None)


def _local_bar(bar: Bar) -> Bar:
    """bar 时间统一为本地 naive；naive bar 直接返回（零拷贝）。"""
    if bar.ts.tzinfo is None:
        return bar
    return replace(bar, ts=_local_naive(bar.ts))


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


def _ir_accepted_params_schema(schema: Mapping[str, Any]) -> dict[str, Any]:
    """提取可交给 IR validator 的参数定义（剔除系统保留命名空间 ``risk``）。"""
    return {
        name: field
        for name, field in schema.items()
        if name not in LIVE_IR_RESERVED_PARAM_SCHEMA_KEYS
    }


# ---------------------------------------------------------------- 规格与加载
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


def load_live_spec(
    *,
    instance_id: str,
    kind: object,
    plan: object,
    ir: object = None,
    source_code: object = None,
    code_entrypoints: object = None,
    params_schema: object = None,
    params: object = None,
    runtime_config: object = None,
    expected_plan_hash: str | None = None,
    expected_compiled_hash: str | None = None,
    expected_code_hash: str | None = None,
    account_id: int | None = None,
    initial_capital: Decimal = Decimal("1000000"),
    risk_per_trade_pct: Decimal = Decimal("0.01"),
) -> LiveRuntimeSpec:
    """校验版本快照并返回可加载的 ``LiveRuntimeSpec``。

    - ``LEGACY``/未知 kind：422 ``LEGACY_STRATEGY_RETIRED`` /
      ``LIVE_RUNTIME_KIND_INVALID``（绝不回退旧运行时）；
    - IR：``validate_plan`` + ``validate_ir``（含 PLAN↔IR 一致性）；
    - CODE：``validate_plan(mode=custom_code, entrypoints=...)`` + 源码
      语法/导入白名单校验；PLAN rule id 与入口 key 必须一一对应；
    - 冻结 hash 不一致：``PLAN_HASH_MISMATCH`` / ``IR_SNAPSHOT_MISMATCH`` /
      ``CODE_INVALID``（fail-closed，禁止用新版本驱动旧实例）。
    """
    token = str(kind or LIVE_KIND_LEGACY).strip().upper()
    if token == LIVE_KIND_LEGACY:
        raise StrategyContractViolation(
            "LEGACY_STRATEGY_RETIRED",
            "历史策略版本只读，不能加载 IR/CODE 运行时；请迁移为 IR 或 CODE 版本",
            instance_id=instance_id,
            kind=token,
        )
    if token not in LIVE_RUNTIME_KINDS:
        raise StrategyContractViolation(
            "LIVE_RUNTIME_KIND_INVALID",
            f"未知的运行时 kind：{kind!r}",
            instance_id=instance_id,
        )
    if plan is None:
        raise StrategyContractViolation(
            "PLAN_MISSING", "缺少 STRATEGY_PLAN，禁止加载运行时", instance_id=instance_id
        )
    if not isinstance(plan, dict):
        raise StrategyContractViolation(
            "PLAN_INVALID", "PLAN 必须是 JSON 对象", instance_id=instance_id
        )
    schema = _string_dict(params_schema)
    runtime_params = _string_dict(params)

    if token == LIVE_KIND_IR:
        if not isinstance(ir, dict):
            raise StrategyContractViolation(
                "IR_INVALID", "IR 版本缺少 IR 本体", instance_id=instance_id
            )
        plan_result = validate_plan(plan, mode="ir")
        ir_result = validate_ir(
            ir,
            plan=plan_result.normalized_plan,
            params_schema=_ir_accepted_params_schema(schema),
        )
        if expected_plan_hash is not None and expected_plan_hash != plan_result.plan_hash:
            raise StrategyContractViolation(
                "PLAN_HASH_MISMATCH",
                "PLAN 快照 hash 不一致，禁止启动",
                instance_id=instance_id,
                expected=expected_plan_hash,
                actual=plan_result.plan_hash,
            )
        if (
            expected_compiled_hash is not None
            and expected_compiled_hash != ir_result.compiled_hash
        ):
            raise StrategyContractViolation(
                "IR_SNAPSHOT_MISMATCH",
                "IR compiled_hash 与实例快照不一致，禁止启动",
                instance_id=instance_id,
                expected=expected_compiled_hash,
                actual=ir_result.compiled_hash,
            )
        normalized_plan = _string_dict(plan_result.normalized_plan)
        normalized_ir = _string_dict(ir_result.normalized_ir)
        # R-10：risk 不参与 IR 校验，但必须原样保留在 spec（启动冻结/展示口径）。
        params = dict(normalized_ir.get("params") or {})
        normalized_schema = dict(normalized_ir.get("params_schema") or {})
        for name in LIVE_IR_RESERVED_PARAM_SCHEMA_KEYS:
            if name in schema:
                normalized_schema[name] = schema[name]
            if name in runtime_params:
                params[name] = runtime_params[name]
        return LiveRuntimeSpec(
            instance_id=instance_id,
            kind=LIVE_KIND_IR,
            plan=normalized_plan,
            plan_hash=plan_result.plan_hash,
            runtime_config=(
                _string_dict(runtime_config)
                if isinstance(runtime_config, dict)
                else _runtime_config_from_plan(normalized_plan)
            ),
            ir=normalized_ir,
            ir_schema_version=int(normalized_ir.get("schema_version") or 1),
            compiled_hash=ir_result.compiled_hash,
            params=params,
            params_schema=normalized_schema,
            account_id=account_id,
            initial_capital=Decimal(initial_capital),
            risk_per_trade_pct=Decimal(risk_per_trade_pct),
        )

    entrypoints = _entrypoint_map(code_entrypoints)
    if not isinstance(source_code, str) or not source_code.strip():
        raise StrategyContractViolation(
            "CODE_INVALID", "CODE 版本缺少策略源码", instance_id=instance_id
        )
    try:
        validate_strategy_code(source_code, sdk_version=2)
    except SdkPrivateAccessError as exc:
        raise StrategyContractViolation(
            "SDK_PRIVATE_ACCESS", str(exc), instance_id=instance_id
        ) from exc
    classes = strategy_class_names(source_code)
    missing = sorted(
        f"{rule_id}:{class_name}"
        for rule_id, class_name in entrypoints.items()
        if class_name not in classes
    )
    if missing:
        raise StrategyContractViolation(
            "CODE_INVALID",
            f"code.entrypoints 指向的入口类不存在于源码：{', '.join(missing)}",
            instance_id=instance_id,
        )
    plan_result = validate_plan(plan, mode="custom_code", entrypoints=entrypoints)
    actual_code_hash = hashlib.sha256(source_code.encode("utf-8")).hexdigest()
    if expected_code_hash is not None and expected_code_hash != actual_code_hash:
        raise StrategyContractViolation(
            "CODE_INVALID",
            "策略代码 hash 与版本快照不一致，禁止启动",
            instance_id=instance_id,
            expected=expected_code_hash,
            actual=actual_code_hash,
        )
    if expected_plan_hash is not None and expected_plan_hash != plan_result.plan_hash:
        raise StrategyContractViolation(
            "PLAN_HASH_MISMATCH",
            "PLAN 快照 hash 不一致，禁止启动",
            instance_id=instance_id,
            expected=expected_plan_hash,
            actual=plan_result.plan_hash,
        )
    normalized_plan = _string_dict(plan_result.normalized_plan)
    return LiveRuntimeSpec(
        instance_id=instance_id,
        kind=LIVE_KIND_CODE,
        plan=normalized_plan,
        plan_hash=plan_result.plan_hash,
        runtime_config=(
            _string_dict(runtime_config)
            if isinstance(runtime_config, dict)
            else _runtime_config_from_plan(normalized_plan)
        ),
        code=source_code,
        code_hash=actual_code_hash,
        code_entrypoints=entrypoints,
        params=runtime_params,
        params_schema=schema,
        account_id=account_id,
        initial_capital=Decimal(initial_capital),
        risk_per_trade_pct=Decimal(risk_per_trade_pct),
    )


def load_live_spec_from_snapshot(*, instance: object, version: object) -> LiveRuntimeSpec:
    """从 ``strategy_instances`` / ``strategy_versions`` 冻结快照加载运行时规格。

    - 实例与版本 kind 必须一致（INV-MIG-08），LEGACY/NULL 一律拒绝；
    - 优先使用实例快照（``plan_snapshot``/``ir_snapshot``/hash），缺失时才回退
      版本快照；hash 校验由 ``load_live_spec`` 执行（INV-MIG-02）；
    - 不读取策略最新版本、不解析 PLAN 产生信号。
    """
    instance_id = str(getattr(instance, "instance_id", "") or "")
    if not instance_id:
        raise ValidationError("实例缺少 instance_id，禁止加载运行时")
    kind = str(getattr(instance, "runtime_kind", "") or "").strip().upper()
    if kind not in LIVE_RUNTIME_KINDS:
        raise StrategyContractViolation(
            "LEGACY_STRATEGY_RETIRED",
            "历史/未声明运行时的实例只读，不能加载 IR/CODE 运行时",
            instance_id=instance_id,
            kind=kind or LIVE_KIND_LEGACY,
        )
    version_kind = str(getattr(version, "kind", "") or "").strip().upper()
    if version_kind != kind:
        raise StrategyContractViolation(
            "IR_SNAPSHOT_MISMATCH",
            "实例 runtime_kind 与策略版本 kind 不一致，禁止启动",
            instance_id=instance_id,
            runtime_kind=kind,
            version_kind=version_kind,
        )
    plan = getattr(instance, "plan_snapshot", None)
    if not isinstance(plan, dict):
        plan = getattr(version, "plan", None)
    plan_hash = getattr(instance, "plan_hash", None) or getattr(version, "plan_hash", None)
    account_id = getattr(instance, "account_id", None)
    resolved_account = account_id if isinstance(account_id, int) else None
    resolved_plan_hash = plan_hash if isinstance(plan_hash, str) else None
    runtime_config = getattr(instance, "runtime_config", None)
    params_schema = getattr(version, "params_schema", None)
    params = getattr(version, "params", None)
    capital = getattr(instance, "capital_slice", None)
    initial_capital = Decimal(capital) if capital is not None else Decimal("1000000")
    if kind == LIVE_KIND_IR:
        ir = getattr(instance, "ir_snapshot", None)
        if not isinstance(ir, dict):
            ir = getattr(version, "ir", None)
        compiled_hash = getattr(instance, "compiled_hash", None) or getattr(
            version, "compiled_hash", None
        )
        return load_live_spec(
            instance_id=instance_id,
            kind=kind,
            plan=plan,
            ir=ir,
            params_schema=params_schema,
            params=params,
            runtime_config=runtime_config,
            expected_plan_hash=resolved_plan_hash,
            expected_compiled_hash=(
                compiled_hash if isinstance(compiled_hash, str) else None
            ),
            account_id=resolved_account,
            initial_capital=initial_capital,
        )
    code_hash = getattr(version, "code_hash", None)
    return load_live_spec(
        instance_id=instance_id,
        kind=kind,
        plan=plan,
        source_code=getattr(version, "code", None),
        code_entrypoints=getattr(version, "code_entrypoints", None),
        params_schema=params_schema,
        params=params,
        runtime_config=runtime_config,
        expected_plan_hash=resolved_plan_hash,
        expected_code_hash=code_hash if isinstance(code_hash, str) else None,
        account_id=resolved_account,
        initial_capital=initial_capital,
    )


def create_live_runtime(
    spec: LiveRuntimeSpec,
    *,
    bars: Mapping[tuple[str, str], Sequence[Bar]] | None = None,
    instruments: Mapping[str, Instrument] | None = None,
) -> IrLiveRuntime | CodeLiveRuntime:
    """按 kind 构造 replay/sandbox 运行时；LEGACY 在此之前已被拒绝。"""
    bar_map = {key: list(value) for key, value in (bars or {}).items()}
    if spec.kind == LIVE_KIND_IR:
        return IrLiveRuntime(spec, bars=bar_map, instruments=instruments)
    if spec.kind == LIVE_KIND_CODE:
        return CodeLiveRuntime(spec, bars=bar_map)
    raise StrategyContractViolation(
        "LIVE_RUNTIME_KIND_INVALID",
        f"未知的运行时 kind：{spec.kind!r}",
        instance_id=spec.instance_id,
    )


# ---------------------------------------------------------------- 公共只读视图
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
    # B8-C3：CODE ``ctx.open`` 的绝对止损/止盈价；随 intent 落库后由
    # ``build_order_payload`` 写入 OrderCommand，成交时 FillWriter 建保护单。
    # IR 的 stop/take 是相对距离（在回测/本地保护单内生效），不写到这里。
    stop_loss_price: Decimal | None = None
    take_profit_price: Decimal | None = None
    # CTP-C：本次评估所用 bar 的来源（LIVE=ctp/tq_fallback；SIM=tq）；
    # 迟到源不回改已落库 intent，故只在创建时写入。
    bar_source: str | None = None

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
        return sum(
            (self.filled.get(order, ZERO) for order in self.orders), ZERO
        )

    def mark_terminal(self, order_id: str, status: str) -> None:
        """记录单腿终态；已有终态不覆盖（先到先得，重复回执幂等）。"""
        if order_id in self.orders and order_id not in self.terminal:
            self.terminal[order_id] = status

    def all_terminal(self) -> bool:
        return bool(self.orders) and all(
            order in self.terminal for order in self.orders
        )

    def all_rejected(self) -> bool:
        return self.all_terminal() and all(
            self.terminal[order] == "REJECTED" for order in self.orders
        )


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


def _latest_bar_source(
    sources: Mapping[tuple[str, str, datetime], str], symbol: str
) -> tuple[str | None, datetime | None]:
    """取该品种最近登记的 ``(source, bar_ts)``；未登记返回 ``(None, None)``。

    ``sources`` 是按写入顺序维护的 OrderedDict，尾部最新；遍历逆序取第一个
    匹配 symbol 的条目，保证 source 与 bar_ts 来自同一根 bar（不拼接）。
    """
    for (source_symbol, _timeframe, bar_ts), source in reversed(list(sources.items())):
        if source_symbol == symbol:
            return source, bar_ts
    return None, None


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


# ---------------------------------------------------------------- IR live 运行时
def _shift_bar(
    bar: Bar,
    *,
    offset: Decimal | None = None,
    factor: Decimal | None = None,
) -> Bar:
    """对单根 bar 做后复权平移并打 ``adj=True``（INV-ADJ-2）。

    ``offset``（difference：OHLC += gap）与 ``factor``（ratio：OHLC ×= 因子）
    二选一；平移后 high/low 大小关系不变（同加同乘正数），不变量不破坏。
    """
    if factor is not None:
        return replace(
            bar,
            open=Price(bar.open * factor),
            high=Price(bar.high * factor),
            low=Price(bar.low * factor),
            close=Price(bar.close * factor),
            adj=True,
            adj_factor=bar.adj_factor * factor,
        )
    assert offset is not None
    return replace(
        bar,
        open=Price(bar.open + offset),
        high=Price(bar.high + offset),
        low=Price(bar.low + offset),
        close=Price(bar.close + offset),
        adj=True,
    )


class LiveRollAdjuster:
    """实盘指标窗口的后复权维护器（路 A Q3③/Q4，INV-ADJ-2/3/4）。

    - 因子不持久化（Q4）：``roll_events_validated.json`` 是唯一事实源，
      seed 历史按事件全量重算（等价于从头 adjust），之后在换月交易日的
      首根 bar 到达时对已注册窗口做**增量平移**（差分 += gap / ratio ×
      factor），空仓照做；roll_executor / 换月门控不参与触发。
    - 事件交易日在这里统一换算（与 engine day_first / roll.adjust_bars
      同源 ``trading_day_of``）；日历不可用由调用方 fail-closed（不平移 +
      WARNING，禁止静默用原始价装作已复权）。
    - ``mark_seeded`` 之后，``td <= seed 交易日`` 的事件已由 seed 精确复权
      吸收（per-bar 精确）；``td > seed 交易日`` 的事件延迟到触发时对整个
      窗口平移（seed 段 + live 段同时 +gap，序列保持连续）。
    """

    def __init__(
        self,
        symbol: str,
        events: Sequence[RollEvent],
        *,
        mode: str = "ratio",
    ) -> None:
        self.symbol = symbol
        self.mode = mode
        # events 按事件 ts 升序；trading_day_of 对 ts 单调非减， timelines 有序。
        self._timelines: list[tuple[date, RollEvent]] = [
            (trading_day_of(event.ts), event) for event in events
        ]
        self._applied = 0

    def mark_seeded(self, newest_trading_day: date | None) -> None:
        """登记 seed 窗口已吸收的事件数（td <= seed 最新交易日）。"""
        if newest_trading_day is None:
            self._applied = 0
            return
        self._applied = sum(
            1 for td, _ in self._timelines if td <= newest_trading_day
        )

    def on_bar_trading_day(
        self, bar_trading_day: date
    ) -> list[tuple[RollEvent, dict[str, Decimal]]]:
        """按 bar 交易日推进事件游标，返回本根 bar 注册前需平移窗口的事件。

        返回 ``(event, kwargs)``：difference 模式 ``kwargs={"offset": gap}``，
        ratio 模式 ``kwargs={"factor": new/old}``，供
        ``runtime.shift_symbol_history`` 直接展开调用。
        """
        pending: list[tuple[RollEvent, dict[str, Decimal]]] = []
        while (
            self._applied < len(self._timelines)
            and self._timelines[self._applied][0] <= bar_trading_day
        ):
            event = self._timelines[self._applied][1]
            if self.mode == "ratio":
                factor = (
                    event.new_price / event.old_price
                    if event.old_price != 0
                    else Decimal("1")
                )
                pending.append((event, {"factor": factor}))
            else:
                pending.append((event, {"offset": event.gap}))
            self._applied += 1
        return pending


class IrLiveRuntime(IrRuntime):
    """IR v1 实盘/沙箱运行时：复用 B8-B 语义 + 实盘行情门禁与 intent 投影。"""

    def __init__(
        self,
        spec: LiveRuntimeSpec,
        *,
        bars: Mapping[tuple[str, str], Sequence[Bar]],
        instruments: Mapping[str, Instrument] | None = None,
    ) -> None:
        if spec.ir is None:
            raise StrategyContractViolation(
                "IR_INVALID", "IR 运行时缺少 IR 快照", instance_id=spec.instance_id
            )
        symbols = _plan_symbols(spec.plan)
        resolved = (
            dict(instruments)
            if instruments is not None
            else {symbol: get_instrument(symbol) for symbol in symbols}
        )
        # C5：历史/执行索引必须与入口 bar 同一时序口径（本地 naive），否则
        # restore/advance 时 aware 与 naive 比较直接 TypeError。
        normalized_bars = {
            key: [_local_bar(bar) for bar in value] for key, value in bars.items()
        }
        super().__init__(
            instance_id=spec.instance_id,
            ir=spec.ir,
            plan=spec.plan,
            bars=normalized_bars,
            instruments=resolved,
            initial_capital=spec.initial_capital,
            risk_per_trade_pct=spec.risk_per_trade_pct,
            lookahead_check=True,
        )
        self.spec = spec
        self._bars = {key: list(value) for key, value in normalized_bars.items()}
        self._intent_records: dict[str, LiveIntent] = {}
        self._intent_objects: dict[str, IrIntent] = {}
        self._intent_revisions: dict[str, int] = {}
        self._intent_delivered: dict[str, int] = {}
        self._executed_qty: dict[str, Decimal] = {}
        # 订单身份映射：一个 intent 可能拆成多条报单（SHFE 平今/平昨），
        # 成交回填按 order_id 累计后再聚合到 intent，避免两腿互相覆盖。
        self._order_legs: dict[str, _OrderLegs] = {}
        self._order_intent: dict[str, str] = {}
        self._order_ack_at: dict[str, datetime] = {}
        self._late_fills: list[LateFill] = []
        self._released_ownership: list[OwnershipView] = []
        # R-23.4：外部/手工平仓成交去重（按 order_id 累计量，进程内有界）。
        self._external_close = _ExternalCloseLedger()
        self._live = False
        self._draining = False
        self._external_positions: set[str] = set()
        self._live_exec_seen: set[tuple[str, datetime]] = set()
        self._event_cursor = 0
        self._rejected_bars: dict[str, int] = {
            BAR_REJECT_FINAL_MISSING: 0,
            BAR_REJECT_PROVISIONAL: 0,
            BAR_REJECT_PARTIAL: 0,
        }
        self._last_rejected_bar: Bar | None = None
        self._recovering = False
        # B8-C4：行情/交易会话不可用时的运行期阻断（只减仓）。与 DRAINING
        # 分开记录，便于产生 DATA_GAP/DATA_GAP_RECOVERED 与保留原因。
        self._live_block_reason: str | None = None
        self._live_block_detail: str | None = None
        # P0：行情不可用按 (symbol, contract) 隔离，避免单品种行情缺失
        # 取消/阻断其它品种的新开仓；账号级会话/对账才用实例级阻断。
        self._quote_blocked: dict[tuple[str, str], str] = {}
        self._quote_blocked_detail: dict[tuple[str, str], str | None] = {}
        # 换月门控：由父进程按 ownership.rolling_plan_id 周期刷新。
        self._rolling_symbols: frozenset[str] = frozenset()
        # CTP-C：bar 源不可用按 symbol 阻断（与行情 (symbol,contract) 隔离）。
        self._bar_blocked: dict[str, str] = {}
        self._bar_blocked_detail: dict[str, str | None] = {}

    # ---- live 模式 ----
    def enable_live(self) -> None:
        """启用生产 SIM 驱动语义（预测下一根执行 bar / 严格单根窗口）。

        ``replay`` 仍走 B8-B 事件与撮合语义；只有 production SIM 驱动在
        执行 bar 到达时才把 intent 交给 trade_gateway（不在预测时刻提前下单）。
        """
        self._live = True

    @property
    def live_mode(self) -> bool:
        return self._live

    @property
    def recovering(self) -> bool:
        """恢复保护期：只允许保护性平仓，禁止新开仓。"""
        return self._recovering

    @property
    def live_block_reason(self) -> str | None:
        """行情/交易链路阻断原因码；None 表示链路可用。

        实例级（账号会话/对账）优先；否则取任一品种级行情阻断用于运行态
        展示（实际开仓门禁按 ``(symbol, contract)`` 精确判断）。
        """
        if self._live_block_reason is not None:
            return self._live_block_reason
        for reason in self._quote_blocked.values():
            return reason
        for reason in self._bar_blocked.values():
            return reason
        return None

    def quote_blocked_reason(self, symbol: str, contract: str) -> str | None:
        """该 ``(symbol, contract)`` 的行情阻断原因；None = 可用。"""
        return self._quote_blocked.get((str(symbol), str(contract)))

    def bar_source_blocked_reason(self, symbol: str) -> str | None:
        """该品种 bar 源阻断原因（CTP-C）；None = 有可用 final。"""
        return self._bar_blocked.get(str(symbol))

    def set_bar_source_blocked(
        self,
        symbol: str,
        reason: str | None,
        *,
        detail: str | None = None,
        ts: datetime | None = None,
    ) -> bool:
        """按 symbol 阻断/恢复 bar 源；返回状态是否变化（CTP-C）。

        ``reason`` 非空时只取消该品种 PENDING OPEN（CLOSE/保护保留），
        并写 ``DATA_GAP`` 事件（``reason_code=BAR_SOURCE_UNAVAILABLE``）；
        任一来源恢复并已决策 final 后由父进程清除，下一根 bar 重新评估。
        """
        key = str(symbol)
        value = reason or None
        previous = self._bar_blocked.get(key)
        event_ts = (
            _local_naive(ts) if ts is not None else (self._watermark or datetime.now())
        )
        if value is None:
            if previous is None:
                return False
            self._bar_blocked.pop(key, None)
            self._bar_blocked_detail.pop(key, None)
            self._emit(
                "DATA_GAP_RECOVERED",
                ts=event_ts,
                symbol=key,
                payload={"previous_reason": previous, "scope": "bar_source"},
                reason="bar 来源恢复，重新评估信号",
            )
            return True
        if previous == value:
            self._bar_blocked_detail[key] = detail
            return False
        self._bar_blocked[key] = value
        self._bar_blocked_detail[key] = detail
        self._cancel_pending_opens(
            value,
            event_ts,
            reason_text=detail or "该品种无可用 final bar，取消未执行的开仓意图",
            symbol=key,
        )
        self._emit(
            "DATA_GAP",
            ts=event_ts,
            symbol=key,
            severity="WARNING",
            payload={
                "reason_code": value,
                "detail": detail,
                "scope": "bar_source",
            },
            reason=detail or "该品种无可用 final bar，停止新开仓",
        )
        return True

    def set_quote_blocked(
        self,
        symbol: str,
        contract: str,
        reason: str | None,
        *,
        detail: str | None = None,
        ts: datetime | None = None,
    ) -> bool:
        """按 ``(symbol, contract)`` 阻断/恢复行情；返回状态是否变化。

        P0：单品种行情不可用只能取消同 ``(symbol, contract)`` 的 PENDING
        OPEN，不得波及其它品种；账号级对账/会话阻断仍走 ``set_live_blocked``。
        """
        key = (str(symbol), str(contract))
        value = reason or None
        previous = self._quote_blocked.get(key)
        event_ts = (
            _local_naive(ts) if ts is not None else (self._watermark or datetime.now())
        )
        if value is None:
            if previous is None:
                return False
            self._quote_blocked.pop(key, None)
            self._quote_blocked_detail.pop(key, None)
            self._emit(
                "DATA_GAP_RECOVERED",
                ts=event_ts,
                symbol=key[0],
                payload={
                    "previous_reason": previous,
                    "contract": key[1],
                    "scope": "quote",
                },
                reason="该合约行情恢复，重新评估信号",
            )
            return True
        if previous == value:
            self._quote_blocked_detail[key] = detail
            return False
        self._quote_blocked[key] = value
        self._quote_blocked_detail[key] = detail
        self._cancel_pending_opens(
            value,
            event_ts,
            reason_text=detail or "该合约行情不可用，取消未执行的开仓意图",
            symbol=key[0],
            contract=key[1],
        )
        self._emit(
            "DATA_GAP",
            ts=event_ts,
            symbol=key[0],
            severity="WARNING",
            payload={
                "reason_code": value,
                "detail": detail,
                "contract": key[1],
                "scope": "quote",
            },
            reason=detail or "该合约行情不可用，停止新开仓",
        )
        return True

    def _quote_block_reason(self, symbol: str, contract: str) -> str | None:
        """实例级优先，其次该合约行情阻断。"""
        if self._live_block_reason is not None:
            return self._live_block_reason
        return self._quote_blocked.get((str(symbol), str(contract)))

    def set_rolling_symbols(self, symbols: set[str] | frozenset[str]) -> None:
        """换月计划进行中的品种（OPEN/CLOSE 均拒绝）。

        由 ``strategy_core`` 在每根 bar 前按 DB ownership 刷新；DB 异常时
        调用方保持上一次值（fail-closed，不放行）。
        """
        self._rolling_symbols = frozenset(str(symbol) for symbol in symbols)

    def set_draining(self, draining: bool) -> None:
        """DRAINING：只允许减仓/保护，不再产生新 OPEN。

        B8-C4：进入 DRAINING 时立即取消尚未执行的 PENDING OPEN（CLOSE 保留），
        否则切换账号后旧实例仍可能把上一根信号的开仓意图发到旧账号。
        重复设置幂等，不重复写取消事件。
        """
        value = bool(draining)
        if value == self._draining:
            return
        self._draining = value
        if value:
            self._cancel_pending_opens(
                "DRAINING",
                self._watermark or datetime.now(),
                reason_text="实例进入 DRAINING，取消未执行的开仓意图（只允许减仓）",
            )

    def set_live_blocked(
        self,
        reason: str | None,
        *,
        detail: str | None = None,
        ts: datetime | None = None,
    ) -> bool:
        """行情/交易链路不可用：取消 PENDING OPEN，只保留减仓/保护。

        ``reason`` 为固定取消原因码（``QUOTE_UNAVAILABLE``/``DATA_GAP``），
        ``detail`` 是人类可读原因。返回是否发生变化（调用方据此 flush/审计）。
        恢复（``None``）只产生 ``DATA_GAP_RECOVERED``，下一根 bar 重新评估信号；
        被取消的旧 OPEN 不复活（无 TTL/不追价）。
        """
        value = reason or None
        if value == self._live_block_reason:
            return False
        previous = self._live_block_reason
        self._live_block_reason = value
        self._live_block_detail = detail
        event_ts = (
            _local_naive(ts) if ts is not None else (self._watermark or datetime.now())
        )
        if value is not None:
            self._cancel_pending_opens(
                value,
                event_ts,
                reason_text=detail or "行情/交易链路不可用，取消未执行的开仓意图",
            )
            self._emit(
                "DATA_GAP",
                ts=event_ts,
                severity="WARNING",
                payload={"reason_code": value, "detail": detail},
                reason=detail or "行情/交易链路不可用，停止新开仓",
            )
        else:
            self._emit(
                "DATA_GAP_RECOVERED",
                ts=event_ts,
                payload={"previous_reason": previous},
                reason="行情/交易链路恢复，重新评估信号",
            )
        return True

    def _cancel_pending_opens(
        self,
        reason: str,
        event_ts: datetime,
        *,
        reason_text: str | None = None,
        symbol: str | None = None,
        contract: str | None = None,
    ) -> None:
        """取消 PENDING OPEN；CLOSE/保护意图保留（设计 §6.3）。

        ``symbol/contract`` 非空时只取消该合约的开仓意图（行情 per 合约
        阻断）；账号级阻断不传，取消全部。
        """
        for intent in list(self._pending.values()):
            if intent.action != "OPEN" or intent.status != "PENDING":
                continue
            if symbol is not None and intent.symbol != symbol:
                continue
            if contract is not None and intent.contract != contract:
                continue
            self._cancel(intent, reason, event_ts)
        if reason_text is not None:
            logger.info(
                "实例 %s 取消未执行 OPEN：%s（%s）",
                self.instance_id,
                reason,
                reason_text,
            )

    def set_external_positions(self, symbols: set[str] | frozenset[str]) -> None:
        """外部/非本策略持仓品种（``adopt_external=false`` 时禁止新开仓）。"""
        self._external_positions = {str(symbol) for symbol in symbols}

    @property
    def rule_ids(self) -> tuple[str, ...]:
        return tuple(self._rules)

    async def evaluate_signal_bar(self, bar: Bar, rule_id: str) -> None:
        """生产 SIM 评估入口；IR 在父进程同步求值（无用户代码）。"""
        self.on_signal_bar(bar, rule_id)

    async def start_code_sandbox(self) -> None:
        """IR 无用户代码，不需要沙箱（supervisor 统一调用同一接口）。"""

    async def stop_code_sandbox(self) -> None:
        """IR 无沙箱资源。"""

    @property
    def sandbox_active(self) -> bool:
        return False

    def rules_for_timeframe(self, timeframe: str) -> tuple[str, ...]:
        """该周期需要评估的规则 id（调用方仍按 symbol 由 on_signal_bar 过滤）。"""
        out: list[str] = []
        for rule_id, rule in self._rules.items():
            if not bool(rule.get("enabled", True)):
                continue
            evaluate_on = rule.get("evaluate_on")
            if isinstance(evaluate_on, list) and timeframe in [
                str(item) for item in evaluate_on
            ]:
                out.append(rule_id)
        return tuple(out)

    # ---- 只读观测 ----
    @property
    def kind(self) -> str:
        return LIVE_KIND_IR

    @property
    def rejected_bar_counts(self) -> dict[str, int]:
        return dict(self._rejected_bars)

    @property
    def last_rejected_bar(self) -> Bar | None:
        return self._last_rejected_bar

    @property
    def ownership_view(self) -> dict[str, OwnershipView]:
        """活动 ownership 只读副本（symbol → view；不返回内部可变对象）。"""
        return _ownership_views(self._ownership)

    @property
    def released_ownership(self) -> tuple[OwnershipView, ...]:
        """本次运行已释放的 ownership（平到 0 后由落库投影标记 released）。"""
        return tuple(self._released_ownership)

    @property
    def intents(self) -> tuple[LiveIntent, ...]:
        return tuple(self._intent_records.values())

    @property
    def pending_intents(self) -> tuple[LiveIntent, ...]:
        return tuple(
            record for record in self._intent_records.values() if record.status == "PENDING"
        )

    def drain_events(self) -> list[IrEvent]:
        """返回自上次 drain 后新增的事件（持久化/时间线投影用）。"""
        events = self._events[self._event_cursor :]
        self._event_cursor = len(self._events)
        return list(events)

    def drain_intents(self) -> list[LiveIntent]:
        """返回自上次 drain 后新增/状态变化的 intent（同 key 只返回最新一次）。"""
        changed: list[LiveIntent] = []
        for key, record in self._intent_records.items():
            revision = self._intent_revisions.get(key, 0)
            if self._intent_delivered.get(key) == revision:
                continue
            changed.append(record)
            self._intent_delivered[key] = revision
        return changed

    # ---- 行情门禁 ----
    def register_bar(self, bar: Bar) -> bool:
        """只接受完整 final bar；provisional/partial/非 final 一律拒绝。"""
        bar = _local_bar(bar)
        reason = bar_rejection_reason(bar)
        if reason is not None:
            self._reject_bar(bar, reason)
            return False
        return super().register_bar(bar)

    def on_signal_bar(self, bar: Bar, rule_id: str) -> None:
        """信号评估前再次门禁，防止外部驱动绕过 ``register_bar``。

        provisional/partial/非 final bar 直接拒绝，不推进 ``_decided`` /
        ``last_bars`` / 条件求值（F-82：forming 只可展示，不可驱动策略）。
        """
        bar = _local_bar(bar)
        reason = bar_rejection_reason(bar)
        if reason is not None:
            self._reject_bar(bar, reason)
            return
        super().on_signal_bar(bar, rule_id)

    def on_execution_bar(self, bar: Bar) -> None:
        """执行撮合前再次门禁：provisional/partial 执行 bar 不得成交。"""
        bar = _local_bar(bar)
        reason = bar_rejection_reason(bar)
        if reason is not None:
            self._reject_bar(bar, reason)
            return
        super().on_execution_bar(bar)

    # ---- 生产 SIM 驱动（C2）----
    def shift_symbol_history(
        self,
        symbol: str,
        *,
        offset: Decimal | None = None,
        factor: Decimal | None = None,
    ) -> int:
        """换月触发：对本品种已注册历史窗口做增量后复权平移（路 A Q3③）。

        - ``_closed`` 内该品种全部周期 bar 平移（差分 += offset / ratio ×
          factor）并打 ``adj=True``（INV-ADJ-2：换月点连续）；
        - ``_series`` 增量指标（ema/atr/rsi/macd 等带状态）按平移后窗口
          **重放重建**——平移跨越换月边界会改变 TR/差分，增量状态不可
          就地修正；
        - ``_last_prices`` 不动（mark-to-market 必须真实价，INV-ADJ-1）；
        - ``_exec_bars`` 只参与执行时点索引（ts），不动。

        返回平移的 bar 数（0 = 无该品种窗口）；调用方负责按事件日志留痕。
        """
        if offset is None and factor is None:
            return 0
        shifted = 0
        for key in list(self._closed):
            closed_symbol, tf = key
            if closed_symbol != symbol:
                continue
            bars = self._closed[key]
            if not bars:
                continue
            new_bars = [_shift_bar(bar, offset=offset, factor=factor) for bar in bars]
            self._closed[key] = new_bars
            shifted += len(new_bars)
            for name, params in self._indicator_specs.get(key, ()):
                series = _IndicatorSeries(name, params, timeframe_minutes(tf))
                window: list[Bar] = []
                for bar in new_bars:
                    window.append(bar)
                    series.append(window)
                self._series[self._series_key(symbol, tf, name, params)] = series
        return shifted

    def seed_history(
        self, bars: Mapping[tuple[str, str], Sequence[Bar]]
    ) -> None:
        """预热历史闭合 bar（只建指标/执行索引，不产生信号或 intent）。

        - 历史 bar 只用于指标窗口与执行窗口索引；不评估条件，避免启动时
          对历史重复开仓；
        - 对仍存在的历史 ``final`` bar 逐根登记（拒绝 provisional/partial）；
        - 记录每个 ``(symbol, tf, rule)`` 的已决策水位，后续同一 bar 重放
          不会再次决策。
        """
        last_close: datetime | None = None
        last_bar_ts: dict[tuple[str, str], datetime] = {}
        for (symbol, tf), items in bars.items():
            for raw_bar in items:
                bar = _local_bar(raw_bar)
                if bar_rejection_reason(bar) is not None:
                    continue
                super().register_bar(bar)
                previous_bar_ts = last_bar_ts.get((symbol, tf))
                if previous_bar_ts is None or bar.ts > previous_bar_ts:
                    last_bar_ts[(symbol, tf)] = bar.ts
                close_ts = _bar_close_ts(bar)
                if last_close is None or close_ts > last_close:
                    last_close = close_ts
        for rule_id, rule in self._rules.items():
            evaluate_on = rule.get("evaluate_on")
            if not isinstance(evaluate_on, list):
                continue
            symbols_value = rule.get("symbols")
            symbols = (
                [str(item) for item in symbols_value]
                if isinstance(symbols_value, list)
                else self._symbols
            )
            for symbol in symbols:
                for tf in [str(item) for item in evaluate_on]:
                    bar_ts = last_bar_ts.get((symbol, tf))
                    if bar_ts is None:
                        continue
                    key = (symbol, tf, rule_id)
                    previous = self._decided.get(key)
                    if previous is None or bar_ts > previous:
                        self._decided[key] = bar_ts
                    state = self._states.get(
                        self._state_key(symbol, rule_id)
                    ) or self._new_state(rule, symbol, rule_id)
                    state.last_bars[tf] = bar_ts
                    state.last_evaluated_by_tf[tf] = bar_ts
        if last_close is not None and (
            self._watermark is None or last_close > self._watermark
        ):
            self._watermark = last_close

    def advance_to(self, event_ts: datetime) -> None:
        """live 水位：缺执行 bar 时立即取消，但在执行 bar 收盘事件上留窗口。

        与回测不同，生产 SIM 的执行 bar 在收盘后才送到；``event_ts`` 等于
        ``execution_open_ts + 执行周期`` 时说明当前事件正是该执行 bar，不能
        在 ``execution_window`` 之前取消。严格的单根窗口由调用方先执行窗口、
        再推进水位保证；这里只在越过 deadline 后取消。
        """
        if not self._live:
            super().advance_to(event_ts)
            return
        event_ts = _local_naive(event_ts)
        if self._watermark is None or event_ts > self._watermark:
            self._watermark = event_ts
        for intent in list(self._pending.values()):
            if intent.status != "PENDING":
                continue
            deadline = intent.execution_open_ts + timedelta(minutes=self._exec_minutes)
            if deadline >= event_ts:
                continue
            self._cancel(intent, "EXECUTION_BAR_MISSING", event_ts)

    def _next_execution_open(
        self,
        symbol: str,
        signal_close_ts: datetime,
        signal_timeframe: str | None = None,
    ) -> datetime | None:
        """先查真实 bar 序列；live 超出历史后按交易 session 预测下一根开盘。

        C5 P0：1m→1m 时 ``signal_close_ts`` 本身就是紧邻下一根执行 bar 的
        开盘，必须用 ``>=``/``inclusive``；严格 ``>`` 会跳过一根到
        ``bar.ts+2m``。跨周期与 3m→3m 保持原严格 ``>`` 口径。
        """
        opens = self._exec_open_ts.get(symbol) or []
        immediate_next_bar = signal_timeframe == self._execution_tf == "1m"
        index = (
            bisect_left(opens, signal_close_ts)
            if immediate_next_bar
            else bisect_right(opens, signal_close_ts)
        )
        if index < len(opens):
            return opens[index]
        if not self._live:
            return None
        return next_interval_open(
            symbol,
            signal_close_ts,
            self._exec_minutes,
            inclusive=immediate_next_bar,
        )

    def execution_window(self, bar: Bar) -> tuple[LiveIntent, ...]:
        """把本根执行 bar 的 PENDING intent 交给 trade_gateway（不撮合）。

        只接受完整 final 且非 provisional/partial 的执行 bar；同一个
        ``(symbol, ts)`` 只处理一次。执行前再次校验数据缺口/归属/行情可交易
        性，异常立即 ``CANCELLED`` 且不产生 OrderCommand（无 TTL/不追价）。

        返回已完成 PENDING→EXECUTING 转换、应由调用方**先落库再发布**
        ``trade.order`` 的 intent 快照。
        """
        reason = bar_rejection_reason(bar)
        if reason is not None:
            self._reject_bar(bar, reason)
            return ()
        tf = _TF_BY_MINUTES.get(bar.interval_minutes)
        if tf != self._execution_tf or bar.symbol not in self._symbols:
            return ()
        bar_key = (bar.symbol, bar.ts)
        if bar_key in self._live_exec_seen:
            return ()
        self._live_exec_seen.add(bar_key)
        self._exec_bar_index[bar.symbol] = (
            self._exec_bar_index.get(bar.symbol, 0) + 1
        )
        handed: list[LiveIntent] = []
        for intent in list(self._pending.values()):
            if intent.symbol != bar.symbol or intent.status != "PENDING":
                continue
            if intent.execution_open_ts < bar.ts:
                self._cancel(intent, "EXECUTION_BAR_MISSING", _bar_close_ts(bar))
                continue
            if intent.execution_open_ts != bar.ts:
                continue
            if bar.ts < intent.signal_bar_close_ts:
                self._cancel(intent, "EXECUTION_BEFORE_SIGNAL", _bar_close_ts(bar))
                continue
            blocked = self._execution_blocked_reason(intent, bar)
            if blocked is not None:
                self._cancel(intent, blocked, _bar_close_ts(bar))
                continue
            intent.status = "EXECUTING"
            self._drop_pending(intent)
            self._emit(
                "INTENT_EXECUTING",
                ts=_bar_close_ts(bar),
                bar_close_ts=_bar_close_ts(bar),
                symbol=intent.symbol,
                rule_id=intent.rule_id,
                timeframe=intent.signal_timeframe,
                intent=intent,
                payload={
                    "action": intent.action,
                    "direction": intent.direction,
                    "quantity": str(intent.quantity),
                    "limit_price": str(bar.open),
                    "execution_open_ts": bar.ts,
                    "execution_price_source": "execution_bar_open",
                    "intent_key": intent.intent_key,
                },
                reason=intent.reason,
            )
            record = self._intent_records.get(intent.intent_key)
            if record is not None:
                handed.append(record)
        return tuple(handed)

    def _execution_blocked_reason(self, intent: IrIntent, bar: Bar) -> str | None:
        """执行前校验（与 B8-B ``_execute_intent`` 同口径，不做撮合）。"""
        if intent.symbol in self._rolling_symbols:
            return ROLL_IN_PROGRESS
        if Decimal(bar.volume) <= ZERO or Decimal(bar.open) <= ZERO:
            return "MARKET_NOT_TRADABLE"
        if (
            Decimal(bar.high) <= ZERO
            or Decimal(bar.low) <= ZERO
            or Decimal(bar.close) <= ZERO
            or Decimal(bar.high) < Decimal(bar.low)
        ):
            return "MARKET_ABNORMAL"
        if intent.action == "OPEN":
            blocked = self._quote_block_reason(intent.symbol, intent.contract)
            if blocked is not None:
                return blocked
            bar_blocked = self._bar_blocked.get(str(intent.symbol))
            if bar_blocked is not None:
                return bar_blocked
            state = self._states.get(self._state_key(intent.symbol, intent.rule_id))
            if state is not None and state.data_gap:
                return "DATA_GAP"
            if (
                intent.symbol in self._external_positions
                and intent.symbol not in self._ownership
            ):
                return "EXTERNAL_POSITION_BLOCKED"
            if intent.symbol in self._ownership:
                return "POSITION_HELD_BLOCKED"
            if self._active_execution_open(intent.symbol) is not None:
                return "POSITION_HELD_BLOCKED"
            return None
        ownership = self._ownership.get(intent.symbol)
        if (
            ownership is None
            or ownership.rule_id != intent.rule_id
            or ownership.direction != intent.direction
        ):
            return "NO_POSITION"
        if self._active_close_intent(
            intent.symbol, exclude_key=intent.intent_key
        ) is not None:
            # 执行前二次预检：创建后若出现更早的活动 CLOSE（含 UNKNOWN），
            # 本条不得再发单，避免同 (instance,symbol,CLOSE,account) 重复平仓。
            return CLOSE_IN_FLIGHT
        return None

    def _active_close_intent(
        self, symbol: str, *, exclude_key: str | None = None
    ) -> IrIntent | None:
        """同 symbol 已有活动 CLOSE intent（PENDING/EXECUTING/UNKNOWN）。

        与 ``uq_strategy_intent_active`` 的 ``(instance,symbol,action,account)``
        口径一致：单实例绑定单账号，account 维度由实例固定。``exclude_key``
        用于执行窗口排除自身。
        """
        for record in self._intent_objects.values():
            if record.symbol != symbol or record.action != "CLOSE":
                continue
            if record.status not in ACTIVE_INTENT_STATUSES:
                continue
            if exclude_key is not None and record.intent_key == exclude_key:
                continue
            return record
        return None

    def _active_execution_open(self, symbol: str) -> IrIntent | None:
        """同 symbol 是否已有 EXECUTING/UNKNOWN 的 OPEN（防重复开仓）。"""
        for record in self._intent_objects.values():
            if (
                record.symbol == symbol
                and record.action == "OPEN"
                and record.status in ("EXECUTING", "UNKNOWN")
            ):
                return record
        return None

    def _create_intent(
        self,
        *,
        action: str,
        direction: str,
        quantity: Decimal,
        symbol: str,
        rule_id: str,
        bar: Bar,
        tf: str,
        event_ts: datetime,
        reason: str | None,
        stop: dict[str, object] | None = None,
        take_profit: dict[str, object] | None = None,
        contract: str | None = None,
    ) -> None:
        """SIM/实盘禁止 ``{symbol}9999`` 占位报单：无合约一律 fail-closed。

        回测仍用 9999 虚拟主力匹配历史 bar；live 发单必须带真实合约，
        空 contract 时拒绝创建 intent 并告警（SHFE 平仓尤其不能伪造成交）。
        ``contract`` 用于换月后的 CLOSE：平仓报单必须指向 ownership 所在
        合约，不能跟随新主力信号 bar。
        """
        report_contract = str(contract or bar.contract or "").strip()
        if not report_contract:
            self._emit(
                "INTENT_REJECTED",
                ts=event_ts,
                bar_close_ts=event_ts,
                symbol=symbol,
                rule_id=rule_id,
                timeframe=tf,
                severity="WARNING",
                payload={
                    "action": action,
                    "error_code": "CONTRACT_MISSING",
                },
                reason="行情缺少合约代码，禁止用 9999 占位报单",
            )
            return
        # CTP-C：LIVE 活动 OPEN 必须能标注 bar 来源（CTP/TQ 回退）。选源器
        # 未登记即拒绝创建，绝不把 NULL bar_source 落库（设计 §7.2）。
        # CLOSE/保护性减仓不受此门禁影响。
        if (
            action == "OPEN"
            and self.live_mode
            and self._bar_sources.get((symbol, tf, bar.ts)) is None
        ):
            self._emit(
                "INTENT_REJECTED",
                ts=event_ts,
                bar_close_ts=event_ts,
                symbol=symbol,
                rule_id=rule_id,
                timeframe=tf,
                severity="WARNING",
                payload={"action": "OPEN", "error_code": BAR_SOURCE_MISSING},
                reason="LIVE 开仓 intent 缺少 bar 来源（CTP/TQ 未登记），拒绝创建",
            )
            return
        super()._create_intent(
            action=action,
            direction=direction,
            quantity=quantity,
            symbol=symbol,
            rule_id=rule_id,
            bar=bar,
            tf=tf,
            event_ts=event_ts,
            reason=reason,
            stop=stop,
            take_profit=take_profit,
            contract=report_contract,
        )

    def apply_execution_fill(
        self,
        intent_key: str,
        *,
        quantity: Decimal,
        ts: datetime,
        complete: bool = True,
        order_id: str | None = None,
    ) -> LiveIntent | None:
        """成交回执：按累计成交量幂等更新 intent 与 ownership。

        ``quantity`` 是订单累计成交量（trade.order.status.filled）；同一回执
        重投不会重复增加归属。OPEN 首次成交建立 ownership；CLOSE 平到 0
        立即释放（FLAT）。未完成成交保持 ``EXECUTING``，继续等待回执；
        ``UNKNOWN``（超时未确认）仍接受迟到成交回填，不丢失真实成交。

        **终态后迟到成交**（C2）：intent 已 EXECUTED/CANCELLED/REJECTED 时仍
        接受按 order_id 的回填（只改 ownership，不改 intent 终态），并记录
        ``LateFill`` 供调用方写审计/风险；``_executed_qty`` 单调去重，重复
        回执不会重复回填。
        """
        intent = self._intent_objects.get(intent_key)
        if intent is None:
            return self._intent_records.get(intent_key)
        late = intent.status in TERMINAL_INTENT_STATUSES
        if not late and intent.status not in ("PENDING", "EXECUTING", "UNKNOWN"):
            return self._intent_records.get(intent_key)
        if not late:
            self._order_ack_at[intent_key] = ts
        cumulative = Decimal(quantity)
        if cumulative < ZERO:
            return self._intent_records.get(intent_key)
        previous = self._executed_qty.get(intent_key, ZERO)
        delta = cumulative - previous
        if delta < ZERO:
            delta = ZERO
        terminal = (not late) and (complete or cumulative >= intent.quantity)
        if not late:
            intent.status = "EXECUTED" if terminal else "EXECUTING"
        if delta > ZERO:
            applied = self._apply_ownership_delta(
                intent, delta=delta, ts=ts, late=late
            )
            # 迟到路径把未应用的缺口也推进水位：缺口已发风险事件，重复回执
            # 不得再次告警/重复记账。
            self._executed_qty[intent_key] = (
                max(previous + applied, cumulative)
                if late
                else previous + delta
            )
            if applied > ZERO:
                self._emit(
                    "INTENT_EXECUTED",
                    ts=ts,
                    bar_close_ts=ts,
                    symbol=intent.symbol,
                    rule_id=intent.rule_id,
                    timeframe=intent.signal_timeframe,
                    intent=intent,
                    severity="WARNING" if late else "INFO",
                    payload={
                        "action": intent.action,
                        "quantity": str(applied),
                        "cumulative_quantity": str(cumulative),
                        "execution_price_source": "gateway_fill",
                        "late_fill": late,
                        "order_id": order_id,
                    },
                    reason=(
                        "intent 终态后的迟到成交已回填 ownership，需对账确认"
                        if late
                        else intent.reason
                    ),
                )
            if late:
                self._late_fills.append(
                    LateFill(
                        intent_key=intent_key,
                        order_id=order_id,
                        action=intent.action,
                        symbol=intent.symbol,
                        delta=delta,
                        cumulative=cumulative,
                        ts=ts,
                    )
                )
        if terminal:
            self._drop_pending(intent)
        # 无论是否新增成交都刷新快照（重复 FILLED / 状态推进也要可落库）。
        previous_record = self._intent_records.get(intent_key)
        record = LiveIntent.from_ir(
            intent,
            instance_id=self.instance_id,
            account_id=self.spec.account_id,
            cancel_reason=previous_record.cancel_reason if previous_record else None,
            error_code=previous_record.error_code if previous_record else None,
            order_ids=self._order_ids_text(intent_key),
        )
        self._intent_records[intent.intent_key] = record
        self._intent_revisions[intent.intent_key] = (
            self._intent_revisions.get(intent.intent_key, 0) + 1
        )
        return self._intent_records.get(intent_key)

    def _apply_ownership_delta(
        self, intent: IrIntent, *, delta: Decimal, ts: datetime, late: bool
    ) -> Decimal:
        """把本笔新增成交应用到 ownership；返回实际应用量。

        迟到开仓若 ownership 已属于其它 rule，不覆盖（否则会偷走别人的持仓
        归属），只发风险事件；迟到平仓若 ownership 已释放，按缺口发风险事件，
        不制造负持仓，也不反向修改已终结的 intent。
        """
        if intent.action == "OPEN":
            ownership = self._ownership.get(intent.symbol)
            if ownership is not None and ownership.rule_id != intent.rule_id:
                self._emit(
                    "LATE_FILL_OWNERSHIP_CONFLICT",
                    ts=ts,
                    bar_close_ts=ts,
                    symbol=intent.symbol,
                    rule_id=intent.rule_id,
                    timeframe=intent.signal_timeframe,
                    intent=intent,
                    severity="ERROR",
                    payload={
                        "owner_rule": ownership.rule_id,
                        "quantity": str(delta),
                        "order_ids": self._order_ids_text(intent.intent_key),
                    },
                    reason="迟到成交的开仓归属与现有 owner 冲突，未覆盖，需人工对账",
                )
                return ZERO
            if ownership is None:
                self._ownership[intent.symbol] = IrOwnership(
                    rule_id=intent.rule_id,
                    contract=intent.contract,
                    direction=intent.direction,
                    opened_qty=delta,
                    remaining_qty=delta,
                    acquired_at=ts,
                )
                self._emit(
                    "OWNERSHIP_ACQUIRED",
                    ts=ts,
                    bar_close_ts=ts,
                    symbol=intent.symbol,
                    rule_id=intent.rule_id,
                    timeframe=intent.signal_timeframe,
                    intent=intent,
                    payload={
                        "contract": intent.contract,
                        "direction": intent.direction,
                        "quantity": str(delta),
                        "execution_price_source": "gateway_fill",
                    },
                    reason=intent.reason,
                )
            else:
                ownership.opened_qty += delta
                ownership.remaining_qty += delta
            return delta

        ownership = self._ownership.get(intent.symbol)
        if ownership is None or ownership.rule_id != intent.rule_id:
            if late:
                self._emit(
                    "LATE_FILL_POSITION_MISSING",
                    ts=ts,
                    bar_close_ts=ts,
                    symbol=intent.symbol,
                    rule_id=intent.rule_id,
                    timeframe=intent.signal_timeframe,
                    intent=intent,
                    severity="ERROR",
                    payload={
                        "quantity": str(delta),
                        "order_ids": self._order_ids_text(intent.intent_key),
                    },
                    reason="迟到平仓成交到达时已无本规则归属，需人工对账",
                )
                return ZERO
            self._cancel(intent, "NO_POSITION", ts)
            return ZERO
        close_qty = min(delta, ownership.remaining_qty)
        if close_qty <= ZERO:
            if late:
                self._emit(
                    "LATE_FILL_POSITION_MISSING",
                    ts=ts,
                    bar_close_ts=ts,
                    symbol=intent.symbol,
                    rule_id=intent.rule_id,
                    timeframe=intent.signal_timeframe,
                    intent=intent,
                    severity="ERROR",
                    payload={"quantity": str(delta)},
                    reason="迟到平仓成交量超出剩余归属，需人工对账",
                )
            return ZERO
        ownership.remaining_qty -= close_qty
        if ownership.remaining_qty <= ZERO:
            ownership.remaining_qty = ZERO
            ownership.released_at = ts
            ownership.release_reason = "FLAT"
            released = OwnershipView(
                symbol=intent.symbol,
                contract=ownership.contract,
                rule_id=ownership.rule_id,
                direction=ownership.direction,
                opened_qty=ownership.opened_qty,
                remaining_qty=ZERO,
                acquired_at=ownership.acquired_at,
            )
            self._released_ownership.append(released)
            self._ownership.pop(intent.symbol, None)
            self._emit(
                "OWNERSHIP_RELEASED",
                ts=ts,
                bar_close_ts=ts,
                symbol=intent.symbol,
                rule_id=intent.rule_id,
                timeframe=intent.signal_timeframe,
                intent=intent,
                payload={
                    "release_reason": "FLAT",
                    "contract": intent.contract,
                },
                reason="平到 0 释放归属",
            )
        return close_qty

    def apply_external_close_fill(
        self,
        symbol: str,
        quantity: Decimal,
        *,
        ts: datetime,
        order_id: str,
        filled_quantity: Decimal | None = None,
        trade_id: str | None = None,
        account_id: int | None = None,
    ) -> bool:
        """外部/手工平仓成交（未知 order_id）按 symbol 减少归属。

        只减不增：无归属或非正数量直接返回 ``False``（不制造负持仓、不发假
        事件）；成交大于剩余归属时截断到剩余量，平到 0 时以 ``FLAT`` 释放并
        写 ``OWNERSHIP_RELEASED``，部分平仓写 ``OWNERSHIP_REDUCED`` 保证
        seq/version 前进且可观测。

        去重：优先按 ``filled_quantity``（订单累计量）+ ``order_id`` 只应用
        增量；累计量缺失时按 ``trade_id``（缺失退回 ``order_id``）去重。
        ``account_id`` 已由调用方 fail-closed 校验；这里再做一次防御，绑定
        账号存在时缺失或不一致都拒绝。返回是否有归属变化（调用方据此 flush）。
        """
        bound = self.spec.account_id
        if bound is not None:
            if account_id is None:
                return False
            try:
                if int(account_id) != int(bound):
                    return False
            except (TypeError, ValueError):
                return False
        ownership = self._ownership.get(str(symbol))
        qty = Decimal(quantity)
        if ownership is None or qty <= ZERO:
            return False
        delta = self._external_close.next_delta(
            order_id=order_id,
            quantity=qty,
            filled_quantity=filled_quantity,
            trade_id=trade_id,
        )
        if delta <= ZERO:
            return False
        previous = ownership.remaining_qty
        applied = min(delta, previous)
        if applied <= ZERO:
            return False
        ownership.remaining_qty = previous - applied
        if ownership.remaining_qty > ZERO:
            self._emit(
                "OWNERSHIP_REDUCED",
                ts=ts,
                bar_close_ts=ts,
                symbol=str(symbol),
                rule_id=ownership.rule_id,
                timeframe=self._execution_tf,
                payload={
                    "contract": ownership.contract,
                    "external": True,
                    "order_id": order_id,
                    "trade_id": trade_id,
                    "quantity": str(applied),
                    "remaining_before": str(previous),
                    "remaining_after": str(ownership.remaining_qty),
                },
                reason="外部/手工平仓成交，减少归属",
            )
            return True
        ownership.remaining_qty = ZERO
        ownership.released_at = ts
        ownership.release_reason = "FLAT"
        self._released_ownership.append(
            OwnershipView(
                symbol=str(symbol),
                contract=ownership.contract,
                rule_id=ownership.rule_id,
                direction=ownership.direction,
                opened_qty=ownership.opened_qty,
                remaining_qty=ZERO,
                acquired_at=ownership.acquired_at,
            )
        )
        self._ownership.pop(str(symbol), None)
        self._emit(
            "OWNERSHIP_RELEASED",
            ts=ts,
            bar_close_ts=ts,
            symbol=str(symbol),
            rule_id=ownership.rule_id,
            timeframe=self._execution_tf,
            payload={
                "release_reason": "FLAT",
                "contract": ownership.contract,
                "external": True,
                "order_id": order_id,
                "trade_id": trade_id,
                "quantity": str(applied),
                "remaining_before": str(previous),
                "remaining_after": str(ZERO),
            },
            reason="外部/手工平仓成交平到 0，释放归属",
        )
        return True

    # ---- C2 订单回执（order_id 维度）----
    def attach_order(
        self, intent_key: str, order_id: str, *, ts: datetime
    ) -> LiveIntent | None:
        """登记 ``order_id → intent``（发布后立即调用，先落库再等回执）。"""
        intent = self._intent_objects.get(intent_key)
        if intent is None:
            return self._intent_records.get(intent_key)
        legs = self._order_legs.setdefault(intent_key, _OrderLegs())
        if legs.attach(order_id):
            self._order_intent[order_id] = intent_key
        self._order_ack_at[intent_key] = ts
        record = self._intent_records.get(intent_key)
        if record is not None:
            record = replace(record, order_ids=self._order_ids_text(intent_key))
            self._intent_records[intent_key] = record
            self._intent_revisions[intent_key] = (
                self._intent_revisions.get(intent_key, 0) + 1
            )
        return self._intent_records.get(intent_key)

    def order_intent_key(self, order_id: str) -> str | None:
        """``trade.fill.order_id`` → intent_key；未登记返回 None（不猜）。"""
        return self._order_intent.get(order_id)

    def apply_order_fill(
        self,
        intent_key: str,
        *,
        order_id: str,
        cumulative: Decimal,
        ts: datetime,
        complete: bool = False,
    ) -> LiveIntent | None:
        """按订单累计成交量回填；多腿报单先聚合到 intent 再应用。

        ``trade.fill.filled_quantity`` 是**该订单**累计量，而一个 intent 可能
        拆成平昨/平今两条订单；直接拿单腿累计当 intent 累计会少算另一腿。
        未登记的 order_id 不猜（返回原记录）。
        """
        legs = self._order_legs.get(intent_key)
        if legs is None or order_id not in legs.orders:
            return self._intent_records.get(intent_key)
        legs.set_filled(order_id, Decimal(cumulative))
        return self.apply_execution_fill(
            intent_key,
            quantity=legs.total(),
            ts=ts,
            complete=complete,
            order_id=order_id,
        )

    def apply_order_terminal(
        self,
        intent_key: str,
        *,
        status: str,
        cumulative: Decimal,
        ts: datetime,
        order_id: str | None = None,
        reason: str | None = None,
    ) -> LiveIntent | None:
        """订单终态回执：按腿记录终态，只有全部已下发腿终态才收敛 intent。

        单腿 CANCELLED/REJECTED 不再直接终结整个 intent（SHFE 平仓两腿可能
        一腿拒一腿成交）；无 ``order_id`` 的回执不按 intent 累计，只把
        EXECUTING 标 UNKNOWN，等待 ``trade.fill``/对账。``reason`` 仅用于
        全腿拒单收敛时保留柜台错误码（不改变状态机）。
        """
        normalized = str(status).upper()
        intent = self._intent_objects.get(intent_key)
        if intent is None:
            return self._intent_records.get(intent_key)
        legs = self._order_legs.get(intent_key)
        if not order_id or legs is None or order_id not in legs.orders:
            return self._mark_ack_without_order_id(intent, ts)
        if normalized == "FILLED" and Decimal(cumulative) <= ZERO:
            # FILLED 但缺累计成交量：不记该腿终态，避免把在途腿误判为
            # “全部终态且无仓”而提前终结；等 trade.fill/超时 UNKNOWN。
            return self._intent_records.get(intent_key)

        legs.set_filled(order_id, Decimal(cumulative))
        legs.mark_terminal(order_id, normalized)
        record = self.apply_execution_fill(
            intent_key,
            quantity=legs.total(),
            ts=ts,
            complete=False,
            order_id=order_id,
        )
        intent = self._intent_objects.get(intent_key)
        if intent is None or intent.status in TERMINAL_INTENT_STATUSES:
            # 累计量已满足或被并发回执终结：不再二次收敛。
            return record
        if not legs.all_terminal():
            # 还有腿在途：保持 EXECUTING/UNKNOWN，等下一腿终态。
            return record
        total = legs.total()
        if total >= intent.quantity:
            return record
        if total <= ZERO and legs.all_rejected():
            return self.apply_execution_reject(
                intent_key, reason=reason or "ORDER_REJECTED", ts=ts
            )
        return self._finish_unfilled(intent, "ORDER_CANCELLED", ts)

    def _mark_ack_without_order_id(
        self, intent: IrIntent, ts: datetime
    ) -> LiveIntent | None:
        """无 order_id 的状态回执：不累计成交，标 UNKNOWN 等待对账。"""
        if intent.status != "EXECUTING":
            return self._intent_records.get(intent.intent_key)
        intent.status = "UNKNOWN"
        self._emit(
            "INTENT_UNKNOWN",
            ts=ts,
            bar_close_ts=ts,
            symbol=intent.symbol,
            rule_id=intent.rule_id,
            timeframe=intent.signal_timeframe,
            severity="WARNING",
            intent=intent,
            payload={
                "action": intent.action,
                "reason": "ORDER_STATUS_WITHOUT_ORDER_ID",
                "order_ids": self._order_ids_text(intent.intent_key),
            },
            reason="订单状态回执缺少 order_id，不按 intent 累计成交，等待 trade.fill/对账",
        )
        return self._intent_records.get(intent.intent_key)

    def drain_late_fills(self) -> list[LateFill]:
        """取出并清空迟到位回填记录（调用方写 audit/risk，不重复）。"""
        items = list(self._late_fills)
        self._late_fills.clear()
        return items

    def cancel_execution(
        self, intent_key: str, reason: str, *, ts: datetime
    ) -> LiveIntent | None:
        """报单前 fail-closed 取消（未发出任何订单）：EXECUTING → CANCELLED。"""
        intent = self._intent_objects.get(intent_key)
        if intent is None:
            return self._intent_records.get(intent_key)
        if intent.status not in ("PENDING", "EXECUTING", "UNKNOWN"):
            return self._intent_records.get(intent_key)
        intent.status = "CANCELLED"
        self._drop_pending(intent)
        self._emit(
            "INTENT_CANCELLED",
            ts=ts,
            bar_close_ts=ts,
            symbol=intent.symbol,
            rule_id=intent.rule_id,
            timeframe=intent.signal_timeframe,
            severity="WARNING",
            intent=intent,
            payload={
                "action": intent.action,
                "cancel_reason": reason,
                "execution_open_ts": intent.execution_open_ts,
            },
            reason=reason,
        )
        return self._intent_records.get(intent_key)

    def expire_order_acks(
        self, now: datetime, timeout_seconds: float
    ) -> tuple[LiveIntent, ...]:
        """EXECUTING 超过确认时限 → UNKNOWN（不再永久 EXECUTING）。

        LIMIT 挂单可能长期不成交；超时只把 intent 标为 UNKNOWN 并记录事件，
        不伪造成交、不释放 ownership。UNKNOWN 仍阻止重复开仓，迟到成交
        回执仍可推进为 EXECUTED。
        """
        expired: list[LiveIntent] = []
        for intent_key, intent in list(self._intent_objects.items()):
            if intent.status != "EXECUTING":
                continue
            since = self._order_ack_at.get(intent_key)
            if since is None or (now - since).total_seconds() < timeout_seconds:
                continue
            intent.status = "UNKNOWN"
            self._emit(
                "INTENT_UNKNOWN",
                ts=now,
                bar_close_ts=now,
                symbol=intent.symbol,
                rule_id=intent.rule_id,
                timeframe=intent.signal_timeframe,
                severity="WARNING",
                intent=intent,
                payload={
                    "action": intent.action,
                    "reason": "ORDER_ACK_TIMEOUT",
                    "timeout_seconds": timeout_seconds,
                    "order_ids": self._order_ids_text(intent_key),
                },
                reason="订单确认超时，状态置 UNKNOWN（等待迟到成交/人工核对）",
            )
            record = self._intent_records.get(intent_key)
            if record is not None:
                expired.append(record)
        return tuple(expired)

    def _finish_unfilled(
        self, intent: IrIntent, reason: str, ts: datetime
    ) -> LiveIntent | None:
        """部分成交/未成交订单被撤/拒后的终态：已成交部分保留，intent 终结。"""
        if intent.status in ("EXECUTED", "CANCELLED", "REJECTED", "SUPERSEDED"):
            return self._intent_records.get(intent.intent_key)
        intent.status = "CANCELLED"
        self._drop_pending(intent)
        self._emit(
            "INTENT_CANCELLED",
            ts=ts,
            bar_close_ts=ts,
            symbol=intent.symbol,
            rule_id=intent.rule_id,
            timeframe=intent.signal_timeframe,
            severity="WARNING",
            intent=intent,
            payload={
                "action": intent.action,
                "cancel_reason": reason,
                "execution_open_ts": intent.execution_open_ts,
            },
            reason=reason,
        )
        return self._intent_records.get(intent.intent_key)

    def _order_ids_text(self, intent_key: str) -> str | None:
        legs = self._order_legs.get(intent_key)
        return ",".join(legs.orders) if legs and legs.orders else None

    def apply_execution_reject(
        self, intent_key: str, *, reason: str, ts: datetime
    ) -> LiveIntent | None:
        """柜台/风控拒绝：intent → REJECTED，写状态事件（不重试）。"""
        intent = self._intent_objects.get(intent_key)
        if intent is None:
            return self._intent_records.get(intent_key)
        if intent.status not in ("PENDING", "EXECUTING", "UNKNOWN"):
            return self._intent_records.get(intent_key)
        intent.status = "REJECTED"
        self._drop_pending(intent)
        self._emit(
            "INTENT_REJECTED",
            ts=ts,
            bar_close_ts=ts,
            symbol=intent.symbol,
            rule_id=intent.rule_id,
            timeframe=intent.signal_timeframe,
            severity="WARNING",
            intent=intent,
            payload={
                "action": intent.action,
                "error_code": reason,
                "intent_key": intent.intent_key,
            },
            reason=reason,
        )
        return self._intent_records.get(intent_key)

    def _reject_bar(self, bar: Bar, reason: str) -> None:
        self._rejected_bars[reason] = self._rejected_bars.get(reason, 0) + 1
        self._last_rejected_bar = bar

    def _execute_trade_action(
        self,
        action: dict[str, object],
        state: _RuleState,
        rule: dict[str, object],
        symbol: str,
        bar: Bar,
        tf: str,
        event_ts: datetime,
    ) -> bool:
        """恢复/实盘保护：OPEN 防重复开仓，CLOSE 防重复平仓。

        同 (instance, symbol, CLOSE, account) 已有 PENDING/EXECUTING/UNKNOWN
        时不再创建新 CLOSE：``create`` 会 SUPERSEDE 同规则旧 intent（哪怕它
        已 EXECUTING），随后再报单就会重复平仓；活动唯一索引冲突只是最后
        一道兜底。阻断事件用 ``CLOSE_IN_FLIGHT``，保留原 intent 继续收敛。
        """
        if str(action.get("type") or "") == "CLOSE":
            active_close = self._active_close_intent(symbol)
            if active_close is not None:
                self._emit(
                    CLOSE_IN_FLIGHT,
                    ts=event_ts,
                    bar_close_ts=event_ts,
                    symbol=symbol,
                    rule_id=str(rule["id"]),
                    timeframe=tf,
                    severity="WARNING",
                    payload={
                        "action": "CLOSE",
                        "owner_rule": active_close.rule_id,
                        "owner_intent_key": active_close.intent_key,
                        "owner_status": active_close.status,
                    },
                    reason="同品种已有活动平仓 intent，不重复平仓",
                )
                return True
        if str(action.get("type") or "") == "OPEN":
            blocked = self._quote_block_reason(symbol, str(bar.contract or ""))
            if blocked is not None:
                self._emit(
                    "INTENT_REJECTED",
                    ts=event_ts,
                    bar_close_ts=event_ts,
                    symbol=symbol,
                    rule_id=str(rule["id"]),
                    timeframe=tf,
                    severity="WARNING",
                    payload={
                        "action": "OPEN",
                        "error_code": "LIVE_FEED_UNAVAILABLE",
                        "reason_code": blocked,
                        "detail": self._live_block_detail
                        if self._live_block_reason is not None
                        else self._quote_blocked_detail.get(
                            (symbol, str(bar.contract or ""))
                        ),
                    },
                    reason="行情/交易链路不可用，只允许减仓/保护，禁止新开仓",
                )
                return True
            if self._recovering or self._draining:
                error_code = (
                    "RECOVERY_OPEN_BLOCKED"
                    if self._recovering
                    else "DRAINING_OPEN_BLOCKED"
                )
                reason_text = (
                    "恢复模式只允许保护性平仓，禁止新开仓"
                    if self._recovering
                    else "实例正在 DRAINING，只允许减仓/保护，禁止新开仓"
                )
                self._emit(
                    "INTENT_REJECTED",
                    ts=event_ts,
                    bar_close_ts=event_ts,
                    symbol=symbol,
                    rule_id=str(rule["id"]),
                    timeframe=tf,
                    severity="WARNING",
                    payload={"action": "OPEN", "error_code": error_code},
                    reason=reason_text,
                )
                return True
            if symbol in self._external_positions and symbol not in self._ownership:
                self._emit(
                    "EXTERNAL_POSITION_BLOCKED",
                    ts=event_ts,
                    bar_close_ts=event_ts,
                    symbol=symbol,
                    rule_id=str(rule["id"]),
                    timeframe=tf,
                    severity="WARNING",
                    payload={"symbol": symbol},
                    reason="外部持仓默认不接管（adopt_external=false），禁止新开仓",
                )
                return True
            active = self._active_execution_open(symbol)
            if active is not None:
                self._emit(
                    "POSITION_HELD_BLOCKED",
                    ts=event_ts,
                    bar_close_ts=event_ts,
                    symbol=symbol,
                    rule_id=str(rule["id"]),
                    timeframe=tf,
                    payload={
                        "owner_rule": active.rule_id,
                        "owner_intent_key": active.intent_key,
                        "owner_status": active.status,
                    },
                    reason="同品种已有执行中的 OPEN intent，不重复开仓",
                )
                return True
        return super()._execute_trade_action(action, state, rule, symbol, bar, tf, event_ts)

    # ---- 原 C1 恢复/回调 ----

    def _emit(
        self,
        event_type: str,
        *,
        ts: datetime,
        bar_close_ts: datetime | None = None,
        symbol: str | None = None,
        rule_id: str | None = None,
        timeframe: str | None = None,
        severity: str = "INFO",
        payload: dict[str, object] | None = None,
        reason: str | None = None,
        intent: IrIntent | None = None,
    ) -> None:
        super()._emit(
            event_type,
            ts=ts,
            bar_close_ts=bar_close_ts,
            symbol=symbol,
            rule_id=rule_id,
            timeframe=timeframe,
            severity=severity,
            payload=payload,
            reason=reason,
            intent=intent,
        )
        if intent is None:
            return
        self._intent_objects[intent.intent_key] = intent
        cancel_reason = None
        error_code = None
        if payload:
            if event_type == "INTENT_CANCELLED" and payload.get("cancel_reason"):
                cancel_reason = str(payload["cancel_reason"])
            if event_type == "INTENT_REJECTED" and payload.get("error_code"):
                error_code = str(payload["error_code"])
        record = LiveIntent.from_ir(
            intent,
            instance_id=self.instance_id,
            account_id=self.spec.account_id,
            cancel_reason=cancel_reason,
            error_code=error_code,
            order_ids=self._order_ids_text(intent.intent_key),
        )
        self._intent_records[record.intent_key] = record
        self._intent_revisions[record.intent_key] = (
            self._intent_revisions.get(record.intent_key, 0) + 1
        )

    # ---- replay ----
    def replay(self, **kwargs: Any) -> IrBacktestResult:
        """用 B8-B 事件引擎回放已加载的 bars（sandbox 撮合）。"""
        return IrBacktestEngine(self, self._bars).run(**kwargs)

    # ---- 重启边界 ----
    def export_snapshot(self) -> LiveRuntimeSnapshot:
        states = []
        for (symbol, rule_id), state in self._states.items():
            last_source, last_ts = _latest_bar_source(self._bar_sources, symbol)
            states.append(
                SymbolStateSnapshot(
                    symbol=symbol,
                    rule_id=rule_id,
                    machine_state=state.machine_state,
                    phase=state.phase,
                    reason=state.reason,
                    last_bars=dict(state.last_bars),
                    cooldown=dict(state.cooldown),
                    data_gap=state.data_gap,
                    error_state=state.error_state,
                    last_condition=state.last_condition,
                    last_evaluated_by_tf=dict(state.last_evaluated_by_tf),
                    last_bar_source=last_source,
                    last_bar_ts=last_ts,
                    bar_blocked_reason=self._bar_blocked.get(symbol),
                )
            )
        decided = tuple(
            DecidedBar(symbol, tf, rule_id, bar_ts)
            for (symbol, tf, rule_id), bar_ts in self._decided.items()
        )
        return LiveRuntimeSnapshot(
            instance_id=self.instance_id,
            kind=LIVE_KIND_IR,
            last_event_seq=self._seq,
            watermark=self._watermark,
            states=tuple(states),
            decided=decided,
            ownership=tuple(self.ownership_view.values()),
            recovering=self._recovering,
        )

    def restore_snapshot(self, snapshot: LiveRuntimeSnapshot) -> None:
        """恢复状态/ownership/去重水位；PENDING intent 与指标缓存不恢复。"""
        if snapshot.instance_id != self.instance_id or snapshot.kind != LIVE_KIND_IR:
            raise ValidationError("恢复快照与运行时实例/kind 不匹配")
        # C5：DB timestamptz 读出为 aware，运行时 bar/水位是 naive 本地时间；
        # 恢复边界统一换回本地 naive，避免 aware/naive 混比 TypeError。
        watermark = (
            _local_naive(snapshot.watermark) if snapshot.watermark is not None else None
        )
        if watermark is not None and (
            self._watermark is None or watermark > self._watermark
        ):
            self._watermark = watermark
        self._seq = snapshot.last_event_seq
        self._intent_records.clear()
        self._intent_objects.clear()
        self._intent_revisions.clear()
        self._intent_delivered.clear()
        self._executed_qty.clear()
        self._order_legs.clear()
        self._order_intent.clear()
        self._order_ack_at.clear()
        self._late_fills.clear()
        self._live_exec_seen.clear()
        self._states = {}
        for item in snapshot.states:
            rule = self._rules.get(item.rule_id)
            if rule is None:
                continue
            state = self._new_state(rule, item.symbol, item.rule_id)
            state.machine_state = item.machine_state
            state.phase = item.phase
            state.reason = item.reason
            state.last_bars = {
                tf: _local_naive(bar_ts) for tf, bar_ts in item.last_bars.items()
            }
            state.cooldown = dict(item.cooldown)
            state.data_gap = item.data_gap
            state.error_state = item.error_state
            state.last_condition = item.last_condition
            state.last_evaluated_by_tf = {
                tf: _local_naive(bar_ts)
                for tf, bar_ts in item.last_evaluated_by_tf.items()
            }
        for decided in snapshot.decided:
            bar_ts = _local_naive(decided.bar_ts)
            key = (decided.symbol, decided.timeframe, decided.rule_id)
            previous = self._decided.get(key)
            if previous is None or bar_ts > previous:
                self._decided[key] = bar_ts
        self._decided_fingerprint = {}
        self._ownership = {
            view.symbol: IrOwnership(
                rule_id=view.rule_id,
                contract=view.contract,
                direction=view.direction,
                opened_qty=view.opened_qty,
                remaining_qty=view.remaining_qty,
                acquired_at=_local_naive(view.acquired_at),
            )
            for view in snapshot.ownership
        }
        # PENDING 只活到下一根执行 bar；重启后不复活（INV-EX-02）。
        self._pending.clear()
        self._positions.clear()
        for symbol, opens in self._exec_open_ts.items():
            self._exec_bar_index[symbol] = (
                bisect_right(opens, watermark) if watermark is not None else 0
            )
        self._recovering = True
        if watermark is not None:
            self._emit(
                "RECOVERY_STARTED",
                ts=watermark,
                payload={
                    "last_event_seq": snapshot.last_event_seq,
                    "pending_intents_dropped": True,
                },
                reason="恢复快照只恢复状态/ownership/水位，不恢复 PENDING intent",
            )

    def complete_recovery(self, ts: datetime | None = None) -> None:
        """历史重放/对账完成后解除恢复模式；未调用前 OPEN 一律拒绝。"""
        if not self._recovering:
            return
        self._recovering = False
        event_ts = _local_naive(ts) if ts is not None else self._watermark
        if event_ts is not None:
            self._emit(
                "RECOVERY_COMPLETED",
                ts=event_ts,
                payload={"last_event_seq": self._seq},
                reason="历史重放完成，允许重新开仓",
            )


# ---------------------------------------------------------------- CODE live 运行时
@dataclass(frozen=True)
class _LiveEvent:
    """CODE replay 的排序事件。"""

    close_ts: datetime
    phase_rank: int
    timeframe_minutes: int
    symbol: str
    rule_id: str
    kind: str
    bar: Bar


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


class LiveIntentBook:
    """CODE 路径的 intent 生命周期（单根窗口/去重/ownership/FLAT 释放）。

    IR 路径已经由 ``IrRuntime`` 内置同一语义；本类只服务 CODE，避免两套
    运行时共用内部私有属性。所有状态变化都通过 ``emit`` 回调写事件。

    跨 rule 语义（与 ``strategy_order_intents`` 活动唯一索引
    ``(instance_id, symbol, action, account)`` 对齐）：

    - ``_active`` 只按 ``(symbol, rule_id)`` 记录每条规则自己的活动 intent，
      新信号只会取代**同规则**旧 intent（``SUPERSEDED``）；
    - 同 symbol **跨 rule** 的 OPEN 唯一性由 ``active_open(symbol)`` 提供，
      调用方（``CodeLiveRuntime``）在创建 OPEN 前检查；不同 rule 不得同时
      持有活动 OPEN，否则持久化会撞唯一索引、真实柜面会重复开仓。
    """

    # 与 DB 活动唯一索引的 status 集合一致（含 UNKNOWN，恢复期不可信任时
    # 仍应阻止新 OPEN/CLOSE，避免撞索引/重复开平仓）。赋值右侧解析到模块
    # 常量（类命名空间此时尚未定义同名属性），保持单一来源。
    ACTIVE_INTENT_STATUSES: tuple[str, ...] = ACTIVE_INTENT_STATUSES

    def __init__(
        self,
        *,
        instance_id: str,
        account_id: int | None,
        execution_timeframe: str,
        execution_opens: Mapping[str, Sequence[datetime]],
        emit: Callable[..., None],
    ) -> None:
        self.instance_id = instance_id
        self.account_id = account_id
        self.execution_timeframe = execution_timeframe
        self._exec_minutes = timeframe_minutes(execution_timeframe)
        self._exec_opens = {symbol: list(opens) for symbol, opens in execution_opens.items()}
        self._exec_close_ts = {
            symbol: {
                ts + timedelta(minutes=self._exec_minutes) for ts in opens
            }
            for symbol, opens in self._exec_opens.items()
        }
        self._emit = emit
        self._entries: dict[str, _BookEntry] = {}
        self._active: dict[tuple[str, str], str] = {}
        self._ownership: dict[str, _OwnershipState] = {}
        self._released_ownership: list[OwnershipView] = []
        self._filled_qty: dict[str, Decimal] = {}
        # 订单身份映射（一个 intent 可能拆多条报单，见 SHFE 平今/平昨）。
        self._order_legs: dict[str, _OrderLegs] = {}
        self._order_intent: dict[str, str] = {}
        self._order_ack_at: dict[str, datetime] = {}
        self._late_fills: list[LateFill] = []
        self._live = False
        self._revisions: dict[str, int] = {}
        self._delivered: dict[str, int] = {}
        self._cancelled_reasons: dict[str, int] = {}
        # R-23.4：外部/手工平仓成交去重（按 order_id 累计量，进程内有界）。
        self._external_close = _ExternalCloseLedger()

    def enable_live(self) -> None:
        self._live = True

    @property
    def released_ownership(self) -> tuple[OwnershipView, ...]:
        return tuple(self._released_ownership)

    # ---- 只读 ----
    @property
    def intents(self) -> tuple[LiveIntent, ...]:
        return tuple(entry.intent for entry in self._entries.values())

    @property
    def pending_intents(self) -> tuple[LiveIntent, ...]:
        return tuple(
            entry.intent
            for entry in self._entries.values()
            if entry.intent.status == "PENDING"
        )

    @property
    def ownership_view(self) -> dict[str, OwnershipView]:
        return {
            symbol: OwnershipView(
                symbol=item.symbol,
                contract=item.contract,
                rule_id=item.rule_id,
                direction=item.direction,
                opened_qty=item.opened_qty,
                remaining_qty=item.remaining_qty,
                acquired_at=item.acquired_at,
            )
            for symbol, item in self._ownership.items()
        }

    @property
    def cancelled_reasons(self) -> dict[str, int]:
        return dict(self._cancelled_reasons)

    def drain_intents(self) -> list[LiveIntent]:
        changed: list[LiveIntent] = []
        for key, entry in self._entries.items():
            revision = self._revisions.get(key, 0)
            if self._delivered.get(key) == revision:
                continue
            changed.append(entry.intent)
            self._delivered[key] = revision
        return changed

    def ownership_for(self, symbol: str) -> OwnershipView | None:
        item = self._ownership.get(symbol)
        if item is None:
            return None
        return OwnershipView(
            symbol=item.symbol,
            contract=item.contract,
            rule_id=item.rule_id,
            direction=item.direction,
            opened_qty=item.opened_qty,
            remaining_qty=item.remaining_qty,
            acquired_at=item.acquired_at,
        )

    def active_open(self, symbol: str) -> LiveIntent | None:
        """返回同 symbol 任意 rule 的活动 OPEN intent（跨 rule 唯一性检查）。

        ``PENDING``/``EXECUTING``/``UNKNOWN`` 都算活动态；不同 rule 不得并存，
        同 rule 的重复信号由 ``create`` 的 SUPERSEDED 语义处理。
        """
        for entry in self._entries.values():
            intent = entry.intent
            if intent.symbol != symbol or intent.action != "OPEN":
                continue
            if intent.status in self.ACTIVE_INTENT_STATUSES:
                return intent
        return None

    def active_close(
        self, symbol: str, *, exclude_key: str | None = None
    ) -> LiveIntent | None:
        """同 symbol 任意 rule 的活动 CLOSE intent（含 UNKNOWN，防重复平仓）。

        与 :meth:`active_open` 同一活动状态集合；``exclude_key`` 供执行窗口
        排除自身。调用方在创建 CLOSE 与执行 CLOSE 前都必须先查。
        """
        for entry in self._entries.values():
            intent = entry.intent
            if intent.symbol != symbol or intent.action != "CLOSE":
                continue
            if intent.status not in self.ACTIVE_INTENT_STATUSES:
                continue
            if exclude_key is not None and intent.intent_key == exclude_key:
                continue
            return intent
        return None

    # ---- 写入 ----
    def create(
        self,
        *,
        rule_id: str,
        symbol: str,
        contract: str,
        action: str,
        direction: str,
        quantity: Decimal,
        quantity_mode: str | None = None,
        requested_lots: int | None = None,
        signal_bar_close_ts: datetime,
        signal_bar_close: Decimal,
        signal_timeframe: str,
        reason: str | None,
        stop_loss_price: Decimal | None = None,
        take_profit_price: Decimal | None = None,
        bar_source: str | None = None,
    ) -> LiveIntent:
        """创建 intent；``intent_key`` 重复直接返回既有记录（不重复发单）。

        ``bar_source`` 是产生该 intent 的 bar 来源（CTP-C），随 intent 落库；
        缺省 None 只服务回测/直接驱动，不改变原有幂等语义。
        """
        key = _intent_key(
            self.instance_id,
            rule_id,
            symbol,
            action,
            direction,
            signal_bar_close_ts,
        )
        existing = self._entries.get(key)
        if existing is not None:
            return existing.intent
        active_key = self._active.get((symbol, rule_id))
        if active_key is not None and active_key != key:
            self._transition(active_key, "SUPERSEDED", "新信号取代旧 intent", signal_bar_close_ts)
        execution_open_ts = self.next_execution_open(
            symbol, signal_bar_close_ts, signal_timeframe
        )
        intent = LiveIntent(
            intent_id=f"intent-{key[:16]}",
            intent_key=key,
            instance_id=self.instance_id,
            account_id=self.account_id,
            rule_id=rule_id,
            symbol=symbol,
            contract=contract,
            action=action,
            direction=direction,
            quantity=Decimal(quantity),
            quantity_mode=quantity_mode
            or ("RISK" if action == "OPEN" else "ALL"),
            requested_lots=requested_lots,
            signal_bar_close_ts=signal_bar_close_ts,
            signal_bar_close=Decimal(signal_bar_close),
            signal_timeframe=signal_timeframe,
            execution_timeframe=self.execution_timeframe,
            execution_open_ts=execution_open_ts or signal_bar_close_ts,
            status="PENDING",
            reason=reason,
            stop_loss_price=stop_loss_price,
            take_profit_price=take_profit_price,
            bar_source=bar_source,
        )
        self._entries[key] = _BookEntry(intent=intent)
        self._active[(symbol, rule_id)] = key
        self._touch(intent)
        self._emit(
            "ACTION_INTENT_CREATED",
            ts=signal_bar_close_ts,
            bar_close_ts=signal_bar_close_ts,
            symbol=symbol,
            rule_id=rule_id,
            timeframe=signal_timeframe,
            payload={
                "action": action,
                "direction": direction,
                "quantity": str(quantity),
                "quantity_mode": intent.quantity_mode,
                "requested_lots": intent.requested_lots,
                "stop_loss_price": (
                    str(stop_loss_price) if stop_loss_price is not None else None
                ),
                "take_profit_price": (
                    str(take_profit_price) if take_profit_price is not None else None
                ),
                "intent_key": key,
                "execution_open_ts": execution_open_ts,
                "execution_timeframe": self.execution_timeframe,
                "execution_mode": "next_open",
            },
            reason=reason,
            intent=intent,
        )
        if execution_open_ts is None:
            self.cancel(key, "EXECUTION_BAR_MISSING", signal_bar_close_ts)
        return self._entries[key].intent

    def next_execution_open(
        self,
        symbol: str,
        signal_close_ts: datetime,
        signal_timeframe: str | None = None,
    ) -> datetime | None:
        """紧邻信号收盘的执行 bar 开盘；1m→1m 用 ``>=`` 不跳根。"""
        opens = self._exec_opens.get(symbol) or []
        immediate_next_bar = (
            signal_timeframe == self.execution_timeframe == "1m"
        )
        index = (
            bisect_left(opens, signal_close_ts)
            if immediate_next_bar
            else bisect_right(opens, signal_close_ts)
        )
        if index < len(opens):
            return opens[index]
        if not self._live:
            return None
        return next_interval_open(
            symbol,
            signal_close_ts,
            self._exec_minutes,
            inclusive=immediate_next_bar,
        )

    def executable(self, symbol: str, ts: datetime) -> list[LiveIntent]:
        """返回本执行窗口内的 PENDING intent（交给 sandbox executor）。"""
        out: list[LiveIntent] = []
        for entry in self._entries.values():
            intent = entry.intent
            if intent.symbol != symbol or intent.status != "PENDING":
                continue
            if intent.execution_open_ts != ts:
                continue
            entry.handed_at = ts
            out.append(intent)
        return out

    def execution_window(
        self,
        symbol: str,
        bar: Bar,
        *,
        blocked: Callable[[LiveIntent], str | None] | None = None,
    ) -> list[LiveIntent]:
        """生产 SIM 执行窗口：校验后 PENDING → EXECUTING（不撮合）。

        同一个 ``(symbol, ts)`` 由调用方保证只处理一次；这里再按窗口精确
        匹配，错过/早于信号/不可交易的 intent 立即取消，不产生命令。
        """
        out: list[LiveIntent] = []
        for key, entry in list(self._entries.items()):
            intent = entry.intent
            if intent.symbol != symbol or intent.status != "PENDING":
                continue
            if intent.execution_open_ts < bar.ts:
                self.cancel(key, "EXECUTION_BAR_MISSING", _bar_close_ts(bar))
                continue
            if intent.execution_open_ts != bar.ts:
                continue
            if bar.ts < intent.signal_bar_close_ts:
                self.cancel(key, "EXECUTION_BEFORE_SIGNAL", _bar_close_ts(bar))
                continue
            reason = blocked(intent) if blocked is not None else None
            if reason is not None:
                self.cancel(key, reason, _bar_close_ts(bar))
                continue
            entry.handed_at = bar.ts
            intent = self._set_status(intent, "EXECUTING")
            self._emit(
                "INTENT_EXECUTING",
                ts=_bar_close_ts(bar),
                bar_close_ts=_bar_close_ts(bar),
                symbol=intent.symbol,
                rule_id=intent.rule_id,
                timeframe=intent.signal_timeframe,
                payload={
                    "action": intent.action,
                    "direction": intent.direction,
                    "quantity": str(intent.quantity),
                    "limit_price": str(bar.open),
                    "execution_open_ts": bar.ts,
                    "execution_price_source": "execution_bar_open",
                    "intent_key": intent.intent_key,
                },
                reason=intent.reason,
                intent=intent,
            )
            out.append(intent)
        return out

    def expire(self, event_ts: datetime, *, cancel_at_deadline: bool = True) -> None:
        """窗口结束仍无成交/拒绝回执 → 取消（不延到第二根）。

        live 模式在 ``execution_open_ts + 执行周期`` 这一刻仍要留给执行窗口
        （final bar 收盘后才到达），因此 ``cancel_at_deadline=False``。
        """
        for key, entry in list(self._entries.items()):
            intent = entry.intent
            if intent.status != "PENDING":
                continue
            deadline = intent.execution_open_ts + timedelta(minutes=self._exec_minutes)
            if deadline > event_ts:
                continue
            if deadline == event_ts and (
                not cancel_at_deadline
                or event_ts in self._exec_close_ts.get(intent.symbol, set())
            ):
                # 同一时刻的执行 bar 会先被 executable 处理，留给执行窗口。
                continue
            reason = (
                "EXECUTION_WINDOW_MISSED"
                if entry.handed_at is not None
                else "EXECUTION_BAR_MISSING"
            )
            self.cancel(key, reason, event_ts)

    def apply_fill(
        self,
        intent_key: str,
        *,
        ts: datetime,
        quantity: Decimal | None = None,
        complete: bool = True,
        late: bool = False,
        order_id: str | None = None,
    ) -> LiveIntent | None:
        """成交回执：按累计成交量幂等更新 intent/ownership；CLOSE 到 0 释放。

        ``late=True``（intent 已终态后的迟到成交）只回填 ownership，不改终态，
        并登记 ``LateFill`` 供调用方写审计/风险；累计水位单调去重。
        """
        entry = self._entries.get(intent_key)
        if entry is None:
            return None
        intent = entry.intent
        if intent.status in TERMINAL_INTENT_STATUSES:
            late = True
        elif intent.status not in ("PENDING", "EXECUTING", "UNKNOWN"):
            return intent
        if not late:
            self._order_ack_at[entry.intent.intent_key] = ts
        cumulative = Decimal(quantity) if quantity is not None else intent.quantity
        if cumulative <= 0:
            return intent
        previous = self._filled_qty.get(intent_key, ZERO)
        delta = cumulative - previous
        if delta < ZERO:
            delta = ZERO
        if delta <= 0:
            return intent
        terminal = (not late) and (complete or cumulative >= intent.quantity)
        price_source = "gateway_fill" if self._live else "sandbox_fill"
        applied = self._apply_ownership_delta(
            intent,
            delta=delta,
            ts=ts,
            late=late,
            price_source=price_source,
        )
        self._filled_qty[intent_key] = (
            max(previous + applied, cumulative) if late else previous + delta
        )
        if applied > 0:
            if not late:
                intent = self._set_status(
                    intent, "EXECUTED" if terminal else "EXECUTING"
                )
            self._emit(
                "INTENT_EXECUTED",
                ts=ts,
                bar_close_ts=ts,
                symbol=intent.symbol,
                rule_id=intent.rule_id,
                timeframe=intent.signal_timeframe,
                severity="WARNING" if late else "INFO",
                payload={
                    "action": intent.action,
                    "quantity": str(applied),
                    "cumulative_quantity": str(cumulative),
                    "execution_price_source": price_source,
                    "late_fill": late,
                    "order_id": order_id,
                },
                reason=(
                    "intent 终态后的迟到成交已回填 ownership，需对账确认"
                    if late
                    else intent.reason
                ),
                intent=intent,
            )
        if late:
            self._late_fills.append(
                LateFill(
                    intent_key=intent_key,
                    order_id=order_id,
                    action=intent.action,
                    symbol=intent.symbol,
                    delta=delta,
                    cumulative=cumulative,
                    ts=ts,
                )
            )
        if terminal:
            self._active.pop((intent.symbol, intent.rule_id), None)
        return self._entries[intent_key].intent

    def _apply_ownership_delta(
        self,
        intent: LiveIntent,
        *,
        delta: Decimal,
        ts: datetime,
        late: bool,
        price_source: str,
    ) -> Decimal:
        """按新增成交更新 ownership；迟到冲突不覆盖、不制造负持仓。"""
        if intent.action == "OPEN":
            ownership = self._ownership.get(intent.symbol)
            if ownership is not None and ownership.rule_id != intent.rule_id:
                self._emit(
                    "LATE_FILL_OWNERSHIP_CONFLICT",
                    ts=ts,
                    bar_close_ts=ts,
                    symbol=intent.symbol,
                    rule_id=intent.rule_id,
                    timeframe=intent.signal_timeframe,
                    severity="ERROR",
                    payload={
                        "owner_rule": ownership.rule_id,
                        "quantity": str(delta),
                    },
                    reason="迟到成交的开仓归属与现有 owner 冲突，未覆盖，需人工对账",
                    intent=intent,
                )
                return ZERO
            if ownership is None:
                self._ownership[intent.symbol] = _OwnershipState(
                    symbol=intent.symbol,
                    contract=intent.contract,
                    rule_id=intent.rule_id,
                    direction=intent.direction,
                    opened_qty=delta,
                    remaining_qty=delta,
                    acquired_at=ts,
                )
                self._emit(
                    "OWNERSHIP_ACQUIRED",
                    ts=ts,
                    bar_close_ts=ts,
                    symbol=intent.symbol,
                    rule_id=intent.rule_id,
                    timeframe=intent.signal_timeframe,
                    payload={
                        "contract": intent.contract,
                        "direction": intent.direction,
                        "quantity": str(delta),
                        "execution_price_source": price_source,
                    },
                    reason=intent.reason,
                    intent=intent,
                )
            else:
                ownership.opened_qty += delta
                ownership.remaining_qty += delta
            return delta
        ownership = self._ownership.get(intent.symbol)
        if ownership is None or ownership.rule_id != intent.rule_id:
            if late:
                self._emit(
                    "LATE_FILL_POSITION_MISSING",
                    ts=ts,
                    bar_close_ts=ts,
                    symbol=intent.symbol,
                    rule_id=intent.rule_id,
                    timeframe=intent.signal_timeframe,
                    severity="ERROR",
                    payload={"quantity": str(delta)},
                    reason="迟到平仓成交到达时已无本规则归属，需人工对账",
                    intent=intent,
                )
                return ZERO
            self.cancel(intent.intent_key, "NO_POSITION", ts)
            return ZERO
        close_qty = min(delta, ownership.remaining_qty)
        if close_qty <= ZERO:
            if late:
                self._emit(
                    "LATE_FILL_POSITION_MISSING",
                    ts=ts,
                    bar_close_ts=ts,
                    symbol=intent.symbol,
                    rule_id=intent.rule_id,
                    timeframe=intent.signal_timeframe,
                    severity="ERROR",
                    payload={"quantity": str(delta)},
                    reason="迟到平仓成交量超出剩余归属，需人工对账",
                    intent=intent,
                )
            return ZERO
        ownership.remaining_qty -= close_qty
        if ownership.remaining_qty <= ZERO:
            ownership.remaining_qty = ZERO
            self._released_ownership.append(
                OwnershipView(
                    symbol=ownership.symbol,
                    contract=ownership.contract,
                    rule_id=ownership.rule_id,
                    direction=ownership.direction,
                    opened_qty=ownership.opened_qty,
                    remaining_qty=ZERO,
                    acquired_at=ownership.acquired_at,
                )
            )
            self._ownership.pop(intent.symbol, None)
            self._emit(
                "OWNERSHIP_RELEASED",
                ts=ts,
                bar_close_ts=ts,
                symbol=intent.symbol,
                rule_id=intent.rule_id,
                timeframe=intent.signal_timeframe,
                payload={"release_reason": "FLAT", "contract": intent.contract},
                reason="平到 0 释放归属",
                intent=intent,
            )
        return close_qty

    def apply_external_close_fill(
        self,
        symbol: str,
        quantity: Decimal,
        *,
        ts: datetime,
        order_id: str,
        filled_quantity: Decimal | None = None,
        trade_id: str | None = None,
        account_id: int | None = None,
    ) -> bool:
        """外部/手工平仓成交（未知 order_id）按 symbol 减少归属。

        与 ``apply_fill`` 的区别：不依赖 intent/order 映射，只按 symbol 的
        活动归属扣减，供手动单/保护单等未登记 order_id 的平仓成交使用。
        去重口径与 IR 一致：``filled_quantity``（订单累计量）+ ``order_id``
        只应用增量，缺失时按 ``trade_id``/``order_id`` 去重；部分平仓写
        ``OWNERSHIP_REDUCED``，平到 0 以 ``FLAT`` 释放。``account_id`` 与
        实例绑定不一致/缺失（绑定存在时）一律拒绝（调用方写审计/风险）。
        """
        if self.account_id is not None:
            if account_id is None:
                return False
            try:
                if int(account_id) != int(self.account_id):
                    return False
            except (TypeError, ValueError):
                return False
        ownership = self._ownership.get(str(symbol))
        qty = Decimal(quantity)
        if ownership is None or qty <= ZERO:
            return False
        delta = self._external_close.next_delta(
            order_id=order_id,
            quantity=qty,
            filled_quantity=filled_quantity,
            trade_id=trade_id,
        )
        if delta <= ZERO:
            return False
        previous = ownership.remaining_qty
        applied = min(delta, previous)
        if applied <= ZERO:
            return False
        ownership.remaining_qty = previous - applied
        if ownership.remaining_qty > ZERO:
            self._emit(
                "OWNERSHIP_REDUCED",
                ts=ts,
                bar_close_ts=ts,
                symbol=str(symbol),
                rule_id=ownership.rule_id,
                timeframe=self.execution_timeframe,
                payload={
                    "contract": ownership.contract,
                    "external": True,
                    "order_id": order_id,
                    "trade_id": trade_id,
                    "quantity": str(applied),
                    "remaining_before": str(previous),
                    "remaining_after": str(ownership.remaining_qty),
                },
                reason="外部/手工平仓成交，减少归属",
            )
            return True
        ownership.remaining_qty = ZERO
        self._released_ownership.append(
            OwnershipView(
                symbol=ownership.symbol,
                contract=ownership.contract,
                rule_id=ownership.rule_id,
                direction=ownership.direction,
                opened_qty=ownership.opened_qty,
                remaining_qty=ZERO,
                acquired_at=ownership.acquired_at,
            )
        )
        self._ownership.pop(str(symbol), None)
        self._emit(
            "OWNERSHIP_RELEASED",
            ts=ts,
            bar_close_ts=ts,
            symbol=str(symbol),
            rule_id=ownership.rule_id,
            timeframe=self.execution_timeframe,
            payload={
                "release_reason": "FLAT",
                "contract": ownership.contract,
                "external": True,
                "order_id": order_id,
                "trade_id": trade_id,
                "quantity": str(applied),
                "remaining_before": str(previous),
                "remaining_after": str(ZERO),
            },
            reason="外部/手工平仓成交平到 0，释放归属",
        )
        return True

    # ---- C2 订单回执（order_id 维度）----
    def attach_order(
        self, intent_key: str, order_id: str, *, ts: datetime
    ) -> LiveIntent | None:
        """登记 ``order_id → intent``（发布后立即调用，先落库再等回执）。"""
        entry = self._entries.get(intent_key)
        if entry is None:
            return None
        legs = self._order_legs.setdefault(intent_key, _OrderLegs())
        if legs.attach(order_id):
            self._order_intent[order_id] = intent_key
        self._order_ack_at[intent_key] = ts
        intent = replace(entry.intent, order_ids=self._order_ids_text(intent_key))
        self._entries[intent_key] = replace(entry, intent=intent)
        self._touch(intent)
        return self._entries[intent_key].intent

    def order_intent_key(self, order_id: str) -> str | None:
        """``trade.fill.order_id`` → intent_key；未登记返回 None（不猜）。"""
        return self._order_intent.get(order_id)

    def apply_order_fill(
        self,
        intent_key: str,
        *,
        order_id: str,
        cumulative: Decimal,
        ts: datetime,
        complete: bool = False,
    ) -> LiveIntent | None:
        """按订单累计成交量回填；多腿报单先聚合到 intent 再应用。

        未登记的 order_id 不猜；intent 终态后仍按累计水位去重回填 ownership。
        """
        legs = self._order_legs.get(intent_key)
        if legs is None or order_id not in legs.orders:
            return self._entries[intent_key].intent if intent_key in self._entries else None
        legs.set_filled(order_id, Decimal(cumulative))
        late = (
            self._entries[intent_key].intent.status in TERMINAL_INTENT_STATUSES
        )
        return self.apply_fill(
            intent_key,
            ts=ts,
            quantity=legs.total(),
            complete=complete,
            late=late,
            order_id=order_id,
        )

    def apply_order_terminal(
        self,
        intent_key: str,
        *,
        status: str,
        cumulative: Decimal,
        ts: datetime,
        order_id: str | None = None,
        reason: str | None = None,
    ) -> LiveIntent | None:
        """订单终态回执：按腿记录终态，只有全部已下发腿终态才收敛 intent。

        单腿 CANCELLED/REJECTED 不终结整个 intent；无 ``order_id`` 的回执不
        按 intent 累计，只把 EXECUTING 标 UNKNOWN 等 ``trade.fill``/对账。
        ``reason`` 仅用于全腿拒单收敛时保留柜台错误码。
        """
        normalized = str(status).upper()
        entry = self._entries.get(intent_key)
        if entry is None:
            return None
        legs = self._order_legs.get(intent_key)
        if not order_id or legs is None or order_id not in legs.orders:
            return self._mark_ack_without_order_id(entry.intent, ts)
        if normalized == "FILLED" and Decimal(cumulative) <= ZERO:
            # FILLED 缺累计成交量：不记终态，避免提前误判“全部腿完成”。
            return entry.intent
        legs.set_filled(order_id, Decimal(cumulative))
        legs.mark_terminal(order_id, normalized)
        late = entry.intent.status in TERMINAL_INTENT_STATUSES
        record = self.apply_fill(
            intent_key,
            ts=ts,
            quantity=legs.total(),
            complete=False,
            late=late,
            order_id=order_id,
        )
        current = self._entries.get(intent_key)
        if current is None or current.intent.status in TERMINAL_INTENT_STATUSES:
            return record
        if not legs.all_terminal():
            return record
        total = legs.total()
        if total >= current.intent.quantity:
            return record
        if total <= ZERO and legs.all_rejected():
            return self.apply_reject(
                intent_key, reason or "ORDER_REJECTED", ts=ts
            )
        return self._finish_unfilled(intent_key, "ORDER_CANCELLED", ts)

    def _order_ids_text(self, intent_key: str) -> str | None:
        legs = self._order_legs.get(intent_key)
        return ",".join(legs.orders) if legs and legs.orders else None

    def _mark_ack_without_order_id(
        self, intent: LiveIntent, ts: datetime
    ) -> LiveIntent | None:
        """无 order_id 的状态回执：不累计成交，标 UNKNOWN 等待对账。"""
        if intent.status != "EXECUTING":
            return self._entries[intent.intent_key].intent
        intent = self._set_status(intent, "UNKNOWN")
        self._emit(
            "INTENT_UNKNOWN",
            ts=ts,
            bar_close_ts=ts,
            symbol=intent.symbol,
            rule_id=intent.rule_id,
            timeframe=intent.signal_timeframe,
            severity="WARNING",
            payload={
                "action": intent.action,
                "reason": "ORDER_STATUS_WITHOUT_ORDER_ID",
                "order_ids": self._order_ids_text(intent.intent_key),
            },
            reason="订单状态回执缺少 order_id，不按 intent 累计成交，等待 trade.fill/对账",
            intent=intent,
        )
        return self._entries[intent.intent_key].intent

    def drain_late_fills(self) -> list[LateFill]:
        """取出并清空迟到位回填记录（调用方写 audit/risk，不重复）。"""
        items = list(self._late_fills)
        self._late_fills.clear()
        return items

    def cancel_execution(
        self, intent_key: str, reason: str, *, ts: datetime
    ) -> LiveIntent | None:
        """报单前 fail-closed 取消（未发出任何订单）：EXECUTING → CANCELLED。"""
        entry = self._entries.get(intent_key)
        if entry is None:
            return None
        if entry.intent.status not in ("PENDING", "EXECUTING", "UNKNOWN"):
            return entry.intent
        intent = self._set_status(
            entry.intent, "CANCELLED", cancel_reason=reason
        )
        self._active.pop((intent.symbol, intent.rule_id), None)
        self._cancelled_reasons[reason] = self._cancelled_reasons.get(reason, 0) + 1
        self._emit(
            "INTENT_CANCELLED",
            ts=ts,
            bar_close_ts=ts,
            symbol=intent.symbol,
            rule_id=intent.rule_id,
            timeframe=intent.signal_timeframe,
            severity="WARNING",
            payload={
                "action": intent.action,
                "cancel_reason": reason,
                "execution_open_ts": intent.execution_open_ts,
            },
            reason=reason,
            intent=intent,
        )
        return self._entries[intent_key].intent

    def expire_order_acks(
        self, now: datetime, timeout_seconds: float
    ) -> tuple[LiveIntent, ...]:
        """EXECUTING 超过确认时限 → UNKNOWN（不再永久 EXECUTING）。"""
        expired: list[LiveIntent] = []
        for intent_key, entry in list(self._entries.items()):
            if entry.intent.status != "EXECUTING":
                continue
            since = self._order_ack_at.get(intent_key)
            if since is None or (now - since).total_seconds() < timeout_seconds:
                continue
            intent = self._set_status(entry.intent, "UNKNOWN")
            self._emit(
                "INTENT_UNKNOWN",
                ts=now,
                bar_close_ts=now,
                symbol=intent.symbol,
                rule_id=intent.rule_id,
                timeframe=intent.signal_timeframe,
                severity="WARNING",
                payload={
                    "action": intent.action,
                    "reason": "ORDER_ACK_TIMEOUT",
                    "timeout_seconds": timeout_seconds,
                    "order_ids": self._order_ids_text(intent_key),
                },
                reason="订单确认超时，状态置 UNKNOWN（等待迟到成交/人工核对）",
                intent=intent,
            )
            expired.append(self._entries[intent_key].intent)
        return tuple(expired)

    def _finish_unfilled(
        self, intent_key: str, reason: str, ts: datetime
    ) -> LiveIntent | None:
        entry = self._entries.get(intent_key)
        if entry is None:
            return None
        if entry.intent.status in ("EXECUTED", "CANCELLED", "REJECTED", "SUPERSEDED"):
            return entry.intent
        intent = self._set_status(
            entry.intent, "CANCELLED", cancel_reason=reason
        )
        self._active.pop((intent.symbol, intent.rule_id), None)
        self._cancelled_reasons[reason] = self._cancelled_reasons.get(reason, 0) + 1
        self._emit(
            "INTENT_CANCELLED",
            ts=ts,
            bar_close_ts=ts,
            symbol=intent.symbol,
            rule_id=intent.rule_id,
            timeframe=intent.signal_timeframe,
            severity="WARNING",
            payload={
                "action": intent.action,
                "cancel_reason": reason,
                "execution_open_ts": intent.execution_open_ts,
            },
            reason=reason,
            intent=intent,
        )
        return self._entries[intent_key].intent

    def apply_reject(self, intent_key: str, reason: str, *, ts: datetime) -> LiveIntent | None:
        entry = self._entries.get(intent_key)
        if entry is None:
            return None
        if entry.intent.status not in ("PENDING", "EXECUTING", "UNKNOWN"):
            return entry.intent
        intent = self._set_status(entry.intent, "REJECTED", error_code=reason)
        self._active.pop((intent.symbol, intent.rule_id), None)
        self._emit(
            "INTENT_REJECTED",
            ts=ts,
            bar_close_ts=ts,
            symbol=intent.symbol,
            rule_id=intent.rule_id,
            timeframe=intent.signal_timeframe,
            severity="WARNING",
            payload={
                "action": intent.action,
                "error_code": reason,
                "intent_key": intent_key,
            },
            reason=reason,
            intent=intent,
        )
        return intent

    def cancel(self, intent_key: str, reason: str, event_ts: datetime) -> LiveIntent | None:
        entry = self._entries.get(intent_key)
        if entry is None or entry.intent.status != "PENDING":
            return entry.intent if entry is not None else None
        intent = self._set_status(
            entry.intent, "CANCELLED", cancel_reason=reason
        )
        self._active.pop((intent.symbol, intent.rule_id), None)
        self._cancelled_reasons[reason] = self._cancelled_reasons.get(reason, 0) + 1
        self._emit(
            "INTENT_CANCELLED",
            ts=event_ts,
            bar_close_ts=event_ts,
            symbol=intent.symbol,
            rule_id=intent.rule_id,
            timeframe=intent.signal_timeframe,
            severity="WARNING",
            payload={
                "action": intent.action,
                "cancel_reason": reason,
                "execution_open_ts": intent.execution_open_ts,
            },
            reason=reason,
            intent=intent,
        )
        return intent

    def cancel_pending_opens(
        self,
        reason: str,
        event_ts: datetime,
        *,
        symbol: str | None = None,
        contract: str | None = None,
    ) -> list[LiveIntent]:
        """取消 PENDING OPEN（DRAINING/链路不可用）；CLOSE 保留。

        ``symbol/contract`` 非空时只取消该合约（行情 per 合约阻断）。
        """
        cancelled: list[LiveIntent] = []
        for entry in list(self._entries.values()):
            intent = entry.intent
            if intent.status != "PENDING" or intent.action != "OPEN":
                continue
            if symbol is not None and intent.symbol != symbol:
                continue
            if contract is not None and intent.contract != contract:
                continue
            result = self.cancel(intent.intent_key, reason, event_ts)
            if result is not None:
                cancelled.append(result)
        return cancelled

    def finalize(self) -> None:
        """replay 结束：未到窗口的 PENDING 一律取消，不跨 bar 保留。"""
        for entry in list(self._entries.values()):
            if entry.intent.status != "PENDING":
                continue
            reason = (
                "EXECUTION_WINDOW_MISSED"
                if entry.handed_at is not None
                else "EXECUTION_BAR_MISSING"
            )
            self.cancel(
                entry.intent.intent_key,
                reason,
                entry.intent.execution_open_ts,
            )

    def restore_ownership(self, views: Sequence[OwnershipView]) -> None:
        """恢复只用 ownership 只读投影；不恢复 intent/持仓/指标。"""
        self._ownership = {
            view.symbol: _OwnershipState(
                symbol=view.symbol,
                contract=view.contract,
                rule_id=view.rule_id,
                direction=view.direction,
                opened_qty=view.opened_qty,
                remaining_qty=view.remaining_qty,
                acquired_at=view.acquired_at,
            )
            for view in views
        }

    # ---- 内部 ----
    def _set_status(
        self,
        intent: LiveIntent,
        status: str,
        *,
        cancel_reason: str | None = None,
        error_code: str | None = None,
    ) -> LiveIntent:
        updated = replace(
            intent,
            status=status,
            cancel_reason=cancel_reason,
            error_code=error_code,
        )
        self._entries[intent.intent_key] = replace(
            self._entries[intent.intent_key], intent=updated
        )
        self._touch(updated)
        return updated

    def _transition(
        self, intent_key: str, status: str, reason: str, ts: datetime
    ) -> None:
        entry = self._entries.get(intent_key)
        if entry is None or entry.intent.status != "PENDING":
            return
        updated = self._set_status(entry.intent, status)
        self._active.pop((updated.symbol, updated.rule_id), None)
        self._emit(
            "INTENT_SUPERSEDED",
            ts=ts,
            bar_close_ts=ts,
            symbol=updated.symbol,
            rule_id=updated.rule_id,
            timeframe=updated.signal_timeframe,
            payload={"action": updated.action, "superseded_by": "new_intent"},
            reason=reason,
            intent=updated,
        )

    def _touch(self, intent: LiveIntent) -> None:
        self._revisions[intent.intent_key] = (
            self._revisions.get(intent.intent_key, 0) + 1
        )


class CodeLiveRuntime:
    """CODE 版 replay/sandbox 运行时：只产 OrderIntent，不撮合、不写网络。

    CODE 的评估时点来自实例 ``runtime_config.evaluation_timeframes``（创建时
    从 PLAN 复制），不解析 PLAN 产生信号。每个 ``(symbol, rule)`` 使用独立
    入口类实例与 state；代码异常只影响该 (symbol, rule)。
    """

    def __init__(
        self,
        spec: LiveRuntimeSpec,
        *,
        bars: Mapping[tuple[str, str], Sequence[Bar]],
    ) -> None:
        if spec.code is None:
            raise StrategyContractViolation(
                "CODE_INVALID", "CODE 运行时缺少策略源码", instance_id=spec.instance_id
            )
        self.spec = spec
        # C5：执行窗口索引与入口 bar 必须同一时序口径（本地 naive）。
        self._bars = {
            key: [_local_bar(bar) for bar in value] for key, value in bars.items()
        }
        self._symbols = _plan_symbols(spec.plan)
        self._execution_tf = _runtime_text(
            spec.runtime_config, "execution_timeframe", "execution"
        )
        self._evaluation_tfs = _runtime_list(
            spec.runtime_config, "evaluation_timeframes", "evaluation"
        )
        execution_opens: dict[str, list[datetime]] = {}
        for (symbol, tf), items in self._bars.items():
            if tf == self._execution_tf:
                execution_opens[symbol] = sorted({bar.ts for bar in items})
        self._book = LiveIntentBook(
            instance_id=spec.instance_id,
            account_id=spec.account_id,
            execution_timeframe=self._execution_tf,
            execution_opens=execution_opens,
            emit=self._emit,
        )
        # B8-C3：父进程默认不加载用户代码；同步 replay 惰性加载，生产 SIM
        # 由 bwrap worker 执行（``start_code_sandbox``）。入口 key 来自版本
        # 快照，未加载前也能回答 ``rules_for_timeframe``。
        self._entrypoints: dict[str, Strategy] | None = None
        self._entrypoint_names = tuple(str(rule) for rule in spec.code_entrypoints)
        self._sandbox: Any | None = None
        self._sandbox_timeout = LIVE_CODE_EVENT_TIMEOUT_SECONDS
        self._params = _resolved_params(spec.params, spec.params_schema)
        self._states: dict[tuple[str, str], dict[str, object]] = {}
        self._closed: dict[tuple[str, int], list[Bar]] = {}
        self._decided: dict[tuple[str, str, str], datetime] = {}
        # SDK v2 指标缓存：同一闭合 bar 重复调用不重复演进状态（与 IR 同源）。
        self._indicator_states: dict[
            tuple[str, str, str, tuple[tuple[str, str], ...]], dict[str, object]
        ] = {}
        self._indicator_prev: dict[
            tuple[str, str, str, tuple[tuple[str, str], ...]], Decimal
        ] = {}
        self._indicator_cache: dict[
            tuple[str, str, str, tuple[tuple[str, str], ...]], IndicatorValue
        ] = {}
        self._started: set[tuple[str, str]] = set()
        self._logs: list[tuple[str, str, datetime]] = []
        self._events: list[IrEvent] = []
        self._event_cursor = 0
        self._seq = 0
        self._watermark: datetime | None = None
        self._recovering = False
        self._live = False
        self._draining = False
        self._external_positions: set[str] = set()
        self._live_exec_seen: set[tuple[str, datetime]] = set()
        self._rejected_bars: dict[str, int] = {
            BAR_REJECT_FINAL_MISSING: 0,
            BAR_REJECT_PROVISIONAL: 0,
            BAR_REJECT_PARTIAL: 0,
        }
        # B8-C4：与 IR 同口径的行情/交易链路阻断（只减仓）。
        self._live_block_reason: str | None = None
        self._live_block_detail: str | None = None
        # P0：行情不可用按 (symbol, contract) 隔离；账号级会话/对账才实例级。
        self._quote_blocked: dict[tuple[str, str], str] = {}
        self._quote_blocked_detail: dict[tuple[str, str], str | None] = {}
        # 换月门控：由父进程按 ownership.rolling_plan_id 周期刷新。
        self._rolling_symbols: frozenset[str] = frozenset()
        # CTP-C：bar 来源登记与按 symbol 的 bar 源阻断（与行情门禁隔离）。
        self._bar_sources: OrderedDict[
            tuple[str, str, datetime], str
        ] = OrderedDict()
        self._bar_blocked: dict[str, str] = {}
        self._bar_blocked_detail: dict[str, str | None] = {}

    # ---- live 模式 ----
    def enable_live(self) -> None:
        """启用生产 SIM 驱动（预测下一根执行 bar / 严格单根窗口）。"""
        self._live = True
        self._book.enable_live()

    @property
    def live_mode(self) -> bool:
        return self._live

    @property
    def recovering(self) -> bool:
        return self._recovering

    @property
    def live_block_reason(self) -> str | None:
        if self._live_block_reason is not None:
            return self._live_block_reason
        for reason in self._quote_blocked.values():
            return reason
        for reason in self._bar_blocked.values():
            return reason
        return None

    def quote_blocked_reason(self, symbol: str, contract: str) -> str | None:
        """该 ``(symbol, contract)`` 的行情阻断原因；None = 可用。"""
        return self._quote_blocked.get((str(symbol), str(contract)))

    def note_bar_source(self, bar: Bar, source: str | None) -> None:
        """登记该 bar 的来源（CTP-C）：父进程选源后调用。"""
        if not source:
            return
        tf = _TF_BY_MINUTES.get(bar.interval_minutes)
        if tf is None:
            return
        key = (bar.symbol, tf, bar.ts)
        self._bar_sources[key] = str(source)
        self._bar_sources.move_to_end(key)
        while len(self._bar_sources) > _MAX_BAR_SOURCES:
            self._bar_sources.popitem(last=False)

    def bar_source_blocked_reason(self, symbol: str) -> str | None:
        """该品种 bar 源阻断原因（CTP-C）；None = 有可用 final。"""
        return self._bar_blocked.get(str(symbol))

    def set_bar_source_blocked(
        self,
        symbol: str,
        reason: str | None,
        *,
        detail: str | None = None,
        ts: datetime | None = None,
    ) -> bool:
        """按 symbol 阻断/恢复 bar 源；只取消 PENDING OPEN（CTP-C）。"""
        key = str(symbol)
        value = reason or None
        previous = self._bar_blocked.get(key)
        event_ts = (
            _local_naive(ts) if ts is not None else (self._watermark or datetime.now())
        )
        if value is None:
            if previous is None:
                return False
            self._bar_blocked.pop(key, None)
            self._bar_blocked_detail.pop(key, None)
            self._emit(
                "DATA_GAP_RECOVERED",
                ts=event_ts,
                symbol=key,
                payload={"previous_reason": previous, "scope": "bar_source"},
                reason="bar 来源恢复，重新评估信号",
            )
            return True
        if previous == value:
            self._bar_blocked_detail[key] = detail
            return False
        self._bar_blocked[key] = value
        self._bar_blocked_detail[key] = detail
        self._book.cancel_pending_opens(value, event_ts, symbol=key)
        self._emit(
            "DATA_GAP",
            ts=event_ts,
            symbol=key,
            severity="WARNING",
            payload={
                "reason_code": value,
                "detail": detail,
                "scope": "bar_source",
            },
            reason=detail or "该品种无可用 final bar，停止新开仓",
        )
        return True

    def set_quote_blocked(
        self,
        symbol: str,
        contract: str,
        reason: str | None,
        *,
        detail: str | None = None,
        ts: datetime | None = None,
    ) -> bool:
        """按 ``(symbol, contract)`` 阻断/恢复行情；返回状态是否变化。

        P0：只取消同合约的 PENDING OPEN，不阻断其它品种；账号级会话/对账
        阻断仍用 ``set_live_blocked``。
        """
        key = (str(symbol), str(contract))
        value = reason or None
        previous = self._quote_blocked.get(key)
        event_ts = (
            _local_naive(ts) if ts is not None else (self._watermark or datetime.now())
        )
        if value is None:
            if previous is None:
                return False
            self._quote_blocked.pop(key, None)
            self._quote_blocked_detail.pop(key, None)
            self._emit(
                "DATA_GAP_RECOVERED",
                ts=event_ts,
                symbol=key[0],
                payload={
                    "previous_reason": previous,
                    "contract": key[1],
                    "scope": "quote",
                },
                reason="该合约行情恢复，重新评估信号",
            )
            return True
        if previous == value:
            self._quote_blocked_detail[key] = detail
            return False
        self._quote_blocked[key] = value
        self._quote_blocked_detail[key] = detail
        self._book.cancel_pending_opens(
            value, event_ts, symbol=key[0], contract=key[1]
        )
        self._emit(
            "DATA_GAP",
            ts=event_ts,
            symbol=key[0],
            severity="WARNING",
            payload={
                "reason_code": value,
                "detail": detail,
                "contract": key[1],
                "scope": "quote",
            },
            reason=detail or "该合约行情不可用，停止新开仓",
        )
        return True

    def _quote_block_reason(self, symbol: str, contract: str) -> str | None:
        """实例级优先，其次该合约行情阻断。"""
        if self._live_block_reason is not None:
            return self._live_block_reason
        return self._quote_blocked.get((str(symbol), str(contract)))

    def set_rolling_symbols(self, symbols: set[str] | frozenset[str]) -> None:
        """换月计划进行中的品种（OPEN/CLOSE 均拒绝，INV-ROLL-10）。"""
        self._rolling_symbols = frozenset(str(symbol) for symbol in symbols)

    def set_draining(self, draining: bool) -> None:
        """DRAINING：只允许减仓/保护，不再产生新 OPEN（取消 PENDING OPEN）。"""
        value = bool(draining)
        if value == self._draining:
            return
        self._draining = value
        if value:
            self._book.cancel_pending_opens(
                "DRAINING", self._watermark or datetime.now()
            )

    def set_live_blocked(
        self,
        reason: str | None,
        *,
        detail: str | None = None,
        ts: datetime | None = None,
    ) -> bool:
        """行情/交易链路不可用：取消 PENDING OPEN，CLOSE/保护保留。"""
        value = reason or None
        if value == self._live_block_reason:
            return False
        previous = self._live_block_reason
        self._live_block_reason = value
        self._live_block_detail = detail
        event_ts = (
            _local_naive(ts) if ts is not None else (self._watermark or datetime.now())
        )
        if value is not None:
            self._book.cancel_pending_opens(value, event_ts)
            self._emit(
                "DATA_GAP",
                ts=event_ts,
                severity="WARNING",
                payload={"reason_code": value, "detail": detail},
                reason=detail or "行情/交易链路不可用，停止新开仓",
            )
        else:
            self._emit(
                "DATA_GAP_RECOVERED",
                ts=event_ts,
                payload={"previous_reason": previous},
                reason="行情/交易链路恢复，重新评估信号",
            )
        return True

    def set_external_positions(self, symbols: set[str] | frozenset[str]) -> None:
        """外部/非本策略持仓品种（``adopt_external=false`` 时禁止新开仓）。"""
        self._external_positions = {str(symbol) for symbol in symbols}

    def rules_for_timeframe(self, timeframe: str) -> tuple[str, ...]:
        if timeframe not in self._evaluation_tfs:
            return ()
        return self._entrypoint_names

    @property
    def rule_ids(self) -> tuple[str, ...]:
        return self._entrypoint_names

    # ---- 只读 ----
    @property
    def kind(self) -> str:
        return LIVE_KIND_CODE

    @property
    def events(self) -> list[IrEvent]:
        return list(self._events)

    @property
    def logs(self) -> list[tuple[str, str, datetime]]:
        return list(self._logs)

    @property
    def ownership_view(self) -> dict[str, OwnershipView]:
        return self._book.ownership_view

    @property
    def intents(self) -> tuple[LiveIntent, ...]:
        return self._book.intents

    @property
    def pending_intents(self) -> tuple[LiveIntent, ...]:
        return self._book.pending_intents

    @property
    def rejected_bar_counts(self) -> dict[str, int]:
        return dict(self._rejected_bars)

    @property
    def cancelled_reasons(self) -> dict[str, int]:
        return self._book.cancelled_reasons

    @property
    def released_ownership(self) -> tuple[OwnershipView, ...]:
        return self._book.released_ownership

    def drain_events(self) -> list[IrEvent]:
        events = self._events[self._event_cursor :]
        self._event_cursor = len(self._events)
        return list(events)

    def drain_intents(self) -> list[LiveIntent]:
        return self._book.drain_intents()

    # ---- 驱动 ----
    def register_bar(self, bar: Bar) -> bool:
        """只接受完整 final bar；provisional/partial/非 final 一律拒绝。"""
        bar = _local_bar(bar)
        reason = bar_rejection_reason(bar)
        if reason is not None:
            self._rejected_bars[reason] += 1
            return False
        if _TF_BY_MINUTES.get(bar.interval_minutes) is None:
            raise ValidationError(f"不支持的 bar 周期：{bar.interval_minutes} 分钟")
        bars = self._closed.setdefault((bar.symbol, bar.interval_minutes), [])
        if bars and bar.ts <= bars[-1].ts:
            return False
        bars.append(bar)
        return True

    def shift_symbol_history(
        self,
        symbol: str,
        *,
        offset: Decimal | None = None,
        factor: Decimal | None = None,
    ) -> int:
        """换月触发：对本品种已注册历史窗口做增量后复权平移（路 A Q3③）。

        - ``_closed``（ctx.history/bars 数据源）内该品种全部周期 bar 平移并
          打 ``adj=True``（INV-ADJ-2）；
        - ``_indicator_states`` 增量状态按平移后窗口**重放重建**，并回填
          ``_indicator_prev``（ctx.indicator 的 prev 语义保持连续）、清除
          ``_indicator_cache``（close_ts 缓存在平移后已失效）；
        - ``_bars``（仅执行时点索引，ts）与 ``_book`` 不动。
        """
        if offset is None and factor is None:
            return 0
        shifted = 0
        for key in list(self._closed):
            closed_symbol, minutes = key
            if closed_symbol != symbol:
                continue
            bars = self._closed[key]
            if not bars:
                continue
            self._closed[key] = [
                _shift_bar(bar, offset=offset, factor=factor) for bar in bars
            ]
            shifted += len(bars)
        for state_key in [k for k in self._indicator_states if k[0] == symbol]:
            _symbol, timeframe, name, params_key = state_key
            tf_minutes = TIMEFRAME_MINUTES.get(timeframe)
            bars = self._closed.get((symbol, tf_minutes), []) if tf_minutes else []
            state: dict[str, object] = {}
            values: list[Decimal] = []
            window: list[Bar] = []
            for bar in bars:
                window.append(bar)
                value = compute_indicator(name, dict(params_key), window, state)
                if value is not None:
                    values.append(value)
            self._indicator_states[state_key] = state
            if len(values) >= 2:
                self._indicator_prev[state_key] = values[-2]
            else:
                # 平移后无上一值：清掉旧 prev，避免跨换月段残留假 prev。
                self._indicator_prev.pop(state_key, None)
            self._indicator_cache.pop(state_key, None)
        return shifted

    def seed_history(
        self, bars: Mapping[tuple[str, str], Sequence[Bar]]
    ) -> None:
        """预热历史闭合 bar：只建缓存/去重水位，不调用 on_bar 产生信号。"""
        last_close: datetime | None = None
        last_bar_ts: dict[tuple[str, str], datetime] = {}
        for (symbol, timeframe), items in bars.items():
            for raw_bar in items:
                bar = _local_bar(raw_bar)
                if bar_rejection_reason(bar) is not None:
                    continue
                if self.register_bar(bar):
                    previous_bar_ts = last_bar_ts.get((symbol, timeframe))
                    if previous_bar_ts is None or bar.ts > previous_bar_ts:
                        last_bar_ts[(symbol, timeframe)] = bar.ts
                close_ts = bar.ts + timedelta(minutes=bar.interval_minutes)
                if last_close is None or close_ts > last_close:
                    last_close = close_ts
        for symbol in self._symbols:
            for timeframe in self._evaluation_tfs:
                bar_ts = last_bar_ts.get((symbol, timeframe))
                if bar_ts is None:
                    continue
                for rule_id in self._entrypoint_names:
                    key = (symbol, timeframe, rule_id)
                    previous = self._decided.get(key)
                    if previous is None or bar_ts > previous:
                        self._decided[key] = bar_ts
                    state = self._states.setdefault((symbol, rule_id), {})
                    existing = state.get("last_bars")
                    merged: dict[str, datetime] = {}
                    if isinstance(existing, dict):
                        merged.update(
                            {
                                str(key): value
                                for key, value in existing.items()
                                if isinstance(value, datetime)
                            }
                        )
                    merged[timeframe] = bar_ts
                    state["last_bars"] = merged
        if last_close is not None and (
            self._watermark is None or last_close > self._watermark
        ):
            self._watermark = last_close

    def advance_to(self, event_ts: datetime) -> None:
        event_ts = _local_naive(event_ts)
        if self._watermark is None or event_ts > self._watermark:
            self._watermark = event_ts
        self._book.expire(event_ts, cancel_at_deadline=not self._live)

    def on_execution_bar(self, bar: Bar) -> list[LiveIntent]:
        """执行窗口：把本根执行 bar 的 PENDING intent 交给 sandbox executor。

        provisional/partial/非 final 执行 bar 不得触发执行窗口（F-82）；
        与信号门禁一致，避免外部驱动绕过 ``register_bar``。
        """
        bar = _local_bar(bar)
        if bar_rejection_reason(bar) is not None:
            return []
        return self._book.executable(bar.symbol, bar.ts)

    def execution_window(self, bar: Bar) -> tuple[LiveIntent, ...]:
        """生产 SIM 执行窗口：校验后 PENDING → EXECUTING（不撮合）。"""
        bar = _local_bar(bar)
        reason = bar_rejection_reason(bar)
        if reason is not None:
            self._rejected_bars[reason] += 1
            return ()
        tf = _TF_BY_MINUTES.get(bar.interval_minutes)
        if tf != self._execution_tf or bar.symbol not in self._symbols:
            return ()
        key = (bar.symbol, bar.ts)
        if key in self._live_exec_seen:
            return ()
        self._live_exec_seen.add(key)
        handed = self._book.execution_window(
            bar.symbol,
            bar,
            blocked=lambda intent: self._execution_blocked_reason(intent, bar),
        )
        return tuple(handed)

    def _execution_blocked_reason(self, intent: LiveIntent, bar: Bar) -> str | None:
        if intent.symbol in self._rolling_symbols:
            return ROLL_IN_PROGRESS
        if Decimal(bar.volume) <= ZERO or Decimal(bar.open) <= ZERO:
            return "MARKET_NOT_TRADABLE"
        if (
            Decimal(bar.high) <= ZERO
            or Decimal(bar.low) <= ZERO
            or Decimal(bar.close) <= ZERO
            or Decimal(bar.high) < Decimal(bar.low)
        ):
            return "MARKET_ABNORMAL"
        if intent.action == "OPEN":
            blocked = self._quote_block_reason(intent.symbol, intent.contract)
            if blocked is not None:
                return blocked
            bar_blocked = self._bar_blocked.get(str(intent.symbol))
            if bar_blocked is not None:
                return bar_blocked
            state = self._states.get((intent.symbol, intent.rule_id))
            if state is not None and bool(state.get("data_gap", False)):
                return "DATA_GAP"
            if (
                intent.symbol in self._external_positions
                and intent.symbol not in self._book.ownership_view
            ):
                return "EXTERNAL_POSITION_BLOCKED"
            if intent.symbol in self._book.ownership_view:
                return "POSITION_HELD_BLOCKED"
            owner = self._book.active_open(intent.symbol)
            if owner is not None and owner.status != "PENDING":
                return "POSITION_HELD_BLOCKED"
            return None
        ownership = self._book.ownership_for(intent.symbol)
        if (
            ownership is None
            or ownership.rule_id != intent.rule_id
            or ownership.direction != intent.direction
        ):
            return "NO_POSITION"
        if self._book.active_close(
            intent.symbol, exclude_key=intent.intent_key
        ) is not None:
            return CLOSE_IN_FLIGHT
        return None

    def on_signal_bar(self, bar: Bar, rule_id: str) -> None:
        """评估周期闭合：父进程同步路径（replay/受控测试）。

        生产 SIM 由 :meth:`evaluate_signal_bar` 在 bwrap worker 内执行。
        """
        bar = _local_bar(bar)
        if not self._accept_signal_bar(bar, rule_id):
            return
        close_ts = bar.ts + timedelta(minutes=bar.interval_minutes)
        self._ensure_started(rule_id, bar.symbol, bar)
        self._call_entrypoint(rule_id, bar.symbol, bar, close_ts)

    def replay(self) -> LiveReplayResult:
        """按设计 §5.1 排序回放全部 bar；不撮合，只产生/取消 intent。"""
        events = _build_code_events(
            self._bars, self._symbols, self._evaluation_tfs, self._execution_tf, self._entrypoint_names
        )
        processed = 0
        for event in events:
            self.advance_to(event.close_ts)
            accepted = self.register_bar(event.bar)
            # register_bar 返回 False 有两种来源：行情门禁拒绝（provisional/
            # partial/非 final）与重复/迟到 bar。只有前者必须阻断执行/信号；
            # 后者保持既有去重语义（signal/execution 事件与 bar 事件共用同一根）。
            if not accepted and bar_rejection_reason(event.bar) is not None:
                continue
            if event.kind == "execution":
                self.on_execution_bar(event.bar)
            elif event.kind == "signal":
                self.on_signal_bar(event.bar, event.rule_id)
            processed += 1
        self._book.finalize()
        return LiveReplayResult(
            runtime_kind=LIVE_KIND_CODE,
            bars_processed=processed,
            events=tuple(self._events),
            intents=self._book.intents,
            intent_cancelled_reason=self._book.cancelled_reasons,
        )

    # ---- 外部执行回执（sandbox）----
    def apply_fill(
        self,
        intent_key: str,
        *,
        ts: datetime,
        quantity: Decimal | None = None,
        complete: bool = True,
    ) -> LiveIntent | None:
        return self._book.apply_fill(
            intent_key, ts=ts, quantity=quantity, complete=complete
        )

    def apply_reject(self, intent_key: str, reason: str, *, ts: datetime) -> LiveIntent | None:
        return self._book.apply_reject(intent_key, reason, ts=ts)

    def apply_execution_fill(
        self,
        intent_key: str,
        *,
        quantity: Decimal,
        ts: datetime,
        complete: bool = True,
    ) -> LiveIntent | None:
        return self._book.apply_fill(
            intent_key, ts=ts, quantity=quantity, complete=complete
        )

    def apply_execution_reject(
        self, intent_key: str, *, reason: str, ts: datetime
    ) -> LiveIntent | None:
        return self._book.apply_reject(intent_key, reason, ts=ts)

    def apply_external_close_fill(
        self,
        symbol: str,
        quantity: Decimal,
        *,
        ts: datetime,
        order_id: str,
        filled_quantity: Decimal | None = None,
        trade_id: str | None = None,
        account_id: int | None = None,
    ) -> bool:
        """外部/手工平仓成交（未知 order_id）：按 symbol 扣减归属。"""
        return self._book.apply_external_close_fill(
            symbol,
            quantity,
            ts=ts,
            order_id=order_id,
            filled_quantity=filled_quantity,
            trade_id=trade_id,
            account_id=account_id,
        )

    # ---- C2 订单回执（order_id 维度）----
    def attach_order(
        self, intent_key: str, order_id: str, *, ts: datetime
    ) -> LiveIntent | None:
        return self._book.attach_order(intent_key, order_id, ts=ts)

    def order_intent_key(self, order_id: str) -> str | None:
        return self._book.order_intent_key(order_id)

    def apply_order_fill(
        self,
        intent_key: str,
        *,
        order_id: str,
        cumulative: Decimal,
        ts: datetime,
        complete: bool = False,
    ) -> LiveIntent | None:
        return self._book.apply_order_fill(
            intent_key,
            order_id=order_id,
            cumulative=cumulative,
            ts=ts,
            complete=complete,
        )

    def apply_order_terminal(
        self,
        intent_key: str,
        *,
        status: str,
        cumulative: Decimal,
        ts: datetime,
        order_id: str | None = None,
        reason: str | None = None,
    ) -> LiveIntent | None:
        return self._book.apply_order_terminal(
            intent_key,
            status=status,
            cumulative=cumulative,
            ts=ts,
            order_id=order_id,
            reason=reason,
        )

    def cancel_execution(
        self, intent_key: str, reason: str, *, ts: datetime
    ) -> LiveIntent | None:
        return self._book.cancel_execution(intent_key, reason, ts=ts)

    def expire_order_acks(
        self, now: datetime, timeout_seconds: float
    ) -> tuple[LiveIntent, ...]:
        return self._book.expire_order_acks(now, timeout_seconds)

    def drain_late_fills(self) -> list[LateFill]:
        """取出并清空迟到位回填记录（调用方写 audit/risk，不重复）。"""
        return self._book.drain_late_fills()

    def request_cancel(self, symbol: str, rule_id: str, *, ts: datetime) -> LiveIntent | None:
        """sdk ``cancel`` 的 C1 入口：取消本规则本品种活动 PENDING intent。"""
        active = self._book.pending_intents
        for intent in active:
            if intent.symbol == symbol and intent.rule_id == rule_id:
                return self._book.cancel(intent.intent_key, "ACTION_CANCEL", ts)
        return None

    # ---- 重启边界 ----
    def export_snapshot(self) -> LiveRuntimeSnapshot:
        states = []
        for (symbol, rule_id), state in self._states.items():
            last_source, last_ts = _latest_bar_source(self._bar_sources, symbol)
            states.append(
                SymbolStateSnapshot(
                    symbol=symbol,
                    rule_id=rule_id,
                    phase=str(state.get("phase") or "") or None,
                    reason=str(state.get("reason") or "") or None,
                    data_gap=bool(state.get("data_gap", False)),
                    error_state=str(state.get("error_state") or "NORMAL"),
                    user_state=dict(state),
                    last_bar_source=last_source,
                    last_bar_ts=last_ts,
                    bar_blocked_reason=self._bar_blocked.get(symbol),
                )
            )
        decided = tuple(
            DecidedBar(symbol, tf, rule_id, bar_ts)
            for (symbol, tf, rule_id), bar_ts in self._decided.items()
        )
        return LiveRuntimeSnapshot(
            instance_id=self.spec.instance_id,
            kind=LIVE_KIND_CODE,
            last_event_seq=self._seq,
            watermark=self._watermark,
            states=tuple(states),
            decided=decided,
            ownership=tuple(self._book.ownership_view.values()),
            recovering=self._recovering,
        )

    def restore_snapshot(self, snapshot: LiveRuntimeSnapshot) -> None:
        """恢复用户 state/ownership/去重水位；intent 与行情缓存不恢复。"""
        if snapshot.instance_id != self.spec.instance_id or snapshot.kind != LIVE_KIND_CODE:
            raise ValidationError("恢复快照与运行时实例/kind 不匹配")
        # C5：DB timestamptz 读出为 aware；统一换回本地 naive 再比较/落内存。
        watermark = (
            _local_naive(snapshot.watermark) if snapshot.watermark is not None else None
        )
        if watermark is not None and (
            self._watermark is None or watermark > self._watermark
        ):
            self._watermark = watermark
        self._seq = snapshot.last_event_seq
        self._live_exec_seen.clear()
        self._states = {
            (item.symbol, item.rule_id): self._normalize_user_state(item.user_state)
            for item in snapshot.states
        }
        for decided in snapshot.decided:
            bar_ts = _local_naive(decided.bar_ts)
            key = (decided.symbol, decided.timeframe, decided.rule_id)
            previous = self._decided.get(key)
            if previous is None or bar_ts > previous:
                self._decided[key] = bar_ts
        self._book.restore_ownership(
            [
                replace(view, acquired_at=_local_naive(view.acquired_at))
                for view in snapshot.ownership
            ]
        )
        self._recovering = True
        if watermark is not None:
            self._emit(
                "RECOVERY_STARTED",
                ts=watermark,
                payload={
                    "last_event_seq": snapshot.last_event_seq,
                    "pending_intents_dropped": True,
                },
                reason="恢复快照只恢复状态/ownership/水位，不恢复 PENDING intent",
            )

    @staticmethod
    def _normalize_user_state(user_state: Mapping[str, object]) -> dict[str, object]:
        """用户 state 深拷贝；``last_bars`` 中的时间统一为本地 naive（C5）。"""
        state = dict(user_state)
        last_bars = state.get("last_bars")
        if isinstance(last_bars, Mapping):
            state["last_bars"] = {
                str(tf): _local_naive(ts) if isinstance(ts, datetime) else ts
                for tf, ts in last_bars.items()
            }
        return state

    def complete_recovery(self, ts: datetime | None = None) -> None:
        if not self._recovering:
            return
        self._recovering = False
        event_ts = _local_naive(ts) if ts is not None else self._watermark
        if event_ts is not None:
            self._emit(
                "RECOVERY_COMPLETED",
                ts=event_ts,
                payload={"last_event_seq": self._seq},
                reason="历史重放完成，允许重新开仓",
            )

    # ---- 内部 ----
    def _ensure_entrypoints(self) -> dict[str, Strategy]:
        """同步 replay 路径惰性加载用户代码（生产 SIM 不调用）。"""
        if self._entrypoints is None:
            if self.spec.code is None:
                raise StrategyContractViolation(
                    "CODE_INVALID",
                    "CODE 运行时缺少策略源码",
                    instance_id=self.spec.instance_id,
                )
            self._entrypoints = load_code_entrypoints(
                self.spec.code,
                self.spec.code_entrypoints,
                sdk_version=2,
            )
        return self._entrypoints

    def _accept_signal_bar(self, bar: Bar, rule_id: str) -> bool:
        """评估门禁 + 去重；返回是否应该调用该规则入口。"""
        if bar.final is not True or bar.provisional or bar.partial:
            return False
        tf = _TF_BY_MINUTES.get(bar.interval_minutes)
        if tf is None or tf not in self._evaluation_tfs:
            return False
        if rule_id not in self._entrypoint_names:
            return False
        symbol = bar.symbol
        if symbol not in self._symbols:
            return False
        decided_key = (symbol, tf, rule_id)
        previous = self._decided.get(decided_key)
        if previous is not None and bar.ts <= previous:
            return False
        self._decided[decided_key] = bar.ts
        return True

    def _ensure_started(self, rule_id: str, symbol: str, bar: Bar) -> None:
        key = (symbol, rule_id)
        if key in self._started:
            return
        self._started.add(key)
        ctx = self._context(rule_id, symbol, bar)
        try:
            self._ensure_entrypoints()[rule_id].on_start(ctx)
        except SdkPrivateAccessError:
            raise
        except Exception as exc:  # noqa: BLE001 - 单 (symbol,rule) 异常不阻断其他品种
            self._state_error(symbol, rule_id, bar, exc)
            return
        # on_start 只做初始化，不产生交易意图（信号只允许在评估 bar 的 on_bar 产生，
        # 否则 execution_open_ts 可能早于信号收盘，破坏 next_open 语义）。

    def _call_entrypoint(
        self,
        rule_id: str,
        symbol: str,
        bar: Bar,
        close_ts: datetime,
    ) -> None:
        entrypoint = self._ensure_entrypoints().get(rule_id)
        if entrypoint is None:
            return
        ctx = self._context(rule_id, symbol, bar)
        try:
            entrypoint.on_bar(ctx, bar)
        except SdkPrivateAccessError:
            raise
        except Exception as exc:  # noqa: BLE001 - 单 (symbol,rule) 异常不阻断其他品种
            self._state_error(symbol, rule_id, bar, exc)
            return
        requests = [
            _SignalRequest(
                action=action.action,
                direction=action.direction,
                reason=action.reason,
                intent_id=action.intent_id,
                lots=action.lots,
                stop_loss=action.stop_loss,
                take_profit=action.take_profit,
                kind=action.kind,
                trigger_price=action.trigger_price,
                quantity=(
                    Decimal(action.quantity)
                    if action.quantity is not None
                    else None
                ),
                symbol=action.symbol,
                error=action.error,
            )
            for action in ctx.actions
        ]
        # 同步 replay/受控路径不落 DB：显式拒绝保护单更新，绝不静默丢弃；
        # 生产 SIM 由 ``evaluate_signal_bar`` 的沙箱结果路径正确 await 执行。
        protective = [
            request for request in requests if request.action == "PROTECTIVE_UPDATE"
        ]
        for request in protective:
            self._emit(
                "INTENT_REJECTED",
                ts=close_ts,
                bar_close_ts=close_ts,
                symbol=symbol,
                rule_id=rule_id,
                timeframe=_TF_BY_MINUTES.get(bar.interval_minutes),
                severity="WARNING",
                payload={
                    "action": "PROTECTIVE_UPDATE",
                    "error_code": "PROTECTIVE_UPDATE_UNAVAILABLE",
                    "kind": request.kind,
                },
                reason="同步 replay 路径不支持保护单更新（生产走沙箱父进程落库）",
            )
        requests = [
            request for request in requests if request.action != "PROTECTIVE_UPDATE"
        ]
        self._handle_requests(requests, symbol, rule_id, bar, close_ts)

    def _state_error(
        self, symbol: str, rule_id: str, bar: Bar, exc: Exception
    ) -> None:
        ts = bar.ts + timedelta(minutes=bar.interval_minutes)
        self._states.setdefault((symbol, rule_id), {})["error_state"] = "ERROR"
        self._emit(
            "STATE_INVALID",
            ts=ts,
            bar_close_ts=ts,
            symbol=symbol,
            rule_id=rule_id,
            timeframe=_TF_BY_MINUTES.get(bar.interval_minutes),
            severity="ERROR",
            payload={"error": type(exc).__name__},
            reason=str(exc)[:200],
        )

    def _handle_requests(
        self,
        requests: Sequence[_SignalRequest],
        symbol: str,
        rule_id: str,
        bar: Bar,
        close_ts: datetime,
    ) -> None:
        """SDK v2 声明动作 → OrderIntent；所有 ownership/风控门禁仍由父进程执行。"""
        tf = _TF_BY_MINUTES.get(bar.interval_minutes) or self._execution_tf
        ownership = self._book.ownership_for(symbol)
        for request in requests:
            quantity = Decimal("0")
            quantity_mode = "ALL"
            requested_lots: int | None = None
            stop_loss_price: Decimal | None = None
            take_profit_price: Decimal | None = None
            if request.error:
                self._emit(
                    "INTENT_REJECTED",
                    ts=close_ts,
                    bar_close_ts=close_ts,
                    symbol=symbol,
                    rule_id=rule_id,
                    timeframe=tf,
                    severity="WARNING",
                    payload={"action": request.action, "error_code": "ACTION_INVALID"},
                    reason=request.error,
                )
                continue
            if request.action == "CANCEL":
                self._cancel_request(symbol, rule_id, request.intent_id, close_ts)
                continue
            if request.action not in {"AUTO", "OPEN", "CLOSE"}:
                self._emit(
                    "INTENT_REJECTED",
                    ts=close_ts,
                    bar_close_ts=close_ts,
                    symbol=symbol,
                    rule_id=rule_id,
                    timeframe=tf,
                    severity="WARNING",
                    payload={"action": request.action, "error_code": "ACTION_UNKNOWN"},
                    reason=f"未知动作 {request.action!r}，拒绝创建 intent",
                )
                continue
            if symbol in self._external_positions and ownership is None:
                self._emit(
                    "EXTERNAL_POSITION_BLOCKED",
                    ts=close_ts,
                    bar_close_ts=close_ts,
                    symbol=symbol,
                    rule_id=rule_id,
                    timeframe=tf,
                    severity="WARNING",
                    payload={"symbol": symbol},
                    reason="外部持仓默认不接管（adopt_external=false），禁止新开仓",
                )
                continue
            if request.action == "OPEN" or (
                request.action == "AUTO" and ownership is None
            ):
                blocked = self._quote_block_reason(symbol, str(bar.contract or ""))
                if blocked is not None:
                    self._emit(
                        "INTENT_REJECTED",
                        ts=close_ts,
                        bar_close_ts=close_ts,
                        symbol=symbol,
                        rule_id=rule_id,
                        timeframe=tf,
                        severity="WARNING",
                        payload={
                            "action": "OPEN",
                            "error_code": "LIVE_FEED_UNAVAILABLE",
                            "reason_code": blocked,
                            "detail": self._live_block_detail
                            if self._live_block_reason is not None
                            else self._quote_blocked_detail.get(
                                (symbol, str(bar.contract or ""))
                            ),
                        },
                        reason="行情/交易链路不可用，只允许减仓/保护，禁止新开仓",
                    )
                    continue
                # CTP-C：LIVE 开仓必须能标注 bar 来源；未登记即拒绝，
                # 不允许 NULL bar_source 落库（设计 §7.2）。
                if (
                    self.live_mode
                    and self._bar_sources.get((symbol, tf, bar.ts)) is None
                ):
                    self._emit(
                        "INTENT_REJECTED",
                        ts=close_ts,
                        bar_close_ts=close_ts,
                        symbol=symbol,
                        rule_id=rule_id,
                        timeframe=tf,
                        severity="WARNING",
                        payload={
                            "action": "OPEN",
                            "error_code": BAR_SOURCE_MISSING,
                        },
                        reason=(
                            "LIVE 开仓 intent 缺少 bar 来源（CTP/TQ 未登记），"
                            "拒绝创建"
                        ),
                    )
                    continue
                if ownership is not None:
                    self._emit(
                        "POSITION_HELD_BLOCKED",
                        ts=close_ts,
                        bar_close_ts=close_ts,
                        symbol=symbol,
                        rule_id=rule_id,
                        timeframe=tf,
                        payload={
                            "owner_rule": ownership.rule_id,
                            "remaining_qty": str(ownership.remaining_qty),
                        },
                        reason="同品种已有活动归属，stack=false 不允许加仓/接管",
                    )
                    continue
                if request.direction not in ("LONG", "SHORT"):
                    self._emit(
                        "INTENT_REJECTED",
                        ts=close_ts,
                        bar_close_ts=close_ts,
                        symbol=symbol,
                        rule_id=rule_id,
                        timeframe=tf,
                        severity="WARNING",
                        payload={"action": "OPEN", "error_code": "DIRECTION_INVALID"},
                        reason=f"开仓方向非法：{request.direction!r}",
                    )
                    continue
                action = "OPEN"
                direction = request.direction
                resolved = self._resolve_open_quantity(
                    request, symbol, rule_id, bar, direction, tf, close_ts
                )
                if resolved is None:
                    continue
                quantity, quantity_mode, requested_lots = resolved
                stop_loss_price = request.stop_loss
                take_profit_price = request.take_profit
            else:
                # CLOSE / AUTO(已有反向归属)：只平本规则 ownership。
                if ownership is None or ownership.rule_id != rule_id:
                    self._emit(
                        "INTENT_REJECTED",
                        ts=close_ts,
                        bar_close_ts=close_ts,
                        symbol=symbol,
                        rule_id=rule_id,
                        timeframe=tf,
                        severity="WARNING",
                        payload={"action": "CLOSE", "error_code": "NO_POSITION"},
                        reason="没有本规则的活动归属，拒绝平仓 intent",
                    )
                    continue
                if (
                    request.action == "AUTO"
                    and ownership.direction == request.direction
                ):
                    self._emit(
                        "POSITION_HELD_BLOCKED",
                        ts=close_ts,
                        bar_close_ts=close_ts,
                        symbol=symbol,
                        rule_id=rule_id,
                        timeframe=tf,
                        payload={"owner_rule": ownership.rule_id},
                        reason="同方向已有归属，stack=false 不叠加",
                    )
                    continue
                action = "CLOSE"
                direction = ownership.direction
                quantity = ownership.remaining_qty
                quantity_mode = "ALL"
                requested_lots = None
                stop_loss_price = None
                take_profit_price = None
            # 换月后新主力 bar 的 contract 与 ownership 不同：CLOSE 必须平
            # ownership 所在合约，否则会把旧仓归属错误消耗到新合约报单上。
            contract = (
                ownership.contract
                if action == "CLOSE" and ownership is not None
                else str(bar.contract or "").strip()
            )
            if not contract:
                # C2：live 禁止 {symbol}9999 占位；SHFE 平仓无法拆今昨时必须
                # fail-closed（不建 intent、不下发固定 CLOSE），并留告警事件。
                self._emit(
                    "INTENT_REJECTED",
                    ts=close_ts,
                    bar_close_ts=close_ts,
                    symbol=symbol,
                    rule_id=rule_id,
                    timeframe=tf,
                    severity="WARNING",
                    payload={"action": action, "error_code": "CONTRACT_MISSING"},
                    reason=(
                        "SHFE 平仓行情缺少合约代码，无法拆今昨，fail-closed 取消"
                        if action == "CLOSE" and _is_shfe_symbol(symbol)
                        else "行情缺少合约代码，禁止用 9999 占位报单"
                    ),
                )
                continue
            if (self._recovering or self._draining) and action == "OPEN":
                error_code = (
                    "RECOVERY_OPEN_BLOCKED"
                    if self._recovering
                    else "DRAINING_OPEN_BLOCKED"
                )
                reason_text = (
                    "恢复模式只允许保护性平仓，禁止新开仓"
                    if self._recovering
                    else "实例正在 DRAINING，只允许减仓/保护，禁止新开仓"
                )
                self._emit(
                    "INTENT_REJECTED",
                    ts=close_ts,
                    bar_close_ts=close_ts,
                    symbol=symbol,
                    rule_id=rule_id,
                    timeframe=tf,
                    severity="WARNING",
                    payload={"action": "OPEN", "error_code": error_code},
                    reason=reason_text,
                )
                continue
            if action == "OPEN":
                # 同 symbol 只允许一个活动 OPEN（与 strategy_order_intents
                # 活动唯一索引 / max_open_per_symbol=1 对齐），**同 rule 的
                # PENDING 也不得被新信号 SUPERSEDED**：1m→1m 时每根信号都
                # 会命中上一根留下的 PENDING，supersede 会让窗口永远追不上
                # （C5 P0）。必须等待执行窗口完成（PENDING→EXECUTING）或
                # 成交/取消后再由下一根信号重新评估。
                owner_intent = self._book.active_open(symbol)
                if owner_intent is not None:
                    if owner_intent.rule_id != rule_id:
                        reason_text = "同品种已有其他规则的活动 OPEN intent，不重复开仓"
                    elif owner_intent.status == "PENDING":
                        reason_text = "本规则已有待执行的 OPEN intent，等待执行窗口完成"
                    else:
                        reason_text = "本规则已有执行中的 OPEN intent，不重复开仓"
                    self._emit(
                        "POSITION_HELD_BLOCKED",
                        ts=close_ts,
                        bar_close_ts=close_ts,
                        symbol=symbol,
                        rule_id=rule_id,
                        timeframe=tf,
                        payload={
                            "owner_rule": owner_intent.rule_id,
                            "owner_intent_key": owner_intent.intent_key,
                            "owner_status": owner_intent.status,
                        },
                        reason=reason_text,
                    )
                    continue
            if action == "CLOSE":
                # 同 (instance,symbol,CLOSE,account) 只允许一个活动 intent：
                # 旧 CLOSE 处于 PENDING/EXECUTING/UNKNOWN 时再建新 CLOSE 会
                # SUPERSEDE 已发单的旧 intent 并重复平仓，必须显式阻断。
                owner_close = self._book.active_close(symbol)
                if owner_close is not None:
                    self._emit(
                        CLOSE_IN_FLIGHT,
                        ts=close_ts,
                        bar_close_ts=close_ts,
                        symbol=symbol,
                        rule_id=rule_id,
                        timeframe=tf,
                        severity="WARNING",
                        payload={
                            "action": "CLOSE",
                            "owner_rule": owner_close.rule_id,
                            "owner_intent_key": owner_close.intent_key,
                            "owner_status": owner_close.status,
                        },
                        reason="同品种已有活动平仓 intent，不重复平仓",
                    )
                    continue
            self._book.create(
                rule_id=rule_id,
                symbol=symbol,
                contract=contract,
                action=action,
                direction=direction,
                quantity=quantity,
                quantity_mode=quantity_mode,
                requested_lots=requested_lots,
                signal_bar_close_ts=close_ts,
                signal_bar_close=Decimal(bar.close),
                signal_timeframe=tf,
                reason=request.reason or None,
                stop_loss_price=stop_loss_price,
                take_profit_price=take_profit_price,
                bar_source=self._bar_sources.get((symbol, tf, bar.ts)),
            )

    def _resolve_open_quantity(
        self,
        request: _SignalRequest,
        symbol: str,
        rule_id: str,
        bar: Bar,
        direction: str,
        tf: str,
        close_ts: datetime,
    ) -> tuple[Decimal, str, int | None] | None:
        """解析 CODE ``ctx.open`` 的 lots/保护价，返回 (手数, 模式, 固定手数)。

        - ``lots`` 为整数 → ``FIXED``；``"risk"`` → 用 ``stop_loss`` 距离与
          品种乘数按 ``initial_capital × risk_per_trade_pct`` 计算 ``RISK``；
        - 不支持/无法计算时写 ``INTENT_REJECTED`` 并返回 ``None``，**绝不**
          静默回退 1 手（C3 review P0）；
        - 止损/止盈为绝对价格，方向必须优于信号收盘价，否则拒绝开仓，
          避免成交后保护单立即触发。
        """
        close = Decimal(bar.close)

        def reject(error_code: str, reason: str) -> None:
            self._emit(
                "INTENT_REJECTED",
                ts=close_ts,
                bar_close_ts=close_ts,
                symbol=symbol,
                rule_id=rule_id,
                timeframe=tf,
                severity="WARNING",
                payload={"action": "OPEN", "error_code": error_code},
                reason=reason,
            )

        protection_error = _protection_price_error(
            request.stop_loss, request.take_profit, direction, close
        )
        if protection_error is not None:
            reject("PROTECTION_INVALID", protection_error)
            return None

        lots: object = request.lots if request.lots is not None else "risk"
        if isinstance(lots, bool):
            reject("LOTS_INVALID", "lots 只支持 'risk' 或正整数")
            return None
        if isinstance(lots, int):
            if lots <= 0:
                reject("LOTS_INVALID", "lots 必须为正整数")
                return None
            return Decimal(lots), "FIXED", lots
        if not (isinstance(lots, str) and lots.strip().lower() == "risk"):
            reject("LOTS_INVALID", "lots 只支持 'risk' 或正整数")
            return None
        stop_loss = request.stop_loss
        if stop_loss is None:
            reject(
                "LOTS_RISK_UNSUPPORTED",
                "lots='risk' 需要同时提供 stop_loss 才能按风险预算计算手数",
            )
            return None
        try:
            instrument = get_instrument(symbol, bar.contract or None)
        except KeyError:
            reject(
                "RISK_INSTRUMENT_MISSING",
                f"品种 {symbol!r} 缺少乘数元数据，无法计算风险手数",
            )
            return None
        per_lot_risk = abs(close - stop_loss) * Decimal(instrument.multiplier)
        if per_lot_risk <= ZERO:
            reject("POSITION_SIZE_ZERO", "止损距离为 0，无法计算风险手数")
            return None
        risk_pct = Decimal(self.spec.risk_per_trade_pct)
        if risk_pct <= ZERO:
            reject("RISK_BUDGET_INVALID", "risk_per_trade_pct 必须为正")
            return None
        budget = Decimal(self.spec.initial_capital) * risk_pct
        lots_value = int(
            (budget / per_lot_risk).to_integral_value(rounding=ROUND_FLOOR)
        )
        return Decimal(max(1, lots_value)), "RISK", None

    def _cancel_request(
        self,
        symbol: str,
        rule_id: str,
        intent_id: str | None,
        ts: datetime,
    ) -> None:
        """SDK v2 ``cancel``：只取消本规则本品种的 PENDING intent。"""
        target = None
        for intent in self._book.pending_intents:
            if intent.symbol != symbol or intent.rule_id != rule_id:
                continue
            if intent_id is not None and intent.intent_id != intent_id:
                continue
            target = intent
            break
        if target is None:
            self._emit(
                "INTENT_REJECTED",
                ts=ts,
                bar_close_ts=ts,
                symbol=symbol,
                rule_id=rule_id,
                severity="WARNING",
                payload={"action": "CANCEL", "error_code": "NO_PENDING_INTENT"},
                reason="没有可取消的 PENDING intent",
            )
            return
        self._book.cancel(target.intent_key, "ACTION_CANCEL", ts)

    # ---- B8-C3 CODE 沙箱 ----
    async def start_code_sandbox(self) -> None:
        """启动每实例 bwrap worker；失败 fail-closed，绝不在父进程执行用户代码。"""
        if self.spec.kind != LIVE_KIND_CODE or self._sandbox is not None:
            return
        sandbox = SandboxProcess(
            instance_id=self.spec.instance_id,
            limits=LIVE_CODE_SANDBOX_LIMITS,
            event_timeout_seconds=self._sandbox_timeout,
            # B8-C3/E：只允许显式 live CODE worker，不存在旧 worker 默认值。
            worker_module=LIVE_CODE_WORKER_MODULE,
            data_dir=None,
        )
        try:
            await sandbox.start(self._sandbox_init_payload())
            ready = await sandbox.next_message(
                timeout=LIVE_CODE_START_TIMEOUT_SECONDS
            )
        except Exception as exc:  # noqa: BLE001 - 转 SandboxError 供 supervisor 重试
            await sandbox.close()
            if isinstance(exc, SandboxError):
                raise
            raise SandboxError(f"CODE 沙箱启动失败：{exc}") from exc
        if ready.get("type") == "error":
            await sandbox.close()
            raise SandboxError(f"CODE 沙箱初始化失败：{ready.get('error')}")
        self._sandbox = sandbox

    async def stop_code_sandbox(self) -> None:
        sandbox, self._sandbox = self._sandbox, None
        if sandbox is None:
            return
        try:
            await sandbox.stop()
        except Exception:  # noqa: BLE001 - 停止失败不拖垮实例退出
            await sandbox.close()

    @property
    def sandbox_active(self) -> bool:
        return self._sandbox is not None

    def _sandbox_init_payload(self) -> dict[str, object]:
        if self.spec.code is None:
            raise StrategyContractViolation(
                "CODE_INVALID", "CODE 运行时缺少策略源码", instance_id=self.spec.instance_id
            )
        state = {
            f"{symbol}|{rule_id}": dict(payload)
            for (symbol, rule_id), payload in self._states.items()
        }
        history = [
            {
                "symbol": symbol,
                "timeframe": timeframe,
                "bars": [bar_to_payload(bar) for bar in items],
            }
            for (symbol, timeframe), items in self._bars.items()
            if timeframe in self._evaluation_tfs
        ]
        return {
            "instance_id": self.spec.instance_id,
            "code": self.spec.code,
            "entrypoints": dict(self.spec.code_entrypoints),
            "params": dict(self._params),
            "state": state,
            "symbols": list(self._symbols),
            "evaluation_timeframes": list(self._evaluation_tfs),
            "history": history,
        }

    async def evaluate_signal_bar(self, bar: Bar, rule_id: str) -> None:
        """生产 SIM：沙箱存在时在 bwrap worker 内执行；否则走父进程 replay 路径。"""
        bar = _local_bar(bar)
        if self._sandbox is None:
            self.on_signal_bar(bar, rule_id)
            return
        if not self._accept_signal_bar(bar, rule_id):
            return
        symbol = bar.symbol
        close_ts = bar.ts + timedelta(minutes=bar.interval_minutes)
        try:
            result = await asyncio.wait_for(
                self._sandbox.request(
                    {
                        "type": "bar",
                        "rule_id": rule_id,
                        "symbol": symbol,
                        "bar": bar_to_payload(bar),
                        "context": self._worker_context(symbol, rule_id),
                    }
                ),
                timeout=self._sandbox_timeout,
            )
        except TimeoutError as exc:
            await self.stop_code_sandbox()
            raise SandboxError(
                f"CODE 沙箱执行 {symbol}/{rule_id} 超时 {self._sandbox_timeout:.0f}s，已终止 worker"
            ) from exc
        except SandboxError:
            await self.stop_code_sandbox()
            raise
        await self._apply_worker_result(rule_id, symbol, bar, close_ts, result)

    def _worker_context(self, symbol: str, rule_id: str) -> dict[str, object]:
        state = self._states.get((symbol, rule_id), {})
        positions = [
            {
                "symbol": owned_symbol,
                "contract": owned.contract,
                "direction": owned.direction,
                "quantity": str(owned.remaining_qty),
                "avg_price": "0",
                "ownership_rule": owned.rule_id,
            }
            for owned_symbol, owned in self._book.ownership_view.items()
        ]
        orders = [
            {
                "intent_id": intent.intent_id,
                "intent_key": intent.intent_key,
                "symbol": intent.symbol,
                "action": intent.action,
                "direction": intent.direction,
                "quantity": str(intent.quantity),
                "status": intent.status,
                "reason": intent.reason,
            }
            for intent in self._book.pending_intents
        ]
        return {
            "positions": positions,
            "orders": orders,
            "state": dict(state),
            "phase": state.get("phase"),
            "reason": state.get("reason"),
            "data_gap": bool(state.get("data_gap", False)),
            "recovering": self._recovering,
            "draining": self._draining,
            "external": symbol in self._external_positions,
            "equity": str(self.spec.initial_capital),
            "available_margin": str(self.spec.initial_capital),
        }

    async def _apply_worker_result(
        self,
        rule_id: str,
        symbol: str,
        bar: Bar,
        close_ts: datetime,
        result: Mapping[str, object],
    ) -> None:
        state = self._states.setdefault((symbol, rule_id), {})
        worker_state = result.get("state")
        if isinstance(worker_state, dict):
            for key, value in worker_state.items():
                if key in {
                    "last_bars",
                    "data_gap",
                    "machine_state",
                    "error_state",
                    "phase",
                    "reason",
                }:
                    continue
                state[str(key)] = value
        logs = result.get("logs")
        if isinstance(logs, list):
            for item in logs:
                if isinstance(item, dict):
                    self._logs.append(
                        (
                            str(item.get("level") or "INFO"),
                            str(item.get("message") or ""),
                            datetime.now(),
                        )
                    )
        if bool(result.get("private_access")):
            raise SdkPrivateAccessError(
                str(result.get("error") or "运行时命中私有属性访问")
            )
        phase = result.get("phase")
        if isinstance(phase, str):
            previous = state.get("phase")
            state["phase"] = phase
            if previous != phase:
                self._emit(
                    "PHASE_CHANGED",
                    ts=close_ts,
                    bar_close_ts=close_ts,
                    symbol=symbol,
                    rule_id=rule_id,
                    timeframe=_TF_BY_MINUTES.get(bar.interval_minutes),
                    payload={"from": previous, "to": phase},
                    reason=str(result.get("reason") or "") or None,
                )
        reason = result.get("reason")
        if isinstance(reason, str):
            state["reason"] = reason
        error = result.get("error")
        if isinstance(error, str) and error:
            self._state_error(symbol, rule_id, bar, RuntimeError(error))
            return
        raw_actions = result.get("actions")
        requests: list[_SignalRequest] = []
        if isinstance(raw_actions, list):
            for item in raw_actions:
                if not isinstance(item, dict):
                    continue
                requests.append(_signal_request(item))
        protective = [
            request for request in requests if request.action == "PROTECTIVE_UPDATE"
        ]
        if protective:
            await self._handle_protective_updates(
                protective, symbol, rule_id, bar, close_ts
            )
        other = [
            request for request in requests if request.action != "PROTECTIVE_UPDATE"
        ]
        self._handle_requests(other, symbol, rule_id, bar, close_ts)

    async def _handle_protective_updates(
        self,
        requests: Sequence[_SignalRequest],
        symbol: str,
        rule_id: str,
        bar: Bar,
        close_ts: datetime,
    ) -> None:
        """R-08：父进程执行 ``PROTECTIVE_UPDATE``（实例/账号/合约由 spec 注入）。

        单个动作失败只写 ``INTENT_REJECTED`` + RiskEvent（独立事务、60s 节流），
        不抛异常拖垮整根 bar；同 bar 其它动作继续由 ``_handle_requests`` 处理。
        """
        tf = _TF_BY_MINUTES.get(bar.interval_minutes) or self._execution_tf
        account_id = self.spec.account_id
        ownership = self._book.ownership_for(symbol)
        current_symbol = str(symbol or "").strip()
        for request in requests:
            error_code: str
            error_reason: str
            severity = "P1"
            protective_id: str | None = None
            # P2：策略传入的 symbol 必须与当前 bar 品种一致；父进程绝不
            # 静默忽略它去更新当前 bar 品种的保护单。
            requested_symbol = str(request.symbol or "").strip()
            if request.error:
                error_code = "PROTECTIVE_UPDATE_INVALID"
                error_reason = request.error
            elif not requested_symbol or (
                requested_symbol.lower() != current_symbol.lower()
            ):
                error_code = "PROTECTIVE_SYMBOL_MISMATCH"
                error_reason = (
                    f"保护单更新品种 {requested_symbol or request.symbol!r} 与当前 bar "
                    f"品种 {current_symbol!r} 不一致，拒绝更新"
                )
            elif account_id is None:
                error_code = "PROTECTIVE_STRATEGY_UPDATE_NO_ACCOUNT"
                error_reason = "策略实例未绑定交易账号，拒绝更新保护单"
            elif ownership is None or not ownership.contract:
                error_code = "NO_POSITION"
                error_reason = "策略实例没有该品种的活动归属，拒绝更新保护单"
            else:
                try:
                    await protective_service.update_strategy_protective_order(
                        instance_id=self.spec.instance_id,
                        account_id=int(account_id),
                        contract=ownership.contract,
                        symbol=symbol,
                        kind=request.kind or "",
                        trigger_price=request.trigger_price,
                        quantity=request.quantity,
                        reason=request.reason,
                    )
                    continue
                except protective_service.ProtectiveError as exc:
                    error_code = exc.code
                    error_reason = exc.message
                    raw_id = exc.context.get("protective_id")
                    protective_id = str(raw_id) if raw_id is not None else None
                    if exc.code == protective_service.PROTECTIVE_STRATEGY_IDENTITY_MISMATCH:
                        severity = "P0"
                except ValidationError as exc:
                    error_code = "PROTECTIVE_UPDATE_INVALID"
                    error_reason = str(exc)
                except Exception as exc:  # noqa: BLE001 - 单动作失败不拖垮整根 bar
                    logger.warning(
                        "策略 %s 更新保护单失败（%s/%s）：%s",
                        self.spec.instance_id,
                        symbol,
                        request.kind,
                        exc,
                    )
                    error_code = "PROTECTIVE_UPDATE_FAILED"
                    error_reason = f"{type(exc).__name__}: {exc}"[:200]
            self._emit(
                "INTENT_REJECTED",
                ts=close_ts,
                bar_close_ts=close_ts,
                symbol=symbol,
                rule_id=rule_id,
                timeframe=tf,
                severity="WARNING",
                payload={
                    "action": "PROTECTIVE_UPDATE",
                    "error_code": error_code,
                    "kind": request.kind,
                },
                reason=error_reason,
            )
            await protective_service.record_strategy_protective_update_rejection(
                instance_id=self.spec.instance_id,
                account_id=int(account_id) if account_id is not None else None,
                reason_code=error_code,
                symbol=requested_symbol or current_symbol,
                kind=request.kind or "",
                contract=ownership.contract if ownership is not None else None,
                protective_id=protective_id,
                severity=severity,
            )

    def _context(self, rule_id: str, symbol: str, bar: Bar) -> CodeContext:
        access = _CodeContextAccess(self, symbol, rule_id)
        return CodeContext(
            runtime=access,
            bar=bar,
            params=self._params,
            state=dict(self._states.setdefault((symbol, rule_id), {})),
            recovering=self._recovering,
            now=datetime.now(),
        )
    def _emit(
        self,
        event_type: str,
        *,
        ts: datetime,
        bar_close_ts: datetime | None = None,
        symbol: str | None = None,
        rule_id: str | None = None,
        timeframe: str | None = None,
        severity: str = "INFO",
        payload: dict[str, object] | None = None,
        reason: str | None = None,
        intent: LiveIntent | None = None,
    ) -> None:
        self._seq += 1
        state = (
            self._states.get((symbol, rule_id))
            if symbol is not None and rule_id is not None
            else None
        )
        machine_state = (
            str(state.get("machine_state") or "") or None if state is not None else None
        )
        phase = str(state.get("phase") or "") or None if state is not None else None
        self._events.append(
            IrEvent(
                seq=self._seq,
                event_type=event_type,
                severity=severity,
                ts=ts,
                bar_close_ts=bar_close_ts,
                symbol=symbol,
                rule_id=rule_id,
                timeframe=timeframe,
                machine_state=machine_state,
                phase=phase,
                intent_id=intent.intent_id if intent is not None else None,
                intent_status=intent.status if intent is not None else None,
                payload=dict(payload or {}),
                reason=reason,
            )
        )


class _SignalRequest:
    """SDK v2 动作请求（父进程统一走 ownership/intent/风控）。

    ``lots``/``stop_loss``/``take_profit`` 来自 ``IntentAction``，必须全链路
    透传到 ``LiveIntent`` 与报单 payload；解析失败时 ``error`` 非空，调用方
    写 ``INTENT_REJECTED`` 而不是静默丢弃或回退默认手数。
    """

    __slots__ = (
        "action",
        "direction",
        "reason",
        "intent_id",
        "lots",
        "stop_loss",
        "take_profit",
        "kind",
        "trigger_price",
        "quantity",
        "symbol",
        "error",
    )

    def __init__(
        self,
        *,
        action: str,
        direction: str | None = None,
        reason: str = "",
        intent_id: str | None = None,
        lots: str | int | None = None,
        stop_loss: Decimal | None = None,
        take_profit: Decimal | None = None,
        kind: str | None = None,
        trigger_price: Decimal | None = None,
        quantity: Decimal | None = None,
        symbol: str | None = None,
        error: str | None = None,
    ) -> None:
        self.action = action
        self.direction = direction
        self.reason = reason
        self.intent_id = intent_id
        self.lots = lots
        self.stop_loss = stop_loss
        self.take_profit = take_profit
        self.kind = kind
        self.trigger_price = trigger_price
        self.quantity = quantity
        self.symbol = symbol
        self.error = error


def _signal_request(item: Mapping[str, object]) -> _SignalRequest:
    """把 worker/父进程回传的声明动作解析成 ``_SignalRequest``。

    数值字段非法时把原因放进 ``error``（不抛异常拖垮整根 bar），由
    ``_handle_requests`` / ``_handle_protective_updates`` 统一写
    ``INTENT_REJECTED`` 事件。
    """
    error: str | None = None
    raw_error = item.get("error")
    if raw_error not in (None, ""):
        # SDK 参数非法的声明动作优先透传原因；父进程只拒绝该条。
        error = str(raw_error)

    def decimal_field(raw: object, name: str) -> Decimal | None:
        nonlocal error
        if raw in (None, ""):
            return None
        try:
            value = Decimal(str(raw))
        except (ArithmeticError, ValueError):
            error = error or f"{name} 不是合法数值：{raw!r}"
            return None
        if not value.is_finite():
            error = error or f"{name} 必须是有限数值：{raw!r}"
            return None
        return value

    action = str(item.get("action") or "").upper()
    raw_lots = item.get("lots")
    lots: str | int | None
    if raw_lots in (None, ""):
        lots = None
    elif isinstance(raw_lots, bool):
        lots = None
        error = error or "lots 只支持 'risk' 或正整数"
    elif isinstance(raw_lots, int):
        lots = raw_lots
    elif isinstance(raw_lots, str):
        lots = raw_lots.strip()
    else:
        lots = None
        error = error or "lots 只支持 'risk' 或正整数"

    raw_kind = item.get("kind")
    kind = str(raw_kind).strip().upper() if raw_kind not in (None, "") else None
    raw_symbol = item.get("symbol")
    symbol = str(raw_symbol).strip() if raw_symbol not in (None, "") else None
    if kind is not None and action == "PROTECTIVE_UPDATE" and kind not in {
        "STOP_LOSS",
        "TAKE_PROFIT",
    }:
        error = error or f"kind 只支持 STOP_LOSS/TAKE_PROFIT：{raw_kind!r}"
        kind = None
    trigger_price = decimal_field(item.get("trigger_price"), "trigger_price")
    if trigger_price is not None and trigger_price <= 0:
        error = error or "trigger_price 必须为正"
        trigger_price = None
    quantity = decimal_field(item.get("quantity"), "quantity")
    if quantity is not None and (
        quantity <= 0 or quantity != quantity.to_integral_value()
    ):
        error = error or "quantity 必须为正整数"
        quantity = None
    if action == "PROTECTIVE_UPDATE":
        if not symbol:
            error = error or "PROTECTIVE_UPDATE 缺少 symbol"
        if kind is None:
            error = error or "PROTECTIVE_UPDATE 缺少合法 kind"
        if trigger_price is None and quantity is None:
            error = error or "PROTECTIVE_UPDATE 至少需要 trigger_price 或 quantity"
    return _SignalRequest(
        action=action,
        direction=(
            str(item["direction"]) if item.get("direction") is not None else None
        ),
        reason=str(item.get("reason") or ""),
        intent_id=(
            str(item["intent_id"]) if item.get("intent_id") is not None else None
        ),
        lots=lots,
        stop_loss=decimal_field(item.get("stop_loss"), "stop_loss"),
        take_profit=decimal_field(item.get("take_profit"), "take_profit"),
        kind=kind,
        trigger_price=trigger_price,
        quantity=quantity,
        symbol=symbol,
        error=error,
    )


class _CodeContextAccess:
    """SDK v2 Context 的只读访问适配器（父进程 replay/受控路径）。"""

    def __init__(self, runtime: CodeLiveRuntime, symbol: str, rule_id: str) -> None:
        self._runtime = runtime
        self._symbol = symbol
        self._rule_id = rule_id

    @property
    def instance_id(self) -> str:
        return self._runtime.spec.instance_id

    def _minutes(self, timeframe: str) -> int:
        if timeframe not in self._runtime._evaluation_tfs:
            raise ValidationError(f"周期 {timeframe!r} 不在评估周期内")
        return timeframe_minutes(timeframe)

    def bars(self, symbol: str, timeframe: str, n: int) -> list[Bar]:
        if symbol not in self._runtime._symbols:
            raise ValidationError(f"品种 {symbol!r} 不在 PLAN universe")
        minutes = self._minutes(timeframe)
        bars = self._runtime._closed.get((symbol, minutes), [])
        return list(bars[-n:]) if n > 0 else []

    def history(self, symbol: str, minutes: int, n: int) -> list[Bar]:
        bars = self._runtime._closed.get((symbol, minutes), [])
        return list(bars[-n:]) if n > 0 else []

    def indicator(
        self,
        name: str,
        symbol: str,
        timeframe: str,
        params: Mapping[str, object],
    ) -> IndicatorValue | None:
        if symbol not in self._runtime._symbols:
            raise ValidationError(f"品种 {symbol!r} 不在 PLAN universe")
        minutes = self._minutes(timeframe)
        bars = self._runtime._closed.get((symbol, minutes), [])
        if not bars:
            return None
        params_key = tuple(sorted((str(k), str(v)) for k, v in params.items()))
        key = (symbol, timeframe, name, params_key)
        close_ts = bars[-1].ts + timedelta(minutes=minutes)
        cached = self._runtime._indicator_cache.get(key)
        if cached is not None and cached.bar_close_ts == close_ts:
            return cached
        state = self._runtime._indicator_states.setdefault(key, {})
        value = compute_indicator(name, params, bars, state)
        if value is None:
            # 数据不足：不写缓存（下一根继续尝试），返回 None 由 SDK 转 UNKNOWN。
            return None
        previous = self._runtime._indicator_prev.get(key)
        result = IndicatorValue(value=value, prev=previous, bar_close_ts=close_ts)
        self._runtime._indicator_prev[key] = value
        self._runtime._indicator_cache[key] = result
        return result

    def position(self, symbol: str) -> PositionView | None:
        if symbol not in self._runtime._symbols:
            raise ValidationError(f"品种 {symbol!r} 不在 PLAN universe")
        ownership = self._runtime.ownership_view.get(symbol)
        if ownership is None:
            return None
        return PositionView(
            symbol=symbol,
            contract=ownership.contract,
            direction=(
                Direction.LONG if ownership.direction == "LONG" else Direction.SHORT
            ),
            quantity=ownership.remaining_qty,
            avg_price=Decimal("0"),
            ownership_rule=ownership.rule_id,
        )

    def positions(self) -> list[PositionView]:
        return [
            PositionView(
                symbol=symbol,
                contract=ownership.contract,
                direction=(
                    Direction.LONG
                    if ownership.direction == "LONG"
                    else Direction.SHORT
                ),
                quantity=ownership.remaining_qty,
                avg_price=Decimal("0"),
                ownership_rule=ownership.rule_id,
            )
            for symbol, ownership in self._runtime.ownership_view.items()
        ]

    def orders(self) -> list[OrderView]:
        return [
            OrderView(
                intent_id=intent.intent_id,
                intent_key=intent.intent_key,
                symbol=intent.symbol,
                action=intent.action,
                direction=intent.direction,
                quantity=intent.quantity,
                status=intent.status,
                reason=intent.reason,
            )
            for intent in self._runtime.pending_intents
        ]

    def state(self, symbol: str | None) -> Mapping[str, object]:
        if symbol is not None and symbol != self._symbol:
            raise ValidationError("SDK 不能跨品种读取 state")
        return dict(self._runtime._states.get((self._symbol, self._rule_id), {}))

    def set_phase(self, value: str, symbol: str) -> None:
        if symbol != self._symbol:
            raise ValidationError("SDK 不能跨品种写 phase")
        state = self._runtime._states.setdefault((self._symbol, self._rule_id), {})
        previous = state.get("phase")
        state["phase"] = value
        if previous != value:
            self._runtime._emit(
                "PHASE_CHANGED",
                ts=self._runtime._watermark or datetime.now(),
                symbol=self._symbol,
                rule_id=self._rule_id,
                payload={"from": previous, "to": value},
                reason=str(state.get("reason") or "") or None,
            )

    def set_reason(self, value: str, symbol: str) -> None:
        if symbol != self._symbol:
            raise ValidationError("SDK 不能跨品种写 reason")
        state = self._runtime._states.setdefault((self._symbol, self._rule_id), {})
        state["reason"] = value

    @property
    def equity(self) -> Decimal:
        return self._runtime.spec.initial_capital

    @property
    def available_margin(self) -> Decimal:
        return self._runtime.spec.initial_capital

    def log(self, message: str, level: str = "INFO") -> None:
        self._runtime._logs.append((level, message, datetime.now()))

    def save_state(self, state: Mapping[str, object]) -> None:
        self._runtime._states.setdefault(
            (self._symbol, self._rule_id), {}
        ).update(dict(state))


# ---------------------------------------------------------------- 驱动辅助
def _protection_price_error(
    stop_loss: Decimal | None,
    take_profit: Decimal | None,
    direction: str,
    close: Decimal,
) -> str | None:
    """CODE 绝对保护价的方向/正数校验（不合法时拒绝开仓，避免立即触发）。"""
    if stop_loss is not None:
        if stop_loss <= ZERO:
            return "stop_loss 必须为正数"
        if direction == "LONG" and stop_loss >= close:
            return "多头 stop_loss 必须低于信号收盘价"
        if direction == "SHORT" and stop_loss <= close:
            return "空头 stop_loss 必须高于信号收盘价"
    if take_profit is not None:
        if take_profit <= ZERO:
            return "take_profit 必须为正数"
        if direction == "LONG" and take_profit <= close:
            return "多头 take_profit 必须高于信号收盘价"
        if direction == "SHORT" and take_profit >= close:
            return "空头 take_profit 必须低于信号收盘价"
    return None


def _is_shfe_symbol(symbol: str) -> bool:
    """品种是否 SHFE/INE；元数据缺失按 True（平仓禁止盲发通用 CLOSE）。"""
    try:
        return get_instrument(symbol).exchange in SHFE_LIKE_EXCHANGES
    except KeyError:
        return True


def replay_ir(
    runtime: IrLiveRuntime,
    *,
    progress_callback: Callable[[int], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> IrBacktestResult:
    """IR replay：复用 B8-B 事件引擎（sandbox 用 bar.open 撮合）。"""
    return runtime.replay(
        progress_callback=progress_callback, cancel_check=cancel_check
    )


def bar_rejection_reason(bar: Bar) -> str | None:
    """行情门禁：返回拒绝原因；``None`` 表示可进入决策缓存。"""
    if bar.provisional:
        return BAR_REJECT_PROVISIONAL
    if bar.partial:
        return BAR_REJECT_PARTIAL
    if bar.final is not True:
        return BAR_REJECT_FINAL_MISSING
    return None


def _build_code_events(
    bars: Mapping[tuple[str, str], Sequence[Bar]],
    symbols: Sequence[str],
    evaluation_tfs: Sequence[str],
    execution_tf: str,
    entrypoints: Sequence[str],
) -> list[_LiveEvent]:
    """CODE replay 事件轴；排序键与设计 §5.1 一致。"""
    events: list[_LiveEvent] = []
    execution_minutes = timeframe_minutes(execution_tf)
    for (symbol, tf), items in bars.items():
        minutes = timeframe_minutes(tf)
        for bar in items:
            close_ts = bar.ts + timedelta(minutes=bar.interval_minutes)
            events.append(
                _LiveEvent(close_ts, 0, minutes, symbol, "", "bar", bar)
            )
            if tf == execution_tf:
                events.append(
                    _LiveEvent(
                        close_ts, 1, execution_minutes, symbol, "", "execution", bar
                    )
                )
    for rule_id in entrypoints:
        for symbol in symbols:
            for tf in evaluation_tfs:
                for bar in bars.get((symbol, tf), ()):
                    events.append(
                        _LiveEvent(
                            bar.ts + timedelta(minutes=bar.interval_minutes),
                            3,
                            timeframe_minutes(tf),
                            symbol,
                            rule_id,
                            "signal",
                            bar,
                        )
                    )
    events.sort(
        key=lambda event: (
            event.close_ts,
            event.phase_rank,
            event.timeframe_minutes,
            event.symbol,
            event.rule_id,
        )
    )
    return events


def _runtime_config_from_plan(plan: Mapping[str, object]) -> dict[str, object]:
    """从已校验 PLAN 复制执行调度快照（与 strategy_service 同口径）。"""
    universe = plan.get("universe")
    symbols = (
        [str(symbol) for symbol in universe["symbols"]]  # type: ignore[index]
        if isinstance(universe, dict) and isinstance(universe.get("symbols"), list)
        else []
    )
    timeframes = plan.get("timeframes")
    evaluation: list[str] = []
    execution: str | None = None
    if isinstance(timeframes, dict):
        raw_eval = timeframes.get("evaluation")
        if isinstance(raw_eval, list):
            evaluation = [str(tf) for tf in raw_eval]
        if isinstance(timeframes.get("execution"), str):
            execution = str(timeframes["execution"])
    mode = "next_open"
    rules = plan.get("rules")
    if isinstance(rules, list) and rules and isinstance(rules[0], dict):
        execution_obj = rules[0].get("execution")
        if isinstance(execution_obj, dict) and isinstance(execution_obj.get("mode"), str):
            mode = str(execution_obj["mode"])
    return {
        "universe": {"mode": "symbols", "symbols": symbols},
        "evaluation_timeframes": evaluation,
        "execution_timeframe": execution,
        "mode": mode,
    }


def _plan_symbols(plan: Mapping[str, object]) -> list[str]:
    universe = plan.get("universe")
    if isinstance(universe, dict) and isinstance(universe.get("symbols"), list):
        return [str(symbol) for symbol in universe["symbols"]]
    return []


def _runtime_text(
    config: Mapping[str, object], primary: str, legacy: str
) -> str:
    value = config.get(primary) or config.get(legacy)
    if not isinstance(value, str) or not value:
        raise StrategyContractViolation(
            "PLAN_INVALID", f"runtime_config 缺少 {primary}，无法确定执行周期"
        )
    return value


def _runtime_list(
    config: Mapping[str, object], primary: str, legacy: str
) -> list[str]:
    value = config.get(primary) or config.get(legacy)
    if not isinstance(value, list) or not value:
        raise StrategyContractViolation(
            "PLAN_INVALID", f"runtime_config 缺少 {primary}，无法确定评估周期"
        )
    return [str(item) for item in value]


def _resolved_params(
    params: Mapping[str, object], schema: Mapping[str, object]
) -> dict[str, object]:
    resolved = {
        key: value.get("default")
        for key, value in schema.items()
        if isinstance(value, dict) and "default" in value
    }
    resolved.update(params)
    return resolved


def _ownership_views(
    ownership: Mapping[str, IrOwnership],
) -> dict[str, OwnershipView]:
    return {
        symbol: OwnershipView(
            symbol=symbol,
            contract=item.contract,
            rule_id=item.rule_id,
            direction=item.direction,
            opened_qty=item.opened_qty,
            remaining_qty=item.remaining_qty,
            acquired_at=item.acquired_at,
        )
        for symbol, item in ownership.items()
        if item.released_at is None
    }


def _string_dict(value: object) -> dict[str, Any]:
    """只接受 JSON 对象（str 键）；调用方已在契约层校验类型。"""
    if not isinstance(value, dict):
        return {}
    return {str(key): item for key, item in value.items()}


def _entrypoint_map(value: object) -> dict[str, str]:
    if not isinstance(value, dict) or not value:
        raise StrategyContractViolation(
            "CODE_INVALID", "CODE 版本缺少 code.entrypoints 映射"
        )
    mapped: dict[str, str] = {}
    for key, class_name in value.items():
        rule_id = str(key).strip()
        name = str(class_name or "").strip()
        if not rule_id or not name:
            raise StrategyContractViolation(
                "CODE_INVALID", "code.entrypoints 的 rule_id 与类名都不能为空"
            )
        mapped[rule_id] = name
    return mapped


__all__ = [
    "BAR_REJECT_FINAL_MISSING",
    "BAR_REJECT_PARTIAL",
    "BAR_REJECT_PROVISIONAL",
    "CodeLiveRuntime",
    "DecidedBar",
    "LiveRollAdjuster",
    "IrLiveRuntime",
    "LIVE_KIND_CODE",
    "LIVE_KIND_IR",
    "LIVE_KIND_LEGACY",
    "LIVE_RUNTIME_KINDS",
    "LateFill",
    "LiveIntent",
    "LiveIntentBook",
    "LiveReplayResult",
    "LiveRuntimeSnapshot",
    "LiveRuntimeSpec",
    "OwnershipView",
    "SymbolStateSnapshot",
    "TERMINAL_INTENT_STATUSES",
    "bar_rejection_reason",
    "create_live_runtime",
    "load_live_spec",
    "load_live_spec_from_snapshot",
    "replay_ir",
]
