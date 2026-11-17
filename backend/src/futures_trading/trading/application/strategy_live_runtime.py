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

安全说明：C1 的 CODE 加载仍在父进程内执行（replay/sandbox 受控路径），
bwrap worker 与 SDK v2 私有属性防护属于 B8-C2 的范围，本模块不宣称已完成。
"""

from __future__ import annotations

import hashlib
from bisect import bisect_right
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from ...common.errors import ValidationError
from ...common.instrument_registry import get_instrument
from ...strategy_sdk import Context, PositionView, Strategy, validate_strategy_code
from ..domain.model.instrument import Instrument
from ..domain.model.signal import Direction
from ..domain.strategy_contract import (
    TIMEFRAME_MINUTES,
    StrategyContractViolation,
    timeframe_minutes,
)
from ..domain.strategy_ir.validator import validate_ir
from ..domain.strategy_plan.validator import validate_plan
from .dtos import Bar
from .strategy_ir_backtest import IrBacktestEngine, IrBacktestResult
from .strategy_ir_runtime import (
    IrEvent,
    IrIntent,
    IrOwnership,
    IrRuntime,
    _intent_key,
    _RuleState,
)

LIVE_KIND_IR = "IR"
LIVE_KIND_CODE = "CODE"
LIVE_KIND_LEGACY = "LEGACY"
LIVE_RUNTIME_KINDS: tuple[str, ...] = (LIVE_KIND_IR, LIVE_KIND_CODE)

# 行情拒绝原因（C1 不产生事件，只计数；见模块 docstring）。
BAR_REJECT_FINAL_MISSING = "final_missing"
BAR_REJECT_PROVISIONAL = "provisional"
BAR_REJECT_PARTIAL = "partial"

# CODE 路径的默认开仓手数：SDK v1 Signal 不携带 lots（由平台风控统一计算），
# C1 没有风控出口，sandbox 只验证 intent 生命周期，故固定 1 手并显式记录。
CODE_DEFAULT_OPEN_LOTS = Decimal("1")

_TF_BY_MINUTES: dict[int, str] = {minutes: tf for tf, minutes in TIMEFRAME_MINUTES.items()}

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
        ir_result = validate_ir(ir, plan=plan_result.normalized_plan, params_schema=schema)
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
            params=dict(normalized_ir.get("params") or {}),
            params_schema=dict(normalized_ir.get("params_schema") or {}),
            account_id=account_id,
            initial_capital=Decimal(initial_capital),
            risk_per_trade_pct=Decimal(risk_per_trade_pct),
        )

    entrypoints = _entrypoint_map(code_entrypoints)
    if not isinstance(source_code, str) or not source_code.strip():
        raise StrategyContractViolation(
            "CODE_INVALID", "CODE 版本缺少策略源码", instance_id=instance_id
        )
    validate_strategy_code(source_code)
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

    @classmethod
    def from_ir(
        cls,
        intent: IrIntent,
        *,
        instance_id: str,
        account_id: int | None,
        cancel_reason: str | None = None,
        error_code: str | None = None,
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
        super().__init__(
            instance_id=spec.instance_id,
            ir=spec.ir,
            plan=spec.plan,
            bars=bars,
            instruments=resolved,
            initial_capital=spec.initial_capital,
            risk_per_trade_pct=spec.risk_per_trade_pct,
            lookahead_check=True,
        )
        self.spec = spec
        self._bars = {key: list(value) for key, value in bars.items()}
        self._intent_records: dict[str, LiveIntent] = {}
        self._intent_revisions: dict[str, int] = {}
        self._intent_delivered: dict[str, int] = {}
        self._event_cursor = 0
        self._rejected_bars: dict[str, int] = {
            BAR_REJECT_FINAL_MISSING: 0,
            BAR_REJECT_PROVISIONAL: 0,
            BAR_REJECT_PARTIAL: 0,
        }
        self._last_rejected_bar: Bar | None = None
        self._recovering = False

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
        reason = bar_rejection_reason(bar)
        if reason is not None:
            self._reject_bar(bar, reason)
            return
        super().on_signal_bar(bar, rule_id)

    def on_execution_bar(self, bar: Bar) -> None:
        """执行撮合前再次门禁：provisional/partial 执行 bar 不得成交。"""
        reason = bar_rejection_reason(bar)
        if reason is not None:
            self._reject_bar(bar, reason)
            return
        super().on_execution_bar(bar)

    def _reject_bar(self, bar: Bar, reason: str) -> None:
        self._rejected_bars[reason] = self._rejected_bars.get(reason, 0) + 1
        self._last_rejected_bar = bar

    # ---- intent 投影 ----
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
        )
        self._intent_records[record.intent_key] = record
        self._intent_revisions[record.intent_key] = (
            self._intent_revisions.get(record.intent_key, 0) + 1
        )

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
        """恢复模式只允许减仓：OPEN 直接拒绝并写 ``INTENT_REJECTED``。"""
        if self._recovering and str(action.get("type") or "") == "OPEN":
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
                    "error_code": "RECOVERY_OPEN_BLOCKED",
                },
                reason="恢复模式只允许保护性平仓，禁止新开仓",
            )
            return True
        return super()._execute_trade_action(action, state, rule, symbol, bar, tf, event_ts)

    # ---- replay ----
    def replay(self, **kwargs: Any) -> IrBacktestResult:
        """用 B8-B 事件引擎回放已加载的 bars（sandbox 撮合）。"""
        return IrBacktestEngine(self, self._bars).run(**kwargs)

    # ---- 重启边界 ----
    def export_snapshot(self) -> LiveRuntimeSnapshot:
        states = tuple(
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
            )
            for (symbol, rule_id), state in self._states.items()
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
            states=states,
            decided=decided,
            ownership=tuple(self.ownership_view.values()),
            recovering=self._recovering,
        )

    def restore_snapshot(self, snapshot: LiveRuntimeSnapshot) -> None:
        """恢复状态/ownership/去重水位；PENDING intent 与指标缓存不恢复。"""
        if snapshot.instance_id != self.instance_id or snapshot.kind != LIVE_KIND_IR:
            raise ValidationError("恢复快照与运行时实例/kind 不匹配")
        self._watermark = snapshot.watermark
        self._seq = snapshot.last_event_seq
        self._states = {}
        for item in snapshot.states:
            rule = self._rules.get(item.rule_id)
            if rule is None:
                continue
            state = self._new_state(rule, item.symbol, item.rule_id)
            state.machine_state = item.machine_state
            state.phase = item.phase
            state.reason = item.reason
            state.last_bars = dict(item.last_bars)
            state.cooldown = dict(item.cooldown)
            state.data_gap = item.data_gap
            state.error_state = item.error_state
            state.last_condition = item.last_condition
            state.last_evaluated_by_tf = dict(item.last_evaluated_by_tf)
        self._decided = {
            (item.symbol, item.timeframe, item.rule_id): item.bar_ts
            for item in snapshot.decided
        }
        self._decided_fingerprint = {}
        self._ownership = {
            view.symbol: IrOwnership(
                rule_id=view.rule_id,
                contract=view.contract,
                direction=view.direction,
                opened_qty=view.opened_qty,
                remaining_qty=view.remaining_qty,
                acquired_at=view.acquired_at,
            )
            for view in snapshot.ownership
        }
        # PENDING 只活到下一根执行 bar；重启后不复活（INV-EX-02）。
        self._pending.clear()
        self._positions.clear()
        for symbol, opens in self._exec_open_ts.items():
            self._exec_bar_index[symbol] = (
                bisect_right(opens, snapshot.watermark)
                if snapshot.watermark is not None
                else 0
            )
        self._recovering = True
        if snapshot.watermark is not None:
            self._emit(
                "RECOVERY_STARTED",
                ts=snapshot.watermark,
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
        event_ts = ts or self._watermark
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
    # 仍应阻止新 OPEN，避免撞索引/重复开仓）。
    ACTIVE_INTENT_STATUSES: tuple[str, ...] = ("PENDING", "EXECUTING", "UNKNOWN")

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
        self._revisions: dict[str, int] = {}
        self._delivered: dict[str, int] = {}
        self._cancelled_reasons: dict[str, int] = {}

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
        signal_bar_close_ts: datetime,
        signal_bar_close: Decimal,
        signal_timeframe: str,
        reason: str | None,
    ) -> LiveIntent:
        """创建 intent；``intent_key`` 重复直接返回既有记录（不重复发单）。"""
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
        execution_open_ts = self.next_execution_open(symbol, signal_bar_close_ts)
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
            quantity_mode="RISK" if action == "OPEN" else "ALL",
            requested_lots=None,
            signal_bar_close_ts=signal_bar_close_ts,
            signal_bar_close=Decimal(signal_bar_close),
            signal_timeframe=signal_timeframe,
            execution_timeframe=self.execution_timeframe,
            execution_open_ts=execution_open_ts or signal_bar_close_ts,
            status="PENDING",
            reason=reason,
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

    def next_execution_open(self, symbol: str, signal_close_ts: datetime) -> datetime | None:
        opens = self._exec_opens.get(symbol) or []
        index = bisect_right(opens, signal_close_ts)
        return opens[index] if index < len(opens) else None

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

    def expire(self, event_ts: datetime) -> None:
        """窗口结束仍无成交/拒绝回执 → 取消（不延到第二根）。"""
        for key, entry in list(self._entries.items()):
            intent = entry.intent
            if intent.status != "PENDING":
                continue
            deadline = intent.execution_open_ts + timedelta(minutes=self._exec_minutes)
            if deadline > event_ts:
                continue
            if deadline == event_ts and event_ts in self._exec_close_ts.get(intent.symbol, set()):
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
    ) -> LiveIntent | None:
        """sandbox 成交回执：更新 intent、ownership；CLOSE 到 0 释放（FLAT）。"""
        entry = self._entries.get(intent_key)
        if entry is None:
            return None
        intent = entry.intent
        if intent.status != "PENDING":
            return intent
        fill_qty = Decimal(quantity) if quantity is not None else intent.quantity
        if fill_qty <= 0:
            return intent
        if intent.action == "OPEN":
            self._ownership[intent.symbol] = _OwnershipState(
                symbol=intent.symbol,
                contract=intent.contract,
                rule_id=intent.rule_id,
                direction=intent.direction,
                opened_qty=fill_qty,
                remaining_qty=fill_qty,
                acquired_at=ts,
            )
            self._active.pop((intent.symbol, intent.rule_id), None)
            intent = self._set_status(intent, "EXECUTED")
            self._emit(
                "INTENT_EXECUTED",
                ts=ts,
                bar_close_ts=ts,
                symbol=intent.symbol,
                rule_id=intent.rule_id,
                timeframe=intent.signal_timeframe,
                payload={
                    "action": "OPEN",
                    "quantity": str(fill_qty),
                    "execution_price_source": "sandbox_fill",
                },
                reason=intent.reason,
                intent=intent,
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
                    "quantity": str(fill_qty),
                },
                reason=intent.reason,
                intent=intent,
            )
            return intent
        ownership = self._ownership.get(intent.symbol)
        if ownership is None or ownership.rule_id != intent.rule_id:
            self.cancel(intent_key, "NO_POSITION", ts)
            return self._entries[intent_key].intent
        close_qty = min(fill_qty, ownership.remaining_qty)
        ownership.remaining_qty -= close_qty
        self._active.pop((intent.symbol, intent.rule_id), None)
        intent = self._set_status(intent, "EXECUTED")
        self._emit(
            "INTENT_EXECUTED",
            ts=ts,
            bar_close_ts=ts,
            symbol=intent.symbol,
            rule_id=intent.rule_id,
            timeframe=intent.signal_timeframe,
            payload={
                "action": "CLOSE",
                "quantity": str(close_qty),
                "execution_price_source": "sandbox_fill",
            },
            reason=intent.reason,
            intent=intent,
        )
        if ownership.remaining_qty <= 0:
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
        return intent

    def apply_reject(self, intent_key: str, reason: str, *, ts: datetime) -> LiveIntent | None:
        entry = self._entries.get(intent_key)
        if entry is None:
            return None
        if entry.intent.status != "PENDING":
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
        self._bars = {key: list(value) for key, value in bars.items()}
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
        self._entrypoints = _load_code_entrypoints(spec.code, spec.code_entrypoints)
        self._params = _resolved_params(spec.params, spec.params_schema)
        self._states: dict[tuple[str, str], dict[str, object]] = {}
        self._closed: dict[tuple[str, int], list[Bar]] = {}
        self._decided: dict[tuple[str, str, str], datetime] = {}
        self._started: set[tuple[str, str]] = set()
        self._logs: list[tuple[str, str, datetime]] = []
        self._events: list[IrEvent] = []
        self._event_cursor = 0
        self._seq = 0
        self._watermark: datetime | None = None
        self._recovering = False
        self._rejected_bars: dict[str, int] = {
            BAR_REJECT_FINAL_MISSING: 0,
            BAR_REJECT_PROVISIONAL: 0,
            BAR_REJECT_PARTIAL: 0,
        }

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

    def drain_events(self) -> list[IrEvent]:
        events = self._events[self._event_cursor :]
        self._event_cursor = len(self._events)
        return list(events)

    def drain_intents(self) -> list[LiveIntent]:
        return self._book.drain_intents()

    # ---- 驱动 ----
    def register_bar(self, bar: Bar) -> bool:
        """只接受完整 final bar；provisional/partial/非 final 一律拒绝。"""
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

    def advance_to(self, event_ts: datetime) -> None:
        if self._watermark is None or event_ts > self._watermark:
            self._watermark = event_ts
        self._book.expire(event_ts)

    def on_execution_bar(self, bar: Bar) -> list[LiveIntent]:
        """执行窗口：把本根执行 bar 的 PENDING intent 交给 sandbox executor。

        provisional/partial/非 final 执行 bar 不得触发执行窗口（F-82）；
        与信号门禁一致，避免外部驱动绕过 ``register_bar``。
        """
        if bar_rejection_reason(bar) is not None:
            return []
        return self._book.executable(bar.symbol, bar.ts)

    def on_signal_bar(self, bar: Bar, rule_id: str) -> None:
        """评估周期闭合：调用对应入口类，并把信号转成 OrderIntent。"""
        if bar.final is not True or bar.provisional or bar.partial:
            return
        tf = _TF_BY_MINUTES.get(bar.interval_minutes)
        if tf is None or tf not in self._evaluation_tfs:
            return
        if rule_id not in self._entrypoints:
            return
        symbol = bar.symbol
        if symbol not in self._symbols:
            return
        close_ts = bar.ts + timedelta(minutes=bar.interval_minutes)
        decided_key = (symbol, tf, rule_id)
        previous = self._decided.get(decided_key)
        if previous is not None and bar.ts <= previous:
            return
        self._decided[decided_key] = bar.ts
        key = (symbol, rule_id)
        state = self._states.setdefault(key, {})
        self._ensure_started(rule_id, symbol, bar)
        self._call_entrypoint(rule_id, symbol, bar, state, close_ts)

    def replay(self) -> LiveReplayResult:
        """按设计 §5.1 排序回放全部 bar；不撮合，只产生/取消 intent。"""
        events = _build_code_events(
            self._bars, self._symbols, self._evaluation_tfs, self._execution_tf, self._entrypoints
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
        self, intent_key: str, *, ts: datetime, quantity: Decimal | None = None
    ) -> LiveIntent | None:
        return self._book.apply_fill(intent_key, ts=ts, quantity=quantity)

    def apply_reject(self, intent_key: str, reason: str, *, ts: datetime) -> LiveIntent | None:
        return self._book.apply_reject(intent_key, reason, ts=ts)

    def request_cancel(self, symbol: str, rule_id: str, *, ts: datetime) -> LiveIntent | None:
        """sdk ``cancel`` 的 C1 入口：取消本规则本品种活动 PENDING intent。"""
        active = self._book.pending_intents
        for intent in active:
            if intent.symbol == symbol and intent.rule_id == rule_id:
                return self._book.cancel(intent.intent_key, "ACTION_CANCEL", ts)
        return None

    # ---- 重启边界 ----
    def export_snapshot(self) -> LiveRuntimeSnapshot:
        states = tuple(
            SymbolStateSnapshot(
                symbol=symbol,
                rule_id=rule_id,
                phase=str(state.get("phase") or "") or None,
                reason=str(state.get("reason") or "") or None,
                data_gap=bool(state.get("data_gap", False)),
                error_state=str(state.get("error_state") or "NORMAL"),
                user_state=dict(state),
            )
            for (symbol, rule_id), state in self._states.items()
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
            states=states,
            decided=decided,
            ownership=tuple(self._book.ownership_view.values()),
            recovering=self._recovering,
        )

    def restore_snapshot(self, snapshot: LiveRuntimeSnapshot) -> None:
        """恢复用户 state/ownership/去重水位；intent 与行情缓存不恢复。"""
        if snapshot.instance_id != self.spec.instance_id or snapshot.kind != LIVE_KIND_CODE:
            raise ValidationError("恢复快照与运行时实例/kind 不匹配")
        self._watermark = snapshot.watermark
        self._seq = snapshot.last_event_seq
        self._states = {
            (item.symbol, item.rule_id): dict(item.user_state)
            for item in snapshot.states
        }
        self._decided = {
            (item.symbol, item.timeframe, item.rule_id): item.bar_ts
            for item in snapshot.decided
        }
        self._book.restore_ownership(snapshot.ownership)
        self._recovering = True
        if snapshot.watermark is not None:
            self._emit(
                "RECOVERY_STARTED",
                ts=snapshot.watermark,
                payload={
                    "last_event_seq": snapshot.last_event_seq,
                    "pending_intents_dropped": True,
                },
                reason="恢复快照只恢复状态/ownership/水位，不恢复 PENDING intent",
            )

    def complete_recovery(self, ts: datetime | None = None) -> None:
        if not self._recovering:
            return
        self._recovering = False
        event_ts = ts or self._watermark
        if event_ts is not None:
            self._emit(
                "RECOVERY_COMPLETED",
                ts=event_ts,
                payload={"last_event_seq": self._seq},
                reason="历史重放完成，允许重新开仓",
            )

    # ---- 内部 ----
    def _ensure_started(self, rule_id: str, symbol: str, bar: Bar) -> None:
        key = (symbol, rule_id)
        if key in self._started:
            return
        self._started.add(key)
        ctx = self._context(rule_id, symbol, bar)
        try:
            self._entrypoints[rule_id].on_start(ctx)
        except Exception as exc:  # noqa: BLE001 - 单 (symbol,rule) 异常不阻断其他品种
            self._state_error(symbol, rule_id, bar, exc)
            return
        # on_start 只做初始化，不产生交易意图（信号只允许在评估 bar 的 on_bar 产生，
        # 否则 execution_open_ts 可能早于信号收盘，破坏 next_open 语义）。
        state = self._states.setdefault((symbol, rule_id), {})
        state.update(ctx.state)

    def _call_entrypoint(
        self,
        rule_id: str,
        symbol: str,
        bar: Bar,
        state: dict[str, object],
        close_ts: datetime,
    ) -> None:
        ctx = self._context(rule_id, symbol, bar)
        try:
            self._entrypoints[rule_id].on_bar(ctx, bar)
        except Exception as exc:  # noqa: BLE001 - 单 (symbol,rule) 异常不阻断其他品种
            self._state_error(symbol, rule_id, bar, exc)
            return
        state.update(ctx.state)
        self._handle_signals(ctx, symbol, rule_id, bar, close_ts)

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

    def _handle_signals(
        self,
        ctx: Context,
        symbol: str,
        rule_id: str,
        bar: Bar,
        close_ts: datetime,
    ) -> None:
        tf = _TF_BY_MINUTES.get(bar.interval_minutes) or self._execution_tf
        ownership = self._book.ownership_for(symbol)
        for signal in ctx.signals:
            if ownership is not None and ownership.rule_id != rule_id:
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
            if ownership is None:
                action = "OPEN"
                direction = signal.direction.value
                quantity = CODE_DEFAULT_OPEN_LOTS
            elif ownership.direction == signal.direction.value:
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
            else:
                action = "CLOSE"
                direction = ownership.direction
                quantity = ownership.remaining_qty
            if self._recovering and action == "OPEN":
                self._emit(
                    "INTENT_REJECTED",
                    ts=close_ts,
                    bar_close_ts=close_ts,
                    symbol=symbol,
                    rule_id=rule_id,
                    timeframe=tf,
                    severity="WARNING",
                    payload={"action": "OPEN", "error_code": "RECOVERY_OPEN_BLOCKED"},
                    reason="恢复模式只允许保护性平仓，禁止新开仓",
                )
                continue
            if action == "OPEN":
                # 跨 rule 唯一性：同 symbol 只允许一个活动 OPEN（与
                # strategy_order_intents 活动唯一索引 / max_open_per_symbol=1
                # 对齐）。同 rule 的旧 intent 交给 book.create 的 SUPERSEDED。
                owner_intent = self._book.active_open(symbol)
                if owner_intent is not None and owner_intent.rule_id != rule_id:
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
                        reason="同品种已有其他规则的活动 OPEN intent，不重复开仓",
                    )
                    continue
            self._book.create(
                rule_id=rule_id,
                symbol=symbol,
                contract=bar.contract or f"{symbol}9999",
                action=action,
                direction=direction,
                quantity=quantity,
                signal_bar_close_ts=close_ts,
                signal_bar_close=Decimal(bar.close),
                signal_timeframe=tf,
                reason=signal.reason or None,
            )

    def _context(self, rule_id: str, symbol: str, bar: Bar) -> Context:
        access = _CodeContextAccess(self, symbol, rule_id)
        return Context(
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


class _CodeContextAccess:
    """SDK Context 的只读访问适配器（C1 仅 replay/sandbox）。"""

    def __init__(self, runtime: CodeLiveRuntime, symbol: str, rule_id: str) -> None:
        self._runtime = runtime
        self._symbol = symbol
        self._rule_id = rule_id

    @property
    def instance_id(self) -> str:
        return self._runtime.spec.instance_id

    def history(self, symbol: str, minutes: int, n: int) -> list[Bar]:
        bars = self._runtime._closed.get((symbol, minutes), [])
        return list(bars[-n:]) if n > 0 else []

    def position(self, symbol: str) -> PositionView | None:
        ownership = self._runtime.ownership_view.get(symbol)
        if ownership is None:
            return None
        return PositionView(
            symbol=symbol,
            contract=ownership.contract,
            direction=(
                Direction.LONG
                if ownership.direction == "LONG"
                else Direction.SHORT
            ),
            quantity=ownership.remaining_qty,
            avg_price=Decimal("0"),
        )

    def positions(self) -> list[PositionView]:
        return [
            view
            for symbol in self._runtime.ownership_view
            if (view := self.position(symbol)) is not None
        ]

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
    entrypoints: Mapping[str, object],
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


def _load_code_entrypoints(
    code: str, entrypoints: Mapping[str, str]
) -> dict[str, Strategy]:
    """按 ``code.entrypoints`` 类名实例化 CODE 入口；不依赖源码声明顺序。

    C1 在父进程内加载（受控 sandbox 路径）；bwrap 隔离与 SDK v2 私有属性
    防护不在本批范围。
    """
    module_name = "user_strategy_live"
    validate_strategy_code(code)
    namespace: dict[str, Any] = {"__name__": module_name}
    try:
        exec(compile(code, module_name, "exec"), namespace)  # noqa: S102 - 受控 replay/sandbox 加载
    except Exception as exc:  # noqa: BLE001 - 用户代码异常转业务错误
        raise ValidationError(f"策略加载失败：{type(exc).__name__}: {exc}") from exc
    loaded: dict[str, Strategy] = {}
    for rule_id, class_name in entrypoints.items():
        cls = namespace.get(class_name)
        if (
            not isinstance(cls, type)
            or not issubclass(cls, Strategy)
            or cls is Strategy
            or getattr(cls, "__module__", None) != module_name
        ):
            raise StrategyContractViolation(
                "CODE_INVALID",
                f"入口类 {class_name!r} 不存在或不是 Strategy 子类",
                rule_id=rule_id,
                class_name=class_name,
            )
        try:
            loaded[rule_id] = cls()
        except Exception as exc:  # noqa: BLE001 - 用户代码异常转业务错误
            raise ValidationError(
                f"策略入口 {class_name} 实例化失败：{type(exc).__name__}: {exc}"
            ) from exc
    return loaded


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
    "CODE_DEFAULT_OPEN_LOTS",
    "CodeLiveRuntime",
    "DecidedBar",
    "IrLiveRuntime",
    "LIVE_KIND_CODE",
    "LIVE_KIND_IR",
    "LIVE_KIND_LEGACY",
    "LIVE_RUNTIME_KINDS",
    "LiveIntent",
    "LiveIntentBook",
    "LiveReplayResult",
    "LiveRuntimeSnapshot",
    "LiveRuntimeSpec",
    "OwnershipView",
    "SymbolStateSnapshot",
    "bar_rejection_reason",
    "create_live_runtime",
    "load_live_spec",
    "load_live_spec_from_snapshot",
    "replay_ir",
]
