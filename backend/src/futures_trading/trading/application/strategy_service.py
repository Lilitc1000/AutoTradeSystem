"""策略库/版本/实例服务 + 运行日志。

M4-B 范围：策略代码托管、不可变版本、参数 schema、单实例启停状态。
运行由 strategy_supervisor/runner 消费 active instance；API 不执行用户代码。
"""

from __future__ import annotations

import copy
import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, cast
from zoneinfo import ZoneInfo

from sqlalchemy import and_, delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ...common.errors import ValidationError
from ...common.settings import settings
from ...strategy_sdk import (
    SdkPrivateAccessError,
    code_hash,
    strategy_class_names,
    validate_strategy_code,
)
from ..domain.strategy_contract import (
    EXECUTION_TIMEFRAMES,
    SUPPORTED_TIMEFRAMES,
    timeframe_minutes,
)
from ..infrastructure.persistence.database import database
from ..infrastructure.persistence.models import (
    AuditLog,
    BacktestRun,
    Order,
    RiskEvent,
    Strategy,
    StrategyInstance,
    StrategyLog,
    StrategyPositionOwnership,
    StrategyStateEvent,
    StrategySymbolState,
    StrategyVersion,
    Trade,
    TradeAccount,
    WebUser,
)
from . import default_strategies
from .account_environment import effective_environment, environment_warning
from .margin_risk import (
    RiskConfigError,
    describe_risk,
    freeze_risk_limits,
    parse_risk_config,
)
from .projections import project_trades
from .quota_service import (
    ensure_instance_create,
    ensure_instance_start,
    ensure_strategy_create,
    ensure_version_create,
    lock_user_quota,
)
from .strategy_dry_run_gate import (
    StrategyDryRunError,
    ensure_instance_dry_run,
    ensure_prepared_dry_run,
)
from .strategy_intent_service import (
    CANCEL_INSTANCE_STOPPED,
    cancel_intents_for_instance_in_session,
)
from .strategy_ir_validate import validate_ir_payload, validate_plan_payload
from .strategy_live_gate import (
    CODE_ACCOUNT_ENV_UNKNOWN,
    CODE_CAPABILITY_UNAVAILABLE,
    evaluate_live_account_gate,
)
from .strategy_runtime_state import delete_runtime_state, read_runtime_state

ACTIVE_STATUSES = ("STARTING", "RECOVERING", "RUNNING")
# W-MA-A/B：账号切换后旧实例转 DRAINING（不再产生新 OPEN，但继续消费已落库
# 减仓/保护）。DRAINING 仍属“在线实例”，其减仓 intent 不得被巡检取消；
# 本批不把它并入 ACTIVE_STATUSES（配额口径属 W-MA-D）。
DRAINING_STATUS = "DRAINING"
# W-MA-D：在线实例集合 = 正常活动 + 账号切换后的 DRAINING（仍消费减仓/保护）。
# 配额/“运行中”统计仍只用 ACTIVE_STATUSES（DRAINING 不占新 live 配额，Q3）。
ONLINE_STATUSES = (*ACTIVE_STATUSES, DRAINING_STATUS)
NO_ACTIVE_ACCOUNT_MESSAGE = "请先创建并激活交易账号"
# F-102：双击/网络重试的重复提交窗口。窗口内同内容的创建请求返回已有
# 结果，不产生第二条策略/版本/实例；超过窗口仍允许用户有意创建同配置对象。
DUPLICATE_SUBMIT_WINDOW_SECONDS = 10
# B7 / R-22：seed 副本的版本 changelog 标记；seed 副本不占用 F-102 新建重复窗口
# （否则「常用策略」默认名/默认代码会命中刚刚 seed 的副本并错误返回旧参数）。
SEED_COPY_CHANGELOG = "默认模板副本"
logger = logging.getLogger(__name__)

# B8-D：实例监控可观测契约（设计 §8.1/§8.4）。时间输出统一 +08:00；
# DB 列是 timestamptz，读出的 aware datetime 必须 astimezone 后再 isoformat，
# 不能对 naive 时间“+8 小时”（AGENTS 硬性约定 #1）。
LOCAL_TZ = ZoneInfo("Asia/Shanghai")
STATE_EVENT_SCHEMA_VERSION = 1
STATE_EVENT_SEVERITIES = ("INFO", "WARNING", "ERROR", "P0")
STATE_EVENT_LIMIT_MAX = 1000

# R-10：``params.risk`` 由后端保留（§8.2.2）。策略代码/前端 schema 不得定义该键；
# 保存时覆盖并审计，避免用户 schema 与风控校验口径漂移。
RISK_PARAMS_SCHEMA: dict[str, Any] = {
    "risk": {
        "type": "object",
        "title": "保证金风控（系统保留）",
        "description": "由后端校验并随实例启动冻结；键缺失用默认，null 关闭该上限。",
        "properties": {
            "max_symbol_margin_pct": {
                "type": "string",
                "title": "单品种保证金占比上限",
                "default": "0.30",
            },
            "max_total_margin_pct": {
                "type": "string",
                "title": "策略总保证金占比上限",
                "default": "0.90",
            },
        },
    }
}


