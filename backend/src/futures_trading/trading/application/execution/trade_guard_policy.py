"""交易保护策略与共享契约：配置/模式/合约校验/异常/协议（不访问 DB）。

运行时门禁在 ``trade_guard`` + ``trade_guard_cancel``；管理面在 ``trade_guard_admin``。
本模块只依赖 kernel 与订单契约，纯函数便于单测与复用。
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol

from ....common.instrument import Instrument
from ....common.instrument_registry import get_instrument
from ....common.order_contract import PriceType
from ....common.order_dto import OrderCommand

# 保护配置默认值（可配置，非监管法定数字）。
DEFAULT_CONFIG: dict[str, int] = {
    "max_order_lots": 1000,
    "orders_per_sec_warn": 10,
    "orders_per_sec_block": 20,
    "orders_per_day_warn": 1000,
    "orders_per_day_block": 5000,
    "cancels_per_sec_warn": 10,
    "cancels_per_sec_block": 20,
    "cancels_per_day_warn": 1000,
    "cancels_per_day_block": 5000,
    "duplicate_window_seconds": 10,
    "duplicate_warn": 3,
    "duplicate_block": 20,
}
CONFIG_INT_FIELDS: tuple[str, ...] = tuple(DEFAULT_CONFIG)

MODE_ACTIVE = "ACTIVE"
MODE_SUSPEND_OPEN = "SUSPEND_OPEN"
MODE_HALT_ALL = "HALT_ALL"
VALID_MODES: tuple[str, ...] = (MODE_ACTIVE, MODE_SUSPEND_OPEN, MODE_HALT_ALL)
_MODE_RANK: dict[str, int] = {MODE_ACTIVE: 0, MODE_SUSPEND_OPEN: 1, MODE_HALT_ALL: 2}

ACTION_ORDER = "ORDER"
ACTION_CANCEL = "CANCEL"
INCLUDED_ATTEMPT_STATUSES: tuple[str, ...] = ("PENDING", "SUBMITTED", "UNKNOWN")

RISK_RULE_BLOCK = "TRADE_GUARD_BLOCK"
RISK_RULE_WARN = "TRADE_GUARD_WARN"
RISK_RULE_CANCEL_FAILED = "TRADE_GUARD_CANCEL_FAILED"
TRADE_GUARD_RISK_RULES: tuple[str, ...] = (RISK_RULE_BLOCK, RISK_RULE_WARN, RISK_RULE_CANCEL_FAILED)

AUDIT_CONTROL_SET = "trade_guard.control.set"
AUDIT_BATCH_CANCEL = "trade_guard.batch_cancel"
AUDIT_CANCEL_RECORD_FAILED = "trade_guard.cancel.record_failed"

CONTRACT_PATTERN = re.compile(r"^(?P<symbol>[A-Za-z]{1,4})(?P<digits>\d{3,4})$")
# pg_advisory_xact_lock(namespace, account_id)：同一账号的计数+插入串行化。
ADVISORY_LOCK_NAMESPACE = 0x54524744

NowProvider = Callable[[], datetime]


class TradeGuardConfigError(ValueError):
    """交易保护配置无效（中文原因可直接返回 API）。"""


class TradeGuardBlocked(RuntimeError):
    """交易保护拒绝：稳定 code + 可读中文 message（HTTP 409/422 映射）。"""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        http_status: int = 409,
        context: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status
        self.context = dict(context or {})

    def to_detail(self) -> dict[str, Any]:
        """转为 FastAPI ``HTTPException.detail`` 对象。"""
        detail: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.context:
            detail["context"] = self.context
        return detail

    def __str__(self) -> str:
        return f"{self.message}（{self.code}）"


class TradeGuardPort(Protocol):
    """ExecutionService 依赖的异步门禁协议（真实实现为 TradeGuardService）。"""

    async def before_order(self, command: OrderCommand, *, attempt_key: str | None = None) -> str: ...

    async def precheck_order(self, command: OrderCommand, *, attempt_key: str | None = None) -> None: ...

    async def before_cancel(
        self,
        order_id: str,
        *,
        attempt_key: str | None = None,
        account_id: int | None = None,
        source: str = "cancel",
        actor: str = "",
        reason: str | None = None,
    ) -> str | None: ...

    async def mark_submitted(self, attempt_id: str, *, action: str = ACTION_ORDER) -> None: ...

    async def mark_unknown(self, attempt_id: str, *, error: str = "", action: str = ACTION_ORDER) -> None: ...


def normalize_config(raw: object) -> dict[str, int]:
    """校验并归一化保护配置（缺省字段用默认值；未知字段拒绝）。"""
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise TradeGuardConfigError("config 必须为 JSON 对象")
    unknown = sorted(str(key) for key in raw if key not in DEFAULT_CONFIG)
    if unknown:
        raise TradeGuardConfigError("未知配置项：" + "、".join(unknown))
    merged = {**DEFAULT_CONFIG, **raw}
    out: dict[str, int] = {}
    for key in CONFIG_INT_FIELDS:
        value = merged[key]
        if isinstance(value, bool) or not isinstance(value, int):
            raise TradeGuardConfigError(f"{key} 必须为正整数")
        if value <= 0:
            raise TradeGuardConfigError(f"{key} 必须为正整数")
        out[key] = value
    for prefix in ("orders_per_sec", "orders_per_day", "cancels_per_sec", "cancels_per_day"):
        warn_key = f"{prefix}_warn"
        block_key = f"{prefix}_block"
        if out[warn_key] > out[block_key]:
            raise TradeGuardConfigError(f"{warn_key} 不能大于 {block_key}")
    if out["duplicate_warn"] > out["duplicate_block"]:
        raise TradeGuardConfigError("duplicate_warn 不能大于 duplicate_block")
    return out


def effective_mode(global_mode: str | None, account_mode: str | None) -> str:
    """取全局/账号较严模式；缺失按 ACTIVE；非法值抛 ValueError。"""
    modes = [mode for mode in (global_mode, account_mode) if mode is not None]
    for mode in modes:
        if mode not in _MODE_RANK:
            raise ValueError(f"非法交易保护模式：{mode}")
    if not modes:
        return MODE_ACTIVE
    return max(modes, key=lambda mode: _MODE_RANK[mode])


def strictest_effective_mode(global_mode: str | None, account_mode: str | None) -> str:
    """状态展示用：非法控制值按最严格的 HALT_ALL 展示（运行门禁另行拒绝）。"""
    try:
        return effective_mode(global_mode, account_mode)
    except ValueError:
        return MODE_HALT_ALL


def infer_order_source(command: OrderCommand) -> str:
    """从 OrderCommand 特征推断尝试来源（manual/strategy/protective/roll/manual_close/chase）。"""
    round_id = str(command.round_id or "")
    if round_id.startswith("rollr"):
        return "roll"
    if str(command.instance_id) == "manual":
        return "manual_close" if round_id else "manual"
    if command.quote_source:
        return "protective"
    if round_id:
        return "chase"
    return "strategy"


def order_id_for_command(command: OrderCommand) -> str:
    """与 CTP 适配器一致的订单号公式（仅用于审计关联，不修改订单）。"""
    return f"{command.instance_id}-{command.idempotency_key}"


def order_attempt_id(command: OrderCommand, attempt_key: str | None = None) -> str:
    """确定性订单尝试键：账号 + 幂等键（outbox/signal/round）或显式 attempt_key。"""
    raw = attempt_key or command.idempotency_key
    account = str(command.account_id) if command.account_id is not None else "none"
    return f"ORDER:{account}:{raw}"


def cancel_attempt_id(account_id: int | None, attempt_key: str | None, order_id: str) -> str:
    """确定性撤单尝试键：账号 + 来源幂等键（缺省退回订单号）。"""
    raw = attempt_key or f"cancel:{order_id}"
    account = str(account_id) if account_id is not None else "none"
    return f"CANCEL:{account}:{raw}"


def validate_instruction(command: OrderCommand, config: dict[str, int]) -> Instrument:
    """校验最终 OrderCommand：合约格式/月份/前缀=品种/注册/tick/单笔最大手数。"""
    contract = str(command.contract or "")
    match = CONTRACT_PATTERN.fullmatch(contract)
    if match is None:
        raise TradeGuardBlocked(
            "CONTRACT_CODE_INVALID",
            f"交易保护：合约代码格式非法：{contract or '（空）'}（应为 1-4 位字母 + 3-4 位数字）",
            http_status=422,
            context={"contract": contract},
        )
    symbol = match.group("symbol")
    digits = match.group("digits")
    month = int(digits[-2:])
    if month < 1 or month > 12:
        raise TradeGuardBlocked(
            "CONTRACT_MONTH_INVALID",
            f"交易保护：合约月份非法（应为 01-12）：{contract}",
            http_status=422,
            context={"contract": contract, "month_suffix": digits[-2:]},
        )
    command_symbol = str(command.symbol or "")
    if command_symbol != symbol:
        raise TradeGuardBlocked(
            "CONTRACT_SYMBOL_MISMATCH",
            f"交易保护：合约代码前缀与品种不匹配（contract={contract}, symbol={command_symbol or '（空）'}）",
            http_status=422,
            context={"contract": contract, "symbol": command_symbol},
        )
    try:
        instrument = get_instrument(symbol)
    except Exception as exc:
        raise TradeGuardBlocked(
            "CONTRACT_NOT_REGISTERED",
            f"交易保护：品种未注册，不可交易：{symbol}",
            http_status=422,
            context={"symbol": symbol, "contract": contract},
        ) from exc
    try:
        qty = Decimal(command.quantity)
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise TradeGuardBlocked(
            "ORDER_QUANTITY_INVALID",
            "交易保护：报单手数非法",
            http_status=422,
            context={"quantity": str(command.quantity)},
        ) from exc
    if not qty.is_finite() or qty <= 0 or qty != qty.to_integral_value():
        raise TradeGuardBlocked(
            "ORDER_QUANTITY_INVALID",
            "交易保护：报单手数必须为正整数",
            http_status=422,
            context={"quantity": str(command.quantity)},
        )
    max_lots = Decimal(config["max_order_lots"])
    if qty > max_lots:
        raise TradeGuardBlocked(
            "ORDER_LOTS_EXCEEDED",
            f"交易保护：单笔手数 {qty} 超过上限 {config['max_order_lots']} 手",
            http_status=422,
            context={"quantity": str(qty), "max_order_lots": config["max_order_lots"]},
        )
    price_type = str(command.price_type)
    if price_type == str(PriceType.LIMIT):
        if command.limit_price is None:
            raise TradeGuardBlocked(
                "LIMIT_PRICE_REQUIRED",
                "交易保护：限价单必须提供有效限价",
                http_status=422,
                context={"contract": contract},
            )
        try:
            price = Decimal(command.limit_price)
        except (InvalidOperation, TypeError, ValueError) as exc:
            raise TradeGuardBlocked(
                "LIMIT_PRICE_INVALID",
                "交易保护：限价非法",
                http_status=422,
                context={"limit_price": str(command.limit_price)},
            ) from exc
        if not price.is_finite() or price <= 0:
            raise TradeGuardBlocked(
                "LIMIT_PRICE_INVALID",
                "交易保护：限价必须为正数",
                http_status=422,
                context={"limit_price": str(command.limit_price)},
            )
        tick = Decimal(instrument.tick_size)
        if not tick.is_finite() or tick <= 0:
            raise TradeGuardBlocked(
                "INSTRUMENT_TICK_INVALID",
                f"交易保护：品种 {symbol} 最小变动价位配置无效",
                http_status=422,
                context={"symbol": symbol},
            )
        if price % tick != 0:
            raise TradeGuardBlocked(
                "LIMIT_PRICE_TICK_INVALID",
                f"交易保护：限价 {price} 不是最小变动价位 {tick} 的整数倍",
                http_status=422,
                context={"price": str(price), "tick_size": str(tick), "contract": contract},
            )
    elif price_type != str(PriceType.MARKET):
        raise TradeGuardBlocked(
            "PRICE_TYPE_INVALID",
            f"交易保护：不支持的报单价格类型：{price_type}",
            http_status=422,
            context={"price_type": price_type},
        )
    return instrument


def _json_safe(value: Any) -> Any:
    """把 context/detail 转成 JSONB 可序列化结构（Decimal/datetime 等转字符串）。"""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_safe(item) for item in value]
    return str(value)


def _exchange_value(instrument: Instrument) -> str:
    return str(instrument.exchange.value)


@dataclass(frozen=True)
class _OrderDecision:
    attempt_id: str | None = None
    blocked: TradeGuardBlocked | None = None


@dataclass(frozen=True)
class _ThresholdMetric:
    key: str
    existing: int
    warn: int
    block: int
    code_prefix: str
    label: str
    unit: str
    window_seconds: int | None = None
    signature: dict[str, Any] | None = None
