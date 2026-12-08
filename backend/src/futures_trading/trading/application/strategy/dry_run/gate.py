"""策略 dry-run 门禁（保存/启动共用入口）与 HTTP 无关错误映射。

本模块是 application 层薄编排（设计 §6.1）：

- **不执行用户代码**：只把版本/实例只读快照组装成 ``ValidationRequest``，
  交给注入的 validation client；默认实现来自 infrastructure（Redis），测试可注入 fake。
- **单一入口**：``execute_dry_run`` 供显式 ``/dry-run``、``create_strategy``、
  ``add_version``、``start_instance`` 共用；不在 router/service/worker 复制执行逻辑。
- **fail-closed**：client 不可用/超时/协议不符/结果 FAIL 都抛
  ``StrategyDryRunError``（携带 HTTP 无关的 status/code/context），调用方据此
  拒绝保存/启动；绝不把不可用当 PASS、绝不在 API 进程执行用户代码。

``input_from_*`` 只读 ORM/快照属性，不访问 DB/Redis，便于 service 在事务外组装。
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Protocol, runtime_checkable

from .....common.errors import ValidationError
from .....common.settings import settings
from .....platform.validation_protocol import ValidationRequest, encode_request
from ....infrastructure.validation_client import (
    RedisValidationClient,
    ValidationBusy,
    ValidationProtocol,
    ValidationTimeout,
    ValidationTooLarge,
    ValidationUnavailable,
)
from .strategy_dry_run import (
    DRY_RUN_INPUT_CONFLICT,
    DRY_RUN_INPUT_INVALID,
    DRY_RUN_SAMPLE_UNAVAILABLE,
    MAX_JSON_BYTES,
    MAX_SOURCE_BYTES,
    STRATEGY_DRY_RUN_FAILED,
    STRATEGY_DRY_RUN_TIMEOUT,
    STRATEGY_DRY_RUN_TOO_LARGE,
    STRATEGY_DRY_RUN_UNAVAILABLE,
)

logger = logging.getLogger(__name__)

DRY_RUN_BUSY = "STRATEGY_DRY_RUN_BUSY"

# dry-run 结果码 → HTTP 状态码（设计 §5.3）；未知结果码按 422 fail-closed。
_STATUS_BY_CODE: dict[str, int] = {
    STRATEGY_DRY_RUN_TOO_LARGE: 413,
    DRY_RUN_BUSY: 429,
    STRATEGY_DRY_RUN_UNAVAILABLE: 503,
    DRY_RUN_SAMPLE_UNAVAILABLE: 503,
    STRATEGY_DRY_RUN_TIMEOUT: 504,
    DRY_RUN_INPUT_CONFLICT: 422,
    DRY_RUN_INPUT_INVALID: 422,
}


class StrategyDryRunError(ValidationError):
    """dry-run 失败/不可用/超时；路由映射为统一 ``{code,message,context}``。"""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        *,
        context: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.context = dict(context or {})


@dataclass(frozen=True)
class DryRunInput:
    """dry-run 输入快照（纯数据，可 JSON 序列化；不含 ORM/DB 句柄）。"""

    kind: str
    instance_id: str = "dry-run"
    plan: dict[str, Any] | None = None
    ir: dict[str, Any] | None = None
    source_code: str | None = None
    code_entrypoints: dict[str, str] | None = None
    params_schema: dict[str, Any] | None = None
    params: dict[str, Any] | None = None
    runtime_config: dict[str, Any] | None = None
    expected_plan_hash: str | None = None
    expected_compiled_hash: str | None = None
    expected_code_hash: str | None = None
    account_id: int | None = None
    initial_capital: Decimal = Decimal("1000000")
    risk_per_trade_pct: Decimal = Decimal("0.01")
    sample_profile: str = "default"

    def __post_init__(self) -> None:
        """IR 参数统一到 ``ir.params``，与 ``_prepare_contract`` 保存口径一致。

        ``params.risk`` 是版本级 R-10 保留键，只留在顶层 ``params``，不进入
        IR 参数空间；其余顶层参数覆盖 ``ir.params``，保证草稿与已保存快照
        dry-run 读取同一份参数（INV-IR-09）。
        """
        if self.kind.upper() != "IR" or not isinstance(self.ir, dict):
            return
        ir = dict(self.ir)
        incoming = {
            name: value
            for name, value in (self.params or {}).items()
            if name != "risk"
        }
        if incoming:
            base = ir.get("params")
            merged = dict(base) if isinstance(base, dict) else {}
            merged.update(incoming)
            ir["params"] = merged
        object.__setattr__(self, "ir", ir)

    def to_request(self, *, request_id: str) -> ValidationRequest:
        return ValidationRequest(
            request_id=request_id,
            kind=self.kind,
            instance_id=self.instance_id,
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
            initial_capital=str(self.initial_capital),
            risk_per_trade_pct=str(self.risk_per_trade_pct),
            sample_profile=self.sample_profile,
        )


@runtime_checkable
class ValidationClient(Protocol):
    """validation client 最小契约；测试/组合根注入。"""

    async def submit(self, request: ValidationRequest) -> dict[str, Any]: ...


def default_validation_client() -> ValidationClient:
    """组合根默认实现；conftest 在单测中替换为 PASS fake。"""
    return RedisValidationClient()


def input_from_prepared(
    prepared: object, *, initial_capital: Decimal | None = None
) -> DryRunInput:
    """从 ``_PreparedContract`` 属性组装（避免 service ↔ gate 反向 import）。"""
    return DryRunInput(
        kind=str(getattr(prepared, "kind", "")).upper(),
        instance_id="dry-run",
        plan=_dict_or_none(getattr(prepared, "plan", None)),
        ir=_dict_or_none(getattr(prepared, "ir", None)),
        source_code=_text_or_none(getattr(prepared, "code", None)),
        code_entrypoints=_entrypoints(
            getattr(prepared, "code_entrypoints", None)
        ),
        params_schema=_dict_or_none(getattr(prepared, "params_schema", None)),
        params=_dict_or_none(getattr(prepared, "params", None)),
        runtime_config=None,
        expected_plan_hash=_text_or_none(getattr(prepared, "plan_hash", None)),
        expected_compiled_hash=_text_or_none(
            getattr(prepared, "compiled_hash", None)
        ),
        expected_code_hash=_text_or_none(getattr(prepared, "code_hash", None)),
        account_id=None,
        initial_capital=Decimal(initial_capital or settings.initial_capital),
        sample_profile="default",
    )


def input_from_instance(
    instance: object,
    version: object,
    *,
    account_id: int | None = None,
) -> DryRunInput:
    """启动门禁用实例冻结快照 + 版本快照组装（与 ``load_live_spec_from_snapshot`` 同口径）。"""
    kind = str(getattr(instance, "runtime_kind", "") or "").strip().upper()
    plan = getattr(instance, "plan_snapshot", None)
    if not isinstance(plan, dict):
        plan = getattr(version, "plan", None)
    plan_hash = getattr(instance, "plan_hash", None) or getattr(
        version, "plan_hash", None
    )
    if kind == "IR":
        ir = getattr(instance, "ir_snapshot", None)
        if not isinstance(ir, dict):
            ir = getattr(version, "ir", None)
        compiled_hash = getattr(instance, "compiled_hash", None) or getattr(
            version, "compiled_hash", None
        )
        expected_compiled = _text_or_none(compiled_hash)
        expected_code_hash = None
        source_code = None
        entrypoints = None
    else:
        ir = None
        expected_compiled = None
        source_code = _text_or_none(getattr(version, "code", None))
        entrypoints = _entrypoints(getattr(version, "code_entrypoints", None))
        expected_code_hash = _text_or_none(getattr(version, "code_hash", None))
    capital = getattr(instance, "capital_slice", None)
    instance_id = str(getattr(instance, "instance_id", "") or "dry-run")
    return DryRunInput(
        kind=kind,
        instance_id=instance_id or "dry-run",
        plan=plan if isinstance(plan, dict) else None,
        ir=_dict_or_none(ir),
        source_code=source_code,
        code_entrypoints=entrypoints,
        params_schema=_dict_or_none(getattr(version, "params_schema", None)),
        params=_dict_or_none(getattr(version, "params", None)),
        runtime_config=_dict_or_none(getattr(instance, "runtime_config", None)),
        expected_plan_hash=_text_or_none(plan_hash),
        expected_compiled_hash=expected_compiled,
        expected_code_hash=expected_code_hash,
        account_id=account_id,
        initial_capital=Decimal(capital) if capital is not None else settings.initial_capital,
        risk_per_trade_pct=Decimal("0.01"),
        sample_profile="default",
    )


def input_from_version_snapshot(
    snapshot: Mapping[str, Any],
    *,
    runtime_config: Mapping[str, Any] | None = None,
    initial_capital: Decimal | None = None,
    sample_profile: str = "default",
) -> DryRunInput:
    """显式 ``/dry-run`` 的已保存版本快照（DB 读取/鉴权在 API 侧完成）。"""
    return DryRunInput(
        kind=str(snapshot.get("kind") or "").upper(),
        instance_id="dry-run",
        plan=_dict_or_none(snapshot.get("plan")),
        ir=_dict_or_none(snapshot.get("ir")),
        source_code=_text_or_none(snapshot.get("source_code")),
        code_entrypoints=_entrypoints(snapshot.get("code_entrypoints")),
        params_schema=_dict_or_none(snapshot.get("params_schema")),
        params=_dict_or_none(snapshot.get("params")),
        runtime_config=_dict_or_none(runtime_config),
        expected_plan_hash=_text_or_none(snapshot.get("plan_hash")),
        expected_compiled_hash=_text_or_none(snapshot.get("compiled_hash")),
        expected_code_hash=_text_or_none(snapshot.get("code_hash")),
        account_id=None,
        initial_capital=Decimal(initial_capital or settings.initial_capital),
        sample_profile=sample_profile,
    )


def input_from_draft(
    *,
    mode: object,
    plan: object = None,
    ir: object = None,
    source_code: object = None,
    code: object = None,
    params_schema: object = None,
    params: object = None,
    runtime_config: object = None,
    sample_profile: str = "default",
) -> DryRunInput:
    """显式 ``/dry-run`` 草稿输入；不做契约校验（由 worker 静态层统一判定）。"""
    entrypoints = None
    if isinstance(code, dict):
        entrypoints = _entrypoints(code.get("entrypoints"))
    if source_code is None and isinstance(code, str):
        source_code = code
    return DryRunInput(
        kind=str(mode or "").upper(),
        instance_id="dry-run",
        plan=_dict_or_none(plan),
        ir=_dict_or_none(ir),
        source_code=_text_or_none(source_code),
        code_entrypoints=entrypoints,
        params_schema=_dict_or_none(params_schema),
        params=_dict_or_none(params),
        runtime_config=_dict_or_none(runtime_config),
        expected_plan_hash=None,
        expected_compiled_hash=None,
        expected_code_hash=None,
        account_id=None,
        initial_capital=settings.initial_capital,
        sample_profile=sample_profile,
    )


async def execute_dry_run(
    input: DryRunInput,
    *,
    client: ValidationClient | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    """执行一次 dry-run；失败一律抛 ``StrategyDryRunError``（不返回半成品）。"""
    _precheck_size(input)
    request = input.to_request(request_id=request_id or _new_request_id())
    resolved = client if client is not None else default_validation_client()
    try:
        result = await resolved.submit(request)
    except ValidationTooLarge as exc:
        raise _error(413, STRATEGY_DRY_RUN_TOO_LARGE, str(exc)) from exc
    except ValidationBusy as exc:
        raise _error(429, DRY_RUN_BUSY, str(exc)) from exc
    except ValidationTimeout as exc:
        raise _error(504, STRATEGY_DRY_RUN_TIMEOUT, str(exc)) from exc
    except ValidationProtocol as exc:
        raise _error(
            503, STRATEGY_DRY_RUN_UNAVAILABLE, f"dry-run 响应协议不合法：{exc}"
        ) from exc
    except ValidationUnavailable as exc:
        raise _error(503, STRATEGY_DRY_RUN_UNAVAILABLE, str(exc)) from exc
    except Exception as exc:  # noqa: BLE001 - 任何传输异常都 fail-closed
        logger.exception("dry-run 传输异常")
        raise _error(
            503, STRATEGY_DRY_RUN_UNAVAILABLE, f"dry-run 传输异常：{type(exc).__name__}"
        ) from exc
    if not isinstance(result, dict):
        raise _error(
            503, STRATEGY_DRY_RUN_UNAVAILABLE, "dry-run 结果不是对象，拒绝按 PASS 处理"
        )
    if result.get("ok") is True and result.get("verdict") == "PASS":
        return result
    # fail-closed：ok 必须是布尔 True 且 verdict 精确为 PASS；字符串 "true"/
    # 非布尔值/verdict 不一致（含缺失）一律按失败处理，不信任宽松真值。
    raise _result_error(result)


async def ensure_prepared_dry_run(
    prepared: object,
    *,
    initial_capital: Decimal | None = None,
    client: ValidationClient | None = None,
) -> None:
    """保存/加版本写库前调用；失败抛 ``StrategyDryRunError``（不落库）。"""
    await execute_dry_run(
        input_from_prepared(prepared, initial_capital=initial_capital), client=client
    )


async def ensure_instance_dry_run(
    instance: object,
    version: object,
    *,
    account_id: int | None = None,
    client: ValidationClient | None = None,
) -> None:
    """启动写 STARTING 前调用；失败抛 ``StrategyDryRunError``（不进 STARTING）。"""
    await execute_dry_run(
        input_from_instance(instance, version, account_id=account_id), client=client
    )


def _precheck_size(input: DryRunInput) -> None:
    """API 侧预检上限（worker 仍二次校验，禁止截断后执行）。"""
    source = input.source_code
    if isinstance(source, str) and len(source.encode("utf-8")) > MAX_SOURCE_BYTES:
        raise _error(
            413,
            STRATEGY_DRY_RUN_TOO_LARGE,
            f"策略源码超过 {MAX_SOURCE_BYTES} 字节上限",
        )
    for name, value in (
        ("plan", input.plan),
        ("ir", input.ir),
        ("params_schema", input.params_schema),
        ("params", input.params),
        ("runtime_config", input.runtime_config),
    ):
        if value is None:
            continue
        try:
            size = len(
                json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode(
                    "utf-8"
                )
            )
        except (TypeError, ValueError) as exc:
            raise _error(
                422, DRY_RUN_INPUT_INVALID, f"{name} 不是合法 JSON 对象"
            ) from exc
        if size > MAX_JSON_BYTES:
            raise _error(
                413,
                STRATEGY_DRY_RUN_TOO_LARGE,
                f"{name} 超过 {MAX_JSON_BYTES} 字节上限",
            )
    try:
        encode_request(
            input.to_request(request_id="size-check"),
            max_bytes=int(settings.validation_max_request_bytes),
        )
    except Exception as exc:  # noqa: BLE001 - 协议大小/结构错误都按请求过大处理
        raise _error(413, STRATEGY_DRY_RUN_TOO_LARGE, str(exc)) from exc


def _result_error(result: Mapping[str, Any]) -> StrategyDryRunError:
    code = str(result.get("code") or STRATEGY_DRY_RUN_FAILED)
    status = _STATUS_BY_CODE.get(code, 422)
    message = str(result.get("message") or "策略运行检查未通过")
    layers = result.get("layers")
    failed_layer = None
    if isinstance(layers, Mapping):
        for name, layer in layers.items():
            if isinstance(layer, Mapping) and not bool(layer.get("ok")):
                failed_layer = str(name)
                break
    if failed_layer is None:
        errors = result.get("errors")
        if isinstance(errors, list) and errors and isinstance(errors[0], Mapping):
            failed_layer = errors[0].get("layer")
    context: dict[str, Any] = {
        "verdict": result.get("verdict") or "FAIL",
        "layers": layers,
        "actions": result.get("actions"),
        "logs": result.get("logs"),
        "errors": result.get("errors"),
        "duration_ms": result.get("duration_ms"),
        "sample": result.get("sample"),
    }
    if failed_layer is not None:
        context["layer"] = str(failed_layer)
    return StrategyDryRunError(status, code, message, context=context)


def _error(status: int, code: str, message: str) -> StrategyDryRunError:
    return StrategyDryRunError(status, code, message)


def _new_request_id() -> str:
    import uuid

    return uuid.uuid4().hex


def _dict_or_none(value: object) -> dict[str, Any] | None:
    return value if isinstance(value, dict) else None


def _text_or_none(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _entrypoints(value: object) -> dict[str, str] | None:
    if not isinstance(value, dict) or not value:
        return None
    if not all(isinstance(key, str) and isinstance(item, str) for key, item in value.items()):
        return None
    return {str(key): str(item) for key, item in value.items()}


__all__ = [
    "DRY_RUN_BUSY",
    "DryRunInput",
    "StrategyDryRunError",
    "ValidationClient",
    "default_validation_client",
    "ensure_instance_dry_run",
    "ensure_prepared_dry_run",
    "execute_dry_run",
    "input_from_draft",
    "input_from_instance",
    "input_from_prepared",
    "input_from_version_snapshot",
]