class StrategyContractError(ValidationError):
    """策略/版本/实例契约错误（C10–C15）：路由映射为统一 ``{code,message,context}``。"""

    def __init__(
        self, status_code: int, code: str, message: str, **context: object
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.context = dict(context)


def _reserve_risk_schema(
    params_schema: dict[str, Any] | None,
) -> tuple[dict[str, Any], bool]:
    """覆盖 ``params_schema.risk`` 为只读保留 schema；返回 (schema, 是否覆盖用户定义)。"""
    schema = dict(params_schema or {})
    existing = schema.get("risk")
    overridden = "risk" in schema and existing != RISK_PARAMS_SCHEMA["risk"]
    schema["risk"] = copy.deepcopy(RISK_PARAMS_SCHEMA["risk"])
    return schema, overridden


def _validate_schema_labels(params_schema: dict[str, Any]) -> None:
    """B7 / R-24 C03：新建策略的每个 schema 字段必须有非空 label 或 title。

    ``risk`` 是系统保留键，前端不渲染、也不要求用户填写显示名。
    """
    missing = [
        str(key)
        for key, field in params_schema.items()
        if key != "risk"
        and (
            not isinstance(field, dict)
            or not str(field.get("label") or field.get("title") or "").strip()
        )
    ]
    if missing:
        raise StrategyContractError(
            422,
            "PARAM_SCHEMA_LABEL_REQUIRED",
            "参数定义缺少显示名称（label/title）",
            fields=missing,
        )


def _param_type(field: dict[str, Any]) -> str:
    """归一化 schema 字段类型（与前端 ``normalizeParamType`` 保持一致）。"""
    raw = str(field.get("type") or "").strip().lower()
    if raw in {"int", "integer", "long"}:
        return "int"
    if raw in {"float", "number", "double", "decimal"}:
        return "float"
    if raw in {"bool", "boolean"}:
        return "bool"
    if raw in {"enum", "select", "choice", "options"}:
        return "enum"
    if raw:
        return "string"
    default = field.get("default", field.get("value"))
    if isinstance(default, bool):
        return "bool"
    if isinstance(default, int):
        return "int"
    if isinstance(default, float):
        return "float"
    return "string"


def _enum_token(value: Any) -> str:
    """枚举值比较口径：布尔转小写字符串，其余 ``str``（前端 Select 会把布尔转字符串）。"""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _enum_values(field: dict[str, Any]) -> set[str]:
    """收集 schema 枚举可选值；兼容 ``options``/``enum``/``choices`` 三种写法。"""
    raw = field.get("options")
    if raw is None:
        raw = field.get("enum")
    if raw is None:
        raw = field.get("choices")
    values: set[str] = set()
    if isinstance(raw, dict):
        # 前端 ``normalizeParamOptions`` 对 `{key: label}` 取 key 作为值。
        values.update(_enum_token(key) for key in raw)
    elif isinstance(raw, (list, tuple)):
        for item in raw:
            if isinstance(item, dict):
                option = item.get("value", item.get("key"))
                if option is not None:
                    values.add(_enum_token(option))
            elif item is not None:
                values.add(_enum_token(item))
    return values


def _param_bound(field: dict[str, Any], primary: str, alias: str) -> Any:
    value = field.get(primary)
    return field.get(alias) if value is None else value


def _param_value_error(field: dict[str, Any], value: Any) -> str | None:
    """按模板 schema 校验单个参数值；返回中文原因，``None`` = 通过。"""
    kind = _param_type(field)
    if kind == "int":
        if isinstance(value, bool) or not isinstance(value, int):
            return "必须是整数"
    elif kind == "float":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return "必须是数字"
    elif kind == "bool":
        if not isinstance(value, bool):
            return "必须是开/关"
    elif kind == "enum":
        options = _enum_values(field)
        if not options:
            return "枚举未定义可选值"
        if _enum_token(value) not in options:
            return "取值不在可选范围"
    elif not isinstance(value, str):
        return "必须是文本"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        minimum = _param_bound(field, "min", "minimum")
        maximum = _param_bound(field, "max", "maximum")
        if (
            isinstance(minimum, (int, float))
            and not isinstance(minimum, bool)
            and value < minimum
        ):
            return f"不能小于 {minimum}"
        if (
            isinstance(maximum, (int, float))
            and not isinstance(maximum, bool)
            and value > maximum
        ):
            return f"不能大于 {maximum}"
    return None


def _merge_template_params(
    template: default_strategies.StrategyTemplate,
    params: dict[str, Any] | None,
) -> dict[str, Any]:
    """模板默认参数 + 表单参数，并按模板 schema 校验。

    - 拒绝模板 schema 外的键（``risk`` 为系统保留例外，交由 ``parse_risk_config``）；
    - 缺失字段回落 schema ``default``；无默认且 ``required`` 的字段必须由用户提交；
    - 校验 ``type``（int/float/bool/enum/string）、``min``/``max``；
    - 任一非法抛 422，策略与版本都不落库。
    """
    merged = {**template.default_params, **dict(params or {})}
    schema = template.params_schema
    allowed = set(schema) | {"risk"}
    unknown = sorted(str(key) for key in merged if key not in allowed)
    if unknown:
        raise StrategyContractError(
            422,
            "PARAM_UNKNOWN_KEY",
            "参数包含模板未定义的键",
            fields=unknown,
        )
    for key, field in schema.items():
        if key not in merged and isinstance(field, dict) and "default" in field:
            merged[key] = field["default"]
    invalid: dict[str, str] = {}
    for key, field in schema.items():
        if not isinstance(field, dict):
            continue
        if key not in merged:
            if field.get("required") is True:
                invalid[key] = "缺少必填参数"
            continue
        reason = _param_value_error(field, merged[key])
        if reason is not None:
            invalid[key] = reason
    if invalid:
        raise StrategyContractError(
            422,
            "PARAM_INVALID",
            "参数值不符合模板定义",
            fields=sorted(invalid),
            reasons=invalid,
            template_key=template.key,
        )
    return merged

CONTRACT_MODES = ("IR", "CODE", "TEMPLATE", "LEGACY")


@dataclass(frozen=True)
class _PreparedContract:
    """B8-D：已校验、可直接写版本的 PLAN/IR/CODE 契约快照。"""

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


def _normalize_code_entrypoints(
    value: object,
    *,
    source_code: str,
) -> dict[str, str]:
    """CODE 入口映射：``{rule_id: 类名}``，必须显式且类名存在于源码。

    不接受 ``list``（只有 rule key，类名只能靠源码声明顺序猜）——B8-D 契约要求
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


def _prepare_contract(
    *,
    kind: str,
    plan: dict[str, Any] | None,
    ir: dict[str, Any] | None = None,
    source_code: str | None = None,
    entrypoints: list[str] | dict[str, Any] | None = None,
    params_schema: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
) -> _PreparedContract:
    """校验 PLAN + (IR|CODE) 并生成版本快照；不写库、不生成 id。

    B8-D 保存契约：IR 必须 ``plan + ir`` 且不得带代码；CODE 必须
    ``plan + source_code + code.entrypoints`` 且不得带 IR。任何失败都在写库前
    抛出统一契约错误，保证“不落无 PLAN 版本”。
    """
    if plan is None:
        raise StrategyContractError(
            422, "PLAN_MISSING", "缺少 STRATEGY_PLAN", path="/plan"
        )
    if kind == "IR":
        if ir is None:
            raise StrategyContractError(422, "IR_INVALID", "缺少 IR 本体", path="/ir")
        if str(source_code or "").strip():
            raise StrategyContractError(
                422, "IR_INVALID", "IR 版本不能包含策略代码", path="/source_code"
            )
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
        return _PreparedContract(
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
            raise StrategyContractError(
                422, "CODE_INVALID", "CODE 版本不能包含 IR", path="/ir"
            )
        source = str(source_code or "")
        if not source.strip():
            raise StrategyContractError(
                422, "CODE_INVALID", "缺少策略源码 source_code", path="/source_code"
            )
        if entrypoints is None:
            raise StrategyContractError(
                422,
                "CODE_INVALID",
                "缺少代码入口 code.entrypoints",
                path="/code/entrypoints",
            )
        try:
            # B8-C3：新建 CODE 版本必须满足 SDK v2 安全边界（INV-SDK-05）。
            validate_strategy_code(source, sdk_version=2)
        except SdkPrivateAccessError as exc:
            raise StrategyContractError(
                422, "SDK_PRIVATE_ACCESS", str(exc), path="/source_code"
            ) from exc
        except ValidationError as exc:
            raise StrategyContractError(
                422, "CODE_INVALID", str(exc), path="/source_code"
            ) from exc
        code_entrypoints = _normalize_code_entrypoints(entrypoints, source_code=source)
        result = validate_plan_payload(
            plan, mode="custom_code", entrypoints=code_entrypoints
        )
        schema = dict(params_schema or {})
        _validate_schema_labels(schema)
        return _PreparedContract(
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
    raise StrategyContractError(
        422, "INVALID_STRATEGY_MODE", "只支持 IR 或 CODE 契约", mode=kind
    )


def _strategy_class_name(source_code: str) -> str | None:
    """从源码 AST 找唯一策略入口类名（模板创建自动生成 code.entrypoints）。

    只读 AST、不执行用户/模板代码；找不到或存在多个 ``Strategy`` 子类返回
    ``None``，模板必须显式声明单一入口，禁止按声明顺序猜测。
    """
    names = strategy_class_names(source_code)
    return next(iter(names)) if len(names) == 1 else None


def _template_execution_timeframe(evaluation: list[str]) -> str:
    """模板执行周期：不超过最短评估周期的最大合法执行周期。"""
    shortest = min(evaluation, key=timeframe_minutes)
    candidates = [
        timeframe
        for timeframe in EXECUTION_TIMEFRAMES
        if timeframe_minutes(timeframe) <= timeframe_minutes(shortest)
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


def _template_plan(
    template: default_strategies.StrategyTemplate,
    universe: list[str] | None,
) -> dict[str, Any]:
    """常用模板 → STRATEGY_PLAN（source=form_generated，规则与模板一一对应）。"""
    evaluation = [
        timeframe
        for timeframe in template.supported_intervals
        if timeframe in SUPPORTED_TIMEFRAMES
    ]
    if not evaluation:
        raise StrategyContractError(
            422,
            "PLAN_TIMEFRAME_INVALID",
            "模板未声明可用的评估周期",
            path="/timeframes/evaluation",
            template_key=template.key,
        )
    evaluation = list(dict.fromkeys(evaluation))
    execution = _template_execution_timeframe(evaluation)
    symbols = list(dict.fromkeys(universe or list(template.default_universe)))
    return {
        "schema_version": 1,
        "source": "form_generated",
        "universe": {"mode": "symbols", "symbols": symbols},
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


def _prepare_template_contract(
    template: default_strategies.StrategyTemplate,
    *,
    universe: list[str] | None,
    params: dict[str, Any] | None,
) -> _PreparedContract:
    """模板创建自动生成 PLAN + entrypoints（kind=CODE）。"""
    merged = _merge_template_params(template, params)
    plan = _template_plan(template, universe)
    entrypoint = _strategy_class_name(template.code)
    if entrypoint is None:
        raise StrategyContractError(
            422,
            "CODE_INVALID",
            "模板代码缺少 Strategy 入口类",
            path="/source_code",
            template_key=template.key,
        )
    rule_id = str(plan["rules"][0]["id"])
    return _prepare_contract(
        kind="CODE",
        plan=plan,
        source_code=template.code,
        entrypoints={rule_id: entrypoint},
        params_schema=template.params_schema,
        params=merged,
    )


# F-87：权限撤销留痕（audit_log.action / risk_events.rule 共用的风险规则名）。
PERMISSION_REVOKED_RULE = "PERMISSION_REVOKED"
PERMISSION_USER_DISABLED = "用户已被管理员禁用"
PERMISSION_LIVE_DISABLED = "实盘权限已关闭"
PERMISSION_OWNER_MISSING = "实例缺少有效归属用户"
PERMISSION_USER_DELETED = "用户已被删除"
# B-014：手动单目标账号环境缺失/UNKNOWN/非法，按 LIVE 处理且实盘权限关闭。
PERMISSION_ACCOUNT_ENV_UNKNOWN = "账号环境未知，已按实盘处理且实盘权限已关闭"


def _require_str(value: object, name: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise ValidationError(f"{name} 不能为空")
    return text


def plan_subscriptions(plan: dict[str, Any] | None) -> list[dict[str, str]]:
    """从 PLAN 推导实例订阅：universe.symbols × (evaluation ∪ execution)。

    这是 IR/CODE 实例订阅的唯一来源（设计 §9.1）；前端不得写死 ``rb@15m``，
    也不得按自己的周期集合提交不同订阅。PLAN 缺失/字段不完整返回空列表，
    由调用方 fail-closed。
    """
    if not isinstance(plan, dict):
        return []
    universe = plan.get("universe")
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
            intervals.extend(
                str(tf) for tf in raw_evaluation if isinstance(tf, str) and tf
            )
        execution = timeframes.get("execution")
        if isinstance(execution, str) and execution:
            intervals.append(execution)
    intervals = list(dict.fromkeys(intervals))
    return [
        {"symbol": symbol, "interval": interval}
        for symbol in dict.fromkeys(symbols)
        for interval in intervals
    ]


def _subscription_set(items: list[dict[str, str]]) -> set[tuple[str, str]]:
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
        symbol = _require_str(symbol, "订阅品种")
        interval = _require_str(interval, "订阅周期")
        normalized = {"symbol": symbol, "interval": interval}
        if normalized not in out:
            out.append(normalized)
    if not out:
        raise ValidationError("至少需要一个订阅")
    return out


async def create_strategy(
    *,
    name: str,
    code: str | dict[str, Any] = "",
    template_key: str | None = None,
    params_schema: dict[str, Any] | None = None,
    universe: list[str] | None = None,
    params: dict[str, Any] | None = None,
    mode: str | None = None,
    plan: dict[str, Any] | None = None,
    ir: dict[str, Any] | None = None,
    source_code: str | None = None,
    entrypoints: list[str] | dict[str, Any] | None = None,
    owner_id: int | None = None,
    is_admin: bool = True,
    actor_name: str = "system",
) -> dict[str, Any]:
    """创建策略 + 首版（版本 1）。

    B8-D 契约优先：
    - ``mode=IR``：必须 ``plan + ir``，写 ``kind=IR`` 与自动 hash；
    - ``mode=CODE``（兼容前端 ``custom_code``）：必须 ``plan + source_code +
      code.entrypoints``，写 ``kind=CODE``；
    - ``template_key`` / ``mode=TEMPLATE``：服务端从模板自动生成 PLAN 与
      entrypoints（``kind=CODE``），前端不提交 PLAN；
    - 未传 mode 且无 PLAN/IR/代码对象：保留旧 LEGACY 创建路径（B8-E 退役）。
    LEGACY 显式请求一律 422；任何新契约失败都在写库前拒绝，不落无 PLAN 版本。
    """
    name = _require_str(name, "策略名称")
    template_key = str(template_key or "").strip() or None
    mode_token = normalize_strategy_mode(mode)
    if mode_token == "LEGACY":
        raise StrategyContractError(
            422,
            "LEGACY_STRATEGY_RETIRED",
            "历史策略只读，不能创建 LEGACY 版本；请使用 IR 或 CODE",
        )

    code_text = code if isinstance(code, str) else ""
    code_entrypoints = code.get("entrypoints") if isinstance(code, dict) else None
    if entrypoints is None:
        entrypoints = code_entrypoints
    source = str(source_code or code_text or "")

    contract_mode = mode_token
    if contract_mode is None and (
        plan is not None
        or ir is not None
        or source_code is not None
        or isinstance(code, dict)
    ):
        # 兼容未显式传 mode 的新调用方：有 IR 走 IR，有代码/入口走 CODE，
        # 只有 plan 时按 IR 处理并报明确的缺 IR 错误。
        contract_mode = "CODE" if ir is None and (source or isinstance(code, dict)) else "IR"

    prepared: _PreparedContract | None = None
    source_template_key: str | None = None
    if template_key is not None and contract_mode in ("IR", "CODE"):
        raise StrategyContractError(
            422,
            "TEMPLATE_CODE_CONFLICT",
            "模板创建不能同时指定 IR/CODE 契约模式",
            template_key=template_key,
        )
    if template_key is not None or contract_mode == "TEMPLATE":
        if source_code is not None or plan is not None or ir is not None or isinstance(code, dict):
            raise StrategyContractError(
                422,
                "TEMPLATE_CODE_CONFLICT",
                "使用模板创建时不能同时提交策略代码或 PLAN/IR",
                template_key=template_key,
            )
        if code_text.strip():
            raise StrategyContractError(
                422,
                "TEMPLATE_CODE_CONFLICT",
                "使用模板创建时不能同时提交策略代码",
                template_key=template_key,
            )
        if template_key is None:
            raise StrategyContractError(
                422, "TEMPLATE_NOT_FOUND", "策略模板不存在", template_key=None
            )
        template = default_strategies.get_template(template_key)
        if template is None:
            raise StrategyContractError(
                422,
                "TEMPLATE_NOT_FOUND",
                "策略模板不存在",
                template_key=template_key,
            )
        if not template.enabled:
            raise StrategyContractError(
                422,
                "TEMPLATE_DISABLED",
                "策略模板已禁用",
                template_key=template_key,
            )
        prepared = _prepare_template_contract(
            template, universe=universe, params=params
        )
        source_template_key = template.key
    elif contract_mode in ("IR", "CODE"):
        if template_key is not None:
            raise StrategyContractError(
                422,
                "TEMPLATE_CODE_CONFLICT",
                "模板创建不能同时提交 PLAN/IR 契约",
                template_key=template_key,
            )
        prepared = _prepare_contract(
            kind=contract_mode,
            plan=plan,
            ir=ir,
            source_code=source,
            entrypoints=entrypoints,
            params_schema=params_schema,
            params=params,
        )

    legacy_code = source
    if prepared is None:
        # 旧兼容路径：无 PLAN 的纯代码创建，显式 LEGACY（B8-E 统一退役）。
        if not legacy_code.strip():
            raise ValidationError("策略代码不能为空")
        params_dict = dict(params or {})
        _validate_schema_labels(dict(params_schema or {}))
        validate_strategy_code(legacy_code)
        parse_risk_config(params_dict)
        schema, schema_overridden = _reserve_risk_schema(params_schema)
        version_kind = "LEGACY"
        version_plan = None
        version_plan_schema_version = None
        version_plan_hash = None
        version_ir = None
        version_ir_schema_version = None
        version_compiled_hash = None
        version_preset_ref = None
        version_code: str | None = legacy_code
        version_code_hash: str | None = code_hash(legacy_code)
        version_code_entrypoints: dict[str, str] | None = None
        symbols = list(dict.fromkeys(universe or []))
    else:
        params_dict = prepared.params
        # INV-R10-13：首版 params.risk 非法即拒绝，策略/版本都不落库。
        parse_risk_config(params_dict)
        schema, schema_overridden = _reserve_risk_schema(prepared.params_schema)
        version_kind = prepared.kind
        version_plan = prepared.plan
        version_plan_schema_version = prepared.plan_schema_version
        version_plan_hash = prepared.plan_hash
        version_ir = prepared.ir
        version_ir_schema_version = prepared.ir_schema_version
        version_compiled_hash = prepared.compiled_hash
        version_preset_ref = prepared.preset_ref
        version_code = prepared.code
        version_code_hash = prepared.code_hash
        version_code_entrypoints = prepared.code_entrypoints
        symbols = [
            str(symbol)
            for symbol in prepared.plan["universe"]["symbols"]
        ]

    # 批次2/INV-B2-07：创建写库前执行真实 dry-run；失败不落库。放在事务外，
    # 避免 20s 沙箱预算期间持有任何 DB 锁。
    if prepared is not None:
        await ensure_prepared_dry_run(
            prepared, initial_capital=settings.initial_capital
        )

    strategy_id = f"stg-{uuid.uuid4().hex[:12]}"
    async with database.session() as session:
        # F-102：admin 虽跳过配额，也必须在同一锁内做重复提交检查，
        # 否则双击会生成两个同名同代码策略。
        if owner_id is not None:
            await lock_user_quota(session, owner_id)
        if owner_id is not None and not is_admin:
            await ensure_strategy_create(session, owner_id)
        duplicate: Strategy | None = None
        if prepared is not None:
            duplicate = await _find_recent_contract_strategy(
                session,
                owner_id=owner_id,
                name=name,
                contract=prepared,
                now=datetime.now(UTC),
            )
        else:
            duplicate = await _find_recent_duplicate_strategy(
                session,
                owner_id=owner_id,
                name=name,
                code=legacy_code,
                now=datetime.now(UTC),
            )
        if duplicate is not None:
            versions = (
                (
                    await session.execute(
                        select(StrategyVersion)
                        .where(StrategyVersion.strategy_pk == duplicate.id)
                        .order_by(StrategyVersion.version)
                    )
                )
                .scalars()
                .all()
            )
            seeded_copy = any(
                version.changelog == SEED_COPY_CHANGELOG for version in versions
            )
            if not seeded_copy:
                return _strategy_dict(
                    duplicate,
                    list(versions),
                    risk_editable=not await _has_active_instances(session, duplicate.id),
                    owner_username=await _owner_username(session, duplicate.owner_id),
                )
        if source_template_key is not None and owner_id is not None:
            # B7 / R-22：同一用户同一模板最多一份副本；seed 副本也占用该约束。
            existing = (
                await session.execute(
                    select(Strategy.id)
                    .where(
                        Strategy.owner_id == owner_id,
                        Strategy.source_template_key == source_template_key,
                    )
                    .limit(1)
                )
            ).first()
            if existing is not None:
                raise StrategyContractError(
                    409,
                    "TEMPLATE_INSTANCE_EXISTS",
                    "你已有该模板策略，请直接编辑或另建自定义策略",
                    template_key=source_template_key,
                )
        strategy = Strategy(
            strategy_id=strategy_id,
            name=name,
            owner_id=owner_id,
            type="USER",
            universe=symbols,
            code=(version_code or ""),
            params_schema=schema,
            current_version=1,
            status="READY",
            source_template_key=source_template_key,
        )
        session.add(strategy)
        await session.flush()
        version = StrategyVersion(
            strategy_pk=strategy.id,
            version=1,
            params=params_dict,
            code=version_code,
            code_hash=version_code_hash,
            params_schema=schema,
            changelog="初始版本",
            kind=version_kind,
            plan=version_plan,
            plan_schema_version=version_plan_schema_version,
            plan_hash=version_plan_hash,
            ir=version_ir,
            ir_schema_version=version_ir_schema_version,
            compiled_hash=version_compiled_hash,
            preset_ref=version_preset_ref,
            code_entrypoints=version_code_entrypoints,
        )
        session.add(version)
        await session.flush()
        if schema_overridden:
            session.add(
                AuditLog(
                    action="strategy.risk_schema_reserved",
                    actor=actor_name,
                    detail={"strategy_id": strategy_id, "version": 1},
                )
            )
        return _strategy_dict(
            strategy,
            [version],
            risk_editable=True,
            owner_username=await _owner_username(session, strategy.owner_id),
        )


async def seed_default_strategy(
    session: AsyncSession,
    user: WebUser,
    *,
    actor_name: str = "system",
) -> dict[str, Any] | None:
    """在用户创建事务内复制默认策略模板（B7 / R-22）。

    幂等双保险：
    1. ``(owner_id, source_template_key)`` 部分唯一索引；
    2. ``web_users.default_strategy_seeded_at`` 审计标记——已 seed 的用户
       即使副本被删除也不会重建（本函数返回 None）。
    调用方必须把本函数与用户插入放在同一事务；抛错即整体回滚。
    """
    template = default_strategies.get_template(default_strategies.DEFAULT_TEMPLATE_KEY)
    if template is None or not template.enabled:
        # 模板注册表缺失/禁用属于启动配置错误：用户创建返回 5xx 并整体回滚。
        raise RuntimeError(
            "默认策略模板不可用，用户创建已回滚"
            f"（template_key={default_strategies.DEFAULT_TEMPLATE_KEY}）"
        )
    owner_id = int(user.id)
    # 与配额/重复提交共用 per-user advisory lock；seed 不检查配额（R-22 S07）。
    await lock_user_quota(session, owner_id)
    existing = (
        await session.execute(
            select(Strategy)
            .where(
                Strategy.owner_id == owner_id,
                Strategy.source_template_key == template.key,
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if existing is not None:
        if user.default_strategy_seeded_at is None:
            user.default_strategy_seeded_at = datetime.now(UTC)
        return _strategy_brief(existing)
    if user.default_strategy_seeded_at is not None:
        # 已 seed 过但副本被用户删除：禁止 lazy seed / 重建（INV-B7-S05）。
        return None
    schema, _ = _reserve_risk_schema(template.params_schema)
    strategy = Strategy(
        strategy_id=f"stg-{uuid.uuid4().hex[:12]}",
        name=template.name,
        owner_id=owner_id,
        type="USER",
        universe=list(template.default_universe),
        code=template.code,
        params_schema=schema,
        current_version=1,
        status="READY",
        source_template_key=template.key,
    )
    session.add(strategy)
    await session.flush()
    session.add(
        StrategyVersion(
            strategy_pk=strategy.id,
            version=1,
            params=dict(template.default_params),
            code=template.code,
            code_hash=code_hash(template.code),
            params_schema=schema,
            changelog=SEED_COPY_CHANGELOG,
            # B8-A：模板副本同属旧创建路径，显式 LEGACY。
            kind="LEGACY",
        )
    )
    session.add(
        AuditLog(
            action="strategy.seed_default",
            actor=actor_name,
            detail={
                "strategy_id": strategy.strategy_id,
                "owner_id": owner_id,
                "template_key": template.key,
            },
        )
    )
    await session.flush()
    user.default_strategy_seeded_at = datetime.now(UTC)
    return _strategy_brief(strategy)


async def _latest_code_entrypoints(strategy_id: str) -> dict[str, str] | None:
    """读取策略最近一个 CODE 版本的入口映射（新版复用，缺失返回 None）。

    只读、无鉴权：调用方随后在写事务内做 ``_ensure_access``；本函数只用于
    “未显式提交 entrypoints 时复用上一版”，不返回策略内容。
    """
    async with database.session() as session:
        row = (
            await session.execute(
                select(StrategyVersion.code_entrypoints)
                .join(Strategy, Strategy.id == StrategyVersion.strategy_pk)
                .where(
                    Strategy.strategy_id == strategy_id,
                    StrategyVersion.kind == "CODE",
                    StrategyVersion.code_entrypoints.is_not(None),
                )
                .order_by(StrategyVersion.version.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
    if not isinstance(row, dict) or not row:
        return None
    return {str(key): str(value) for key, value in row.items()}


async def add_version(
    strategy_id: str,
    *,
    code: str | dict[str, Any] = "",
    params_schema: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
    changelog: str = "",
    mode: str | None = None,
    plan: dict[str, Any] | None = None,
    ir: dict[str, Any] | None = None,
    source_code: str | None = None,
    entrypoints: list[str] | dict[str, Any] | None = None,
    owner_id: int | None = None,
    is_admin: bool = True,
    actor_name: str = "system",
) -> dict[str, Any]:
    """新增不可变版本（只增不改），并更新策略当前代码。

    B8-D：``mode=IR|CODE`` 必须先通过 PLAN + 执行快照校验；新契约版本必须
    带 PLAN 才落库。未传 mode 且无 PLAN/IR：保留旧 LEGACY 路径（B8-E 退役）。
    """
    mode_token = normalize_strategy_mode(mode)
    if mode_token == "LEGACY":
        raise StrategyContractError(
            422,
            "LEGACY_STRATEGY_RETIRED",
            "历史策略只读，不能创建 LEGACY 版本；请使用 IR 或 CODE",
        )
    code_text = code if isinstance(code, str) else ""
    code_entrypoints = code.get("entrypoints") if isinstance(code, dict) else None
    if entrypoints is None:
        entrypoints = code_entrypoints
    source = str(source_code or code_text or "")

    contract_mode = mode_token
    if contract_mode is None and (
        plan is not None
        or ir is not None
        or source_code is not None
        or isinstance(code, dict)
    ):
        contract_mode = "CODE" if ir is None and (source or isinstance(code, dict)) else "IR"
    if contract_mode == "CODE" and entrypoints is None:
        # 新版复用上一版入口映射：前端只改代码/参数时不得因缺 entrypoints 失败，
        # 也不得按类声明顺序猜；无历史映射则保持 None，由契约校验 fail-closed。
        entrypoints = await _latest_code_entrypoints(strategy_id)

    prepared: _PreparedContract | None = None
    if contract_mode in ("IR", "CODE"):
        prepared = _prepare_contract(
            kind=contract_mode,
            plan=plan,
            ir=ir,
            source_code=source,
            entrypoints=entrypoints,
            params_schema=params_schema,
            params=params,
        )

    if prepared is None:
        if not source.strip():
            raise StrategyContractError(
                422, "CODE_INVALID", "策略代码不能为空", path="/code"
            )
        validate_strategy_code(source)
        # INV-R10-13：``params.risk`` 非法 422 RISK_CONFIG_INVALID，版本不落库。
        params_dict = dict(params or {})
        parse_risk_config(params_dict)
        schema, schema_overridden = _reserve_risk_schema(params_schema)
        version_code: str | None = source
        version_code_hash: str | None = code_hash(source)
    else:
        params_dict = prepared.params
        parse_risk_config(params_dict)
        schema, schema_overridden = _reserve_risk_schema(prepared.params_schema)
        version_code = prepared.code
        version_code_hash = prepared.code_hash
    # 批次2/INV-B2-07：加版本写库前真实 dry-run；失败版本不落库，事务外执行。
    if prepared is not None:
        await ensure_prepared_dry_run(
            prepared, initial_capital=settings.initial_capital
        )
    async with database.session() as session:
        # F-102：同一策略的版本追加用行锁串行化；并发双击时后到请求
        # 能看到先到请求已提交的最新版本，命中下面的重复窗口后直接复用。
        strategy = await _get_strategy_row(session, strategy_id, for_update=True)
        _ensure_access(strategy.owner_id, owner_id, is_admin)
        if strategy.owner_id is not None and not is_admin:
            await ensure_version_create(session, strategy.owner_id, strategy.id)
        latest = (
            (
                await session.execute(
                    select(StrategyVersion)
                    .where(StrategyVersion.strategy_pk == strategy.id)
                    .order_by(StrategyVersion.version.desc())
                    .limit(1)
                )
            )
            .scalars()
            .one_or_none()
        )
        duplicate_version = (
            _is_duplicate_contract_version(
                latest,
                contract=prepared,
                params=params_dict,
                schema=schema,
                changelog=changelog,
            )
            if prepared is not None
            else _is_duplicate_version(
                latest,
                code=source,
                params=params_dict,
                schema=schema,
                changelog=changelog,
            )
        )
        if duplicate_version:
            all_versions = (
                (
                    await session.execute(
                        select(StrategyVersion)
                        .where(StrategyVersion.strategy_pk == strategy.id)
                        .order_by(StrategyVersion.version)
                    )
                )
                .scalars()
                .all()
            )
            return _strategy_dict(
                strategy,
                list(all_versions),
                risk_editable=not await _has_active_instances(session, strategy.id),
                owner_username=await _owner_username(session, strategy.owner_id),
            )
        next_version = (latest.version + 1) if latest else 1
        version = StrategyVersion(
            strategy_pk=strategy.id,
            version=next_version,
            params=params_dict,
            code=version_code,
            code_hash=version_code_hash,
            params_schema=schema,
            changelog=changelog,
            kind=(prepared.kind if prepared is not None else "LEGACY"),
            plan=(prepared.plan if prepared is not None else None),
            plan_schema_version=(
                prepared.plan_schema_version if prepared is not None else None
            ),
            plan_hash=(prepared.plan_hash if prepared is not None else None),
            ir=(prepared.ir if prepared is not None else None),
            ir_schema_version=(
                prepared.ir_schema_version if prepared is not None else None
            ),
            compiled_hash=(
                prepared.compiled_hash if prepared is not None else None
            ),
            preset_ref=(prepared.preset_ref if prepared is not None else None),
            code_entrypoints=(
                prepared.code_entrypoints if prepared is not None else None
            ),
        )
        session.add(version)
        strategy.code = version_code or ""
        strategy.params_schema = schema
        # 维持既有语义：add_version 已把顶层 code/params_schema 更新为最新版本，
        # 当前版本指针同步跟随；C2 的显式切换端点/UI 不在本批范围。
        strategy.current_version = next_version
        strategy.status = "READY"
        if schema_overridden:
            session.add(
                AuditLog(
                    action="strategy.risk_schema_reserved",
                    actor=actor_name,
                    detail={"strategy_id": strategy_id, "version": next_version},
                )
            )
        await session.flush()
        all_versions = (
            (
                await session.execute(
                    select(StrategyVersion)
                    .where(StrategyVersion.strategy_pk == strategy.id)
                    .order_by(StrategyVersion.version)
                )
            )
            .scalars()
            .all()
        )
        return _strategy_dict(
            strategy,
            list(all_versions),
            risk_editable=not await _has_active_instances(session, strategy.id),
            owner_username=await _owner_username(session, strategy.owner_id),
        )


async def list_strategies(
    *, owner_id: int | None = None, all_owners: bool = False
) -> list[dict[str, Any]]:
    """C10：按 owner 过滤（``all_owners`` 仅 admin 使用），并附实例聚合状态。"""
    async with database.session() as session:
        stmt = select(Strategy).order_by(Strategy.created_at.desc())
        if not all_owners:
            stmt = stmt.where(Strategy.owner_id == owner_id)
        rows = list((await session.execute(stmt)).scalars().all())
        ids = [row.id for row in rows]
        summaries = await _instance_summaries(session, ids)
        updated = await _strategy_updated_at(session, ids)
        usernames = await _owner_usernames(
            session, [row.owner_id for row in rows]
        )
        out: list[dict[str, Any]] = []
        for row in rows:
            data = _strategy_brief(row)
            data["owner_username"] = (
                usernames.get(int(row.owner_id))
                if row.owner_id is not None
                else None
            )
            data["current_version"] = row.current_version
            data["instance_summary"] = summaries.get(
                row.id, _instance_summary([])
            )
            # Strategy 无 updated_at 列：以最新版本创建时间派生（切换版本不改内容时间）。
            data["updated_at"] = (updated.get(row.id) or row.created_at).isoformat()
            out.append(data)
        return out


async def get_strategy(
    strategy_id: str, *, owner_id: int | None = None, is_admin: bool = True
) -> dict[str, Any]:
    async with database.session() as session:
        strategy = await _get_strategy_row(session, strategy_id)
        _ensure_access(strategy.owner_id, owner_id, is_admin)
        versions = (
            (
                await session.execute(
                    select(StrategyVersion)
                    .where(StrategyVersion.strategy_pk == strategy.id)
                    .order_by(StrategyVersion.version)
                )
            )
            .scalars()
            .all()
        )
        return _strategy_dict(
            strategy,
            list(versions),
            risk_editable=not await _has_active_instances(session, strategy.id),
            owner_username=await _owner_username(session, strategy.owner_id),
        )


async def create_instance(
    strategy_id: str,
    *,
    version: int,
    subscriptions: list[Any] | None = None,
    capital_slice: Decimal = Decimal("1000000"),
    params: dict[str, Any] | None = None,
    owner_id: int | None = None,
    is_admin: bool = True,
) -> dict[str, Any]:
    """创建 STOPPED 实例；启动由 start_instance 绑定账号后显式触发。

    B-016/D-16-3=A：创建时不查账号、不选模式，允许先配置后开账号；实例
    ``account_id/execution_environment/bound_at`` 均为 NULL，``mode`` 写 SIM
    legacy 占位（不参与任何判定）。

    B8-A：只有可运行的 IR/CODE 版本能创建实例；LEGACY/NULL 或快照不完整
    返回 422 ``LEGACY_STRATEGY_RETIRED``，防止旧 worker 写已归档的 pending 表。
    B8-D：``subscriptions`` 可省略，由 PLAN universe × (evaluation ∪ execution)
    推导；显式传入则必须与 PLAN 完全一致（否则 422，禁止前端写死 rb@15m）。
    """
    if not capital_slice.is_finite() or capital_slice <= 0:
        # NaN/Infinity 的 <= 0 比较可能为 False（NaN），必须显式 is_finite。
        raise ValidationError("资金切片必须为正且有限")
    async with database.session() as session:
        # F-102：策略行锁串行化实例创建，避免双击在“查重 + 插入”之间各建一条。
        strategy = await _get_strategy_row(session, strategy_id, for_update=True)
        _ensure_access(strategy.owner_id, owner_id, is_admin)
        strategy_version = (
            await session.execute(
                select(StrategyVersion).where(
                    StrategyVersion.strategy_pk == strategy.id,
                    StrategyVersion.version == version,
                )
            )
        ).scalar_one_or_none()
        if strategy_version is None:
            raise ValidationError(f"策略 {strategy_id} 不存在版本 {version}")
        # B8-A 硬切换：LEGACY/NULL 或契约快照不完整的版本不可绑定新实例。
        # 旧 pending 表已归档停写，旧 worker 不再有可执行入口；必须在创建
        # 入口就 fail-closed，而不是等到进程运行时报错。
        run_mode = strategy_version_run_mode(strategy_version)
        if run_mode is None:
            raise StrategyContractError(
                422,
                "LEGACY_STRATEGY_RETIRED",
                "历史策略版本只读，不能创建实例；请迁移为 IR 或 CODE 版本",
                strategy_id=strategy_id,
                version=version,
                kind=str(strategy_version.kind or "LEGACY"),
            )
        expected_subs = plan_subscriptions(strategy_version.plan)
        if not expected_subs:
            raise StrategyContractError(
                422,
                "PLAN_INVALID",
                "策略 PLAN 缺少 universe/timeframes，无法推导实例订阅",
                strategy_id=strategy_id,
                version=version,
            )
        if subscriptions:
            subs = parse_subscriptions(subscriptions)
            if _subscription_set(subs) != _subscription_set(expected_subs):
                raise StrategyContractError(
                    422,
                    "INSTANCE_SUBSCRIPTIONS_MISMATCH",
                    "实例订阅必须与 PLAN 的 universe × (evaluation ∪ execution) 一致",
                    path="/subscriptions",
                    expected=expected_subs,
                    actual=subs,
                )
        else:
            subs = expected_subs
        universe = list(dict.fromkeys(item["symbol"] for item in subs))
        if strategy.owner_id is not None and not is_admin:
            await ensure_instance_create(
                session,
                strategy.owner_id,
                # 配额按去重品种计数：同品种多周期只占一个品种额度。
                symbols=len(universe),
            )
        duplicate = await _find_recent_duplicate_instance(
            session,
            owner_id=strategy.owner_id,
            strategy_pk=strategy.id,
            version=version,
            subscriptions=subs,
            capital_slice=capital_slice,
            now=datetime.now(UTC),
        )
        if duplicate is not None:
            return _instance_dict(duplicate, strategy, strategy_version, params)
        strategy.universe = list(dict.fromkeys([*strategy.universe, *universe]))
        instance = StrategyInstance(
            instance_id=f"si-{uuid.uuid4().hex[:12]}",
            owner_id=strategy.owner_id,
            strategy_pk=strategy.id,
            strategy_version_pk=strategy_version.id,
            param_version=version,
            mode="SIM",  # legacy 占位：执行环境由 start_instance 绑定账号决定。
            status="STOPPED",
            subscriptions=subs,
            state={},
            capital_slice=capital_slice,
            slice_peak=capital_slice,
            daily_pnl=Decimal("0"),
            # B8-A：实例 kind 与版本 kind 必须一致；快照冻结，启动时校验。
            runtime_kind=run_mode,
            plan_snapshot=dict(strategy_version.plan or {}),
            plan_hash=strategy_version.plan_hash,
            plan_schema_version=strategy_version.plan_schema_version,
            ir_snapshot=dict(strategy_version.ir) if strategy_version.ir is not None else None,
            ir_schema_version=strategy_version.ir_schema_version,
            compiled_hash=strategy_version.compiled_hash,
            # B8-D：从 PLAN 复制的执行调度快照；监控 API 的 universe 以此为准。
            runtime_config=_runtime_config_from_version(strategy_version, subs),
            last_event_seq=0,
        )
        session.add(instance)
        await session.flush()
        return _instance_dict(instance, strategy, strategy_version, params)


async def list_instances(
    *, owner_id: int | None = None, is_admin: bool = True
) -> list[dict[str, Any]]:
    async with database.session() as session:
        stmt = select(StrategyInstance).order_by(StrategyInstance.created_at.desc())
        if not is_admin:
            stmt = stmt.where(StrategyInstance.owner_id == owner_id)
        rows = (await session.execute(stmt)).scalars().all()
        return [_instance_brief(row) for row in rows]


@dataclass(frozen=True)
class _StartDryRunSnapshot:
    """启动前 dry-run 的只读 preflight 指纹，用于短写事务重检。"""

    version_pk: int
    account_id: int
    environment: str


async def _preflight_start_dry_run(
    instance_id: str,
    *,
    actor_id: int | None,
    actor_name: str,
    is_admin: bool,
) -> _StartDryRunSnapshot | None:
    """启动写 ``STARTING`` 前的只读 dry-run preflight（事务外，不持锁）。

    返回 ``None`` 表示“无需 dry-run，交给原写事务按既有逻辑报错/幂等返回”：
    实例已在线、无权限、LEGACY/版本不匹配、无 active 账号、LIVE 门禁不通过。
    其余情况必须真实执行 dry-run；失败写审计并抛 ``StrategyDryRunError``，
    绝不进入写事务。长耗时阶段不持有任何 DB 锁（INV-B2-16）。
    """
    async with database.session() as session:
        try:
            instance = await _get_instance_row(session, instance_id)
        except ValidationError:
            return None
        try:
            _ensure_access(instance.owner_id, actor_id, is_admin)
        except StrategyContractError:
            return None
        if instance.status in ACTIVE_STATUSES:
            return None
        if instance.strategy_version_pk is None:
            return None
        version = await session.get(StrategyVersion, instance.strategy_version_pk)
        if version is None:
            return None
        runtime_kind = str(instance.runtime_kind or "LEGACY").upper()
        if runtime_kind not in ("IR", "CODE") or strategy_version_run_mode(version) != runtime_kind:
            return None
        if instance.owner_id is None:
            return None
        owner = await session.get(WebUser, instance.owner_id)
        if owner is None or owner.status != "active":
            return None
        account = await _get_active_account(session, instance.owner_id)
        if account is None:
            return None
        environment = effective_environment(account.environment)
        if environment == "LIVE":
            if not is_admin and not bool(owner.live_enabled):
                return None
            gate = evaluate_live_account_gate(
                instance_id=instance_id,
                instance_owner_id=instance.owner_id,
                declared_environment=environment,
                account=account,
                owner=owner,
            )
            if not gate.allowed:
                return None
        snapshot = _StartDryRunSnapshot(
            version_pk=int(instance.strategy_version_pk),
            account_id=int(account.id),
            environment=environment,
        )
        owner_id = instance.owner_id

    # 事务已提交/关闭；detached ORM 属性已加载（expire_on_commit=False），
    # 只读组装请求，不触发额外 IO。
    try:
        await ensure_instance_dry_run(
            instance, version, account_id=snapshot.account_id
        )
    except StrategyDryRunError as exc:
        await record_audit(
            "strategy.start_rejected",
            actor_name,
            {
                "instance_id": instance_id,
                "owner_id": owner_id,
                "account_id": snapshot.account_id,
                "environment": snapshot.environment,
                "reason_code": exc.code,
                "reason": exc.message,
                "gate": "dry_run",
                "failed_layer": exc.context.get("layer"),
            },
        )
        raise
    return snapshot


async def start_instance(
    instance_id: str,
    *,
    actor_id: int | None = None,
    actor_name: str = "system",
    is_admin: bool = True,
) -> dict[str, Any]:
    """启动并绑定实例 owner 当前 active 交易账号（B-016 唯一绑定点）。

    - 已 STARTING/RECOVERING/RUNNING 的实例重复 start 幂等返回，不改绑定；
    - 无 active 账号同步拒绝（实例保持 STOPPED，不写 STARTING），写
      ``strategy.start_rejected`` 审计；
    - 环境由 ``effective_environment(bound_account.environment)`` 推导并写快照，
      LIVE 且非管理员要求 owner ``live_enabled=true``；
    - 实盘配额按“绑定 LIVE 账号的活动实例数”在启动时校验（D-16-8）；
      F-102=A：管理员同样受 ``max_live_instances`` 限制，不允许在运行时跳过。

    F-87 / D-87-5：对 owner 行取 ``FOR SHARE``，与用户禁用/撤销的
    ``FOR UPDATE`` 串行；``web_users`` 行锁与 per-user 配额 advisory lock
    共同防止并发 start 突破配额。

    B8-A：LEGACY/NULL 实例返回 422 ``LEGACY_STRATEGY_RETIRED``；实例
    ``runtime_kind`` 与绑定版本 kind 不一致返回 422 ``INSTANCE_RUNTIME_MISMATCH``。
    """
    preflight = await _preflight_start_dry_run(
        instance_id,
        actor_id=actor_id,
        actor_name=actor_name,
        is_admin=is_admin,
    )
    async with database.session() as session:
        instance = await _get_instance_row(session, instance_id, for_update=True)
        _ensure_access(instance.owner_id, actor_id, is_admin)
        version = (
            await session.get(StrategyVersion, instance.strategy_version_pk)
            if instance.strategy_version_pk is not None
            else None
        )
        # B8-A 硬切换：旧 runtime 已无表可写（pending 已归档），LEGACY/NULL
        # 实例不得启动；实例 runtime_kind 还必须与绑定版本一致。
        runtime_kind = str(instance.runtime_kind or "LEGACY").upper()
        version_mode = strategy_version_run_mode(version)
        if runtime_kind not in ("IR", "CODE") or version_mode != runtime_kind:
            reason_code = (
                "LEGACY_STRATEGY_RETIRED"
                if runtime_kind not in ("IR", "CODE")
                else "INSTANCE_RUNTIME_MISMATCH"
            )
            reason = (
                "历史策略实例只读，不能启动；请新建 IR/CODE 版本与实例"
                if reason_code == "LEGACY_STRATEGY_RETIRED"
                else "实例运行时类型与绑定版本不一致，拒绝启动"
            )
            await record_audit(
                "strategy.start_rejected",
                actor_name,
                {
                    "instance_id": instance_id,
                    "owner_id": instance.owner_id,
                    "reason_code": reason_code,
                    "reason": reason,
                    "runtime_kind": instance.runtime_kind,
                    "version_kind": version.kind if version is not None else None,
                },
            )
            raise StrategyContractError(
                422,
                reason_code,
                reason,
                instance_id=instance_id,
            )
        if instance.status in ACTIVE_STATUSES:
            # INV-16-3：重复 start 幂等，绑定不变；仅对升级前遗留的 NULL
            # risk_limits 做一次性补冻结，已有值不重写（INV-R10-2）。
            await ensure_risk_limits_frozen(session, instance)
            return _instance_brief(instance)
        # dry-run preflight 之后、写 STARTING 之前重检版本快照；若并发切换版本，
        # 不在长耗时检查与写事务之间启动错误版本（INV-B2-16，可重试）。
        if preflight is not None and int(instance.strategy_version_pk or 0) != preflight.version_pk:
            raise StrategyContractError(
                409,
                "INSTANCE_CHANGED",
                "实例绑定的版本已变化，请重试启动",
                instance_id=instance_id,
                expected_version_pk=preflight.version_pk,
                actual_version_pk=instance.strategy_version_pk,
            )
        # R-10：启动时在**同一事务**读取绑定版本的 params.risk，校验后冻结到
        # strategy_instances.risk_limits；非法/读取失败 → 实例保持 STOPPED。
        if version is None:  # pragma: no cover - 上面的 runtime_kind 门禁已拦截
            raise StrategyContractError(
                422,
                "LEGACY_STRATEGY_RETIRED",
                "历史策略实例只读，不能启动；请新建 IR/CODE 版本与实例",
                instance_id=instance_id,
            )
        try:
            risk_config = parse_risk_config(version.params or {})
        except RiskConfigError as exc:
            await record_audit(
                "strategy.start_rejected",
                actor_name,
                {
                    "instance_id": instance_id,
                    "owner_id": instance.owner_id,
                    "reason_code": exc.code,
                    "reason": exc.message,
                },
            )
            raise StrategyContractError(
                422,
                exc.code,
                exc.message,
                instance_id=instance_id,
            ) from exc
        instance.risk_limits = freeze_risk_limits(
            risk_config, version=int(version.version)
        )
        owner = await _lock_active_owner(session, instance.owner_id, instance_id=instance_id)
        account = await _get_active_account(session, instance.owner_id)
        if account is None:
            await record_audit(
                "strategy.start_rejected",
                actor_name,
                {
                    "instance_id": instance_id,
                    "owner_id": instance.owner_id,
                    "reason_code": "NO_ACTIVE_ACCOUNT",
                    "reason": NO_ACTIVE_ACCOUNT_MESSAGE,
                },
            )
            raise ValidationError(NO_ACTIVE_ACCOUNT_MESSAGE)
        if preflight is not None and int(account.id) != preflight.account_id:
            raise StrategyContractError(
                409,
                "INSTANCE_CHANGED",
                "绑定的交易账号已变化，请重试启动",
                instance_id=instance_id,
                expected_account_id=preflight.account_id,
                actual_account_id=int(account.id),
            )
        environment = effective_environment(account.environment)
        if environment == "LIVE" and not is_admin and not bool(owner.live_enabled):
            await record_audit(
                "strategy.start_rejected",
                actor_name,
                {
                    "instance_id": instance_id,
                    "owner_id": instance.owner_id,
                    "account_id": int(account.id),
                    "reason_code": "LIVE_DISABLED",
                    "reason": PERMISSION_LIVE_DISABLED,
                    "environment": environment,
                },
            )
            raise ValidationError("实盘权限已关闭，不能启动绑定实盘账号的实例；请联系管理员")
        # B8-C4 P0：API 同步执行启动门禁（环境声明/权限/能力）。LIVE 能力
        # 未 PASS 或账号环境未声明时立即 422，不能用“先写 STARTING、等
        # supervisor 再拒绝”的异步窗口放行；supervisor 仍保留同一门禁兜底。
        if environment == "LIVE":
            gate = evaluate_live_account_gate(
                instance_id=instance_id,
                instance_owner_id=instance.owner_id,
                declared_environment=environment,
                account=account,
                owner=owner,
            )
            if not gate.allowed:
                reason_code = gate.reason_code or CODE_CAPABILITY_UNAVAILABLE
                if reason_code in (
                    CODE_ACCOUNT_ENV_UNKNOWN,
                    CODE_CAPABILITY_UNAVAILABLE,
                ):
                    # 环境未知与能力未通过对外统一为不可执行实盘（D-B8-01）。
                    reason_code = "EXECUTION_CAPABILITY_UNAVAILABLE"
                reason = gate.reason or "LIVE 实盘启动门禁未通过，拒绝启动"
                await record_audit(
                    "strategy.start_rejected",
                    actor_name,
                    {
                        "instance_id": instance_id,
                        "owner_id": instance.owner_id,
                        "account_id": int(account.id),
                        "reason_code": reason_code,
                        "reason": reason,
                        "environment": environment,
                        "gate": "startup",
                    },
                )
                raise StrategyContractError(
                    422,
                    reason_code,
                    reason,
                    instance_id=instance_id,
                    account_id=int(account.id),
                    environment=environment,
                    gate_detail=gate.detail,
                )
        if instance.owner_id is not None:
            try:
                await ensure_instance_start(
                    session, instance.owner_id, environment=environment
                )
            except ValidationError as exc:
                await record_audit(
                    "strategy.start_rejected",
                    actor_name,
                    {
                        "instance_id": instance_id,
                        "owner_id": instance.owner_id,
                        "account_id": int(account.id),
                        "reason_code": "QUOTA_EXCEEDED",
                        "reason": str(exc),
                        "environment": environment,
                    },
                )
                raise
        old_account_id = instance.account_id
        now = datetime.now(UTC)
        instance.account_id = int(account.id)
        instance.execution_environment = environment
        instance.bound_at = now
        instance.status = "STARTING"
        instance.last_error = None
        instance.updated_at = now
        session.add(
            AuditLog(
                action="strategy.start",
                actor=actor_name,
                detail={
                    "instance_id": instance_id,
                    "owner_id": instance.owner_id,
                    "account_id": int(account.id),
                    "environment": environment,
                    "old_account_id": old_account_id,
                    "account_environment": account.environment,
                    "environment_warning": environment_warning(
                        account.environment, account.broker_id
                    ),
                },
            )
        )
        await session.flush()
        return _instance_brief(instance)


async def _get_active_account(
    session: AsyncSession, owner_id: int | None
) -> TradeAccount | None:
    """事务内读取 owner 当前 active 账号（与 start 绑定同事务，避免竞态）。"""
    if owner_id is None:
        return None
    row = (
        await session.execute(
            select(TradeAccount)
            .where(TradeAccount.owner_id == owner_id, TradeAccount.is_active.is_(True))
            .order_by(TradeAccount.id)
            .limit(1)
        )
    ).scalars().first()
    return cast(TradeAccount | None, row)


async def ensure_risk_limits_frozen(
    session: AsyncSession, instance: StrategyInstance
) -> None:
    """risk_limits 为 NULL 时一次性冻结绑定版本（升级前 RUNNING 遗留）。

    - 只补 NULL，绝不重写已有快照（INV-R10-2）；
    - 无版本绑定的历史实例按默认 30%/90% 冻结；
    - 历史版本配置非法时不写快照，仅告警，出口后续按 R10_DATA_UNAVAILABLE
      fail-closed（不在恢复链路抛异常拖垮实例）。
    """
    if instance.risk_limits is not None:
        return
    version = (
        await session.get(StrategyVersion, instance.strategy_version_pk)
        if instance.strategy_version_pk is not None
        else None
    )
    try:
        config = parse_risk_config(version.params if version is not None else {})
    except RiskConfigError as exc:
        logger.warning(
            "实例 %s 绑定版本风控配置非法，无法补冻结: %s",
            instance.instance_id,
            exc.message,
        )
        return
    instance.risk_limits = freeze_risk_limits(
        config, version=int(version.version) if version is not None else None
    )


async def _lock_active_owner(
    session: AsyncSession, owner_id: int | None, *, instance_id: str
) -> WebUser:
    """启动前锁定并校验实例 owner（INV-87-7 fail-closed）。"""
    if owner_id is None:
        raise ValidationError(f"策略实例 {instance_id} 缺少归属用户，拒绝启动")
    owner = (
        await session.execute(
            select(WebUser).where(WebUser.id == owner_id).with_for_update(read=True)
        )
    ).scalar_one_or_none()
    if owner is None or owner.status != "active":
        raise ValidationError("用户已被管理员禁用，不能启动策略实例")
    return cast(WebUser, owner)


async def stop_instance(
    instance_id: str,
    *,
    actor_id: int | None = None,
    actor_name: str = "system",
    is_admin: bool = True,
) -> dict[str, Any]:
    """主动停止：状态与活动 intent 取消在同一事务内提交（INV-16-9）。"""
    async with database.session() as session:
        instance = await _get_instance_row(session, instance_id, for_update=True)
        _ensure_access(instance.owner_id, actor_id, is_admin)
        instance.status = "STOPPED"
        instance.updated_at = datetime.now(UTC)
        # F-82 A1-6c / INV-82-12 / INV-16-9：主动停止必须取消该实例活动
        # intent（含 EXECUTING），否则重新 start 后旧意图会被恢复执行。
        await cancel_intents_for_instance_in_session(
            session, instance_id, reason=CANCEL_INSTANCE_STOPPED, actor=actor_name
        )
        session.add(
            AuditLog(
                action="strategy.stop",
                actor=actor_name,
                detail={"instance_id": instance_id, "source": "user"},
            )
        )
        await session.flush()
    # B8-C3：实例停止后清理 Redis 当前态（超出事务，失败只告警）。
    await delete_runtime_state(instance_id)
    return _instance_brief(instance)


async def delete_instance(
    instance_id: str,
    *,
    actor_id: int | None = None,
    actor_name: str = "system",
    is_admin: bool = True,
) -> dict[str, Any]:
    """F-53：删除已停止实例；运行中实例必须先停止。

    ``strategy_logs`` 只有 ``instance_id`` 字符串列、没有外键（见 models），
    因此不能依赖 DB 级联：在同一事务内按 ``instance_id`` 显式删除日志。
    历史订单/成交/信号/风险事件是账本与审计，不随实例删除。
    """
    async with database.session() as session:
        instance = await _get_instance_row(session, instance_id, for_update=True)
        _ensure_access(instance.owner_id, actor_id, is_admin)
        if instance.status in ONLINE_STATUSES:
            raise StrategyContractError(
                409,
                "INSTANCE_RUNNING",
                "实例运行中（含 DRAINING），请先停止再删除",
                instance_id=instance_id,
                status=instance.status,
            )
        deleted_logs = int(
            (
                await session.execute(
                    select(func.count(StrategyLog.id)).where(
                        StrategyLog.instance_id == instance_id
                    )
                )
            ).scalar_one()
        )
        await session.execute(
            delete(StrategyLog).where(StrategyLog.instance_id == instance_id)
        )
        session.add(
            AuditLog(
                action="strategy.instance.delete",
                actor=actor_name,
                detail={
                    "instance_id": instance_id,
                    "owner_id": instance.owner_id,
                    "strategy_pk": instance.strategy_pk,
                    "param_version": instance.param_version,
                    "deleted_logs": deleted_logs,
                },
            )
        )
        await session.delete(instance)
        await session.flush()
    # B8-C3：删除实例后清理 Redis 当前态/seq，避免残留键。
    await delete_runtime_state(instance_id)
    return {"ok": True}


async def switch_current_version(
    strategy_id: str,
    *,
    version: int,
    owner_id: int | None = None,
    is_admin: bool = True,
    actor_name: str = "system",
) -> dict[str, Any]:
    """C12：切换默认版本指针；运行中实例必须先停止（D-B1-10）。

    只影响新建实例/详情默认版本，不改变运行实例已绑版本。
    """
    async with database.session() as session:
        strategy = await _get_strategy_row(
            session, strategy_id, for_update=True
        )
        _ensure_access(strategy.owner_id, owner_id, is_admin)
        target = (
            await session.execute(
                select(StrategyVersion).where(
                    StrategyVersion.strategy_pk == strategy.id,
                    StrategyVersion.version == version,
                )
            )
        ).scalar_one_or_none()
        if target is None:
            raise StrategyContractError(
                422,
                "VERSION_NOT_FOUND",
                f"策略 {strategy_id} 不存在版本 {version}",
                strategy_id=strategy_id,
                version=version,
            )
        if await _has_active_instances(session, strategy.id):
            raise StrategyContractError(
                409,
                "INSTANCE_RUNNING",
                "该策略存在运行中实例，请先停止实例再切换版本",
                strategy_id=strategy_id,
                version=version,
            )
        strategy.current_version = version
        # C11：顶层 code/params_schema 必须与 current_version 保持一致。
        strategy.code = target.code
        strategy.params_schema = target.params_schema
        session.add(
            AuditLog(
                action="strategy.version.switch",
                actor=actor_name,
                detail={"strategy_id": strategy_id, "version": version},
            )
        )
        await session.flush()
        versions = (
            (
                await session.execute(
                    select(StrategyVersion)
                    .where(StrategyVersion.strategy_pk == strategy.id)
                    .order_by(StrategyVersion.version)
                )
            )
            .scalars()
            .all()
        )
        return _strategy_dict(
            strategy,
            list(versions),
            risk_editable=True,
            owner_username=await _owner_username(session, strategy.owner_id),
        )


async def delete_version(
    strategy_id: str,
    *,
    version: int,
    owner_id: int | None = None,
    is_admin: bool = True,
    actor_name: str = "system",
) -> dict[str, Any]:
    """C13：删除未被引用的版本；不级联实例/回测。

    ``strategy_logs`` 按实例而非版本关联，删除版本不改动日志。
    """
    async with database.session() as session:
        strategy = await _get_strategy_row(session, strategy_id, for_update=True)
        _ensure_access(strategy.owner_id, owner_id, is_admin)
        target = (
            await session.execute(
                select(StrategyVersion).where(
                    StrategyVersion.strategy_pk == strategy.id,
                    StrategyVersion.version == version,
                )
            )
        ).scalar_one_or_none()
        if target is None:
            raise StrategyContractError(
                404,
                "VERSION_NOT_FOUND",
                f"策略 {strategy_id} 不存在版本 {version}",
                strategy_id=strategy_id,
                version=version,
            )
        # 最后一个版本优先：删除后策略将没有任何版本，先切换也无意义。
        total = int(
            (
                await session.execute(
                    select(func.count(StrategyVersion.id)).where(
                        StrategyVersion.strategy_pk == strategy.id
                    )
                )
            ).scalar_one()
        )
        if total <= 1:
            raise StrategyContractError(
                409,
                "LAST_VERSION",
                "不能删除策略的最后一个版本",
                strategy_id=strategy_id,
                version=version,
            )
        in_use = (
            await session.execute(
                select(StrategyInstance.instance_id)
                .where(StrategyInstance.strategy_version_pk == target.id)
                .limit(1)
            )
        ).first()
        if in_use is not None:
            raise StrategyContractError(
                409,
                "VERSION_IN_USE",
                "该版本已被策略实例引用，不能删除",
                strategy_id=strategy_id,
                version=version,
            )
        in_backtest = (
            await session.execute(
                select(BacktestRun.id)
                .where(
                    BacktestRun.strategy_id == strategy.strategy_id,
                    BacktestRun.param_version == version,
                )
                .limit(1)
            )
        ).first()
        if in_backtest is not None:
            raise StrategyContractError(
                409,
                "VERSION_IN_BACKTEST",
                "该版本已被回测记录引用，不能删除",
                strategy_id=strategy_id,
                version=version,
            )
        if strategy.current_version == version:
            raise StrategyContractError(
                409,
                "VERSION_IS_CURRENT",
                "该版本是当前默认版本，请先切换到其他版本再删除",
                strategy_id=strategy_id,
                version=version,
            )
        await session.delete(target)
        session.add(
            AuditLog(
                action="strategy.version.delete",
                actor=actor_name,
                detail={"strategy_id": strategy_id, "version": version},
            )
        )
        return {"ok": True}


async def delete_strategy(
    strategy_id: str,
    *,
    owner_id: int | None = None,
    is_admin: bool = True,
    actor_name: str = "system",
) -> dict[str, Any]:
    """C14：显式检查实例/进行中回测后删除策略与版本（禁止依赖 ORM 级联删实例）。

    策略删除要求实例数为 0；B7 / R-22 起只有 PENDING/RUNNING 回测阻塞删除，
    COMPLETED/SUCCEEDED/FAILED/CANCELLED 等历史回测不阻塞——回测报告已保存
    策略名与参数快照，删除策略不影响历史报告可读性。
    ``strategy_logs`` 只按 ``instance_id`` 关联，因此新日志已在实例删除时清理，
    历史孤儿日志无策略归属、保留不动。
    """
    async with database.session() as session:
        strategy = await _get_strategy_row(session, strategy_id, for_update=True)
        _ensure_access(strategy.owner_id, owner_id, is_admin)
        has_instance = (
            await session.execute(
                select(StrategyInstance.instance_id)
                .where(StrategyInstance.strategy_pk == strategy.id)
                .limit(1)
            )
        ).first()
        if has_instance is not None:
            raise StrategyContractError(
                409,
                "STRATEGY_HAS_INSTANCES",
                "该策略仍有实例，请先删除全部实例",
                strategy_id=strategy_id,
            )
        has_active_backtest = (
            await session.execute(
                select(BacktestRun.id)
                .where(
                    BacktestRun.strategy_id == strategy.strategy_id,
                    BacktestRun.status.in_(("PENDING", "RUNNING")),
                )
                .limit(1)
            )
        ).first()
        if has_active_backtest is not None:
            raise StrategyContractError(
                409,
                "STRATEGY_IN_BACKTEST",
                "该策略仍有进行中的回测，请等待完成或取消后再删除",
                strategy_id=strategy_id,
            )
        session.add(
            AuditLog(
                action="strategy.delete",
                actor=actor_name,
                detail={"strategy_id": strategy_id},
            )
        )
        # 实例已确认为 0；版本随策略显式删除（不依赖实例级联）。
        await session.delete(strategy)
        return {"ok": True}


async def _run_strategy_instances(
    strategy_id: str,
    *,
    start: bool,
    actor_id: int | None,
    actor_name: str,
    is_admin: bool,
) -> dict[str, Any]:
    """C15：对该策略全部实例复用实例级 start/stop，返回成功/失败明细。"""
    async with database.session() as session:
        strategy = await _get_strategy_row(session, strategy_id)
        _ensure_access(strategy.owner_id, actor_id, is_admin)
        instance_ids = list(
            (
                await session.execute(
                    select(StrategyInstance.instance_id)
                    .where(StrategyInstance.strategy_pk == strategy.id)
                    .order_by(StrategyInstance.created_at)
                )
            )
            .scalars()
            .all()
        )
    if not instance_ids:
        raise StrategyContractError(
            409, "NO_INSTANCE", "该策略没有实例", strategy_id=strategy_id
        )
    results: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    for instance_id in instance_ids:
        try:
            brief = (
                await start_instance(
                    instance_id,
                    actor_id=actor_id,
                    actor_name=actor_name,
                    is_admin=is_admin,
                )
                if start
                else await stop_instance(
                    instance_id,
                    actor_id=actor_id,
                    actor_name=actor_name,
                    is_admin=is_admin,
                )
            )
            results.append(
                {"instance_id": instance_id, "status": brief["status"]}
            )
        except ValidationError as exc:
            failed.append(
                {
                    "instance_id": instance_id,
                    "code": (
                        getattr(exc, "code", None)
                        or (
                            "INSTANCE_START_FAILED"
                            if start
                            else "INSTANCE_STOP_FAILED"
                        )
                    ),
                    "message": str(exc),
                }
            )
    await record_audit(
        "strategy.start_all" if start else "strategy.stop_all",
        actor_name,
        {
            "strategy_id": strategy_id,
            "requested": len(instance_ids),
            "ok": len(results),
            "failed": [item["instance_id"] for item in failed],
        },
    )
    return {"results": results, "failed": failed}


async def start_strategy_instances(
    strategy_id: str,
    *,
    actor_id: int | None = None,
    actor_name: str = "system",
    is_admin: bool = True,
) -> dict[str, Any]:
    return await _run_strategy_instances(
        strategy_id,
        start=True,
        actor_id=actor_id,
        actor_name=actor_name,
        is_admin=is_admin,
    )


async def stop_strategy_instances(
    strategy_id: str,
    *,
    actor_id: int | None = None,
    actor_name: str = "system",
    is_admin: bool = True,
) -> dict[str, Any]:
    return await _run_strategy_instances(
        strategy_id,
        start=False,
        actor_id=actor_id,
        actor_name=actor_name,
        is_admin=is_admin,
    )


async def stop_instances_by_owner(
    owner_id: int | None,
    *,
    reason: str,
    last_error: str,
    live_only: bool = False,
    actor: str = "system",
    session: AsyncSession | None = None,
) -> list[str]:
    """F-87 权限撤销的唯一写点：按 owner 批量停止活动实例。

    - ``owner_id=None`` 只停 owner 缺失的实例（INV-87-7 fail-closed）；
    - ``live_only=True`` 只停 LIVE（关闭 live_enabled，D-87-2）；
    - 幂等：只处理在线实例（STARTING/RECOVERING/RUNNING/DRAINING），已 STOPPED
      不重复写审计；DRAINING 同样必须在权限撤销时停止并取消 PENDING；
    - ``session`` 传入时复用调用方事务（用户更新与停实例原子提交）；
    - 审计/风险事件写入失败不回滚停止结果（INV-87-5），只告警。
    """
    if session is not None:
        return await _stop_instances_by_owner(
            session,
            owner_id,
            reason=reason,
            last_error=last_error,
            live_only=live_only,
            actor=actor,
        )
    async with database.session() as own_session:
        return await _stop_instances_by_owner(
            own_session,
            owner_id,
            reason=reason,
            last_error=last_error,
            live_only=live_only,
            actor=actor,
        )


async def _stop_instances_by_owner(
    session: AsyncSession,
    owner_id: int | None,
    *,
    reason: str,
    last_error: str,
    live_only: bool,
    actor: str,
) -> list[str]:
    owner_filter = (
        StrategyInstance.owner_id.is_(None)
        if owner_id is None
        else StrategyInstance.owner_id == owner_id
    )
    stmt = select(StrategyInstance).where(
        owner_filter, StrategyInstance.status.in_(ONLINE_STATUSES)
    )
    rows = list((await session.execute(stmt.with_for_update())).scalars().all())
    if live_only:
        # B-016：按绑定账号 effective_environment 判定；无绑定/账号缺失按
        # LIVE fail-closed。行锁已覆盖同 owner 全部活动实例，避免 join 锁歧义。
        envs: dict[int, str | None] = {}
        account_ids = {int(row.account_id) for row in rows if row.account_id is not None}
        if account_ids:
            env_rows = (
                await session.execute(
                    select(TradeAccount.id, TradeAccount.environment).where(
                        TradeAccount.id.in_(account_ids)
                    )
                )
            ).all()
            envs = {int(account_id): environment for account_id, environment in env_rows}
        rows = [
            row
            for row in rows
            if effective_environment(envs.get(int(row.account_id)) if row.account_id else None)
            == "LIVE"
        ]
    if not rows:
        return []

    now = datetime.now(UTC)
    instance_ids = [row.instance_id for row in rows]
    for row in rows:
        row.status = "STOPPED"
        row.last_error = last_error
        row.updated_at = now
    await session.flush()

    # INV-16-9：停止必须取消活动 intent。单实例失败用 savepoint 隔离，
    # 不得回滚“已停止”这一安全结果（INV-87-5）。
    for instance_id in instance_ids:
        try:
            async with session.begin_nested():
                await cancel_intents_for_instance_in_session(
                    session,
                    instance_id,
                    reason=reason,
                    actor=actor,
                )
        except Exception as exc:  # noqa: BLE001 - 停止已生效，intent 交巡检兜底
            logger.error("停止实例 %s 后取消 intent 失败（巡检兜底）：%s", instance_id, exc)

    detail = {
        "target_user_id": owner_id,
        "instance_ids": instance_ids,
        "reason": reason,
        "actor": actor,
    }
    # 审计失败不得回滚“已停止”这一安全结果：放进 savepoint 单独提交。
    try:
        async with session.begin_nested():
            session.add(
                AuditLog(
                    action="strategy.permission_revoked",
                    actor=actor,
                    detail=dict(detail),
                )
            )
            for instance_id in instance_ids:
                session.add(
                    RiskEvent(
                        rule=PERMISSION_REVOKED_RULE,
                        severity="P0",
                        instance_id=instance_id,
                        detail=dict(detail),
                    )
                )
    except Exception as exc:  # noqa: BLE001 - INV-87-5：审计失败不回滚停止
        logger.error(
            "权限撤销审计写入失败（实例已停止）owner=%s instances=%s: %s",
            owner_id,
            instance_ids,
            exc,
        )
    return instance_ids


async def list_permission_revoked_owners() -> list[dict[str, Any]]:
    """F-87 supervisor 巡检：单条 JOIN 查出权限已不合规的活动实例。

    返回按 owner 去重的 ``{owner_id, reason, live_only}``：
    - owner 缺失/用户不存在 → 全停；
    - 用户 disabled → 全停（含 SIM/LIVE，D-87-1）；
    - 用户 active 但绑定 LIVE（或无绑定/账号缺失，fail-closed）
      ``live_enabled=false`` → 只停 LIVE（D-87-2 / INV-16-5）。
    """
    async with database.session() as session:
        rows = (
            await session.execute(
                select(
                    StrategyInstance.owner_id,
                    TradeAccount.environment.label("account_environment"),
                    WebUser.status.label("user_status"),
                    WebUser.live_enabled.label("live_enabled"),
                )
                .outerjoin(WebUser, WebUser.id == StrategyInstance.owner_id)
                .outerjoin(
                    TradeAccount, TradeAccount.id == StrategyInstance.account_id
                )
                .where(StrategyInstance.status.in_(ONLINE_STATUSES))
            )
        ).all()

    grouped: dict[int | None, dict[str, Any]] = {}
    for row in rows:
        owner_id = row.owner_id
        if owner_id is None or row.user_status is None:
            grouped[owner_id] = {
                "owner_id": owner_id,
                "reason": PERMISSION_OWNER_MISSING,
                "live_only": False,
            }
            continue
        if str(row.user_status) != "active":
            grouped[owner_id] = {
                "owner_id": owner_id,
                "reason": PERMISSION_USER_DISABLED,
                "live_only": False,
            }
            continue
        if (
            effective_environment(row.account_environment) == "LIVE"
            and not bool(row.live_enabled)
        ):
            grouped.setdefault(
                owner_id,
                {
                    "owner_id": owner_id,
                    "reason": PERMISSION_LIVE_DISABLED,
                    "live_only": True,
                },
            )
    return list(grouped.values())



async def get_active_instances() -> list[dict[str, Any]]:
    """supervisor 启动/巡检时取全部在线实例（含 DRAINING）。

    DRAINING 必须被 supervisor 加载，才能继续消费已落库 CLOSE PENDING 与保护单。
    """
    async with database.session() as session:
        instances = (
            (
                await session.execute(
                    select(StrategyInstance)
                    .where(StrategyInstance.status.in_(ONLINE_STATUSES))
                    .order_by(StrategyInstance.updated_at.desc())
                )
            )
            .scalars()
            .all()
        )
        result: list[dict[str, Any]] = []
        for instance in instances:
            strategy = await session.get(Strategy, instance.strategy_pk)
            version = (
                await session.get(StrategyVersion, instance.strategy_version_pk)
                if instance.strategy_version_pk
                else None
            )
            if strategy is None:
                continue
            result.append(_instance_dict(instance, strategy, version, None))
        return result


async def load_runtime_payload(
    instance_id: str, *, account_id: int | None = None
) -> dict[str, Any] | None:
    """supervisor 启动/恢复所需完整快照：代码、参数、订阅、持仓、state。

    ``account_id`` 非空时只恢复该账号的成交/持仓，避免多账号实例把 A/B
    仓位混在一起；为空仅用于历史/异常的无绑定账号实例（不会执行 PENDING）。
    """
    async with database.session() as session:
        instance = (
            await session.execute(
                select(StrategyInstance).where(StrategyInstance.instance_id == instance_id)
            )
        ).scalar_one_or_none()
        if instance is None:
            return None
        strategy = await session.get(Strategy, instance.strategy_pk)
        version = (
            await session.get(StrategyVersion, instance.strategy_version_pk)
            if instance.strategy_version_pk
            else None
        )
        if strategy is None:
            return None
        trade_stmt = (
            select(Trade, Order)
            .join(Order, Trade.order_pk == Order.id)
            .where(Order.instance_id == instance_id)
            .order_by(Trade.ts)
        )
        if account_id is not None:
            trade_stmt = trade_stmt.where(Order.account_id == account_id)
        rows = (await session.execute(trade_stmt)).all()
        trade_dicts: list[dict[str, object]] = [
            {
                "instance_id": order.instance_id,
                "contract": order.contract,
                "symbol": order.symbol,
                "direction": order.direction,
                "offset": order.offset,
                "quantity": str(trade.quantity),
                "price": str(trade.price),
                "ts": trade.ts.isoformat(),
            }
            for trade, order in rows
        ]
        projection = project_trades(trade_dicts)
        positions = [
            {
                "contract": position.contract,
                "symbol": position.symbol,
                "direction": position.direction,
                "quantity": str(position.quantity),
                "avg_price": str(position.avg_price),
                "today_quantity": str(position.today_quantity),
                "yesterday_quantity": str(position.yesterday_quantity),
            }
            for position in projection.positions
            if position.instance_id == instance_id and position.quantity > 0
        ]
        data = _instance_dict(instance, strategy, version, None)
        data["positions"] = positions
        data["runtime_account_id"] = account_id
        return data


async def owner_exists(owner_id: int) -> bool:
    """C10：admin 指定 ``owner_id`` 时校验存在性（不存在 404，不泄露资源）。"""
    async with database.session() as session:
        row = (
            await session.execute(
                select(WebUser.id).where(WebUser.id == owner_id)
            )
        ).first()
        return row is not None


async def record_audit(action: str, actor: str, detail: dict[str, Any]) -> None:
    """事故/人工干预审计（append-only）。"""
    async with database.session() as session:
        session.add(AuditLog(action=action, actor=actor, detail=dict(detail)))


async def record_risk_event(
    rule: str,
    severity: str,
    instance_id: str | None,
    detail: dict[str, Any],
) -> None:
    """写策略运行期风险事件（append-only，P0 隔离事件等）。"""
    async with database.session() as session:
        session.add(
            RiskEvent(
                rule=rule,
                severity=severity,
                instance_id=instance_id,
                detail=dict(detail),
            )
        )


async def get_instance_status(instance_id: str) -> str | None:
    async with database.session() as session:
        instance = (
            await session.execute(
                select(StrategyInstance).where(StrategyInstance.instance_id == instance_id)
            )
        ).scalar_one_or_none()
        return instance.status if instance else None


async def heartbeat(instance_id: str) -> None:
    async with database.session() as session:
        instance = await _get_instance_row(session, instance_id)
        instance.last_heartbeat_at = datetime.now(UTC)


async def set_instance_status(instance_id: str, status: str, error: str | None = None) -> None:
    async with database.session() as session:
        instance = await _get_instance_row(session, instance_id)
        instance.status = status
        instance.last_error = error
        instance.updated_at = datetime.now(UTC)
        # R-10：进程升级后恢复/首次进入 RUNNING 时补冻结 NULL 快照；
        # 已有值不重写（升级前已 RUNNING 的实例必须能正常继续开仓）。
        if status.upper() == "RUNNING":
            await ensure_risk_limits_frozen(session, instance)
        # F-82 A1-6c / INV-82-12 / INV-16-9：任何 STOPPED 终态（账号切换/
        # 无激活账号/日切歧义）统一取消活动 intent；RECOVERING 不取消
        # （崩溃恢复保留意图）。
        if status.upper() == "STOPPED":
            await cancel_intents_for_instance_in_session(
                session, instance_id, reason=CANCEL_INSTANCE_STOPPED, actor="system"
            )


async def log_message(
    instance_id: str,
    message: str,
    level: str = "INFO",
    ts: datetime | None = None,
) -> None:
    async with database.session() as session:
        session.add(
            StrategyLog(
                instance_id=instance_id,
                level=level.upper(),
                message=message,
                ts=ts or datetime.now(UTC),
            )
        )


async def list_logs(
    instance_id: str,
    limit: int = 100,
    *,
    owner_id: int | None = None,
    is_admin: bool = True,
) -> list[dict[str, Any]]:
    async with database.session() as session:
        instance = await _get_instance_row(session, instance_id)
        _ensure_access(instance.owner_id, owner_id, is_admin)
        rows = (
            (
                await session.execute(
                    select(StrategyLog)
                    .where(StrategyLog.instance_id == instance_id)
                    .order_by(StrategyLog.ts.desc())
                    .limit(limit)
                )
            )
            .scalars()
            .all()
        )
        return [
            {
                "ts": row.ts.isoformat(),
                "level": row.level,
                "message": row.message,
            }
            for row in rows
        ]


# ----------------------------------------------------- B8-D 实例状态/事件
def _local_iso(value: datetime | None) -> str | None:
    """DB/运行时时间 → 带 +08:00 的 ISO 字符串。

    timestamptz 读出为 aware datetime，必须 ``astimezone``；naive 时间按项目
    本地时区（容器 ``TZ=Asia/Shanghai``）补 tzinfo，禁止再手工 +8 小时。
    """
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=LOCAL_TZ)
    return value.astimezone(LOCAL_TZ).isoformat()


def _normalize_event_ts(value: datetime | None) -> datetime:
    """事件时间统一存 UTC aware；naive 输入按本地时区解释（BAR 时间同口径）。"""
    if value is None:
        return datetime.now(UTC)
    if value.tzinfo is None:
        return value.replace(tzinfo=LOCAL_TZ).astimezone(UTC)
    return value.astimezone(UTC)


def _state_text(
    value: object,
    name: str,
    *,
    max_length: int,
    allow_empty: bool = False,
) -> str:
    """状态/事件字符串参数校验（长度上限防止写放大与前端排版溢出）。"""
    if not isinstance(value, str):
        raise ValidationError(f"{name} 必须是字符串")
    text = value.strip()
    if not text and not allow_empty:
        raise ValidationError(f"{name} 不能为空")
    if len(text) > max_length:
        raise ValidationError(f"{name} 长度不能超过 {max_length}")
    return text


async def _load_instance_with_strategy(
    session: AsyncSession,
    instance_id: str,
    *,
    strategy_id: str | None,
    owner_id: int | None,
    is_admin: bool,
    for_update: bool = False,
) -> tuple[StrategyInstance, Strategy]:
    """加载实例 + 所属策略并做 owner/admin 校验；越权/不存在统一抛校验错误。"""
    instance = await _get_instance_row(session, instance_id, for_update=for_update)
    strategy = cast(Strategy | None, await session.get(Strategy, instance.strategy_pk))
    if strategy is None:
        raise ValidationError(f"策略实例 {instance_id} 的策略不存在")
    if strategy_id is not None and strategy.strategy_id != strategy_id:
        raise ValidationError(f"策略实例 {instance_id} 不属于策略 {strategy_id}")
    owner = strategy.owner_id if strategy.owner_id is not None else instance.owner_id
    _ensure_access(owner, owner_id, is_admin)
    return instance, strategy


async def _load_symbol_state(
    session: AsyncSession,
    instance_id: str,
    symbol: str,
    rule_id: str,
    *,
    for_update: bool = False,
) -> StrategySymbolState | None:
    stmt = select(StrategySymbolState).where(
        StrategySymbolState.instance_id == instance_id,
        StrategySymbolState.symbol == symbol,
        StrategySymbolState.rule_id == rule_id,
    )
    if for_update:
        stmt = stmt.with_for_update()
    return cast(StrategySymbolState | None, (await session.execute(stmt)).scalar_one_or_none())


async def _append_state_event_in_session(
    session: AsyncSession,
    instance: StrategyInstance,
    event_type: str,
    *,
    symbol: str | None = None,
    rule_id: str | None = None,
    timeframe: str | None = None,
    severity: str = "INFO",
    ts: datetime | None = None,
    bar_close_ts: datetime | None = None,
    account_id: int | None = None,
    payload: dict[str, Any] | None = None,
    reason: str | None = None,
) -> StrategyStateEvent:
    """在既有事务内分配实例 ``seq`` 并写状态事件（append-only，无 TTL）。

    调用方必须已对实例行 ``FOR UPDATE``：``seq`` 的单调性依赖同一行锁，
    跨重启不重置（INV-OBS-01）。
    """
    seq = int(instance.last_event_seq or 0) + 1
    instance.last_event_seq = seq
    event = StrategyStateEvent(
        instance_id=instance.instance_id,
        seq=seq,
        event_type=event_type,
        severity=severity,
        ts=_normalize_event_ts(ts),
        bar_close_ts=_normalize_event_ts(bar_close_ts) if bar_close_ts is not None else None,
        symbol=symbol,
        rule_id=rule_id,
        timeframe=timeframe,
        # 设计 §8.1：无绑定账号的历史事件允许 null；新事件优先用实例绑定账号。
        account_id=account_id if account_id is not None else instance.account_id,
        schema_version=STATE_EVENT_SCHEMA_VERSION,
        payload=dict(payload or {}),
        reason=reason,
    )
    session.add(event)
    await session.flush()
    return event


def _event_dict(row: StrategyStateEvent) -> dict[str, Any]:
    """事件 ORM → 设计 §8.1 事件 schema（时间统一 +08:00）。"""
    payload = row.payload if isinstance(row.payload, dict) else {}
    return {
        "schema_version": int(row.schema_version),
        "instance_id": row.instance_id,
        "seq": int(row.seq),
        "event_type": row.event_type,
        "severity": row.severity,
        "ts": _local_iso(row.ts),
        "bar_close_ts": _local_iso(row.bar_close_ts),
        "symbol": row.symbol,
        "rule_id": row.rule_id,
        "timeframe": row.timeframe,
        "account_id": row.account_id,
        "payload": dict(payload),
        "reason": row.reason,
    }


async def append_state_event(
    instance_id: str,
    event_type: str,
    *,
    symbol: str | None = None,
    rule_id: str | None = None,
    timeframe: str | None = None,
    severity: str = "INFO",
    ts: datetime | None = None,
    bar_close_ts: datetime | None = None,
    account_id: int | None = None,
    payload: dict[str, Any] | None = None,
    reason: str | None = None,
) -> dict[str, Any]:
    """B8-C 前置：通用状态事件写入接口（B8-D 本批不接实盘运行时）。

    只做参数校验、``seq`` 分配与落库；交易/风控语义由调用方决定。开仓前
    必须等本函数提交成功（INV-OBS-04 fail-closed）。
    """
    event_type = _state_text(event_type, "event_type", max_length=40).upper()
    severity = _state_text(severity, "severity", max_length=8).upper()
    if severity not in STATE_EVENT_SEVERITIES:
        raise ValidationError(f"severity 只能是 {'/'.join(STATE_EVENT_SEVERITIES)}")
    if symbol is not None:
        symbol = _state_text(symbol, "symbol", max_length=32)
    if rule_id is not None:
        rule_id = _state_text(rule_id, "rule_id", max_length=64)
    if timeframe is not None:
        timeframe = _state_text(timeframe, "timeframe", max_length=8)
    if reason is not None:
        reason = _state_text(reason, "reason", max_length=2000, allow_empty=True)
    if payload is not None and not isinstance(payload, dict):
        raise ValidationError("payload 必须是 JSON 对象")
    async with database.session() as session:
        instance = await _get_instance_row(session, instance_id, for_update=True)
        event = await _append_state_event_in_session(
            session,
            instance,
            event_type,
            symbol=symbol,
            rule_id=rule_id,
            timeframe=timeframe,
            severity=severity,
            ts=ts,
            bar_close_ts=bar_close_ts,
            account_id=account_id,
            payload=payload,
            reason=reason,
        )
        return _event_dict(event)


async def set_symbol_phase(
    instance_id: str,
    symbol: str,
    phase: str,
    *,
    rule_id: str,
    reason: str | None = None,
    timeframe: str | None = None,
    bar_close_ts: datetime | None = None,
    account_id: int | None = None,
) -> dict[str, Any]:
    """SDK v2 ``set_phase`` 的服务层写入（B8-C 接线前先固化契约）。

    更新 ``strategy_symbol_states.phase`` 并写 ``PHASE_CHANGED`` 事件；
    ``phase`` 只影响用户可见阶段，不改变命名状态机。返回写入的事件。
    """
    symbol = _state_text(symbol, "symbol", max_length=32)
    rule_id = _state_text(rule_id, "rule_id", max_length=64)
    phase = _state_text(phase, "phase", max_length=64)
    if reason is not None:
        reason = _state_text(reason, "reason", max_length=2000, allow_empty=True)
    if timeframe is not None:
        timeframe = _state_text(timeframe, "timeframe", max_length=8)
    async with database.session() as session:
        instance = await _get_instance_row(session, instance_id, for_update=True)
        state = await _load_symbol_state(
            session, instance_id, symbol, rule_id, for_update=True
        )
        previous = state.phase if state is not None else None
        if state is None:
            state = StrategySymbolState(
                instance_id=instance_id,
                symbol=symbol,
                rule_id=rule_id,
                state={},
                last_bars={},
                cooldown={},
                data_gap=False,
                error_state="NORMAL",
                last_event_seq=0,
            )
            session.add(state)
        state.phase = phase
        if reason:
            state.reason = reason
        state.updated_at = datetime.now(UTC)
        payload: dict[str, Any] = {"from": previous, "to": phase}
        if reason:
            payload["reason"] = reason
        event = await _append_state_event_in_session(
            session,
            instance,
            "PHASE_CHANGED",
            symbol=symbol,
            rule_id=rule_id,
            timeframe=timeframe,
            bar_close_ts=bar_close_ts,
            account_id=account_id,
            payload=payload,
            reason=reason or None,
        )
        state.last_event_seq = event.seq
        return _event_dict(event)


async def set_symbol_reason(
    instance_id: str,
    symbol: str,
    reason: str,
    *,
    rule_id: str,
) -> dict[str, Any]:
    """SDK v2 ``set_reason`` 的服务层写入：更新当前原因，不产生交易/事件。

    设计 §8.1.1 的 v1 事件清单没有 ``REASON_CHANGED``，本接口不发明事件类型；
    reason 的当前态落在 ``strategy_symbol_states.reason``，历史由后续 intent/
    状态事件携带的 ``reason`` 承担。
    """
    symbol = _state_text(symbol, "symbol", max_length=32)
    rule_id = _state_text(rule_id, "rule_id", max_length=64)
    reason = _state_text(reason, "reason", max_length=2000)
    async with database.session() as session:
        await _get_instance_row(session, instance_id, for_update=True)
        state = await _load_symbol_state(
            session, instance_id, symbol, rule_id, for_update=True
        )
        if state is None:
            state = StrategySymbolState(
                instance_id=instance_id,
                symbol=symbol,
                rule_id=rule_id,
                state={},
                last_bars={},
                cooldown={},
                data_gap=False,
                error_state="NORMAL",
                last_event_seq=0,
            )
            session.add(state)
        state.reason = reason
        state.updated_at = datetime.now(UTC)
        return {
            "instance_id": instance_id,
            "symbol": symbol,
            "rule_id": rule_id,
            "reason": reason,
            "updated_at": _local_iso(state.updated_at),
        }


def _instance_rule_ids(instance: StrategyInstance) -> dict[str, list[str]]:
    """按品种列出 PLAN 规则 id（IR 规则级 ``symbols`` 子集生效）。

    PLAN 是展示骨架（INV-OBS-08）：即使某规则尚无状态行，也要在监控里显示
    “未声明”，不得因缺 state 就隐藏规则。
    """
    plan = instance.plan_snapshot if isinstance(instance.plan_snapshot, dict) else {}
    raw_plan_rules: list[Any] = []
    plan_rules_value = plan.get("rules")
    if isinstance(plan_rules_value, list):
        raw_plan_rules = plan_rules_value
    plan_rule_ids = [
        str(rule["id"])
        for rule in raw_plan_rules
        if isinstance(rule, dict) and rule.get("id") is not None
    ]
    ir = instance.ir_snapshot if isinstance(instance.ir_snapshot, dict) else {}
    raw_ir_rules: list[Any] = []
    ir_rules_value = ir.get("rules")
    if isinstance(ir_rules_value, list):
        raw_ir_rules = ir_rules_value
    rule_symbols: dict[str, set[str] | None] = {}
    for rule in raw_ir_rules:
        if not isinstance(rule, dict) or rule.get("id") is None:
            continue
        raw_symbols = rule.get("symbols")
        rule_symbols[str(rule["id"])] = (
            {str(symbol) for symbol in raw_symbols} if isinstance(raw_symbols, list) else None
        )
    result: dict[str, list[str]] = {}
    for symbol in _instance_universe(instance):
        ids: list[str] = []
        for rule_id in plan_rule_ids:
            allowed = rule_symbols.get(rule_id)
            if allowed is None or symbol in allowed:
                ids.append(rule_id)
        result[symbol] = ids
    return result


def _ownership_dict(row: StrategyPositionOwnership | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {
        "account_id": row.account_id,
        "symbol": row.symbol,
        "contract": row.contract,
        "rule_id": row.rule_id,
        "direction": row.direction,
        "opened_qty": _fmt_decimal(row.opened_qty),
        "remaining_qty": _fmt_decimal(row.remaining_qty),
        "acquired_at": _local_iso(row.acquired_at),
        "release_reason": row.release_reason,
    }


def _position_dict(row: StrategyPositionOwnership | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {
        "contract": row.contract,
        "direction": row.direction,
        "quantity": _fmt_decimal(row.remaining_qty),
        "rule_id": row.rule_id,
    }


def _latest_last_bar_value(last_bars: Any) -> Any:
    """取 ``last_bars``（DB JSON，值为 ISO 字符串）中最新时间戳；空返回 None。"""
    if not isinstance(last_bars, dict):
        return None
    values = [value for value in last_bars.values() if value]
    return max(values, key=str) if values else None


def _instance_state_payload(
    instance: StrategyInstance,
    strategy: Strategy,
    states: list[StrategySymbolState],
    ownership_rows: list[StrategyPositionOwnership],
    *,
    symbol: str | None = None,
) -> dict[str, Any]:
    """构造 ``GET .../state`` 响应：每品种 phase/reason/持仓/更新时间 + declared。"""
    rule_ids_by_symbol = _instance_rule_ids(instance)
    universe = _instance_universe(instance)
    state_by_rule = {
        (row.symbol, row.rule_id or ""): row for row in states
    }
    ownership_by_symbol = {row.symbol: row for row in ownership_rows}
    if symbol is not None:
        wanted = [symbol]
    else:
        extra_symbols = sorted(
            ({row.symbol for row in states} | {row.symbol for row in ownership_rows}) - set(universe)
        )
        wanted = [*universe, *extra_symbols]
    symbols: dict[str, Any] = {}
    for current_symbol in wanted:
        rule_ids = list(rule_ids_by_symbol.get(current_symbol, []))
        for row in states:
            if row.symbol == current_symbol and (row.rule_id or "") not in rule_ids:
                rule_ids.append(row.rule_id or "")
        rules: dict[str, Any] = {}
        declared: dict[str, bool] = {}
        updated_values: list[datetime] = []
        last_bars: dict[str, Any] = {}
        data_gap = False
        for rule_id in rule_ids:
            rule_state = state_by_rule.get((current_symbol, rule_id))
            rule_last_bars = (
                dict(rule_state.last_bars)
                if rule_state is not None and isinstance(rule_state.last_bars, dict)
                else {}
            )
            entry = {
                "machine_state": rule_state.machine_state if rule_state is not None else None,
                "phase": rule_state.phase if rule_state is not None else None,
                "reason": rule_state.reason if rule_state is not None else None,
                "error_state": rule_state.error_state if rule_state is not None else "NORMAL",
                "data_gap": bool(rule_state.data_gap) if rule_state is not None else False,
                "last_bars": rule_last_bars,
                "last_event_seq": (
                    int(rule_state.last_event_seq or 0) if rule_state is not None else 0
                ),
                "updated_at": (
                    _local_iso(rule_state.updated_at) if rule_state is not None else None
                ),
                # CTP-E 观测字段：DB 只持久化 state/last_bars，不保存 bar source
                # 与运行期阻断；回源时如实给 null，不伪造（真实值优先取 Redis）。
                "last_bar_source": None,
                "last_bar_ts": _latest_last_bar_value(rule_last_bars),
                "bar_blocked_reason": None,
            }
            for field in ("machine_state", "phase", "reason"):
                if entry[field] is None:
                    declared[f"{rule_id}.{field}"] = False
            for field in ("last_bar_source", "last_bar_ts"):
                if entry[field] is None:
                    declared[f"{rule_id}.{field}"] = False
            rules[rule_id] = entry
            if rule_state is not None:
                data_gap = data_gap or bool(rule_state.data_gap)
                updated_values.append(rule_state.updated_at)
                if isinstance(rule_state.last_bars, dict):
                    for timeframe, bar_ts in rule_state.last_bars.items():
                        last_bars.setdefault(str(timeframe), bar_ts)
        ownership_row = ownership_by_symbol.get(current_symbol)
        if ownership_row is not None:
            updated_values.append(ownership_row.updated_at)
        item: dict[str, Any] = {
            "ownership": _ownership_dict(ownership_row),
            "position": _position_dict(ownership_row),
            "data_gap": data_gap,
            "last_bars": last_bars,
            "last_bar_source": None,
            "last_bar_ts": _latest_last_bar_value(last_bars),
            "bar_blocked_reason": None,
            "rules": rules,
            "declared": declared,
            "updated_at": _local_iso(max(updated_values) if updated_values else None),
        }
        # 单规则品种额外给顶层 phase/reason（前端表格“当前阶段/原因”列）；
        # 多规则时阶段按规则独立（INV-RT-06），不得用一条全局阶段代表品种。
        if len(rules) == 1:
            only_rule = next(iter(rules.values()))
            item["phase"] = only_rule["phase"]
            item["reason"] = only_rule["reason"]
        symbols[current_symbol] = item
    return {
        **_state_base_payload(instance, strategy),
        "source": "db",
        "symbols": symbols,
    }


def _state_base_payload(
    instance: StrategyInstance, strategy: Strategy
) -> dict[str, Any]:
    """状态 API 顶层元数据（DB 权威）；``symbols`` 由 Redis 或 DB 填充。"""
    return {
        "instance_id": instance.instance_id,
        "strategy_id": strategy.strategy_id,
        "schema_version": STATE_EVENT_SCHEMA_VERSION,
        "status": instance.status,
        "runtime_kind": instance.runtime_kind,
        "plan_source": (
            instance.plan_snapshot.get("source")
            if isinstance(instance.plan_snapshot, dict)
            else None
        ),
        "last_event_seq": int(instance.last_event_seq or 0),
        "heartbeat_at": _local_iso(instance.last_heartbeat_at),
        "updated_at": _local_iso(instance.updated_at),
    }


def _with_observability_fields(item: Any) -> Any:
    """为旧版/手工写入的 Redis 品种 payload 补齐 CTP-E 观测字段（不改原对象）。

    这些字段只用于展示；旧缓存缺字段时补 ``None``，避免同一 API 在不同
    ``source`` 下响应结构漂移。``bar_blocked_reason=None`` 表示无阻断。
    """
    if not isinstance(item, dict):
        return item
    normalized = dict(item)
    for field in ("last_bar_source", "last_bar_ts", "bar_blocked_reason"):
        normalized.setdefault(field, None)
    rules = normalized.get("rules")
    if isinstance(rules, dict):
        normalized["rules"] = {
            rule_id: (
                {
                    **entry,
                    "last_bar_source": entry.get("last_bar_source"),
                    "last_bar_ts": entry.get("last_bar_ts"),
                    "bar_blocked_reason": entry.get("bar_blocked_reason"),
                }
                if isinstance(entry, dict)
                else entry
            )
            for rule_id, entry in rules.items()
        }
    return normalized


def _cached_state_payload(
    instance: StrategyInstance,
    strategy: Strategy,
    cached: dict[str, Any],
    *,
    symbol: str | None,
) -> dict[str, Any]:
    """Redis 当前态 → 与 DB 同结构的响应（``source=redis``）。

    顶层 status/runtime_kind/心跳仍取 DB（权威）；symbols/phase/position 来自
    supervisor 最近一次 flush。Redis miss 时调用方回源 DB。
    """
    cached_symbols = cached.get("symbols")
    raw_symbols = dict(cached_symbols) if isinstance(cached_symbols, dict) else {}
    symbols = {
        key: _with_observability_fields(value) for key, value in raw_symbols.items()
    }
    if symbol is not None:
        item = symbols.get(symbol)
        symbols = {symbol: item} if item is not None else {}
    return {
        **_state_base_payload(instance, strategy),
        "source": "redis",
        "symbols": symbols,
    }


async def get_instance_state(
    instance_id: str,
    *,
    strategy_id: str | None = None,
    symbol: str | None = None,
    owner_id: int | None = None,
    is_admin: bool = True,
) -> dict[str, Any]:
    """实例当前态：每品种 phase/reason/持仓/更新时间；未声明字段给 declared=false。"""
    if symbol is not None:
        symbol = _state_text(symbol, "symbol", max_length=32)
    async with database.session() as session:
        instance, strategy = await _load_instance_with_strategy(
            session,
            instance_id,
            strategy_id=strategy_id,
            owner_id=owner_id,
            is_admin=is_admin,
        )
        # B8-C3：优先读 Redis 当前态；miss/损坏/Redis 异常回源 DB（source=db）。
        cached = await read_runtime_state(instance_id)
        if cached is not None:
            cached_symbols = cached.get("symbols")
            if isinstance(cached_symbols, dict) and (
                (symbol is None and cached_symbols)
                or (symbol is not None and symbol in cached_symbols)
            ):
                return _cached_state_payload(
                    instance, strategy, cached, symbol=symbol
                )
        stmt = select(StrategySymbolState).where(
            StrategySymbolState.instance_id == instance_id
        )
        if symbol is not None:
            stmt = stmt.where(StrategySymbolState.symbol == symbol)
        states = list(
            (
                await session.execute(
                    stmt.order_by(
                        StrategySymbolState.symbol, StrategySymbolState.rule_id
                    )
                )
            )
            .scalars()
            .all()
        )
        ownership_stmt = select(StrategyPositionOwnership).where(
            StrategyPositionOwnership.instance_id == instance_id,
            StrategyPositionOwnership.released_at.is_(None),
        )
        if symbol is not None:
            ownership_stmt = ownership_stmt.where(
                StrategyPositionOwnership.symbol == symbol
            )
        ownership_rows = list(
            (
                await session.execute(
                    ownership_stmt.order_by(StrategyPositionOwnership.symbol)
                )
            )
            .scalars()
            .all()
        )
        return _instance_state_payload(
            instance, strategy, states, ownership_rows, symbol=symbol
        )


async def list_instance_events(
    instance_id: str,
    *,
    strategy_id: str | None = None,
    symbol: str | None = None,
    event_type: str | None = None,
    limit: int = 200,
    since_seq: int = 0,
    owner_id: int | None = None,
    is_admin: bool = True,
) -> dict[str, Any]:
    """实例状态事件时间线：按 ``seq`` 升序，支持 symbol/type/增量分页。"""
    if limit < 1:
        raise ValidationError("limit 必须为正")
    limit = min(limit, STATE_EVENT_LIMIT_MAX)
    if since_seq < 0:
        raise ValidationError("since_seq 不能为负")
    if symbol is not None:
        symbol = _state_text(symbol, "symbol", max_length=32)
    if event_type is not None:
        event_type = _state_text(event_type, "event_type", max_length=40).upper()
    async with database.session() as session:
        await _load_instance_with_strategy(
            session,
            instance_id,
            strategy_id=strategy_id,
            owner_id=owner_id,
            is_admin=is_admin,
        )
        stmt = select(StrategyStateEvent).where(
            StrategyStateEvent.instance_id == instance_id,
            StrategyStateEvent.seq > since_seq,
        )
        if symbol is not None:
            stmt = stmt.where(StrategyStateEvent.symbol == symbol)
        if event_type is not None:
            stmt = stmt.where(StrategyStateEvent.event_type == event_type)
        rows = list(
            (
                await session.execute(
                    stmt.order_by(StrategyStateEvent.seq).limit(limit + 1)
                )
            )
            .scalars()
            .all()
        )
        has_more = len(rows) > limit
        items = rows[:limit]
        return {
            "items": [_event_dict(row) for row in items],
            "has_more": has_more,
            "next_seq": int(items[-1].seq) if items else since_seq,
        }


async def _find_recent_contract_strategy(
    session: AsyncSession,
    *,
    owner_id: int | None,
    name: str,
    contract: _PreparedContract,
    now: datetime,
) -> Strategy | None:
    """B8-D：窗口内同 owner + 同名 + 同 kind/PLAN hash（CODE 再比源码）即重复。

    只看 ``current_version``：新创建策略的 current_version 必为首版；双击的第二
    次请求在窗口内能看到已提交的首版，直接返回既有策略，不新增行。
    """
    cutoff = now - timedelta(seconds=DUPLICATE_SUBMIT_WINDOW_SECONDS)
    stmt = (
        select(Strategy)
        .join(
            StrategyVersion,
            and_(
                StrategyVersion.strategy_pk == Strategy.id,
                StrategyVersion.version == Strategy.current_version,
            ),
        )
        .where(
            Strategy.name == name,
            Strategy.created_at >= cutoff,
            StrategyVersion.kind == contract.kind,
            StrategyVersion.plan_hash == contract.plan_hash,
        )
    )
    if contract.code_hash is not None:
        stmt = stmt.where(StrategyVersion.code_hash == contract.code_hash)
    if contract.code_entrypoints is not None:
        stmt = stmt.where(
            StrategyVersion.code_entrypoints == contract.code_entrypoints
        )
    stmt = (
        stmt.where(Strategy.owner_id.is_(None))
        if owner_id is None
        else stmt.where(Strategy.owner_id == owner_id)
    )
    row = (
        await session.execute(stmt.order_by(Strategy.created_at.desc()).limit(1))
    ).scalars().first()
    return cast(Strategy | None, row)


async def _find_recent_duplicate_strategy(
    session: AsyncSession,
    *,
    owner_id: int | None,
    name: str,
    code: str,
    now: datetime,
) -> Strategy | None:
    """F-102：窗口内同 owner + 同名 + 同代码的策略视为重复提交。"""
    cutoff = now - timedelta(seconds=DUPLICATE_SUBMIT_WINDOW_SECONDS)
    stmt = select(Strategy).where(
        Strategy.name == name,
        Strategy.code == code,
        Strategy.created_at >= cutoff,
    )
    stmt = (
        stmt.where(Strategy.owner_id.is_(None))
        if owner_id is None
        else stmt.where(Strategy.owner_id == owner_id)
    )
    row = (
        await session.execute(stmt.order_by(Strategy.created_at.desc()).limit(1))
    ).scalars().first()
    return cast(Strategy | None, row)


def _is_duplicate_contract_version(
    latest: StrategyVersion | None,
    *,
    contract: _PreparedContract,
    params: dict[str, Any],
    schema: dict[str, Any],
    changelog: str,
) -> bool:
    """B8-D：窗口内最新版本与本次契约完全一致 → 双击/重试，不新增版本。

    PLAN hash 是版本身份；IR 再比 compiled_hash，CODE 再比 code_hash，
    params/schema/changelog 沿用旧规则，避免把用户有意追加的版本吞掉。
    """
    if latest is None:
        return False
    cutoff = datetime.now(UTC) - timedelta(seconds=DUPLICATE_SUBMIT_WINDOW_SECONDS)
    created_at = latest.created_at
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=UTC)
    return (
        created_at >= cutoff
        and str(latest.kind or "") == contract.kind
        and latest.plan_hash == contract.plan_hash
        and (latest.code_hash or None) == contract.code_hash
        and (latest.compiled_hash or None) == contract.compiled_hash
        and (latest.code_entrypoints or None) == contract.code_entrypoints
        and latest.params == params
        and (latest.params_schema or {}) == schema
        and (latest.changelog or "") == changelog
    )


def _is_duplicate_version(
    latest: StrategyVersion | None,
    *,
    code: str,
    params: dict[str, Any],
    schema: dict[str, Any],
    changelog: str,
) -> bool:
    """F-102：窗口内最新版本内容完全一致 → 双击/重试，不新增版本。

    changelog 也必须一致：同代码不同说明是用户有意追加的版本，不属于重复提交。
    """
    if latest is None:
        return False
    cutoff = datetime.now(UTC) - timedelta(seconds=DUPLICATE_SUBMIT_WINDOW_SECONDS)
    created_at = latest.created_at
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=UTC)
    return (
        created_at >= cutoff
        and latest.code_hash == code_hash(code)
        and latest.params == params
        and (latest.params_schema or {}) == schema
        and (latest.changelog or "") == changelog
    )


async def _find_recent_duplicate_instance(
    session: AsyncSession,
    *,
    owner_id: int | None,
    strategy_pk: int,
    version: int,
    subscriptions: list[dict[str, str]],
    capital_slice: Decimal,
    now: datetime,
) -> StrategyInstance | None:
    """F-102：窗口内同 owner/策略/版本/订阅/资金切片的 STOPPED 实例即重复。"""
    cutoff = now - timedelta(seconds=DUPLICATE_SUBMIT_WINDOW_SECONDS)
    stmt = select(StrategyInstance).where(
        StrategyInstance.strategy_pk == strategy_pk,
        StrategyInstance.param_version == version,
        StrategyInstance.subscriptions == subscriptions,
        StrategyInstance.capital_slice == capital_slice,
        StrategyInstance.status == "STOPPED",
        StrategyInstance.created_at >= cutoff,
    )
    stmt = (
        stmt.where(StrategyInstance.owner_id.is_(None))
        if owner_id is None
        else stmt.where(StrategyInstance.owner_id == owner_id)
    )
    row = (
        await session.execute(
            stmt.order_by(StrategyInstance.created_at.desc()).limit(1)
        )
    ).scalars().first()
    return cast(StrategyInstance | None, row)


async def _get_strategy_row(
    session: Any, strategy_id: str, *, for_update: bool = False
) -> Strategy:
    stmt = select(Strategy).where(Strategy.strategy_id == strategy_id)
    if for_update:
        stmt = stmt.with_for_update()
    row = (await session.execute(stmt)).scalar_one_or_none()
    if row is None:
        raise ValidationError(f"策略 {strategy_id} 不存在")
    return cast(Strategy, row)


async def _get_instance_row(
    session: Any, instance_id: str, *, for_update: bool = False
) -> StrategyInstance:
    stmt = select(StrategyInstance).where(
        StrategyInstance.instance_id == instance_id
    )
    if for_update:
        stmt = stmt.with_for_update()
    row = (await session.execute(stmt)).scalar_one_or_none()
    if row is None:
        raise ValidationError(f"策略实例 {instance_id} 不存在")
    return cast(StrategyInstance, row)


async def load_version_snapshot_for_dry_run(
    strategy_id: str,
    version: int,
    *,
    owner_id: int | None = None,
    is_admin: bool = True,
) -> dict[str, Any]:
    """显式 ``/dry-run`` 读取已保存版本快照（鉴权在 API 侧，worker 不读 DB）。

    不存在与越权统一抛 ``ValidationError``，路由按 404 处理，不泄露存在性。
    """
    async with database.session() as session:
        strategy = await _get_strategy_row(session, strategy_id)
        _ensure_access(strategy.owner_id, owner_id, is_admin)
        row = (
            await session.execute(
                select(StrategyVersion).where(
                    StrategyVersion.strategy_pk == strategy.id,
                    StrategyVersion.version == version,
                )
            )
        ).scalar_one_or_none()
        if row is None:
            raise ValidationError(f"策略 {strategy_id} 不存在版本 {version}")
        return {
            "kind": row.kind,
            "plan": row.plan,
            "ir": row.ir,
            "source_code": row.code,
            "code_entrypoints": row.code_entrypoints,
            "params_schema": row.params_schema,
            "params": row.params,
            "plan_hash": row.plan_hash,
            "compiled_hash": row.compiled_hash,
            "code_hash": row.code_hash,
        }


def _ensure_access(owner_id: int | None, user_id: int | None, is_admin: bool) -> None:
    """B8-D：不存在与越权统一 404，不泄露资源存在性（设计 §10.4）。"""
    if is_admin:
        return
    if owner_id is None or owner_id != user_id:
        raise StrategyContractError(
            404, "STRATEGY_NOT_FOUND", "策略不存在或无权访问"
        )


async def _has_active_instances(session: AsyncSession, strategy_pk: int) -> bool:
    """C11：任一实例活动 → 风控配置只读（risk_editable=false）。"""
    row = (
        await session.execute(
            select(StrategyInstance.id)
            .where(
                StrategyInstance.strategy_pk == strategy_pk,
                StrategyInstance.status.in_(ACTIVE_STATUSES),
            )
            .limit(1)
        )
    ).first()
    return row is not None


def _instance_summary(statuses: list[str]) -> dict[str, Any]:
    """C10/C15：实例聚合状态（任一 ACTIVE=running；全 STOPPED=stopped；否则 mixed）。"""
    total = len(statuses)
    running = sum(1 for status in statuses if status in ACTIVE_STATUSES)
    if running:
        state = "running"
    elif total == 0 or all(status == "STOPPED" for status in statuses):
        state = "stopped"
    else:
        state = "mixed"
    return {
        "total": total,
        "running": running,
        "mixed": 0 < running < total,
        "status": state,
    }


async def _owner_username(
    session: AsyncSession, owner_id: int | None
) -> str | None:
    """C10/C11：策略归属用户名；owner 为空/用户不存在返回 None（不崩）。"""
    if owner_id is None:
        return None
    username = (
        await session.execute(
            select(WebUser.username).where(WebUser.id == owner_id)
        )
    ).scalar_one_or_none()
    return str(username) if username is not None else None


async def _owner_usernames(
    session: AsyncSession, owner_ids: list[int | None]
) -> dict[int, str]:
    """批量取归属用户名，避免列表 N+1；查不到的用户不在结果中。"""
    ids = {int(owner_id) for owner_id in owner_ids if owner_id is not None}
    if not ids:
        return {}
    rows = (
        await session.execute(
            select(WebUser.id, WebUser.username).where(WebUser.id.in_(ids))
        )
    ).all()
    return {int(user_id): str(username) for user_id, username in rows}


async def _instance_summaries(
    session: AsyncSession, strategy_pks: list[int]
) -> dict[int, dict[str, Any]]:
    if not strategy_pks:
        return {}
    rows = (
        await session.execute(
            select(StrategyInstance.strategy_pk, StrategyInstance.status).where(
                StrategyInstance.strategy_pk.in_(strategy_pks)
            )
        )
    ).all()
    grouped: dict[int, list[str]] = {}
    for strategy_pk, status in rows:
        grouped.setdefault(int(strategy_pk), []).append(str(status))
    return {
        strategy_pk: _instance_summary(statuses)
        for strategy_pk, statuses in grouped.items()
    }


async def _strategy_updated_at(
    session: AsyncSession, strategy_pks: list[int]
) -> dict[int, datetime]:
    """C10 ``updated_at``：以最新版本创建时间派生（Strategy 无该列，不新增 migration）。"""
    if not strategy_pks:
        return {}
    rows = (
        await session.execute(
            select(
                StrategyVersion.strategy_pk,
                func.max(StrategyVersion.created_at),
            )
            .where(StrategyVersion.strategy_pk.in_(strategy_pks))
            .group_by(StrategyVersion.strategy_pk)
        )
    ).all()
    return {
        int(strategy_pk): updated_at
        for strategy_pk, updated_at in rows
        if updated_at is not None
    }


def _fmt_decimal(value: Decimal) -> str:
    return format(Decimal(value).normalize(), "f")


def _strategy_brief(row: Strategy) -> dict[str, Any]:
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
    """B8-A：版本可加载的运行时 kind；不可运行返回 ``None``。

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


def _runtime_config_from_version(
    version: StrategyVersion | None,
    subscriptions: list[dict[str, str]],
) -> dict[str, Any]:
    """B8-A/D：从 PLAN 复制执行调度快照（``runtime_config``）。

    运行时只读此列，不再解析 PLAN（INV-PLAN-03）。PLAN 缺字段时用实例订阅兜底；
    IR/CODE 版本保存时已校验 PLAN，正常路径不会走到兜底。LEGACY 不写快照。
    """
    plan = version.plan if version is not None and isinstance(version.plan, dict) else {}
    universe = plan.get("universe")
    symbols: list[str] = []
    if isinstance(universe, dict):
        raw_symbols = universe.get("symbols")
        if isinstance(raw_symbols, list):
            symbols = [str(symbol) for symbol in raw_symbols]
    if not symbols:
        symbols = list(dict.fromkeys(item["symbol"] for item in subscriptions))

    raw_timeframes = plan.get("timeframes")
    timeframes: dict[str, Any] = raw_timeframes if isinstance(raw_timeframes, dict) else {}
    evaluation = [
        str(tf) for tf in (timeframes.get("evaluation") or []) if isinstance(tf, str)
    ]
    if not evaluation:
        evaluation = list(dict.fromkeys(item["interval"] for item in subscriptions))
    execution = timeframes.get("execution")
    raw_rules = plan.get("rules")
    plan_rules: list[Any] = raw_rules if isinstance(raw_rules, list) else []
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
    return {
        "universe": {"mode": "symbols", "symbols": symbols},
        "evaluation_timeframes": evaluation,
        "execution_timeframe": execution,
        "mode": mode,
    }


def _rule_action_types(rule: dict[str, Any]) -> list[str]:
    """规则动作类型（顶层 + 状态机转移），去重保持声明顺序；只给摘要展示。"""
    types: list[str] = []
    raw_actions: list[Any] = []
    actions_value = rule.get("actions")
    if isinstance(actions_value, list):
        raw_actions = actions_value
    for action in raw_actions:
        if isinstance(action, dict) and isinstance(action.get("type"), str):
            types.append(str(action["type"]))
    state_machine = rule.get("state_machine")
    states: dict[str, Any] | None = None
    if isinstance(state_machine, dict):
        raw_states = state_machine.get("states")
        if isinstance(raw_states, dict):
            states = raw_states
    if states is not None:
        for state in states.values():
            if not isinstance(state, dict):
                continue
            transitions = state.get("on")
            if not isinstance(transitions, list):
                continue
            for transition in transitions:
                if not isinstance(transition, dict):
                    continue
                actions = transition.get("actions")
                if not isinstance(actions, list):
                    continue
                for action in actions:
                    if isinstance(action, dict) and isinstance(action.get("type"), str):
                        types.append(str(action["type"]))
    return list(dict.fromkeys(types))


def _rule_summaries(
    plan: dict[str, Any] | None,
    ir: dict[str, Any] | None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """B8-D：PLAN 规则摘要 + 可读链路（前端只展示，不解析 PLAN/IR）。

    PLAN 是展示骨架（INV-OBS-08），IR 只补 ``evaluate_on/timeframes/动作`` 等
    结构化提示；不在此推断交易语义，也不把摘要反向写入 PLAN。LEGACY 返回空。
    """
    if not isinstance(plan, dict):
        return [], []
    raw_plan_rules = plan.get("rules")
    plan_rules = (
        [rule for rule in raw_plan_rules if isinstance(rule, dict)]
        if isinstance(raw_plan_rules, list)
        else []
    )
    ir_rules: dict[str, dict[str, Any]] = {}
    if isinstance(ir, dict):
        raw_ir_rules = ir.get("rules")
        if isinstance(raw_ir_rules, list):
            for rule in raw_ir_rules:
                if isinstance(rule, dict) and rule.get("id") is not None:
                    ir_rules[str(rule["id"])] = rule
    raw_timeframes = plan.get("timeframes")
    timeframes: dict[str, Any] = raw_timeframes if isinstance(raw_timeframes, dict) else {}
    default_evaluation = [
        str(tf) for tf in (timeframes.get("evaluation") or []) if isinstance(tf, str)
    ]
    default_execution = timeframes.get("execution")
    summaries: list[dict[str, Any]] = []
    chains: list[str] = []
    for rule in plan_rules:
        rule_id = str(rule.get("id") or "").strip()
        if not rule_id:
            continue
        ir_rule: dict[str, Any] = ir_rules.get(rule_id) or {}
        raw_execution = rule.get("execution")
        execution: dict[str, Any] = (
            raw_execution if isinstance(raw_execution, dict) else {}
        )
        execution_timeframe = execution.get("timeframe") or default_execution
        mode = execution.get("mode") or "next_open"
        evaluate_on = [
            str(tf) for tf in (ir_rule.get("evaluate_on") or []) if isinstance(tf, str)
        ] or default_evaluation
        rule_timeframes = [
            str(tf) for tf in (ir_rule.get("timeframes") or []) if isinstance(tf, str)
        ]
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
                "actions": _rule_action_types(ir_rule),
                "state_count": state_count,
                "chain": chain or None,
            }
        )
        if chain:
            chains.append(chain)
    return summaries, chains


