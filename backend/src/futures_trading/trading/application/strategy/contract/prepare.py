"""策略契约准备纯函数。

从 ``strategy_service`` 下沉 PLAN/IR/CODE 契约校验与新用户默认种子契约构造；
只做纯计算与校验，不写库、不生成 id，失败统一抛 ``StrategyContractError``。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .....common.errors import ValidationError
from .....strategy_sdk import SdkPrivateAccessError, code_hash, strategy_class_names, validate_strategy_code
from ....domain.universe import is_auto_universe
from .. import default_strategies as default_strategies
from ..live.strategy_ir_validate import validate_ir_payload, validate_plan_payload
from .schema import StrategyContractError, validate_schema_labels

CONTRACT_MODES = ("IR", "CODE", "LEGACY")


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


def prepare_default_strategy_contract() -> PreparedContract:
    """构造新用户默认 seed 的普通 CODE 策略契约（内部常量，不经公开 API 暴露）。

    与自定义 CODE 策略同形：``source=custom_code``、单条规则与对应 entrypoint，
    code / 参数 schema / 默认参数 / 默认品种与周期来自 ``default_strategies``；
    仅由 ``seed_default_strategy`` 在用户创建事务内调用。
    """
    execution = default_strategies.DEFAULT_STRATEGY_EXECUTION_INTERVAL
    plan = {
        "schema_version": 1,
        "source": "custom_code",
        "universe": {
            "mode": "symbols",
            "symbols": list(default_strategies.DEFAULT_STRATEGY_UNIVERSE),
        },
        "timeframes": {
            "execution": execution,
            "evaluation": list(default_strategies.DEFAULT_STRATEGY_INTERVALS),
        },
        "rules": [
            {
                "id": default_strategies.DEFAULT_STRATEGY_RULE_ID,
                "name": default_strategies.DEFAULT_STRATEGY_NAME,
                "summary": default_strategies.DEFAULT_STRATEGY_SUMMARY,
                "execution": {"timeframe": execution, "mode": "next_open"},
            }
        ],
    }
    return prepare_contract(
        kind="CODE",
        plan=plan,
        source_code=default_strategies.TREND_ATR_CODE,
        entrypoints={
            default_strategies.DEFAULT_STRATEGY_RULE_ID: default_strategies.DEFAULT_STRATEGY_ENTRYPOINT,
        },
        params_schema=default_strategies.TREND_ATR_PARAMS_SCHEMA,
        params=default_strategies.TREND_ATR_DEFAULT_PARAMS,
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
    "parse_subscriptions",
    "plan_static_symbols",
    "plan_subscriptions",
    "prepare_contract",
    "prepare_default_strategy_contract",
    "require_str",
    "subscription_set",
]
