"""策略契约准备纯函数。

从 ``strategy_service`` 下沉 PLAN/IR/CODE 契约校验与模板契约生成；只做
纯计算与校验，不写库、不生成 id，失败统一抛 ``StrategyContractError``。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .....common.errors import ValidationError
from .....strategy_sdk import SdkPrivateAccessError, code_hash, strategy_class_names, validate_strategy_code
from ....domain.strategy_contract import (
    EXECUTION_TIMEFRAMES,
    SUPPORTED_TIMEFRAMES,
    StrategyContractViolation,
    timeframe_minutes,
)
from ....domain.universe import is_auto_universe, normalize_auto_universe
from .. import default_strategies as default_strategies
from ..live.strategy_ir_validate import validate_ir_payload, validate_plan_payload
from .schema import StrategyContractError, merge_template_params, validate_schema_labels

CONTRACT_MODES = ("IR", "CODE", "TEMPLATE", "LEGACY")


@dataclass(frozen=True)
class PreparedContract:
    """已校验、可直接写版本的 PLAN/IR/CODE 契约快照。"""

    kind: str
    plan: dict[str, Any]
    plan_hash: str
    plan_schema_version: int
    ir: dict[str, Any] | None
    ir_schema_version: int | None
    compiled_hash: str | None
    preset_ref: dict[str, Any] | None
    code: str | None
    code_hash: str | None
    code_entrypoints: dict[str, str] | None
    params: dict[str, Any]
    params_schema: dict[str, Any]
    warnings: list[dict[str, Any]]


def normalize_strategy_mode(raw: object) -> str | None:
    """创建/版本 ``mode`` 归一化：``ir``/``IR`` → IR，``custom_code``/``CODE`` → CODE。

    空值返回 ``None``（旧调用方未传 mode）；未知值 422，不做大小写/别名猜测。
    """
    if raw is None:
        return None
    token = str(raw).strip()
    if not token:
        return None
    lowered = token.lower()
    if lowered == "ir":
        return "IR"
    if lowered in ("code", "custom_code", "custom"):
        return "CODE"
    if lowered == "template":
        return "TEMPLATE"
    if lowered == "legacy":
        return "LEGACY"
    raise StrategyContractError(
        422,
        "INVALID_STRATEGY_MODE",
        "mode 只能是 IR 或 CODE",
        mode=token,
    )


def normalize_code_entrypoints(
    value: object,
    *,
    source_code: str,
) -> dict[str, str]:
    """CODE 入口映射：``{rule_id: 类名}``，必须显式且类名存在于源码。

    不接受 ``list``（只有 rule key，类名只能靠源码声明顺序猜）——契约要求
    入口与 PLAN rule id 一一对应，详情/版本/新版复用都依赖持久化映射。
    """
    if not isinstance(value, dict) or not value:
        raise StrategyContractError(
            422,
            "CODE_INVALID",
            "code.entrypoints 必须是 {rule_id: 类名} 映射",
            path="/code/entrypoints",
        )
    mapped: dict[str, str] = {}
    classes = strategy_class_names(source_code)
    for key, raw_name in value.items():
        rule_id = str(key).strip()
        class_name = str(raw_name or "").strip()
        if not rule_id or not class_name:
            raise StrategyContractError(
                422,
                "CODE_INVALID",
                "code.entrypoints 的 rule_id 与类名都不能为空",
                path="/code/entrypoints",
            )
        if class_name not in classes:
            raise StrategyContractError(
                422,
                "CODE_INVALID",
                f"入口类 {class_name!r} 不存在于策略代码",
                path="/code/entrypoints",
                rule_id=rule_id,
                class_name=class_name,
            )
        mapped[rule_id] = class_name
    return mapped


def prepare_contract(
    *,
    kind: str,
    plan: dict[str, Any] | None,
    ir: dict[str, Any] | None = None,
    source_code: str | None = None,
    entrypoints: list[str] | dict[str, Any] | None = None,
    params_schema: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
) -> PreparedContract:
    """校验 PLAN + (IR|CODE) 并生成版本快照；不写库、不生成 id。

    保存契约：IR 必须 ``plan + ir`` 且不得带代码；CODE 必须
    ``plan + source_code + code.entrypoints`` 且不得带 IR。任何失败都在写库前
    抛出统一契约错误，保证“不落无 PLAN 版本”。
    """
    if plan is None:
        raise StrategyContractError(422, "PLAN_MISSING", "缺少 STRATEGY_PLAN", path="/plan")
    if kind == "IR":
        if ir is None:
            raise StrategyContractError(422, "IR_INVALID", "缺少 IR 本体", path="/ir")
        if str(source_code or "").strip():
            raise StrategyContractError(422, "IR_INVALID", "IR 版本不能包含策略代码", path="/source_code")
        request_params = dict(params or {})
        # ``risk`` 是版本级 R-10 风控保留键，不是 IR 策略参数；只留在 version.params，
        # 不写进 ir.params（否则会被 IR 参数白名单误判为未知参数）。
        risk_params = request_params.pop("risk", None)
        raw_ir = dict(ir)
        if request_params:
            # INV-IR-09 唯一参数源：请求参数合并进 IR 顶层 params 后再校验/落库，
            # 回测与运行时只读 ir.params，避免 version.params 与 IR 两套值漂移。
            merged_params = dict(raw_ir.get("params") or {}) if isinstance(raw_ir.get("params"), dict) else {}
            merged_params.update(request_params)
            raw_ir["params"] = merged_params
        result = validate_ir_payload(plan, raw_ir, params_schema=params_schema)
        normalized_ir = result["normalized_ir"]
        ir_schema = dict(normalized_ir.get("params_schema") or {})
        if params_schema and ir_schema and dict(params_schema) != ir_schema:
            # validate_ir_payload 已校验一致；这里仅防御调用方传入不同对象。
            raise StrategyContractError(
                422, "IR_PARAM_INVALID", "IR 与请求中的 params_schema 不一致", path="/params_schema"
            )
        ir_params = dict(normalized_ir.get("params") or {})
        return PreparedContract(
            kind="IR",
            plan=result["normalized_plan"],
            plan_hash=result["plan_hash"],
            plan_schema_version=int(result["normalized_plan"]["schema_version"]),
            ir=normalized_ir,
            ir_schema_version=int(normalized_ir["schema_version"]),
            compiled_hash=result["compiled_hash"],
            preset_ref=result.get("preset_ref"),
            code=None,
            code_hash=None,
            code_entrypoints=None,
            params={**ir_params, **({"risk": risk_params} if risk_params is not None else {})},
            params_schema=ir_schema,
            warnings=list(result.get("warnings") or []),
        )
    if kind == "CODE":
        if ir is not None:
            raise StrategyContractError(422, "CODE_INVALID", "CODE 版本不能包含 IR", path="/ir")
        source = str(source_code or "")
        if not source.strip():
            raise StrategyContractError(422, "CODE_INVALID", "缺少策略源码 source_code", path="/source_code")
        if entrypoints is None:
            raise StrategyContractError(
                422,
                "CODE_INVALID",
                "缺少代码入口 code.entrypoints",
                path="/code/entrypoints",
            )
        try:
            # 新建 CODE 版本必须满足 SDK 安全边界（INV-SDK-05）。
            validate_strategy_code(source)
        except SdkPrivateAccessError as exc:
            raise StrategyContractError(422, "SDK_PRIVATE_ACCESS", str(exc), path="/source_code") from exc
        except ValidationError as exc:
            raise StrategyContractError(422, "CODE_INVALID", str(exc), path="/source_code") from exc
        code_entrypoints = normalize_code_entrypoints(entrypoints, source_code=source)
        result = validate_plan_payload(plan, mode="custom_code", entrypoints=code_entrypoints)
        schema = dict(params_schema or {})
        validate_schema_labels(schema)
        return PreparedContract(
            kind="CODE",
            plan=result["normalized_plan"],
            plan_hash=result["plan_hash"],
            plan_schema_version=int(result["normalized_plan"]["schema_version"]),
            ir=None,
            ir_schema_version=None,
            compiled_hash=None,
            preset_ref=None,
            code=source,
            code_hash=code_hash(source),
            code_entrypoints=code_entrypoints,
            params=dict(params or {}),
            params_schema=schema,
            warnings=list(result.get("warnings") or []),
        )
    raise StrategyContractError(422, "INVALID_STRATEGY_MODE", "只支持 IR 或 CODE 契约", mode=kind)


def strategy_class_name(source_code: str) -> str | None:
    """从源码 AST 找唯一策略入口类名（模板创建自动生成 code.entrypoints）。

    只读 AST、不执行用户/模板代码；找不到或存在多个 ``Strategy`` 子类返回
    ``None``，模板必须显式声明单一入口，禁止按声明顺序猜测。
    """
    names = strategy_class_names(source_code)
    return next(iter(names)) if len(names) == 1 else None


def template_execution_timeframe(evaluation: list[str]) -> str:
    """模板执行周期：不超过最短评估周期的最大合法执行周期。"""
    shortest = min(evaluation, key=timeframe_minutes)
    candidates = [
        timeframe for timeframe in EXECUTION_TIMEFRAMES if timeframe_minutes(timeframe) <= timeframe_minutes(shortest)
    ]
    if not candidates:
        raise StrategyContractError(
            422,
            "PLAN_TIMEFRAME_INVALID",
            "模板支持的评估周期无法匹配执行周期",
            path="/timeframes/execution",
            evaluation=evaluation,
        )
    return candidates[-1]


def normalize_template_universe_policy(value: object) -> dict[str, Any]:
    """模板创建请求里的 auto policy 规范化；错误路径指向 ``/universe_policy``。

    domain 的 ``normalize_auto_universe`` 抛 ``StrategyContractViolation``；
    这里转成应用契约错误，保留原 code / path / context，供路由统一 422。
    """
    try:
        return normalize_auto_universe(value, path="/universe_policy")
    except StrategyContractViolation as exc:
        raise StrategyContractError(
            422,
            exc.code,
            exc.message,
            path=exc.path,
            **exc.context,
        ) from exc


def template_plan(
    template: default_strategies.StrategyTemplate,
    universe: list[str] | None,
    universe_policy: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """常用模板 → STRATEGY_PLAN（source=form_generated，规则与模板一一对应）。

    ``universe_policy`` 提供时生成 auto_turnover PLAN（与手选 ``universe``
    严格互斥）；否则保持原 static symbols 生成逻辑与输出。
    """
    evaluation = [timeframe for timeframe in template.supported_intervals if timeframe in SUPPORTED_TIMEFRAMES]
    if not evaluation:
        raise StrategyContractError(
            422,
            "PLAN_TIMEFRAME_INVALID",
            "模板未声明可用的评估周期",
            path="/timeframes/evaluation",
            template_key=template.key,
        )
    evaluation = list(dict.fromkeys(evaluation))
    execution = template_execution_timeframe(evaluation)
    universe_payload: dict[str, Any]
    if universe_policy is not None:
        if universe:
            raise StrategyContractError(
                422,
                "UNIVERSE_TEMPLATE_CONFLICT",
                "模板自动跟踪不能同时提交手选 universe；请仅提交 universe_policy",
                path="/universe",
                template_key=template.key,
            )
        universe_payload = normalize_template_universe_policy(universe_policy)
    else:
        symbols = list(dict.fromkeys(universe or list(template.default_universe)))
        universe_payload = {"mode": "symbols", "symbols": symbols}
    return {
        "schema_version": 1,
        "source": "form_generated",
        "universe": universe_payload,
        "timeframes": {"execution": execution, "evaluation": evaluation},
        "rules": [
            {
                "id": template.key.strip().lower(),
                "name": template.name,
                "summary": template.description or template.name,
                "execution": {"timeframe": execution, "mode": "next_open"},
            }
        ],
    }


def prepare_template_contract(
    template: default_strategies.StrategyTemplate,
    *,
    universe: list[str] | None,
    params: dict[str, Any] | None,
    universe_policy: dict[str, Any] | None = None,
) -> PreparedContract:
    """模板创建自动生成 PLAN + entrypoints（kind=CODE）。

    ``universe_policy`` 非空时生成 auto_turnover PLAN；为空时 static 模板行为
    与 payload 不变（默认品种仍来自模板）。参数/规则/时间周期始终由模板生成。
    """
    merged = merge_template_params(template, params)
    plan = template_plan(template, universe, universe_policy=universe_policy)
    entrypoint = strategy_class_name(template.code)
    if entrypoint is None:
        raise StrategyContractError(
            422,
            "CODE_INVALID",
            "模板代码缺少 Strategy 入口类",
            path="/source_code",
            template_key=template.key,
        )
    rule_id = str(plan["rules"][0]["id"])
    return prepare_contract(
        kind="CODE",
        plan=plan,
        source_code=template.code,
        entrypoints={rule_id: entrypoint},
        params_schema=template.params_schema,
        params=merged,
    )


def require_str(value: object, name: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise ValidationError(f"{name} 不能为空")
    return text


def plan_subscriptions(plan: dict[str, Any] | None) -> list[dict[str, str]]:
    """从 PLAN 推导实例订阅：universe.symbols × (evaluation ∪ execution)。

    这是 IR/CODE static 实例订阅的唯一来源（设计 §9.1）；前端不得写死
    ``rb@15m``，也不得按自己的周期集合提交不同订阅。auto_turnover 返回空
    （成员/订阅由实例 universe state 维护）；static 仍由 PLAN symbols 推导。
    PLAN 缺失/字段不完整返回空列表，由调用方 fail-closed。
    """
    if not isinstance(plan, dict):
        return []
    universe = plan.get("universe")
    if is_auto_universe(universe):
        return []
    symbols: list[str] = []
    if isinstance(universe, dict):
        raw_symbols = universe.get("symbols")
        if isinstance(raw_symbols, list):
            symbols = [str(symbol) for symbol in raw_symbols if str(symbol).strip()]
    timeframes = plan.get("timeframes")
    intervals: list[str] = []
    if isinstance(timeframes, dict):
        raw_evaluation = timeframes.get("evaluation")
        if isinstance(raw_evaluation, list):
            intervals.extend(str(tf) for tf in raw_evaluation if isinstance(tf, str) and tf)
        execution = timeframes.get("execution")
        if isinstance(execution, str) and execution:
            intervals.append(execution)
    intervals = list(dict.fromkeys(intervals))
    return [{"symbol": symbol, "interval": interval} for symbol in dict.fromkeys(symbols) for interval in intervals]


def plan_static_symbols(plan: dict[str, Any] | None) -> list[str]:
    """从 PLAN 取 static universe.symbols；auto_turnover 返回空（成员在 state）。"""
    if not isinstance(plan, dict):
        return []
    universe = plan.get("universe")
    if is_auto_universe(universe) or not isinstance(universe, dict):
        return []
    raw_symbols = universe.get("symbols")
    if not isinstance(raw_symbols, list):
        return []
    return [str(symbol) for symbol in raw_symbols if str(symbol).strip()]


def subscription_set(items: list[dict[str, str]]) -> set[tuple[str, str]]:
    """订阅比较用集合（品种大小写不敏感、周期原样），顺序不构成差异。"""
    return {(item["symbol"].strip().lower(), item["interval"]) for item in items}


def parse_subscriptions(raw: list[Any]) -> list[dict[str, str]]:
    """支持 [{"symbol":"rb","interval":"15m"}] 或 ["rb@15m"]。"""
    out: list[dict[str, str]] = []
    for item in raw:
        if isinstance(item, str):
            try:
                symbol, interval = item.split("@", 1)
            except ValueError as exc:
                raise ValidationError(f"订阅格式应为 symbol@interval：{item}") from exc
        elif isinstance(item, dict):
            symbol = str(item.get("symbol", ""))
            interval = str(item.get("interval", ""))
        else:
            raise ValidationError(f"非法订阅项：{item!r}")
        symbol = require_str(symbol, "订阅品种")
        interval = require_str(interval, "订阅周期")
        normalized = {"symbol": symbol, "interval": interval}
        if normalized not in out:
            out.append(normalized)
    if not out:
        raise ValidationError("至少需要一个订阅")
    return out


__all__ = [
    "CONTRACT_MODES",
    "PreparedContract",
    "normalize_code_entrypoints",
    "normalize_strategy_mode",
    "normalize_template_universe_policy",
    "parse_subscriptions",
    "plan_static_symbols",
    "plan_subscriptions",
    "prepare_contract",
    "prepare_template_contract",
    "require_str",
    "strategy_class_name",
    "subscription_set",
    "template_execution_timeframe",
    "template_plan",
]