def _strategy_dict(
    row: Strategy,
    versions: list[StrategyVersion],
    *,
    risk_editable: bool = True,
    owner_username: str | None = None,
) -> dict[str, Any]:
    data = _strategy_brief(row)
    data["owner_username"] = owner_username
    # C1-0 的默认版本指针；C19 未显式指定版本时据此回测。
    data["current_version"] = row.current_version
    # C11：顶层 code/params_schema 必须与 current_version 对应（切换/删除/新增后同步）。
    current = next(
        (version for version in versions if version.version == row.current_version),
        None,
    )
    data["code"] = (current.code if current else row.code) or ""
    data["params_schema"] = (
        current.params_schema if current else row.params_schema
    ) or {}
    # §8.2：生效值 = 当前版本 params.risk 合并默认；running 实例存在时只读。
    risk_limits, risk_source = describe_risk(current.params if current else None)
    data["risk_limits"] = risk_limits
    data["risk_source"] = risk_source
    data["risk_editable"] = risk_editable
    # B8-A：详情暴露 PLAN/IR 契约快照。LEGACY 一律只读：plan/ir 为 null、
    # runnable=false（拒绝启动/重跑由运行时门禁执行）。
    current_kind = str((current.kind if current else None) or "LEGACY").upper()
    current_run_mode = strategy_version_run_mode(current)
    data["kind"] = current_kind
    data["plan"] = current.plan if current else None
    data["plan_schema_version"] = current.plan_schema_version if current else None
    data["plan_hash"] = current.plan_hash if current else None
    data["ir"] = current.ir if current else None
    data["ir_schema_version"] = current.ir_schema_version if current else None
    data["compiled_hash"] = current.compiled_hash if current else None
    data["preset_ref"] = current.preset_ref if current else None
    data["code_entrypoints"] = current.code_entrypoints if current else None
    data["runnable"] = current_run_mode is not None
    data["plan_source"] = _plan_source(current)
    rules, rule_chain = _rule_summaries(
        current.plan if current else None,
        current.ir if current else None,
    )
    data["rules"] = rules
    data["rule_chain"] = rule_chain
    version_rows: list[dict[str, Any]] = []
    for version in versions:
        version_rules, version_chain = _rule_summaries(version.plan, version.ir)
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
                "plan_source": _plan_source(version),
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


