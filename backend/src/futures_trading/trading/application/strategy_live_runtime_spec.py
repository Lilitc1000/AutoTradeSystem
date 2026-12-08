"""strategy_live_runtime 的版本快照加载与校验（G-01-E3-A1）。"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

from ...common.errors import ValidationError
from ...common.market_data_dto import Bar
from ...strategy_sdk import (
    SdkPrivateAccessError,
    strategy_class_names,
    validate_strategy_code,
)
from ..domain.model.instrument import Instrument
from ..domain.strategy_contract import StrategyContractViolation
from ..domain.strategy_ir.validator import validate_ir
from ..domain.strategy_plan.validator import validate_plan
from .strategy_live_code_core import CodeLiveRuntime
from .strategy_live_ir_core import IrLiveRuntime
from .strategy_live_runtime_helpers import (
    _entrypoint_map,
    _runtime_config_from_plan,
    _string_dict,
)
from .strategy_live_runtime_types import (
    LIVE_IR_RESERVED_PARAM_SCHEMA_KEYS,
    LIVE_KIND_CODE,
    LIVE_KIND_IR,
    LIVE_KIND_LEGACY,
    LIVE_RUNTIME_KINDS,
    LiveRuntimeSpec,
)


def _ir_accepted_params_schema(schema: Mapping[str, Any]) -> dict[str, Any]:
    """提取可交给 IR validator 的参数定义（剔除系统保留命名空间 ``risk``）。"""
    return {
        name: field
        for name, field in schema.items()
        if name not in LIVE_IR_RESERVED_PARAM_SCHEMA_KEYS
    }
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
