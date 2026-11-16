"""STRATEGY_PLAN / Strategy IR v1 契约公共设施。

只放两类内容：
1. 契约错误类型 ``StrategyContractViolation``：携带统一错误码与 JSON Pointer，
   路由层映射为 422 ``{code,message,path,context}``；
2. 两个契约共用的常量（周期、白名单、数量上限）与规范化/hash 工具。

本模块属于 domain 层：只依赖标准库与 ``common``，不访问 DB/网络/运行时。
"""

from __future__ import annotations

import hashlib
import json
from decimal import Decimal, InvalidOperation
from typing import Any, NoReturn

from ...common.errors import ValidationError

# 指标/评估可引用的数据周期（与 backend/data/bars 目录一致）。
SUPPORTED_TIMEFRAMES: tuple[str, ...] = ("1m", "3m", "5m", "15m", "30m", "60m", "4h", "day")
# v1 执行周期白名单：不大于最短评估周期，且 tick 执行时钟只支持分钟级。
EXECUTION_TIMEFRAMES: tuple[str, ...] = ("1m", "3m", "5m", "15m")
TIMEFRAME_MINUTES: dict[str, int] = {
    "1m": 1,
    "3m": 3,
    "5m": 5,
    "15m": 15,
    "30m": 30,
    "60m": 60,
    "4h": 240,
    "day": 1440,
}
EXECUTION_MODES: tuple[str, ...] = ("next_open",)
RULE_ID_PATTERN = r"^[a-z][a-z0-9_]{1,63}$"
MAX_RULES = 64
MAX_CONDITION_DEPTH = 8
MAX_CONDITION_NODES = 200
MAX_RULE_INDICATOR_REFS = 64
PLAN_SCHEMA_VERSION = 1
IR_SCHEMA_VERSION = 1
# 条件树白名单：不允许任意表达式/函数调用/eval。
CONDITION_OPS: tuple[str, ...] = ("AND", "OR", "NOT", "CMP")
CMP_OPS: tuple[str, ...] = ("GT", "GTE", "LT", "LTE", "EQ", "NE", "CROSS_OVER", "CROSS_UNDER")
OPERAND_KINDS: tuple[str, ...] = (
    "BAR_FIELD",
    "INDICATOR",
    "CONST",
    "PARAM",
    "POSITION",
    "VOLUME_RATIO",
)
INDICATOR_NAMES: tuple[str, ...] = ("sma", "ema", "atr", "rsi", "macd", "boll", "volume_ma")
BAR_FIELDS: tuple[str, ...] = ("open", "high", "low", "close", "volume")
POSITION_FIELDS: tuple[str, ...] = (
    "quantity",
    "net_direction",
    "unrealized_pct",
    "ownership_rule",
)
ACTION_TYPES: tuple[str, ...] = ("OPEN", "CLOSE", "CANCEL", "SET_PHASE", "SET_REASON", "NOOP")
TRADE_ACTION_TYPES: tuple[str, ...] = ("OPEN", "CLOSE", "CANCEL")
STOP_KINDS: tuple[str, ...] = ("ATR", "TICKS", "PERCENT", "FIXED")
# 止盈与止损同结构；RR 是唯一的加法：按止损距离 × ratio 推导，必须同时有 stop。
TAKE_PROFIT_KINDS: tuple[str, ...] = (*STOP_KINDS, "RR")
# 运行态空仓唯一表示：状态机 initial 必须为 FLAT，退出路径必须回到 FLAT；
# IDLE 只属于旧运行时/账号状态，不得出现在 IR 状态机（避免“空仓”有两种语义）。
FLAT_STATE = "FLAT"
FORBIDDEN_STATE_NAMES: tuple[str, ...] = ("IDLE",)