def _plan_source(version: StrategyVersion | None) -> str | None:
    """PLAN 来源（form_generated / custom_code）；LEGACY 为 None。"""
    if version is None or not isinstance(version.plan, dict):
        return None
    source = version.plan.get("source")
    return str(source) if isinstance(source, str) else None


def _instance_brief(row: StrategyInstance) -> dict[str, Any]:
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
        # B8-D：实例监控以 runtime_config 为准（创建时从 PLAN 复制，不解析 PLAN）。
        "runtime_kind": row.runtime_kind,
        "runtime_config": row.runtime_config,
        "universe": _instance_universe(row),
        "plan_source": plan_snapshot.get("source"),
        "last_event_seq": int(row.last_event_seq or 0),
        "capital_slice": _fmt_decimal(row.capital_slice),
        "slice_peak": _fmt_decimal(row.slice_peak),
        "daily_pnl": _fmt_decimal(row.daily_pnl),
        "state": row.state,
        # §8.2.7：实例冻结的 R-10 配置（只读；NULL = 从未启动）。
        "risk_limits": row.risk_limits,
        "last_bar_ts": row.last_bar_ts.isoformat() if row.last_bar_ts else None,
        "last_heartbeat_at": row.last_heartbeat_at.isoformat() if row.last_heartbeat_at else None,
        "last_error": row.last_error,
        "created_at": row.created_at.isoformat(),
        "updated_at": row.updated_at.isoformat(),
    }


