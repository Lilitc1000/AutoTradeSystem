"""策略契约 schema 校验纯函数（G-01-E3-B1）。

从 ``strategy_service`` 下沉的契约错误、参数 schema 校验与模板参数合并；
零 I/O、零 DB/Redis 访问，供契约准备与创建/版本用例共用。
"""

from __future__ import annotations

import copy
from typing import Any

from .....common.errors import ValidationError
from .. import default_strategies as default_strategies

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


def reserve_risk_schema(
    params_schema: dict[str, Any] | None,
) -> tuple[dict[str, Any], bool]:
    """覆盖 ``params_schema.risk`` 为只读保留 schema；返回 (schema, 是否覆盖用户定义)。"""
    schema = dict(params_schema or {})
    existing = schema.get("risk")
    overridden = "risk" in schema and existing != RISK_PARAMS_SCHEMA["risk"]
    schema["risk"] = copy.deepcopy(RISK_PARAMS_SCHEMA["risk"])
    return schema, overridden


def validate_schema_labels(params_schema: dict[str, Any]) -> None:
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


def param_type(field: dict[str, Any]) -> str:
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


def enum_token(value: Any) -> str:
    """枚举值比较口径：布尔转小写字符串，其余 ``str``（前端 Select 会把布尔转字符串）。"""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def enum_values(field: dict[str, Any]) -> set[str]:
    """收集 schema 枚举可选值；兼容 ``options``/``enum``/``choices`` 三种写法。"""
    raw = field.get("options")
    if raw is None:
        raw = field.get("enum")
    if raw is None:
        raw = field.get("choices")
    values: set[str] = set()
    if isinstance(raw, dict):
        # 前端 ``normalizeParamOptions`` 对 `{key: label}` 取 key 作为值。
        values.update(enum_token(key) for key in raw)
    elif isinstance(raw, (list, tuple)):
        for item in raw:
            if isinstance(item, dict):
                option = item.get("value", item.get("key"))
                if option is not None:
                    values.add(enum_token(option))
            elif item is not None:
                values.add(enum_token(item))
    return values


def param_bound(field: dict[str, Any], primary: str, alias: str) -> Any:
    value = field.get(primary)
    return field.get(alias) if value is None else value


def param_value_error(field: dict[str, Any], value: Any) -> str | None:
    """按模板 schema 校验单个参数值；返回中文原因，``None`` = 通过。"""
    kind = param_type(field)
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
        options = enum_values(field)
        if not options:
            return "枚举未定义可选值"
        if enum_token(value) not in options:
            return "取值不在可选范围"
    elif not isinstance(value, str):
        return "必须是文本"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        minimum = param_bound(field, "min", "minimum")
        maximum = param_bound(field, "max", "maximum")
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


def merge_template_params(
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
        reason = param_value_error(field, merged[key])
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


__all__ = [
    "RISK_PARAMS_SCHEMA",
    "StrategyContractError",
    "enum_token",
    "enum_values",
    "merge_template_params",
    "param_bound",
    "param_type",
    "param_value_error",
    "reserve_risk_schema",
    "validate_schema_labels",
]
