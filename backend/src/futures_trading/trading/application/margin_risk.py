"""R-10 策略级保证金风控：配置解析、启动冻结与出口评估。

设计依据 `docs/features/wave-12-scene.md §8.2`（INV-R10-1..16）：

- 配置属于策略版本 ``strategy_versions.params["risk"]``，不新增独立风控表；
- 启动时冻结到 ``strategy_instances.risk_limits``，运行期只读冻结值；
- 分母恒为实例 ``capital_slice``；分子 = 现有持仓 + 在途 OPEN 剩余 + 本次 OPEN；
- 单品种按 ``symbol`` 跨合约聚合、多空双边累加；平仓/保护单/策略 PENDING 不计入；
- 任一输入缺失/过期/非法即拒绝（``R10_DATA_UNAVAILABLE``），绝不按 0 放行；
- 比较用未量化 ``Decimal``，严格大于上限才拒绝（等于上限通过）。

本模块只做配置/计算与只读查询，不写审计、不发状态；拒绝落库与发布由
``processes/trade_gateway.py`` 的出口守卫完成（唯一守卫点）。
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ...common.errors import ValidationError
from ...common.instrument_registry import get_instrument
from ...common.types import ZERO
from ..domain.model.order import Offset, PriceType
from ..infrastructure.persistence.models import Order, StrategyInstance, Trade
from .dtos import OrderCommand
from .projections import DerivedPosition, project_trades

logger = logging.getLogger(__name__)

# §8.2.2：默认上限（用户 2026-11-11 确认 30%/90%）；策略版本可覆盖。
DEFAULT_MAX_SYMBOL_MARGIN_PCT = Decimal("0.30")
DEFAULT_MAX_TOTAL_MARGIN_PCT = Decimal("0.90")
RISK_KEYS = ("max_symbol_margin_pct", "max_total_margin_pct")
MAX_RISK_DECIMALS = 6
# 与保护单同一行情新鲜度口径（§8.2.4 / §8.1.6）。
R10_TICK_MAX_AGE_SECONDS = 120.0
# 出口拒绝错误码（同时写 risk_events.rule）。
RISK_CONFIG_INVALID = "RISK_CONFIG_INVALID"
R10_SYMBOL_MARGIN = "R10_SYMBOL_MARGIN"
R10_TOTAL_MARGIN = "R10_TOTAL_MARGIN"
R10_DATA_UNAVAILABLE = "R10_DATA_UNAVAILABLE"
R10_AUDIT_ACTION = "strategy.order.risk_rejected"
# 出口守卫只看策略实例 OPEN；手工单不适用（§8.4.2）。
MANUAL_INSTANCE_IDS = ("", "manual")
OPEN_ORDER_STATUSES = ("PENDING", "SUBMITTED", "PARTIAL")
_QUANT_6 = Decimal("0.000001")


class RiskConfigError(ValidationError):
    """``params.risk`` 非法（保存/启动统一 422 ``RISK_CONFIG_INVALID``）。

    版本不落库、实例不启动（INV-R10-13）。
    """

    code = RISK_CONFIG_INVALID

    def __init__(self, message: str, **context: object) -> None:
        super().__init__(message)
        self.message = message
        self.context = dict(context)


class RiskDataUnavailable(Exception):
    """出口评估输入缺失/过期/非法（fail-closed，拒绝 OPEN）。"""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class RiskConfig:
    """版本 ``params.risk`` 的生效配置（None = 显式关闭该维度）。"""

    max_symbol_margin_pct: Decimal | None
    max_total_margin_pct: Decimal | None
    source: str  # "version" | "default"
    defaults_applied: bool


@dataclass(frozen=True)
class FrozenLimits:
    """实例启动时冻结的生效上限。"""

    max_symbol_margin_pct: Decimal | None
    max_total_margin_pct: Decimal | None
    source_version: int | None
    frozen_at: str | None


@dataclass(frozen=True)
class MarginDenial:
    """出口 R-10 拒绝：错误码 + 用户文案 + 可入库审计明细。"""

    error_code: str
    message: str
    detail: dict[str, Any]


def _positive_finite(value: object, *, field: str) -> Decimal:
    """参与计算的 Decimal 必须有限且 > 0；NaN/Infinity/0/负值一律 fail-closed。"""
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise RiskDataUnavailable(f"{field}非法") from exc
    if not parsed.is_finite() or parsed <= ZERO:
        raise RiskDataUnavailable(f"{field}非法")
    return parsed


def _non_negative_finite(value: object, *, field: str) -> Decimal:
    """累计量（如 filled_quantity）必须有限且 >= 0。"""
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise RiskDataUnavailable(f"{field}非法") from exc
    if not parsed.is_finite() or parsed < ZERO:
        raise RiskDataUnavailable(f"{field}非法")
    return parsed


def _plain(value: Decimal) -> str:
    """Decimal → 无科学计数法的普通字符串（审计/文案用）。"""
    text = format(Decimal(value), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _quantize(value: Decimal) -> str:
    """展示/审计量化到 6 位小数（§8.2.3）。"""
    return _plain(Decimal(value).quantize(_QUANT_6, rounding=ROUND_HALF_UP))


def _parse_limit(raw: object, *, key: str) -> Decimal | None:
    """单个上限值：null=关闭；十进制 → (0, 1] 且最多 6 位小数。"""
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise RiskConfigError(f"{key} 必须是十进制比例或 null", field=key)
    if isinstance(raw, float):
        # JSON 数字经 Python float 会丢精度；转字符串后仍按十进制校验。
        text = repr(raw)
    elif isinstance(raw, (str, int, Decimal)):
        text = str(raw).strip()
    else:
        raise RiskConfigError(f"{key} 必须是十进制比例或 null", field=key)
    if not text:
        raise RiskConfigError(f"{key} 不能为空字符串", field=key)
    try:
        value = Decimal(text)
    except (InvalidOperation, ValueError) as exc:
        raise RiskConfigError(f"{key} 不是合法数字", field=key) from exc
    if not value.is_finite():
        raise RiskConfigError(f"{key} 必须是有限数字", field=key)
    if not ZERO < value <= Decimal("1"):
        raise RiskConfigError(f"{key} 必须在 (0, 1] 区间", field=key)
    exponent = value.as_tuple().exponent
    if not isinstance(exponent, int) or exponent < -MAX_RISK_DECIMALS:
        raise RiskConfigError(f"{key} 最多 {MAX_RISK_DECIMALS} 位小数", field=key)
    return value


def parse_risk_config(params: Mapping[str, Any] | None) -> RiskConfig:
    """解析版本参数里的 ``risk`` 命名空间（键缺失=默认，null=关闭）。"""
    params = params or {}
    raw = params.get("risk")
    if raw is None:
        return RiskConfig(
            DEFAULT_MAX_SYMBOL_MARGIN_PCT,
            DEFAULT_MAX_TOTAL_MARGIN_PCT,
            source="default",
            defaults_applied=True,
        )
    if not isinstance(raw, Mapping):
        raise RiskConfigError("params.risk 必须是对象")
    unknown = set(raw) - set(RISK_KEYS)
    if unknown:
        raise RiskConfigError(
            f"params.risk 含未知键: {', '.join(sorted(str(key) for key in unknown))}",
            unknown=sorted(str(key) for key in unknown),
        )
    defaults_applied = any(key not in raw for key in RISK_KEYS)
    return RiskConfig(
        max_symbol_margin_pct=_parse_or_default(
            raw, RISK_KEYS[0], DEFAULT_MAX_SYMBOL_MARGIN_PCT
        ),
        max_total_margin_pct=_parse_or_default(
            raw, RISK_KEYS[1], DEFAULT_MAX_TOTAL_MARGIN_PCT
        ),
        source="version",
        defaults_applied=defaults_applied,
    )


def _parse_or_default(raw: Mapping[str, Any], key: str, default: Decimal) -> Decimal | None:
    if key not in raw:
        return default
    return _parse_limit(raw.get(key), key=key)


def freeze_risk_limits(
    config: RiskConfig, *, version: int | None, now: datetime | None = None
) -> dict[str, Any]:
    """实例启动时写入 ``strategy_instances.risk_limits`` 的快照（§8.2.2）。"""
    frozen_at = (now or datetime.now().astimezone()).isoformat()
    return {
        "max_symbol_margin_pct": (
            _plain(config.max_symbol_margin_pct)
            if config.max_symbol_margin_pct is not None
            else None
        ),
        "max_total_margin_pct": (
            _plain(config.max_total_margin_pct)
            if config.max_total_margin_pct is not None
            else None
        ),
        "source_version": version,
        "defaults_applied": config.defaults_applied,
        "frozen_at": frozen_at,
    }


def describe_risk(params: Mapping[str, Any] | None) -> tuple[dict[str, str | None], str]:
    """策略详情用：生效值 + 来源。历史非法配置降级为默认展示（运行/启动仍 fail-closed）。"""
    try:
        config = parse_risk_config(params)
    except RiskConfigError as exc:
        logger.warning("策略版本 params.risk 非法，详情按默认展示: %s", exc)
        config = parse_risk_config({})
    return (
        {
            "max_symbol_margin_pct": (
                _plain(config.max_symbol_margin_pct)
                if config.max_symbol_margin_pct is not None
                else None
            ),
            "max_total_margin_pct": (
                _plain(config.max_total_margin_pct)
                if config.max_total_margin_pct is not None
                else None
            ),
        },
        config.source,
    )


def parse_frozen_limits(raw: object) -> FrozenLimits:
    """读取实例冻结配置；缺失/非法一律 fail-closed（INV-R10-8）。"""
    if not isinstance(raw, Mapping):
        raise RiskDataUnavailable("实例风控配置未冻结")
    if any(key not in raw for key in RISK_KEYS):
        raise RiskDataUnavailable("实例风控配置缺少上限字段")
    try:
        symbol_limit = _parse_limit(raw.get(RISK_KEYS[0]), key=RISK_KEYS[0])
        total_limit = _parse_limit(raw.get(RISK_KEYS[1]), key=RISK_KEYS[1])
    except RiskConfigError as exc:
        raise RiskDataUnavailable(f"实例风控配置非法: {exc.message}") from exc
    source_version = raw.get("source_version")
    frozen_at = raw.get("frozen_at")
    return FrozenLimits(
        max_symbol_margin_pct=symbol_limit,
        max_total_margin_pct=total_limit,
        source_version=int(source_version) if isinstance(source_version, int) else None,
        frozen_at=str(frozen_at) if frozen_at else None,
    )


def _symbol_of(contract: str) -> str:
    """合约代码 → 品种符号（rb2601 → rb）。"""
    return "".join(ch for ch in contract if not ch.isdigit())


def _normalize_contract(contract: str) -> str:
    value = str(contract).strip()
    return value.split(".")[-1] if "." in value else value


def _instrument_meta(symbol: str) -> tuple[Decimal, Decimal]:
    """乘数/保证金率（注册表近似值，§8.5 F-B1-6）；缺失/非法即不可用。"""
    if not symbol:
        raise RiskDataUnavailable("品种符号缺失")
    try:
        instrument = get_instrument(symbol)
    except (KeyError, ValidationError) as exc:
        raise RiskDataUnavailable(f"品种 {symbol} 无乘数/保证金率元数据") from exc
    multiplier = _positive_finite(
        instrument.multiplier, field=f"品种 {symbol} 乘数"
    )
    margin_rate = _positive_finite(
        instrument.margin_rate, field=f"品种 {symbol} 保证金率"
    )
    if margin_rate > Decimal("1"):
        raise RiskDataUnavailable(f"品种 {symbol} 保证金率非法")
    return multiplier, margin_rate


def _margin(
    price: Decimal, quantity: Decimal, multiplier: Decimal, margin_rate: Decimal
) -> Decimal:
    value = price * multiplier * margin_rate * quantity
    if not value.is_finite() or value <= ZERO:
        raise RiskDataUnavailable("保证金计算结果非法")
    return value


def _quote_last(
    payload: Mapping[str, Any] | None,
    *,
    symbol: str,
    contract: str,
    main_contract: Callable[[str], str],
    now: datetime,
) -> Decimal:
    """行情快照最新价：缺失/过期/合约不可确认一律不可用（INV-R10-16）。

    payload 由出口按账号环境经 ``QuoteSnapshotReader`` 注入：LIVE 只可能是本账号
    CTP 快照，SIM 可能是 TQ 或整体切换后的 CTP；本函数不关心来源，只做判定。
    """
    if payload is None:
        raise RiskDataUnavailable("行情快照缺失")
    try:
        ts = datetime.fromisoformat(str(payload.get("ts")))
    except (TypeError, ValueError) as exc:
        raise RiskDataUnavailable("行情时间不可解析") from exc
    if ts.tzinfo is not None:
        ts = ts.astimezone().replace(tzinfo=None)
    if abs((now - ts).total_seconds()) > R10_TICK_MAX_AGE_SECONDS:
        raise RiskDataUnavailable("行情快照过期")
    seen = str(payload.get("contract") or "").strip()
    if seen:
        if _normalize_contract(seen) != _normalize_contract(contract):
            raise RiskDataUnavailable("行情合约与委托合约不一致")
    else:
        resolved = _normalize_contract(main_contract(symbol)) if symbol else ""
        if not resolved or _normalize_contract(contract) != resolved:
            raise RiskDataUnavailable("行情合约不可确认")
    try:
        last = Decimal(str(payload.get("last") or "0"))
    except (InvalidOperation, ValueError) as exc:
        raise RiskDataUnavailable("行情最新价不可解析") from exc
    return _positive_finite(last, field="行情最新价")


def _order_price(
    order: Order,
    *,
    symbol: str,
    contract: str,
    quote_payload: Callable[[str, str], Mapping[str, Any] | None],
    main_contract: Callable[[str], str],
    now: datetime,
) -> tuple[Decimal, str]:
    if str(order.price_type) == PriceType.LIMIT.value:
        if order.limit_price is None:
            raise RiskDataUnavailable(f"在途订单 {order.order_id} 缺少限价")
        return (
            _positive_finite(
                order.limit_price, field=f"在途订单 {order.order_id} 限价"
            ),
            "limit_price",
        )
    last = _quote_last(
        quote_payload(symbol, contract), symbol=symbol, contract=contract,
        main_contract=main_contract, now=now,
    )
    return last, "quote"


def _detail(
    *,
    command: OrderCommand,
    symbol: str,
    price: Decimal,
    price_source: str,
    multiplier: Decimal,
    margin_rate: Decimal,
    denominator: Decimal,
    symbol_before: Decimal,
    symbol_after: Decimal,
    total_before: Decimal,
    total_after: Decimal,
    limits: FrozenLimits,
    result: str,
) -> dict[str, Any]:
    """拒绝审计明细（§8.2.6）：全部 Decimal 转字符串，JSONB 可序列化。"""
    return {
        "instance_id": command.instance_id,
        "account_id": command.account_id,
        "symbol": symbol,
        "contract": command.contract,
        "offset": str(command.offset),
        "quantity": _plain(Decimal(command.quantity)),
        "price": _quantize(price),
        "price_source": price_source,
        "multiplier": _plain(multiplier),
        "margin_rate": _plain(margin_rate),
        "denominator": _quantize(denominator),
        "symbol_margin_before": _quantize(symbol_before),
        "symbol_margin_after": _quantize(symbol_after),
        "total_margin_before": _quantize(total_before),
        "total_margin_after": _quantize(total_after),
        "symbol_ratio": _quantize(symbol_after / denominator),
        "total_ratio": _quantize(total_after / denominator),
        "limits": {
            "max_symbol_margin_pct": (
                _plain(limits.max_symbol_margin_pct)
                if limits.max_symbol_margin_pct is not None
                else None
            ),
            "max_total_margin_pct": (
                _plain(limits.max_total_margin_pct)
                if limits.max_total_margin_pct is not None
                else None
            ),
        },
        "source_version": limits.source_version,
        "risk_limits_frozen_at": limits.frozen_at,
        "result": result,
    }


async def evaluate_open_margin(
    command: OrderCommand,
    session: AsyncSession,
    *,
    quote_payload: Callable[[str, str], Mapping[str, Any] | None],
    main_contract: Callable[[str], str],
    now: datetime | None = None,
) -> MarginDenial | None:
    """评估策略 OPEN 委托；返回拒绝原因，``None`` 表示放行。

    手工单/平仓/保护单不适用（返回 None）；输入缺失/过期/非法抛
    ``RiskDataUnavailable``，由出口统一转 ``R10_DATA_UNAVAILABLE`` 拒绝。
    """
    if command.instance_id in MANUAL_INSTANCE_IDS:
        return None
    if str(command.offset) != Offset.OPEN.value:
        return None

    instance = (
        await session.execute(
            select(StrategyInstance).where(
                StrategyInstance.instance_id == command.instance_id
            )
        )
    ).scalar_one_or_none()
    if instance is None or instance.owner_id is None:
        raise RiskDataUnavailable("策略实例不存在或缺少归属")
    limits = parse_frozen_limits(instance.risk_limits)
    denominator = _positive_finite(instance.capital_slice, field="实例资金切片")
    if limits.max_symbol_margin_pct is None and limits.max_total_margin_pct is None:
        # 两个维度都显式关闭：无需读取持仓/行情（INV-R10-14 可区分默认与关闭）。
        return None

    symbol = (command.symbol or _symbol_of(command.contract)).strip()
    if not symbol:
        raise RiskDataUnavailable("委托品种缺失")
    now = now or datetime.now()

    trade_stmt = (
        select(Trade, Order)
        .join(Order, Trade.order_pk == Order.id)
        .where(Order.instance_id == command.instance_id)
    )
    if command.account_id is not None:
        trade_stmt = trade_stmt.where(Order.account_id == command.account_id)
    trade_rows = (await session.execute(trade_stmt)).all()
    projection = project_trades(
        [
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
            for trade, order in trade_rows
        ]
    )
    # INV-R10-8：先校验持仓数量有限性，再判断零仓；不能用 ``quantity > 0``
    # 直接把 NaN（比较恒 False）与 0 混在一起静默丢弃。
    positions: list[DerivedPosition] = []
    for position in projection.positions:
        if position.instance_id != command.instance_id:
            continue
        quantity = _non_negative_finite(
            position.quantity, field=f"持仓 {position.contract} 数量"
        )
        if quantity == ZERO:
            continue
        positions.append(position)

    order_stmt = select(Order).where(
        Order.instance_id == command.instance_id,
        Order.offset == Offset.OPEN.value,
        Order.status.in_(OPEN_ORDER_STATUSES),
    )
    if command.account_id is not None:
        order_stmt = order_stmt.where(Order.account_id == command.account_id)
    open_orders = list((await session.execute(order_stmt)).scalars().all())

    symbol_before = ZERO
    total_before = ZERO

    def _accumulate(
        position_symbol: str, price: Decimal, quantity: Decimal
    ) -> None:
        nonlocal symbol_before, total_before
        multiplier, margin_rate = _instrument_meta(position_symbol)
        margin = _margin(price, quantity, multiplier, margin_rate)
        total_before += margin
        if position_symbol == symbol:
            symbol_before += margin

    for position in positions:
        position_symbol = (position.symbol or _symbol_of(position.contract)).strip()
        if position.avg_price is None:
            raise RiskDataUnavailable(f"持仓 {position.contract} 缺少均价")
        _accumulate(
            position_symbol,
            _positive_finite(
                position.avg_price, field=f"持仓 {position.contract} 均价"
            ),
            _positive_finite(
                position.quantity, field=f"持仓 {position.contract} 数量"
            ),
        )

    for order in open_orders:
        total_quantity = _positive_finite(
            order.quantity, field=f"在途订单 {order.order_id} 数量"
        )
        filled_quantity = _non_negative_finite(
            order.filled_quantity, field=f"在途订单 {order.order_id} 已成交量"
        )
        remaining = total_quantity - filled_quantity
        if not remaining.is_finite():
            raise RiskDataUnavailable(f"在途订单 {order.order_id} 剩余量非法")
        if remaining <= ZERO:
            continue
        order_symbol = (order.symbol or _symbol_of(order.contract)).strip()
        price, _source = _order_price(
            order,
            symbol=order_symbol,
            contract=order.contract,
            quote_payload=quote_payload,
            main_contract=main_contract,
            now=now,
        )
        _accumulate(order_symbol, price, remaining)

    if str(command.price_type) == PriceType.LIMIT.value:
        if command.limit_price is None:
            raise RiskDataUnavailable("本次限价委托缺少 limit_price")
        price = _positive_finite(command.limit_price, field="本次限价委托价格")
        price_source = "limit_price"
    else:
        price = _quote_last(
            quote_payload(symbol, command.contract),
            symbol=symbol,
            contract=command.contract,
            main_contract=main_contract,
            now=now,
        )
        price_source = "quote"
    multiplier, margin_rate = _instrument_meta(symbol)
    this_margin = _margin(
        price,
        _positive_finite(command.quantity, field="本次委托数量"),
        multiplier,
        margin_rate,
    )
    symbol_after = symbol_before + this_margin
    total_after = total_before + this_margin

    detail = _detail(
        command=command,
        symbol=symbol,
        price=price,
        price_source=price_source,
        multiplier=multiplier,
        margin_rate=margin_rate,
        denominator=denominator,
        symbol_before=symbol_before,
        symbol_after=symbol_after,
        total_before=total_before,
        total_after=total_after,
        limits=limits,
        result="DENIED",
    )
    # INV-R10-7：严格大于才拒绝；等于上限通过；全程未量化比较。
    if (
        limits.max_symbol_margin_pct is not None
        and symbol_after / denominator > limits.max_symbol_margin_pct
    ):
        ratio = symbol_after / denominator
        return MarginDenial(
            R10_SYMBOL_MARGIN,
            f"本单使 {symbol} 保证金占比达到 {_plain(ratio)}，"
            f"超过上限 {_plain(limits.max_symbol_margin_pct)}，已拒绝报单。",
            detail,
        )
    if (
        limits.max_total_margin_pct is not None
        and total_after / denominator > limits.max_total_margin_pct
    ):
        ratio = total_after / denominator
        return MarginDenial(
            R10_TOTAL_MARGIN,
            f"本单使策略总保证金占比达到 {_plain(ratio)}，"
            f"超过上限 {_plain(limits.max_total_margin_pct)}，已拒绝报单。",
            detail,
        )
    return None


def data_unavailable_denial(
    command: OrderCommand, reason: str
) -> MarginDenial:
    """把输入不可用转成出口拒绝（文案模板见 §8.2.6）。"""
    return MarginDenial(
        R10_DATA_UNAVAILABLE,
        f"保证金风控数据不可用（{reason}），已拒绝报单；"
        "请等待行情/账户同步恢复后重试。",
        {
            "instance_id": command.instance_id,
            "account_id": command.account_id,
            "symbol": command.symbol,
            "contract": command.contract,
            "offset": str(command.offset),
            "quantity": _plain(Decimal(command.quantity)),
            "reason": reason,
            "result": "DENIED",
        },
    )


__all__ = [
    "DEFAULT_MAX_SYMBOL_MARGIN_PCT",
    "DEFAULT_MAX_TOTAL_MARGIN_PCT",
    "R10_AUDIT_ACTION",
    "R10_DATA_UNAVAILABLE",
    "R10_SYMBOL_MARGIN",
    "R10_TOTAL_MARGIN",
    "RISK_CONFIG_INVALID",
    "FrozenLimits",
    "MarginDenial",
    "RiskConfig",
    "RiskConfigError",
    "RiskDataUnavailable",
    "data_unavailable_denial",
    "describe_risk",
    "evaluate_open_margin",
    "freeze_risk_limits",
    "parse_frozen_limits",
    "parse_risk_config",
]