def _instance_universe(row: StrategyInstance) -> list[str]:
    """实例品种：``runtime_config.universe`` → PLAN 快照 → 订阅去重，逐级兜底。"""
    config = row.runtime_config if isinstance(row.runtime_config, dict) else {}
    raw_universe = config.get("universe")
    raw_symbols = raw_universe.get("symbols") if isinstance(raw_universe, dict) else raw_universe
    symbols = _dedupe_symbols(raw_symbols)
    if symbols:
        return symbols
    plan = row.plan_snapshot if isinstance(row.plan_snapshot, dict) else {}
    plan_universe = plan.get("universe")
    plan_symbols = (
        plan_universe.get("symbols") if isinstance(plan_universe, dict) else plan_universe
    )
    symbols = _dedupe_symbols(plan_symbols)
    if symbols:
        return symbols
    subscriptions = row.subscriptions if isinstance(row.subscriptions, list) else []
    return _dedupe_symbols(
        sub.get("symbol") for sub in subscriptions if isinstance(sub, dict)
    )


def _dedupe_symbols(values: object) -> list[str]:
    """去重并保持顺序；忽略空值/非字符串，避免把脏数据放大到响应。"""
    if not isinstance(values, (list, tuple, set)):
        return []
    out: list[str] = []
    for value in values:
        if not isinstance(value, str):
            continue
        symbol = value.strip()
        if symbol and symbol not in out:
            out.append(symbol)
    return out


