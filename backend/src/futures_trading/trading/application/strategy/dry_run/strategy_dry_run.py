"""策略 dry-run 核心（唯一编排实现，不接 API/Redis/worker 进程）。

设计依据已归档；口径见 `docs/agents/backend.md` 与 `docs/agents/architecture.md`：

- **静态层**：复用 ``load_live_spec`` / ``load_live_spec_from_snapshot``（语法、
  import 白名单、敏感名、入口映射、PLAN/IR 契约）；``params.risk`` 用本地同口径
  解析（避免 import ``risk_protection.margin_risk`` 把 SQLAlchemy/models 带进 validation 进程，
  单测与 ``parse_risk_config`` 对拍）。不执行用户代码、不启动 worker。
- **最小启动层**：CODE 复用 ``CodeLiveRuntime.start_code_sandbox`` 启动真实
  bwrap（``SandboxProcess`` + ``live_sandbox_worker``）；bwrap 缺失/无权限
  即 ``STRATEGY_DRY_RUN_UNAVAILABLE``，**绝不**在父进程执行用户代码。
  IR 不使用 bwrap（受信 DSL，本层标记 not applicable）。
- **短样例模拟层**：CODE 用 ``_DryRunCodeRuntime``（只覆写
  ``_sandbox_init_payload`` 清空初始 history，防止未来 bar 泄漏）驱动
  ``register_bar``/``advance_to``/``evaluate_signal_bar``/``execution_window``；
  IR 用 ``IrLiveRuntime.replay()`` 内存模拟；fake broker 仅在 execution bar
  以 ``bar.open`` 全量成交并调用运行时既有 ``apply_execution_fill`` 路径。

零副作用：本模块不 import DB/Redis/bus/order_outbox，不发布 ``trade.order``、
不写 intent/orders/positions/protective_orders、不写运行态 Redis、不生成回测
run/report；所有结果只在内存返回。错误码保持 HTTP 无关，路由映射留给 2-C。
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import os
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from futures_trading.common.cost_contract import CommissionMode, CostProfile, SlippageConfig, SlippageMode

from .....common.errors import ValidationError
from .....common.instrument_registry import get_instrument
from .....common.market_data_dto import Bar
from .....common.types import Price
from .....platform.sandbox import SandboxError, SandboxUnavailable
from .....strategy_sdk import SdkPrivateAccessError
from ....domain.service.cost_model import CostModel
from ....domain.strategy_contract import StrategyContractViolation
from ....domain.universe import auto_runtime_config_for_plan, is_auto_universe
from ..live.strategy_live_runtime import (
    LIVE_KIND_CODE,
    CodeLiveRuntime,
    IrLiveRuntime,
    LiveRuntimeSpec,
    bar_rejection_reason,
    create_live_runtime,
    load_live_spec,
    load_live_spec_from_snapshot,
)
from ..live.strategy_live_runtime_helpers import (
    _build_code_events,
    _plan_symbols,
    _runtime_list,
    _runtime_text,
    _SignalRequest,
)
from .dry_run_samples import (
    DRY_RUN_SAMPLE_UNAVAILABLE,
    MAX_SAMPLE_BARS,
    SAMPLE_PROFILES,
    DryRunSample,
    DryRunSampleError,
    build_dry_run_sample,
    sample_to_payload,
)

# 顶层错误码（HTTP 映射由 2-C 路由完成；核心只返回稳定字符串）。
STRATEGY_DRY_RUN_FAILED = "STRATEGY_DRY_RUN_FAILED"
STRATEGY_DRY_RUN_UNAVAILABLE = "STRATEGY_DRY_RUN_UNAVAILABLE"
STRATEGY_DRY_RUN_TIMEOUT = "STRATEGY_DRY_RUN_TIMEOUT"
STRATEGY_DRY_RUN_TOO_LARGE = "STRATEGY_DRY_RUN_TOO_LARGE"
DRY_RUN_INPUT_INVALID = "DRY_RUN_INPUT_INVALID"
DRY_RUN_INTERNAL_ERROR = "DRY_RUN_INTERNAL_ERROR"
DRY_RUN_REPLAY_ERROR = "DRY_RUN_REPLAY_ERROR"
DRY_RUN_INPUT_CONFLICT = "DRY_RUN_INPUT_CONFLICT"

# 分层名（响应/证据稳定键）。
LAYER_STATIC = "static"
LAYER_SANDBOX = "sandbox"
LAYER_SIMULATION = "simulation"

# 样例级风险配置解析（与 ``risk_protection.margin_risk.parse_risk_config`` 同键/默认/边界）。
# 不 import risk_protection.margin_risk：该模块会拉 SQLAlchemy/models，validation 进程按
# INV-B2-19 不得 import DB 模块；这里只复刻 ``params.risk`` 的解析口径，并由
# 单测与 ``parse_risk_config`` 对拍，避免语义漂移。
DRY_RUN_RISK_KEYS = ("max_symbol_margin_pct", "max_total_margin_pct")
DEFAULT_MAX_SYMBOL_MARGIN_PCT = Decimal("0.30")
DEFAULT_MAX_TOTAL_MARGIN_PCT = Decimal("0.90")
MAX_RISK_DECIMALS = 6


class _DryRunRiskConfigError(ValidationError):
    """``params.risk`` 非法（与生产 ``RISK_CONFIG_INVALID`` 同码）。"""

    code = "RISK_CONFIG_INVALID"

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


@dataclass(frozen=True)
class _DryRunRiskConfig:
    """dry-run 只需要的两个保证金上限（None = 显式关闭该维度）。"""

    max_symbol_margin_pct: Decimal | None
    max_total_margin_pct: Decimal | None


def _parse_dry_run_risk(
    params: Mapping[str, Any] | None,
) -> _DryRunRiskConfig:
    """解析版本 ``params.risk``；口径与 ``risk_protection.margin_risk.parse_risk_config`` 一致。"""
    params = params or {}
    raw = params.get("risk")
    if raw is None:
        return _DryRunRiskConfig(DEFAULT_MAX_SYMBOL_MARGIN_PCT, DEFAULT_MAX_TOTAL_MARGIN_PCT)
    if not isinstance(raw, Mapping):
        raise _DryRunRiskConfigError("params.risk 必须是对象")
    unknown = set(raw) - set(DRY_RUN_RISK_KEYS)
    if unknown:
        raise _DryRunRiskConfigError(f"params.risk 含未知键: {', '.join(sorted(str(key) for key in unknown))}")
    return _DryRunRiskConfig(
        _parse_dry_run_risk_limit(
            raw.get(DRY_RUN_RISK_KEYS[0]) if DRY_RUN_RISK_KEYS[0] in raw else DEFAULT_MAX_SYMBOL_MARGIN_PCT,
            key=DRY_RUN_RISK_KEYS[0],
        ),
        _parse_dry_run_risk_limit(
            raw.get(DRY_RUN_RISK_KEYS[1]) if DRY_RUN_RISK_KEYS[1] in raw else DEFAULT_MAX_TOTAL_MARGIN_PCT,
            key=DRY_RUN_RISK_KEYS[1],
        ),
    )


def _parse_dry_run_risk_limit(raw: object, *, key: str) -> Decimal | None:
    """单个上限：null=关闭；Decimal → (0,1] 且最多 6 位小数（同生产）。"""
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise _DryRunRiskConfigError(f"{key} 必须是十进制比例或 null")
    if isinstance(raw, float):
        text = repr(raw)
    elif isinstance(raw, (str, int, Decimal)):
        text = str(raw).strip()
    else:
        raise _DryRunRiskConfigError(f"{key} 必须是十进制比例或 null")
    if not text:
        raise _DryRunRiskConfigError(f"{key} 不能为空字符串")
    try:
        value = Decimal(text)
    except (InvalidOperation, ValueError) as exc:
        raise _DryRunRiskConfigError(f"{key} 不是合法数字") from exc
    if not value.is_finite():
        raise _DryRunRiskConfigError(f"{key} 必须是有限数字")
    if not Decimal("0") < value <= Decimal("1"):
        raise _DryRunRiskConfigError(f"{key} 必须在 (0, 1] 区间")
    exponent = value.as_tuple().exponent
    if not isinstance(exponent, int) or exponent < -MAX_RISK_DECIMALS:
        raise _DryRunRiskConfigError(f"{key} 最多 {MAX_RISK_DECIMALS} 位小数")
    return value


# 明确视为整体失败的运行时错误码/事件（D3：非法 intent、ownership、风控拒绝）。
_EXPLICIT_FAILURE_CODES = frozenset(
    {
        "ACTION_INVALID",
        "ACTION_UNKNOWN",
        "CODE_INVALID",
        "OWNERSHIP_CONFLICT",
        "PROTECTION_INVALID",
        "PROTECTION_MISSING",
        "RISK_DENIED",
        "RISK_INSTRUMENT_MISSING",
        "SDK_PRIVATE_ACCESS",
    }
)

# 源码/请求大小、样例规模、总预算与单事件边界（D4/§5.5）。
MAX_SOURCE_BYTES = 256 * 1024
MAX_JSON_BYTES = 64 * 1024
# CODE 父类启动超时固定 20s；总预算留出单事件与清理余量，仍为有界 fail-closed。
DEFAULT_TOTAL_TIMEOUT_SECONDS = 30.0
DEFAULT_EVENT_TIMEOUT_SECONDS = 5.0
MAX_ERRORS = 50
MAX_LOGS = 200
MAX_MESSAGE_CHARS = 500


@dataclass(frozen=True)
class DryRunLimits:
    """dry-run 有界参数；测试可注入更短超时，但不得关闭 fail-closed。"""

    total_seconds: float = DEFAULT_TOTAL_TIMEOUT_SECONDS
    event_seconds: float = DEFAULT_EVENT_TIMEOUT_SECONDS
    max_source_bytes: int = MAX_SOURCE_BYTES
    max_json_bytes: int = MAX_JSON_BYTES
    max_sample_bars: int = MAX_SAMPLE_BARS

    def __post_init__(self) -> None:
        for name in ("total_seconds", "event_seconds"):
            value = float(getattr(self, name))
            if value <= 0:
                raise ValidationError(f"{name} 必须为正")
        for name in ("max_source_bytes", "max_json_bytes", "max_sample_bars"):
            if int(getattr(self, name)) <= 0:
                raise ValidationError(f"{name} 必须为正")


@dataclass(frozen=True)
class DryRunError:
    """一条分层错误（message 中文可读、已截断，不含完整源码/凭证）。"""

    layer: str
    code: str
    message: str
    path: str | None = None
    symbol: str | None = None
    rule_id: str | None = None
    bar_ts: datetime | None = None

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "layer": self.layer,
            "code": self.code,
            "message": self.message,
        }
        if self.path is not None:
            payload["path"] = self.path
        if self.symbol is not None:
            payload["symbol"] = self.symbol
        if self.rule_id is not None:
            payload["rule_id"] = self.rule_id
        if self.bar_ts is not None:
            payload["bar_ts"] = self.bar_ts.isoformat()
        return payload


@dataclass(frozen=True)
class DryRunLayer:
    """单层结果（ok/duration_ms + 结构化 details）。"""

    ok: bool
    duration_ms: int
    details: Mapping[str, object] = field(default_factory=dict)

    def to_dict(self) -> dict[str, object]:
        return {"ok": self.ok, "duration_ms": self.duration_ms, **dict(self.details)}


@dataclass(frozen=True)
class DryRunAction:
    """dry-run 动作序列（来自运行时 intent 投影，不是真实报单）。"""

    symbol: str
    rule_id: str
    action: str
    direction: str
    quantity: str
    status: str
    reason: str | None
    intent_key: str
    error_code: str | None = None

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "symbol": self.symbol,
            "rule_id": self.rule_id,
            "action": self.action,
            "direction": self.direction,
            "quantity": self.quantity,
            "status": self.status,
            "reason": self.reason,
            "intent_key": self.intent_key,
        }
        if self.error_code is not None:
            payload["error_code"] = self.error_code
        return payload


@dataclass(frozen=True)
class DryRunResult:
    """结构化 dry-run 结果（HTTP 无关；2-C 负责映射状态码）。"""

    ok: bool
    verdict: str
    code: str | None
    message: str
    layers: Mapping[str, DryRunLayer]
    actions: tuple[DryRunAction, ...]
    logs: tuple[dict[str, str], ...]
    errors: tuple[DryRunError, ...]
    duration_ms: int
    sample: dict[str, object] | None

    def to_dict(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "verdict": self.verdict,
            "code": self.code,
            "message": self.message,
            "layers": {name: layer.to_dict() for name, layer in self.layers.items()},
            "actions": [action.to_dict() for action in self.actions],
            "logs": list(self.logs),
            "errors": [error.to_dict() for error in self.errors],
            "duration_ms": self.duration_ms,
            "sample": self.sample,
        }


class _InputTooLarge(Exception):
    """内部输入超限（映射 ``STRATEGY_DRY_RUN_TOO_LARGE``）。"""


def _elapsed_ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)


def _safe_message(value: object) -> str:
    """错误/日志文本：单行、去仓库绝对路径、截断，绝不回显完整源码。"""
    text = " ".join(str(value).split())
    root = os.getcwd()
    if root and root in text:
        text = text.replace(root, "<repo>")
    if len(text) > MAX_MESSAGE_CHARS:
        text = text[: MAX_MESSAGE_CHARS - 3] + "..."
    return text


def _json_size(value: object) -> int:
    try:
        encoded = json.dumps(value, ensure_ascii=False, default=str).encode("utf-8")
    except (TypeError, ValueError):
        return MAX_JSON_BYTES + 1
    return len(encoded)


def _dry_run_cost_model(sample: DryRunSample) -> CostModel:
    """IR replay 的确定性零成本模型（样例级，不承诺与生产费率等价）。"""
    profiles: list[CostProfile] = []
    for symbol in sample.symbols:
        instrument = get_instrument(symbol)
        profiles.append(
            CostProfile(
                symbol=symbol,
                effective_from=date(2020, 1, 1),
                exchange=instrument.exchange.value,
                commission_mode=CommissionMode.PER_LOT,
                margin_exchange_rate=instrument.margin_rate,
                open_per_lot=Decimal("0"),
                close_today_per_lot=Decimal("0"),
                close_yesterday_per_lot=Decimal("0"),
                broker_per_lot_fee=Decimal("0"),
            )
        )
    return CostModel(profiles, slippage=SlippageConfig(mode=SlippageMode.NONE))


class _DryRunCodeRuntime(CodeLiveRuntime):
    """dry-run 专用 CODE runtime：清空初始 history + 屏蔽保护单真实副作用（D3）。

    - ``CodeLiveRuntime._sandbox_init_payload`` 会把构造时的 ``_bars`` 作为
      history 灌入 worker；dry-run 的 ``_bars`` 是本次样例全量，直接灌入会向
      第一根 bar 泄漏未来 bar。覆写只把 ``history`` 置空。
    - ``ctx.update_protective`` 由 worker 透传为 ``PROTECTIVE_UPDATE``，父类
      会调用保护单 service / 写 DB / 建 RiskEvent。dry-run 的零副作用契约
      要求受控跳过该动作：不访问 DB、不写 protective_orders/audit/risk，
      也不因无账号/无归属把整次 dry-run 判 FAIL。
    """

    def _sandbox_init_payload(self) -> dict[str, object]:
        payload = super()._sandbox_init_payload()
        payload["history"] = []
        return payload

    async def _handle_protective_updates(
        self,
        requests: Sequence[_SignalRequest],
        symbol: str,
        rule_id: str,
        bar: Bar,
        close_ts: datetime,
    ) -> None:
        """dry-run 零副作用：保护单更新只在真实 live 路径执行，这里跳过。"""
        del requests, symbol, rule_id, bar, close_ts


def _dry_run_runtime_spec(spec: LiveRuntimeSpec, sample: DryRunSample) -> LiveRuntimeSpec:
    """auto dry-run 的运行时副本：只把合成样本标记为 active symbols。

    - 仅修改内存副本，冻结的 PLAN/IR hash 与持久化快照不受影响；
    - CODE 的 worker 默认 membership 由运行时 symbols 推导，因此合成样本
      在 ``ctx.membership()`` 中表现为 active（exit_only/staged 为空）；
    - IR 运行时需要 universe.symbols 驱动事件索引，同样用合成样本副本。
    """
    if not is_auto_universe(spec.plan.get("universe")):
        return spec
    synthetic = {"mode": "symbols", "symbols": list(sample.symbols)}
    runtime_plan = copy.deepcopy(spec.plan)
    runtime_plan["universe"] = dict(synthetic)
    runtime_ir = copy.deepcopy(spec.ir) if isinstance(spec.ir, dict) else None
    if runtime_ir is not None:
        runtime_ir["universe"] = dict(synthetic)
    return replace(spec, plan=runtime_plan, ir=runtime_ir)


class _DryRunRunner:
    """一次 dry-run 的状态容器；失败即停，所有结果只留内存。"""

    def __init__(
        self,
        *,
        limits: DryRunLimits,
        sample_profile: str,
        instance_id: str,
        kind: object,
        plan: object,
        ir: object,
        source_code: object,
        code_entrypoints: object,
        params_schema: object,
        params: object,
        runtime_config: object,
        expected_plan_hash: str | None,
        expected_compiled_hash: str | None,
        expected_code_hash: str | None,
        account_id: int | None,
        initial_capital: Decimal,
        risk_per_trade_pct: Decimal,
        instance: object | None,
        version: object | None,
    ) -> None:
        self.limits = limits
        self.sample_profile = str(sample_profile or "default").strip().lower()
        self.instance_id = instance_id
        self.kind = kind
        self.plan = plan
        self.ir = ir
        self.source_code = source_code
        self.code_entrypoints = code_entrypoints
        self.params_schema = params_schema
        self.params = params
        self.runtime_config = runtime_config
        self.expected_plan_hash = expected_plan_hash
        self.expected_compiled_hash = expected_compiled_hash
        self.expected_code_hash = expected_code_hash
        self.account_id = account_id
        self.initial_capital = Decimal(initial_capital)
        self.risk_per_trade_pct = Decimal(risk_per_trade_pct)
        self.instance = instance
        self.version = version

        self.started = time.monotonic()
        self.layers: dict[str, DryRunLayer] = {}
        self.errors: list[DryRunError] = []
        self.logs: list[dict[str, str]] = []
        self.sample: DryRunSample | None = None
        self.spec: LiveRuntimeSpec | None = None
        self.runtime_spec: LiveRuntimeSpec | None = None
        self.risk: _DryRunRiskConfig | None = None
        self.runtime: IrLiveRuntime | CodeLiveRuntime | None = None
        self.current_layer = LAYER_STATIC
        self.top_code: str | None = None
        # fake broker 的样例级保证金近似（simulated=true，不替代生产 R-10）。
        self._margin_by_symbol: dict[str, Decimal] = {}

    async def execute(self) -> DryRunResult:
        try:
            if self.sample_profile not in SAMPLE_PROFILES:
                self._fail_static_input(
                    DRY_RUN_INPUT_INVALID,
                    f"不支持的 sample_profile {self.sample_profile!r}",
                )
                return self._build_result()
            if not self._static_layer():
                return self._build_result()
            if not self._sample_layer():
                return self._build_result()
            if not self._runtime_layer():
                return self._build_result()
            if self.spec is not None and self.spec.kind == LIVE_KIND_CODE:
                if not await self._sandbox_layer():
                    return self._build_result()
                if self.sample_profile == "default" and not await self._simulation_code():
                    return self._build_result()
            else:
                self._ir_sandbox_layer()
                if not self._simulation_ir():
                    return self._build_result()
            return self._build_result()
        finally:
            await self.cleanup()

    async def cleanup(self) -> None:
        runtime = self.runtime
        if isinstance(runtime, CodeLiveRuntime):
            # 清理失败不得掩盖 dry-run 结果（worker 仍由 SandboxProcess 兜底杀进程）。
            with contextlib.suppress(Exception):
                await runtime.stop_code_sandbox()

    # ------------------------------------------------------------ 分层执行
    def _static_layer(self) -> bool:
        started = time.monotonic()
        self.current_layer = LAYER_STATIC
        try:
            self._check_raw_size()
            self.spec = self._load_spec()
            self._check_spec_size(self.spec)
            # 快照路径的资金切片以实例冻结值为准（草稿路径沿用调用参数）。
            self.initial_capital = Decimal(self.spec.initial_capital)
            self.risk_per_trade_pct = Decimal(self.spec.risk_per_trade_pct)
            self.risk = _parse_dry_run_risk(self.spec.params)
        except _InputTooLarge as exc:
            self.top_code = STRATEGY_DRY_RUN_TOO_LARGE
            self._add_error(LAYER_STATIC, STRATEGY_DRY_RUN_TOO_LARGE, str(exc), layer_failed=True)
            self._set_layer(LAYER_STATIC, False, started, {"warnings": []})
            return False
        except StrategyContractViolation as exc:
            self.top_code = STRATEGY_DRY_RUN_FAILED
            self._add_error(
                LAYER_STATIC,
                str(getattr(exc, "code", None) or "CODE_INVALID"),
                getattr(exc, "message", str(exc)),
                path=getattr(exc, "path", None),
                layer_failed=True,
            )
            self._set_layer(LAYER_STATIC, False, started, {"warnings": []})
            return False
        except _DryRunRiskConfigError as exc:
            self.top_code = STRATEGY_DRY_RUN_FAILED
            self._add_error(
                LAYER_STATIC,
                "RISK_CONFIG_INVALID",
                exc.message,
                layer_failed=True,
            )
            self._set_layer(LAYER_STATIC, False, started, {"warnings": []})
            return False
        except ValidationError as exc:
            self.top_code = STRATEGY_DRY_RUN_FAILED
            self._add_error(
                LAYER_STATIC,
                str(getattr(exc, "code", None) or "CODE_INVALID"),
                str(exc),
                layer_failed=True,
            )
            self._set_layer(LAYER_STATIC, False, started, {"warnings": []})
            return False
        except Exception as exc:  # noqa: BLE001 - 静态层任何异常都 fail-closed
            self.top_code = STRATEGY_DRY_RUN_FAILED
            self._add_error(LAYER_STATIC, DRY_RUN_INTERNAL_ERROR, str(exc), layer_failed=True)
            self._set_layer(LAYER_STATIC, False, started, {"warnings": []})
            return False
        self._set_layer(LAYER_STATIC, True, started, {"warnings": []})
        return True

    def _sample_layer(self) -> bool:
        self.current_layer = LAYER_SIMULATION
        assert self.spec is not None
        try:
            self.sample = build_dry_run_sample(self.spec, profile=self.sample_profile)
        except DryRunSampleError as exc:
            self.top_code = DRY_RUN_SAMPLE_UNAVAILABLE
            self._add_error(
                LAYER_SIMULATION,
                DRY_RUN_SAMPLE_UNAVAILABLE,
                str(exc),
                layer_failed=True,
            )
            return False
        if self.sample.bar_count > self.limits.max_sample_bars:
            self.top_code = STRATEGY_DRY_RUN_TOO_LARGE
            self._add_error(
                LAYER_SIMULATION,
                STRATEGY_DRY_RUN_TOO_LARGE,
                f"样例 bar 数 {self.sample.bar_count} 超过上限 {self.limits.max_sample_bars}",
                layer_failed=True,
            )
            return False
        return True

    def _runtime_layer(self) -> bool:
        assert self.spec is not None and self.sample is not None
        try:
            # auto PLAN 的 universe 是 policy 对象；dry-run 仅用固定合成样本
            # rb/i/TA 标记 active 构造运行时副本，不改动冻结的 PLAN/IR 快照/hash。
            runtime_spec = _dry_run_runtime_spec(self.spec, self.sample)
            self.runtime_spec = runtime_spec
            runtime: IrLiveRuntime | CodeLiveRuntime
            if runtime_spec.kind == LIVE_KIND_CODE:
                # D3：dry-run 子类只清空 worker 初始 history，其余驱动全复用父类。
                runtime = _DryRunCodeRuntime(runtime_spec, bars=self.sample.bars)
            else:
                runtime = create_live_runtime(runtime_spec, bars=self.sample.bars)
        except KeyError as exc:
            self.top_code = DRY_RUN_SAMPLE_UNAVAILABLE
            self._add_error(
                LAYER_SIMULATION,
                DRY_RUN_SAMPLE_UNAVAILABLE,
                f"品种/合约元数据缺失：{exc}",
                layer_failed=True,
            )
            return False
        except Exception as exc:  # noqa: BLE001 - 运行时装配失败 fail-closed
            self.top_code = STRATEGY_DRY_RUN_FAILED
            self._add_error(LAYER_SIMULATION, DRY_RUN_INTERNAL_ERROR, str(exc), layer_failed=True)
            return False
        self.runtime = runtime
        if isinstance(runtime, IrLiveRuntime):
            try:
                runtime.set_cost_model(_dry_run_cost_model(self.sample))
            except KeyError as exc:
                self.top_code = DRY_RUN_SAMPLE_UNAVAILABLE
                self._add_error(
                    LAYER_SIMULATION,
                    DRY_RUN_SAMPLE_UNAVAILABLE,
                    f"品种元数据缺失：{exc}",
                    layer_failed=True,
                )
                return False
        else:
            # 单事件超时（D3/§5.5）：示例级 5s；超时由父类终止 worker。
            runtime.set_sandbox_timeout(self.limits.event_seconds)
        return True

    def _ir_sandbox_layer(self) -> None:
        """IR 不使用 bwrap；保留稳定层键并标注差异。"""
        self.current_layer = LAYER_SANDBOX
        self._set_layer(
            LAYER_SANDBOX,
            True,
            time.monotonic(),
            {
                "applicable": False,
                "reason": "IR 是受信 DSL，在内存 replay，不使用 bwrap",
            },
        )

    async def _sandbox_layer(self) -> bool:
        assert isinstance(self.runtime, CodeLiveRuntime)
        started = time.monotonic()
        self.current_layer = LAYER_SANDBOX
        try:
            await self.runtime.start_code_sandbox()
            if self.sample_profile == "minimal":
                assert self.sample is not None
                await self._drive_code()
                self._collect_code_events(LAYER_SANDBOX)
                self._collect_code_logs()
            if self._layer_has_errors(LAYER_SANDBOX):
                self.top_code = self.top_code or STRATEGY_DRY_RUN_FAILED
                self._set_layer(
                    LAYER_SANDBOX,
                    False,
                    started,
                    {"worker_started": True, "empty_run_ok": False},
                )
                return False
        except Exception as exc:  # noqa: BLE001 - 沙箱启动/最小层失败 fail-closed
            self._map_runtime_exception(LAYER_SANDBOX, exc)
            self._set_layer(
                LAYER_SANDBOX,
                False,
                started,
                {"worker_started": self.runtime.sandbox_active},
            )
            return False
        details: dict[str, object] = {
            "worker_started": True,
            "empty_run_ok": True,
        }
        if self.sample_profile == "minimal" and self.sample is not None:
            details["bars"] = self.sample.bar_count
        self._set_layer(LAYER_SANDBOX, True, started, details)
        return True

    async def _simulation_code(self) -> bool:
        assert isinstance(self.runtime, CodeLiveRuntime) and self.sample is not None
        started = time.monotonic()
        self.current_layer = LAYER_SIMULATION
        try:
            await self._drive_code()
            self._collect_code_events(LAYER_SIMULATION)
            self._collect_code_logs()
        except Exception as exc:  # noqa: BLE001 - 模拟失败 fail-closed
            self._collect_code_events(LAYER_SIMULATION)
            self._collect_code_logs()
            self._map_runtime_exception(LAYER_SIMULATION, exc)
            self._set_layer(
                LAYER_SIMULATION,
                False,
                started,
                self._simulation_details(),
            )
            return False
        ok = not self._layer_has_errors(LAYER_SIMULATION)
        if not ok:
            self.top_code = self.top_code or STRATEGY_DRY_RUN_FAILED
        self._set_layer(
            LAYER_SIMULATION,
            ok,
            started,
            self._simulation_details(),
        )
        return ok

    def _simulation_ir(self) -> bool:
        assert isinstance(self.runtime, IrLiveRuntime) and self.sample is not None
        started = time.monotonic()
        self.current_layer = LAYER_SIMULATION
        try:
            result = self.runtime.replay()
            self._collect_events(LAYER_SIMULATION, result.events)
        except Exception as exc:  # noqa: BLE001 - IR replay 失败 fail-closed
            self.top_code = STRATEGY_DRY_RUN_FAILED
            self._add_error(
                LAYER_SIMULATION,
                DRY_RUN_REPLAY_ERROR,
                str(exc),
                layer_failed=True,
            )
            self._set_layer(LAYER_SIMULATION, False, started, self._simulation_details())
            return False
        ok = not self._layer_has_errors(LAYER_SIMULATION)
        if not ok:
            self.top_code = self.top_code or STRATEGY_DRY_RUN_FAILED
        self._set_layer(LAYER_SIMULATION, ok, started, self._simulation_details())
        return ok

    async def _drive_code(self) -> None:
        """CODE 样例驱动：复用事件轴与运行时公开驱动方法（不重写撮合）。"""
        runtime = self.runtime
        assert isinstance(runtime, CodeLiveRuntime)
        assert self.spec is not None and self.sample is not None
        if not runtime.sandbox_active:
            raise SandboxUnavailable("CODE dry-run 未启动 bwrap，禁止父进程回放用户代码")
        runtime_spec = self.runtime_spec if self.runtime_spec is not None else self.spec
        events = _build_code_events(
            self.sample.bars,
            _plan_symbols(runtime_spec.plan),
            _runtime_list(self.spec.runtime_config, "evaluation_timeframes", "evaluation"),
            _runtime_text(self.spec.runtime_config, "execution_timeframe", "execution"),
            tuple(self.spec.code_entrypoints),
        )
        for event in events:
            runtime.advance_to(event.close_ts)
            accepted = runtime.register_bar(event.bar)
            if not accepted and bar_rejection_reason(event.bar) is not None:
                continue
            if event.kind == "execution":
                handed = runtime.execution_window(event.bar)
                if handed:
                    self._fill_execution(handed, event.bar)
            elif event.kind == "signal":
                await runtime.evaluate_signal_bar(event.bar, event.rule_id)

    # ------------------------------------------------------------ fake broker
    def _fill_execution(
        self,
        intents: Sequence[Any],
        bar: Any,
    ) -> None:
        """execution bar 以 ``open`` 全量成交；OPEN 先过样例级保证金检查。"""
        runtime = self.runtime
        assert runtime is not None  # 调用方在 runtime 就绪后才进入回放，缺失即编程错误
        for intent in intents:
            if intent.action == "OPEN":
                reason = self._risk_rejection(intent, bar)
                if reason is not None:
                    runtime.apply_execution_reject(intent.intent_key, reason="RISK_DENIED", ts=bar.ts)
                    self._add_error(
                        self.current_layer,
                        "RISK_DENIED",
                        reason,
                        symbol=str(intent.symbol),
                        rule_id=str(intent.rule_id),
                        bar_ts=bar.ts,
                        layer_failed=True,
                    )
                    continue
            runtime.apply_execution_fill(
                intent.intent_key,
                quantity=Decimal(intent.quantity),
                ts=bar.ts,
                complete=True,
            )
            self._update_margin(intent, bar)

    def _risk_rejection(self, intent: Any, bar: Any) -> str | None:
        if self.risk is None:
            return None
        try:
            instrument = get_instrument(str(intent.symbol), str(intent.contract) or None)
        except KeyError:
            return f"品种 {intent.symbol!r} 缺少合约乘数元数据，无法估算保证金"
        price = Decimal(bar.open)
        quantity = Decimal(intent.quantity)
        if price <= 0 or quantity <= 0:
            return "样例成交价/数量非正，无法估算保证金"
        margin = Decimal(instrument.margin_per_lot(Price(price))) * quantity
        symbol_total = self._margin_by_symbol.get(str(intent.symbol), Decimal("0")) + margin
        total = sum(self._margin_by_symbol.values(), Decimal("0")) + margin
        capital = self.initial_capital
        limits = (
            ("单品种", self.risk.max_symbol_margin_pct, symbol_total),
            ("总保证金", self.risk.max_total_margin_pct, total),
        )
        for label, limit, value in limits:
            if limit is None:
                continue
            if value > capital * Decimal(limit):
                return (
                    f"样例级{label}保证金占用 {value:.2f} 超过上限 "
                    f"{capital * Decimal(limit):.2f}"
                    f"（{intent.symbol}，simulated=true）"
                )
        return None

    def _update_margin(self, intent: Any, bar: Any) -> None:
        if self.risk is None:
            return
        try:
            instrument = get_instrument(str(intent.symbol), str(intent.contract) or None)
        except KeyError:
            return
        try:
            margin = Decimal(instrument.margin_per_lot(Price(Decimal(bar.open)))) * Decimal(intent.quantity)
        except Exception:  # noqa: BLE001 - 样例近似失败不阻断后续成交
            return
        symbol = str(intent.symbol)
        previous = self._margin_by_symbol.get(symbol, Decimal("0"))
        if intent.action == "OPEN":
            self._margin_by_symbol[symbol] = previous + margin
        else:
            self._margin_by_symbol[symbol] = max(Decimal("0"), previous - margin)

    # ------------------------------------------------------------ 事件/结果
    def _collect_code_events(self, layer: str) -> None:
        runtime = self.runtime
        if not isinstance(runtime, CodeLiveRuntime):
            return
        self._collect_events(layer, runtime.drain_events())

    def _collect_code_logs(self) -> None:
        runtime = self.runtime
        if not isinstance(runtime, CodeLiveRuntime):
            return
        for level, message, _ts in runtime.logs:
            self._add_log(level, message)

    def _collect_events(self, layer: str, events: Sequence[Any]) -> None:
        for event in events:
            reason = getattr(event, "reason", None) or ""
            event_type = str(getattr(event, "event_type", ""))
            severity = str(getattr(event, "severity", "INFO"))
            self._add_log(severity, f"{event_type}: {reason}" if reason else event_type)
            payload = getattr(event, "payload", {}) or {}
            symbol = getattr(event, "symbol", None)
            rule_id = getattr(event, "rule_id", None)
            bar_ts = getattr(event, "bar_close_ts", None) or getattr(event, "ts", None)
            if severity == "ERROR":
                self._add_error(
                    layer,
                    str(payload.get("error_code") or event_type or "STATE_INVALID"),
                    reason or event_type,
                    symbol=symbol,
                    rule_id=rule_id,
                    bar_ts=bar_ts,
                    layer_failed=True,
                )
                continue
            if event_type == "INTENT_REJECTED":
                code = str(payload.get("error_code") or "INTENT_REJECTED")
                self._add_error(
                    layer,
                    code,
                    reason or code,
                    symbol=symbol,
                    rule_id=rule_id,
                    bar_ts=bar_ts,
                    layer_failed=True,
                )
                continue
            if event_type == "POSITION_HELD_BLOCKED":
                owner = payload.get("owner_rule")
                if owner is not None and rule_id is not None and str(owner) != str(rule_id):
                    self._add_error(
                        layer,
                        "OWNERSHIP_CONFLICT",
                        f"品种 {symbol} 已有规则 {owner} 的持仓归属，当前规则 {rule_id} 不能开仓",
                        symbol=symbol,
                        rule_id=rule_id,
                        bar_ts=bar_ts,
                        layer_failed=True,
                    )

    def _simulation_details(self) -> dict[str, object]:
        runtime = self.runtime
        sample = self.sample
        intents = tuple(runtime.intents) if runtime is not None else ()
        fills = 0
        rejected = 0
        if isinstance(runtime, CodeLiveRuntime):
            fills = len([item for item in intents if item.status == "EXECUTED"])
            rejected = len([item for item in intents if item.status == "REJECTED"])
        return {
            "bars": sample.bar_count if sample is not None else 0,
            "symbols": list(sample.symbols) if sample is not None else [],
            "timeframes": list(sample.timeframes) if sample is not None else [],
            "intents": len(intents),
            "fills": fills,
            "rejected": rejected,
            "simulated": True,
        }

    def _map_runtime_exception(self, layer: str, exc: Exception) -> None:
        if isinstance(exc, SdkPrivateAccessError):
            self.top_code = self.top_code or STRATEGY_DRY_RUN_FAILED
            self._add_error(
                layer,
                "SDK_PRIVATE_ACCESS",
                str(exc),
                layer_failed=True,
            )
            return
        if isinstance(exc, SandboxUnavailable):
            self.top_code = self.top_code or STRATEGY_DRY_RUN_UNAVAILABLE
            self._add_error(
                layer,
                STRATEGY_DRY_RUN_UNAVAILABLE,
                str(exc),
                layer_failed=True,
            )
            return
        if isinstance(exc, SandboxError):
            timeout = "超时" in str(exc)
            code = STRATEGY_DRY_RUN_TIMEOUT if timeout else STRATEGY_DRY_RUN_UNAVAILABLE
            self.top_code = self.top_code or code
            self._add_error(layer, code, str(exc), layer_failed=True)
            return
        if isinstance(exc, StrategyContractViolation):
            self.top_code = self.top_code or STRATEGY_DRY_RUN_FAILED
            self._add_error(
                layer,
                str(getattr(exc, "code", None) or "CODE_INVALID"),
                getattr(exc, "message", str(exc)),
                path=getattr(exc, "path", None),
                layer_failed=True,
            )
            return
        if isinstance(exc, ValidationError):
            self.top_code = self.top_code or STRATEGY_DRY_RUN_FAILED
            self._add_error(
                layer,
                str(getattr(exc, "code", None) or "VALIDATION_ERROR"),
                str(exc),
                layer_failed=True,
            )
            return
        self.top_code = self.top_code or STRATEGY_DRY_RUN_FAILED
        self._add_error(layer, DRY_RUN_INTERNAL_ERROR, str(exc), layer_failed=True)

    def _add_error(
        self,
        layer: str,
        code: str,
        message: str,
        *,
        path: str | None = None,
        symbol: str | None = None,
        rule_id: str | None = None,
        bar_ts: datetime | None = None,
        layer_failed: bool = False,
    ) -> None:
        if any(
            item.layer == layer and item.code == code and item.symbol == symbol and item.rule_id == rule_id
            for item in self.errors
        ):
            return
        if len(self.errors) >= MAX_ERRORS:
            return
        self.errors.append(
            DryRunError(
                layer=layer,
                code=str(code),
                message=_safe_message(message or code),
                path=path,
                symbol=symbol,
                rule_id=rule_id,
                bar_ts=bar_ts,
            )
        )
        if layer_failed and layer in self.layers:
            previous = self.layers[layer]
            if previous.ok:
                self.layers[layer] = DryRunLayer(
                    ok=False,
                    duration_ms=previous.duration_ms,
                    details=previous.details,
                )

    def _add_log(self, level: str, message: str) -> None:
        if len(self.logs) >= MAX_LOGS:
            return
        text = _safe_message(message)
        if not text:
            return
        self.logs.append({"level": str(level or "INFO"), "message": text})

    def _layer_has_errors(self, layer: str) -> bool:
        return any(error.layer == layer for error in self.errors)

    def _set_layer(
        self,
        name: str,
        ok: bool,
        started: float,
        details: Mapping[str, object],
    ) -> None:
        self.layers[name] = DryRunLayer(ok=ok, duration_ms=_elapsed_ms(started), details=dict(details))

    def _fail_static_input(self, code: str, message: str) -> None:
        started = time.monotonic()
        self.top_code = STRATEGY_DRY_RUN_FAILED
        self._add_error(LAYER_STATIC, code, message, layer_failed=True)
        self._set_layer(LAYER_STATIC, False, started, {"warnings": []})

    def _check_raw_size(self) -> None:
        if self.instance is not None or self.version is not None:
            return
        source = self.source_code
        if isinstance(source, str) and len(source.encode("utf-8")) > self.limits.max_source_bytes:
            raise _InputTooLarge(f"策略源码超过 {self.limits.max_source_bytes} 字节上限")
        for name, value in (
            ("plan", self.plan),
            ("ir", self.ir),
            ("params_schema", self.params_schema),
            ("params", self.params),
            ("runtime_config", self.runtime_config),
        ):
            if value is None:
                continue
            if _json_size(value) > self.limits.max_json_bytes:
                raise _InputTooLarge(f"{name} 超过 {self.limits.max_json_bytes} 字节上限")

    def _check_spec_size(self, spec: LiveRuntimeSpec) -> None:
        if spec.code is not None and len(spec.code.encode("utf-8")) > self.limits.max_source_bytes:
            raise _InputTooLarge(f"策略源码超过 {self.limits.max_source_bytes} 字节上限")
        for name, value in (
            ("plan", spec.plan),
            ("ir", spec.ir),
            ("params_schema", spec.params_schema),
            ("params", spec.params),
            ("runtime_config", spec.runtime_config),
        ):
            if value is None:
                continue
            if _json_size(value) > self.limits.max_json_bytes:
                raise _InputTooLarge(f"{name} 超过 {self.limits.max_json_bytes} 字节上限")

    def _load_spec(self) -> LiveRuntimeSpec:
        if self.instance is not None or self.version is not None:
            if self.instance is None or self.version is None:
                raise StrategyContractViolation(
                    DRY_RUN_INPUT_CONFLICT,
                    "instance 与 version 必须同时提供",
                )
            spec = load_live_spec_from_snapshot(instance=self.instance, version=self.version)
        else:
            spec = load_live_spec(
                instance_id=self.instance_id or "dry-run",
                kind=self.kind,
                plan=self.plan,
                ir=self.ir,
                source_code=self.source_code,
                code_entrypoints=self.code_entrypoints,
                params_schema=self.params_schema,
                params=self.params,
                runtime_config=self.runtime_config,
                expected_plan_hash=self.expected_plan_hash,
                expected_compiled_hash=self.expected_compiled_hash,
                expected_code_hash=self.expected_code_hash,
                account_id=self.account_id,
                initial_capital=self.initial_capital,
                risk_per_trade_pct=self.risk_per_trade_pct,
            )
        if self.runtime_config is None and is_auto_universe(spec.plan.get("universe")):
            # 草稿/版本未带 runtime_config：auto 也必须是“无 symbols”的调度快照。
            spec = replace(spec, runtime_config=auto_runtime_config_for_plan(spec.plan))
        return spec

    def _build_actions(self) -> tuple[DryRunAction, ...]:
        runtime = self.runtime
        if runtime is None:
            return ()
        actions: list[DryRunAction] = []
        for intent in runtime.intents:
            actions.append(
                DryRunAction(
                    symbol=str(intent.symbol),
                    rule_id=str(intent.rule_id),
                    action=str(intent.action),
                    direction=str(intent.direction),
                    quantity=str(intent.quantity),
                    status=str(intent.status),
                    reason=intent.reason,
                    intent_key=str(intent.intent_key),
                    error_code=intent.error_code,
                )
            )
        return tuple(actions)

    def _build_result(self) -> DryRunResult:
        ok = (
            self.top_code is None
            and not self.errors
            and bool(self.layers)
            and all(layer.ok for layer in self.layers.values())
        )
        code = self.top_code
        if not ok and code is None:
            code = self._derive_failure_code()
        message = "dry-run 通过" if ok else (self.errors[0].message if self.errors else "dry-run 失败")
        return DryRunResult(
            ok=ok,
            verdict="PASS" if ok else "FAIL",
            code=code,
            message=message,
            layers=dict(self.layers),
            actions=self._build_actions(),
            logs=tuple(self.logs),
            errors=tuple(self.errors),
            duration_ms=_elapsed_ms(self.started),
            sample=sample_to_payload(self.sample),
        )

    def _derive_failure_code(self) -> str:
        codes = {error.code for error in self.errors}
        if DRY_RUN_SAMPLE_UNAVAILABLE in codes:
            return DRY_RUN_SAMPLE_UNAVAILABLE
        if STRATEGY_DRY_RUN_TOO_LARGE in codes:
            return STRATEGY_DRY_RUN_TOO_LARGE
        if STRATEGY_DRY_RUN_TIMEOUT in codes:
            return STRATEGY_DRY_RUN_TIMEOUT
        if STRATEGY_DRY_RUN_UNAVAILABLE in codes:
            return STRATEGY_DRY_RUN_UNAVAILABLE
        if codes & _EXPLICIT_FAILURE_CODES:
            return STRATEGY_DRY_RUN_FAILED
        return STRATEGY_DRY_RUN_FAILED

    def timeout_result(self) -> DryRunResult:
        """总预算超时：未完成的当前层标记失败，结果仍带已产生证据。"""
        self.top_code = self.top_code or STRATEGY_DRY_RUN_TIMEOUT
        layer = self.current_layer
        previous = self.layers.get(layer)
        self.layers[layer] = DryRunLayer(
            ok=False,
            duration_ms=_elapsed_ms(self.started),
            details=dict(previous.details) if previous is not None else {},
        )
        self._add_error(
            layer,
            STRATEGY_DRY_RUN_TIMEOUT,
            f"dry-run 超过总预算 {self.limits.total_seconds:.1f}s，已终止 worker",
            layer_failed=True,
        )
        return self._build_result()


async def run_dry_run(
    *,
    limits: DryRunLimits | None = None,
    sample_profile: str = "default",
    instance_id: str = "dry-run",
    kind: object = None,
    plan: object = None,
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
    instance: object | None = None,
    version: object | None = None,
) -> DryRunResult:
    """执行一次分层 dry-run；唯一编排入口（2-C/门禁/测试共用）。

    输入二选一：草稿字段（``kind/plan/ir/source_code/...``）或已保存版本的
    ``instance`` + ``version`` 冻结快照（复用 ``load_live_spec_from_snapshot``）。
    本函数不写任何业务表/生产运行态 Redis、不发布交易消息、不生成回测报告。
    """
    resolved_limits = limits or DryRunLimits()
    runner = _DryRunRunner(
        limits=resolved_limits,
        sample_profile=sample_profile,
        instance_id=instance_id,
        kind=kind,
        plan=plan,
        ir=ir,
        source_code=source_code,
        code_entrypoints=code_entrypoints,
        params_schema=params_schema,
        params=params,
        runtime_config=runtime_config,
        expected_plan_hash=expected_plan_hash,
        expected_compiled_hash=expected_compiled_hash,
        expected_code_hash=expected_code_hash,
        account_id=account_id,
        initial_capital=initial_capital,
        risk_per_trade_pct=risk_per_trade_pct,
        instance=instance,
        version=version,
    )
    try:
        return await asyncio.wait_for(runner.execute(), timeout=resolved_limits.total_seconds)
    except TimeoutError:
        await runner.cleanup()
        return runner.timeout_result()


__all__ = [
    "DRY_RUN_INPUT_CONFLICT",
    "DRY_RUN_INPUT_INVALID",
    "DRY_RUN_INTERNAL_ERROR",
    "DRY_RUN_REPLAY_ERROR",
    "DRY_RUN_SAMPLE_UNAVAILABLE",
    "DryRunAction",
    "DryRunError",
    "DryRunLayer",
    "DryRunLimits",
    "DryRunResult",
    "LAYER_SANDBOX",
    "LAYER_SIMULATION",
    "LAYER_STATIC",
    "STRATEGY_DRY_RUN_FAILED",
    "STRATEGY_DRY_RUN_TIMEOUT",
    "STRATEGY_DRY_RUN_TOO_LARGE",
    "STRATEGY_DRY_RUN_UNAVAILABLE",
    "run_dry_run",
]
