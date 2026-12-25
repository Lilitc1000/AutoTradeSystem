"""PLAN/IR validate/expand 用例与数据覆盖纯函数。

路由只做鉴权/错误映射；校验语义全部在 domain（``strategy_plan`` /
``strategy_ir``）。本模块负责：

- 组织 ``plan/validate``、``ir/validate`` 的返回结构；
- PLAN 与 IR 的一致性（rule id/universe/timeframes/execution）；
- ``required_data`` 与数据覆盖检查纯函数（启动/回测门禁复用）。

**不写库、不启动运行时**：validate 成功不代表已保存策略版本。
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from typing import Any

from .....common.instrument_registry import known_symbols
from ....domain.strategy_contract import SUPPORTED_TIMEFRAMES
from ....domain.strategy_ir.validator import validate_ir
from ....domain.strategy_plan.validator import dynamic_required_data, required_data, validate_plan

DEFAULT_POSITION_POLICY: dict[str, Any] = {
    "ownership": "open_rule",
    "reverse": False,
    "stack": False,
    "adopt_external": False,
    "max_open_per_symbol": 1,
}


def validate_plan_payload(
    plan: object,
    *,
    mode: str,
    entrypoints: list[str] | dict[str, Any] | None = None,
) -> dict[str, Any]:
    """``POST /api/strategies/plan/validate`` 的用例实现。"""
    result = validate_plan(plan, mode=mode, entrypoints=entrypoints)
    return {
        "valid": True,
        "normalized_plan": result.normalized_plan,
        "plan_hash": result.plan_hash,
        "warnings": result.warnings,
        "required_data": result.required_data,
        "universe_policy": result.universe_policy,
        "policy_hash": result.policy_hash,
        "dynamic_required_data": result.dynamic_required_data,
    }


def validate_ir_payload(
    plan: object,
    ir: object,
    *,
    params_schema: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """``POST /api/strategies/ir/validate``：先校验 PLAN，再校验 IR 一致性。"""
    plan_result = validate_plan(plan, mode="ir")
    ir_result = validate_ir(ir, plan=plan_result.normalized_plan, params_schema=params_schema)
    return {
        "valid": True,
        "normalized_plan": plan_result.normalized_plan,
        "plan_hash": plan_result.plan_hash,
        "normalized_ir": ir_result.normalized_ir,
        "ir_schema_version": ir_result.normalized_ir["schema_version"],
        "compiled_hash": ir_result.compiled_hash,
        "preset_ref": ir_result.preset_ref,
        "warnings": [*plan_result.warnings, *ir_result.warnings],
        "required_data": ir_result.required_data,
        "universe_policy": plan_result.universe_policy,
        "policy_hash": plan_result.policy_hash,
        "dynamic_required_data": plan_result.dynamic_required_data,
    }


def expand_ir_payload(
    *,
    stage: object,
    universe: object,
    timeframes: object,
    params_schema: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """``POST /api/strategies/ir/expand``：只读预览预设展开结果，不写库。"""
    ir: dict[str, Any] = {
        "schema_version": 1,
        "universe": universe,
        "timeframes": timeframes,
        "stage": stage,
        "position_policy": dict(DEFAULT_POSITION_POLICY),
    }
    if params_schema:
        ir["params_schema"] = params_schema
    result = validate_ir(ir)
    return {
        "normalized_ir": result.normalized_ir,
        "preset_ref": result.preset_ref,
        "compiled_hash": result.compiled_hash,
        "warnings": result.warnings,
        "required_data": result.required_data,
        "universe_policy": result.universe_policy,
        "policy_hash": result.policy_hash,
        "dynamic_required_data": result.dynamic_required_data,
    }


def required_strategy_data(plan: dict[str, Any]) -> list[dict[str, str]]:
    """从规范化 PLAN 推导所需 ``(symbol,timeframe)`` 清单。

    auto_turnover 返回空列表；调用方必须同时检查 ``plan_requires_dynamic_data``，
    不得把空列表当“无需数据”。
    """
    return required_data(plan)


def plan_requires_dynamic_data(plan: dict[str, Any]) -> bool:
    """auto PLAN 所需数据为动态全量（required_data 为空不代表无需数据）。"""
    return dynamic_required_data(plan)


def missing_data_coverage(
    required: Collection[Mapping[str, str]],
    available: Mapping[str, Collection[str]],
) -> list[dict[str, str]]:
    """纯函数：返回缺失数据项；``available`` 为 ``{timeframe: symbols}``。

    只做集合比较，不读取文件系统——调用方负责提供真实可用数据（或测试夹具）。
    品种比较大小写不敏感（注册表大小写混排）。
    """
    missing: list[dict[str, str]] = []
    for item in required:
        symbol = str(item.get("symbol", ""))
        timeframe = str(item.get("timeframe", ""))
        pool = {str(value).lower() for value in available.get(timeframe, ())}
        if symbol.lower() not in pool:
            missing.append({"symbol": symbol, "timeframe": timeframe})
    return missing


def available_data_symbols(
    timeframes: Collection[str] | None = None,
) -> dict[str, set[str]]:
    """读取 ``data/bars`` 的可用品种（只列文件名，不加载 parquet 内容）。"""
    from ....infrastructure.market_data.parquet_store import list_symbols

    selected = list(timeframes) if timeframes is not None else list(SUPPORTED_TIMEFRAMES)
    return {timeframe: set(list_symbols(timeframe)) for timeframe in selected}


def check_data_coverage(plan: dict[str, Any]) -> list[dict[str, str]]:
    """按当前磁盘数据计算缺失项（只供调用方观测，不自动降级周期）。"""
    return missing_data_coverage(required_data(plan), available_data_symbols())


def known_universe_symbols() -> list[str]:
    """可被 PLAN 引用的已注册品种（排序稳定；用于错误提示/文档）。"""
    return sorted(known_symbols())


__all__ = [
    "DEFAULT_POSITION_POLICY",
    "available_data_symbols",
    "check_data_coverage",
    "expand_ir_payload",
    "known_universe_symbols",
    "missing_data_coverage",
    "plan_requires_dynamic_data",
    "required_strategy_data",
    "validate_ir_payload",
    "validate_plan_payload",
]