def _instance_dict(
    row: StrategyInstance,
    strategy: Strategy,
    version: StrategyVersion | None,
    params: dict[str, Any] | None,
) -> dict[str, Any]:
    data = _instance_brief(row)
    data["strategy_id"] = strategy.strategy_id
    data["strategy_name"] = strategy.name or strategy.strategy_id
    data["code"] = (version.code if version else strategy.code) or ""
    data["params"] = dict(params or (version.params if version else {}))
    data["params_schema"] = (version.params_schema if version else strategy.params_schema) or {}
    return data


__all__ = [
    "ACTIVE_STATUSES",
    "ONLINE_STATUSES",
    "RISK_PARAMS_SCHEMA",
    "PERMISSION_ACCOUNT_ENV_UNKNOWN",
    "PERMISSION_LIVE_DISABLED",
    "PERMISSION_OWNER_MISSING",
    "PERMISSION_REVOKED_RULE",
    "PERMISSION_USER_DELETED",
    "PERMISSION_USER_DISABLED",
    "StrategyContractError",
    "add_version",
    "append_state_event",
    "create_instance",
    "create_strategy",
    "delete_strategy",
    "ensure_risk_limits_frozen",
    "delete_version",
    "get_active_instances",
    "get_instance_state",
    "get_instance_status",
    "get_strategy",
    "heartbeat",
    "list_instance_events",
    "list_instances",
    "list_logs",
    "list_permission_revoked_owners",
    "list_strategies",
    "load_runtime_payload",
    "log_message",
    "owner_exists",
    "parse_subscriptions",
    "record_audit",
    "record_risk_event",
    "seed_default_strategy",
    "set_instance_status",
    "set_symbol_phase",
    "set_symbol_reason",
    "start_instance",
    "start_strategy_instances",
    "stop_instance",
    "stop_strategy_instances",
    "switch_current_version",
    "stop_instances_by_owner",
]