class StrategyContractViolation(ValidationError):
    """PLAN/IR 契约错误：``code`` 为设计 §8.4 的稳定错误码。

    ``path`` 是 JSON Pointer（如 ``/rules/0/conditions/args/1/left/tf``），
    前端据此定位字段；``context`` 只放可机读的补充信息，不回显内部堆栈。
    """

    def __init__(
        self,
        code: str,
        message: str,
        *,
        path: str | None = None,
        status_code: int = 422,
        **context: Any,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.path = path
        self.status_code = status_code
        self.context = dict(context)


def fail(
    code: str,
    message: str,
    path: str | None = None,
    **context: Any,
) -> NoReturn:
    """抛出契约错误（便于在深度校验函数里直接 return ``fail(...)``）。"""
    raise StrategyContractViolation(code, message, path=path, **context)


def canon_json(payload: Any) -> str:
    """规范化 JSON：键排序、紧凑分隔符、保留中文——用于稳定 hash。"""
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def sha256_hex(payload: Any) -> str:
    """规范化 JSON 的 sha256（64 位十六进制）。"""
    return hashlib.sha256(canon_json(payload).encode("utf-8")).hexdigest()


def is_int(value: object) -> bool:
    """bool 是 int 子类，JSON 契约里必须排除。"""
    return isinstance(value, int) and not isinstance(value, bool)


def as_decimal(value: object) -> Decimal | None:
    """契约数值 → Decimal；非数值/NaN/Infinity 返回 None（禁止 float 误差）。"""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    if isinstance(value, (int, float)):
        return Decimal(str(value))
    if isinstance(value, str):
        try:
            parsed = Decimal(value)
        except InvalidOperation:
            return None
        return parsed if parsed.is_finite() else None
    return None


def timeframe_minutes(value: str) -> int:
    """周期字符串 → 分钟数；调用方已保证 ``value`` 在支持集合内。"""
    return TIMEFRAME_MINUTES[value]


def json_pointer(base: str, part: str | int) -> str:
    """拼 JSON Pointer；``~``/``/`` 按 RFC 6901 转义。"""
    token = str(part).replace("~", "~0").replace("/", "~1")
    return f"{base}/{token}" if base else f"/{token}"


def expect_object(
    value: object,
    path: str,
    *,
    code: str,
    allowed: frozenset[str] | None = None,
) -> dict[str, Any]:
    """断言 JSON 对象；``allowed`` 非空时执行 additionalProperties=false。"""
    if not isinstance(value, dict):
        fail(code, "必须是 JSON 对象", path)
    obj = dict(value)
    if allowed is not None:
        extra = sorted(set(obj) - allowed)
        if extra:
            fail(
                code,
                f"不支持的字段：{', '.join(extra)}",
                json_pointer(path, extra[0]),
                extra=extra,
            )
    return obj


def require_keys(obj: dict[str, Any], keys: tuple[str, ...], path: str, *, code: str) -> None:
    """断言必填键存在（空值由字段级校验另行判断）。"""
    for key in keys:
        if key not in obj:
            fail(code, f"缺少必填字段 {key}", json_pointer(path, key))


def expect_array(
    value: object,
    path: str,
    *,
    code: str,
    min_length: int = 0,
    max_length: int | None = None,
) -> list[Any]:
    if not isinstance(value, list):
        fail(code, "必须是数组", path)
    if len(value) < min_length:
        fail(code, f"数组长度不能小于 {min_length}", path)
    if max_length is not None and len(value) > max_length:
        fail(code, f"数组长度不能大于 {max_length}", path)
    return list(value)


def expect_string(
    value: object,
    path: str,
    *,
    code: str,
    allow_empty: bool = False,
    max_length: int | None = None,
) -> str:
    if not isinstance(value, str):
        fail(code, "必须是字符串", path)
    text = value.strip()
    if not text and not allow_empty:
        fail(code, "不能为空", path)
    if max_length is not None and len(text) > max_length:
        fail(code, f"长度不能超过 {max_length}", path)
    return text


def expect_bool(value: object, path: str, *, code: str) -> bool:
    if not isinstance(value, bool):
        fail(code, "必须是布尔值", path)
    return value


def expect_int(
    value: object,
    path: str,
    *,
    code: str,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        fail(code, "必须是整数", path)
    number = value
    if minimum is not None and number < minimum:
        fail(code, f"不能小于 {minimum}", path)
    if maximum is not None and number > maximum:
        fail(code, f"不能大于 {maximum}", path)
    return number
