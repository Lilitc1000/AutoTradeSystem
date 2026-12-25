"""策略/版本/实例响应 DTO 纯函数。

从 ``strategy_service`` 下沉的只读展示映射：策略、版本、实例 brief/dict、
规则摘要与运行配置快照；只读取 ORM 属性，不写库、不产生 side effect。
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from ....domain.universe import (
    auto_universe_policy,
    dynamic_required_data_for_plan,
    instance_universe_mode,
    is_auto_universe,
    plan_universe_mode,
    universe_policy_hash,
)
from ....infrastructure.persistence.models import Strategy, StrategyInstance, StrategyVersion
from ...risk_protection import describe_risk
from ..state.dto import instance_universe, rule_action_types


def fmt_decimal(value: Decimal) -> str:
    return format(Decimal(value).normalize(), "f")


def strategy_brief(row: Strategy) -> dict[str, Any]:
    return {
        "id": row.id,
        "strategy_id": row.strategy_id,
        # C10/C11：admin 需要确认策略归属；username 由调用方批量/单条查询补充。
        "owner_id": row.owner_id,
        "name": row.name,
        "type": row.type,
        "universe": row.universe,
        "status": row.status,
        "source_template_key": row.source_template_key,
        "created_at": row.created_at.isoformat(),
    }


def strategy_version_run_mode(version: StrategyVersion | None) -> str | None:
    """版本可加载的运行时 kind；不可运行返回 ``None``。

    规则（设计 §11）：``IR`` 必须有 PLAN + IR 快照；``CODE`` 必须有 PLAN + code；
    ``LEGACY``/NULL 或快照缺失一律不可运行。调用方据此 fail-closed（禁止静默
    回退旧 live 运行时，也不让旧 worker 写已归档的 pending 表）。
    """
    if version is None or version.plan is None:
        return None
    kind = str(version.kind or "LEGACY").upper()
    if kind == "IR" and version.ir is not None:
        return "IR"
    if kind == "CODE" and bool(version.code):
        return "CODE"
    return None


def runtime_config_from_version(
    version: StrategyVersion | None,
    subscriptions: list[dict[str, str]],
) -> dict[str, Any]:
    """从 PLAN 复制执行调度快照（``runtime_config``）。

    运行时只读此列，不再解析 PLAN（INV-PLAN-03）。static 的
    ``universe/timeframes/mode`` 字节级保持原状；auto_turnover 写
    ``universe={"mode":"auto_turnover","policy":{...}}``，不写 symbols，
    成员只来自实例 universe membership state/UniverseGate（B/C 批接线）。
    """
    plan = version.plan if version is not None and isinstance(version.plan, dict) else {}
    universe = plan.get("universe")
    raw_timeframes = plan.get("timeframes")
    timeframes: dict[str, Any] = raw_timeframes if isinstance(raw_timeframes, dict) else {}
    evaluation = [str(tf) for tf in (timeframes.get("evaluation") or []) if isinstance(tf, str)]
    raw_rules = plan.get("rules")
    plan_rules: list[Any] = raw_rules if isinstance(raw_rules, list) else []
    execution = timeframes.get("execution")
    if not evaluation and not is_auto_universe(universe):
        evaluation = list(dict.fromkeys(item["interval"] for item in subscriptions))
    if not isinstance(execution, str) or not execution:
        first_rule = plan_rules[0] if plan_rules and isinstance(plan_rules[0], dict) else {}
        execution_obj = first_rule.get("execution")
        execution = (
            execution_obj.get("timeframe")
            if isinstance(execution_obj, dict) and isinstance(execution_obj.get("timeframe"), str)
            else None
        )
    mode = "next_open"
    if plan_rules and isinstance(plan_rules[0], dict):
        execution_obj = plan_rules[0].get("execution")
        if isinstance(execution_obj, dict) and isinstance(execution_obj.get("mode"), str):
            mode = str(execution_obj["mode"])
    if is_auto_universe(universe):
        policy = dict(universe) if isinstance(universe, dict) else {}
        return {
            "universe": {"mode": "auto_turnover", "policy": policy},
            "evaluation_timeframes": evaluation,
            "execution_timeframe": execution,
            "mode": mode,
        }
    symbols: list[str] = []
    if isinstance(universe, dict):
        raw_symbols = universe.get("symbols")
        if isinstance(raw_symbols, list):
            symbols = [str(symbol) for symbol in raw_symbols]
    if not symbols:
        symbols = list(dict.fromkeys(item["symbol"] for item in subscriptions))
    return {
        "universe": {"mode": "symbols", "symbols": symbols},
        "evaluation_timeframes": evaluation,
        "execution_timeframe": execution,
        "mode": mode,
    }


def rule_summaries(
    plan: dict[str, Any] | None,
    ir: dict[str, Any] | None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """PLAN 规则摘要 + 可读链路（前端只展示，不解析 PLAN/IR）。

    PLAN 是展示骨架（INV-OBS-08），IR 只补 ``evaluate_on/timeframes/动作`` 等
    结构化提示；不在此推断交易语义，也不把摘要反向写入 PLAN。LEGACY 返回空。
    """
    if not isinstance(plan, dict):
        return [], []
    raw_plan_rules = plan.get("rules")
    plan_rules = [rule for rule in raw_plan_rules if isinstance(rule, dict)] if isinstance(raw_plan_rules, list) else []
    ir_rules: dict[str, dict[str, Any]] = {}
    if isinstance(ir, dict):
        raw_ir_rules = ir.get("rules")
        if isinstance(raw_ir_rules, list):
            for rule in raw_ir_rules:
                if isinstance(rule, dict) and rule.get("id") is not None:
                    ir_rules[str(rule["id"])] = rule
    raw_timeframes = plan.get("timeframes")
    timeframes: dict[str, Any] = raw_timeframes if isinstance(raw_timeframes, dict) else {}
    default_evaluation = [str(tf) for tf in (timeframes.get("evaluation") or []) if isinstance(tf, str)]
    default_execution = timeframes.get("execution")
    summaries: list[dict[str, Any]] = []
    chains: list[str] = []
    for rule in plan_rules:
        rule_id = str(rule.get("id") or "").strip()
        if not rule_id:
            continue
        ir_rule: dict[str, Any] = ir_rules.get(rule_id) or {}
        raw_execution = rule.get("execution")
        execution: dict[str, Any] = raw_execution if isinstance(raw_execution, dict) else {}
        execution_timeframe = execution.get("timeframe") or default_execution
        mode = execution.get("mode") or "next_open"
        evaluate_on = [
            str(tf) for tf in (ir_rule.get("evaluate_on") or []) if isinstance(tf, str)
        ] or default_evaluation
        rule_timeframes = [str(tf) for tf in (ir_rule.get("timeframes") or []) if isinstance(tf, str)]
        state_machine = ir_rule.get("state_machine")
        states: dict[str, Any] | None = None
        if isinstance(state_machine, dict):
            raw_states = state_machine.get("states")
            if isinstance(raw_states, dict):
                states = raw_states
        state_count = len(states) if states is not None else None
        summary_text = str(rule.get("summary") or "").strip()
        chain_parts: list[str] = []
        if evaluate_on:
            chain_parts.append(f"{'/'.join(evaluate_on)} 评估")
        if isinstance(execution_timeframe, str) and execution_timeframe:
            chain_parts.append(f"{execution_timeframe} 下一根开盘执行")
        chain = " → ".join(chain_parts)
        if summary_text:
            chain = f"{chain} · {summary_text}" if chain else summary_text
        summaries.append(
            {
                "id": rule_id,
                "name": str(rule.get("name") or rule_id),
                "summary": summary_text,
                "enabled": bool(ir_rule.get("enabled", True)),
                "execution": {
                    "timeframe": execution_timeframe,
                    "mode": mode,
                },
                "evaluate_on": evaluate_on or None,
                "timeframes": rule_timeframes or None,
                "symbols": ir_rule.get("symbols"),
                "actions": rule_action_types(ir_rule),
                "state_count": state_count,
                "chain": chain or None,
            }
        )
        if chain:
            chains.append(chain)
    return summaries, chains


def _plan_universe_fields(plan: dict[str, Any] | None) -> dict[str, Any]:
    """策略/版本响应中带出的 auto policy 派生字段；static 旧字段不变。"""
    if not isinstance(plan, dict) or not isinstance(plan.get("universe"), dict):
        return {
            "universe_mode": None,
            "universe_policy": None,
            "policy_hash": None,
            "dynamic_required_data": False,
        }
    universe = plan["universe"]
    auto = auto_universe_policy(plan)
    return {
        "universe_mode": plan_universe_mode(plan),
        "universe_policy": auto,
        "policy_hash": universe_policy_hash(universe),
        "dynamic_required_data": dynamic_required_data_for_plan(plan),
    }


def strategy_dict(
    row: Strategy,
    versions: list[StrategyVersion],
    *,
    risk_editable: bool = True,
    owner_username: str | None = None,
) -> dict[str, Any]:
    data = strategy_brief(row)
    data["owner_username"] = owner_username
    # C1-0 的默认版本指针；C19 未显式指定版本时据此回测。
    data["current_version"] = row.current_version
    # C11：顶层 code/params_schema 必须与 current_version 对应（切换/删除/新增后同步）。
    current = next(
        (version for version in versions if version.version == row.current_version),
        None,
    )
    data["code"] = (current.code if current else row.code) or ""
    data["params_schema"] = (current.params_schema if current else row.params_schema) or {}
    # §8.2：生效值 = 当前版本 params.risk 合并默认；running 实例存在时只读。
    risk_limits, risk_source = describe_risk(current.params if current else None)
    data["risk_limits"] = risk_limits
    data["risk_source"] = risk_source
    data["risk_editable"] = risk_editable
    # 详情暴露 PLAN/IR 契约快照。LEGACY 一律只读：plan/ir 为 null、
    # runnable=false（拒绝启动/重跑由运行时门禁执行）。
    current_kind = str((current.kind if current else None) or "LEGACY").upper()
    current_run_mode = strategy_version_run_mode(current)
    data["kind"] = current_kind
    data["plan"] = current.plan if current else None
    data["plan_schema_version"] = current.plan_schema_version if current else None
    data["plan_hash"] = current.plan_hash if current else None
    data.update(_plan_universe_fields(current.plan if current else None))
    data["ir"] = current.ir if current else None
    data["ir_schema_version"] = current.ir_schema_version if current else None
    data["compiled_hash"] = current.compiled_hash if current else None
    data["preset_ref"] = current.preset_ref if current else None
    data["code_entrypoints"] = current.code_entrypoints if current else None
    data["runnable"] = current_run_mode is not None
    data["plan_source"] = plan_source(current)
    rules, rule_chain = rule_summaries(
        current.plan if current else None,
        current.ir if current else None,
    )
    data["rules"] = rules
    data["rule_chain"] = rule_chain
    version_rows: list[dict[str, Any]] = []
    for version in versions:
        version_rules, version_chain = rule_summaries(version.plan, version.ir)
        version_rows.append(
            {
                "version": version.version,
                "kind": str(version.kind or "LEGACY").upper(),
                "params": version.params,
                "code": version.code or "",
                "code_hash": version.code_hash,
                "params_schema": version.params_schema or {},
                "changelog": version.changelog or "",
                "plan": version.plan,
                "plan_schema_version": version.plan_schema_version,
                "plan_hash": version.plan_hash,
                **_plan_universe_fields(version.plan),
                "plan_source": plan_source(version),
                "ir": version.ir,
                "ir_schema_version": version.ir_schema_version,
                "compiled_hash": version.compiled_hash,
                "preset_ref": version.preset_ref,
                "code_entrypoints": version.code_entrypoints,
                "runnable": strategy_version_run_mode(version) is not None,
                "rules": version_rules,
                "rule_chain": version_chain,
                "created_at": version.created_at.isoformat(),
            }
        )
    data["versions"] = version_rows
    return data


def plan_source(version: StrategyVersion | None) -> str | None:
    """PLAN 来源（form_generated / custom_code）；LEGACY 为 None。"""
    if version is None or not isinstance(version.plan, dict):
        return None
    source = version.plan.get("source")
    return str(source) if isinstance(source, str) else None


def instance_brief(row: StrategyInstance) -> dict[str, Any]:
    plan_snapshot = row.plan_snapshot if isinstance(row.plan_snapshot, dict) else {}
    return {
        "instance_id": row.instance_id,
        "owner_id": row.owner_id,
        "strategy_pk": row.strategy_pk,
        "strategy_version_pk": row.strategy_version_pk,
        "param_version": row.param_version,
        "mode": row.mode,  # legacy：仅展示，不参与执行/权限判定。
        "account_id": row.account_id,
        "execution_environment": row.execution_environment,
        "bound_at": row.bound_at.isoformat() if row.bound_at else None,
        "status": row.status,
        "subscriptions": row.subscriptions,
        # 实例监控以 runtime_config 为准（创建时从 PLAN 复制，不解析 PLAN）。
        "runtime_kind": row.runtime_kind,
        "runtime_config": row.runtime_config,
        "universe": instance_universe(row),
        "universe_mode": instance_universe_mode(plan_snapshot, row.runtime_config),
        # 列表/创建入口按 DB 实际 universe state 填充摘要；基础 brief 默认 None。
        "universe_status": None,
        "plan_source": plan_snapshot.get("source"),
        "last_event_seq": int(row.last_event_seq or 0),
        "capital_slice": fmt_decimal(row.capital_slice),
        "slice_peak": fmt_decimal(row.slice_peak),
        "daily_pnl": fmt_decimal(row.daily_pnl),
        "state": row.state,
        # §8.2.7：实例冻结的 R-10 配置（只读；NULL = 从未启动）。
        "risk_limits": row.risk_limits,
        "last_bar_ts": row.last_bar_ts.isoformat() if row.last_bar_ts else None,
        "last_heartbeat_at": row.last_heartbeat_at.isoformat() if row.last_heartbeat_at else None,
        "last_error": row.last_error,
        "created_at": row.created_at.isoformat(),
        "updated_at": row.updated_at.isoformat(),
    }


def instance_dict(
    row: StrategyInstance,
    strategy: Strategy,
    version: StrategyVersion | None,
    params: dict[str, Any] | None,
) -> dict[str, Any]:
    data = instance_brief(row)
    data["strategy_id"] = strategy.strategy_id
    data["strategy_name"] = strategy.name or strategy.strategy_id
    data["code"] = (version.code if version else strategy.code) or ""
    data["params"] = dict(params or (version.params if version else {}))
    data["params_schema"] = (version.params_schema if version else strategy.params_schema) or {}
    return data


__all__ = [
    "fmt_decimal",
    "instance_brief",
    "instance_dict",
    "plan_source",
    "rule_summaries",
    "runtime_config_from_version",
    "strategy_brief",
    "strategy_dict",
    "strategy_version_run_mode",
]
