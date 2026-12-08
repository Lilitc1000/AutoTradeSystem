"""R-10 策略级保证金风控：配置解析、启动冻结与出口评估。

设计依据 `docs/features/system-trading.md`「R-10 策略级保证金风控」（INV-R10）：

- 配置属于策略版本 ``strategy_versions.params["risk"]``，不新增独立风控表；
- 启动时冻结到 ``strategy_instances.risk_limits``，运行期只读冻结值；
- 分母恒为实例 ``capital_slice``；分子 = 现有持仓 + 在途 OPEN 剩余 + 本次 OPEN；
- 单品种按 ``symbol`` 跨合约聚合、多空双边累加；平仓/保护单/策略 PENDING 不计入；
- 任一输入缺失/过期/非法即拒绝（``R10_DATA_UNAVAILABLE``），绝不按 0 放行；
- 比较用未量化 ``Decimal``，严格大于上限才拒绝（等于上限通过）；
- **保证金一律由 ``CostModel.margin_required`` 估算**（Wave RC-D）：按品种 + 交易日
  解析 ``instrument_cost_profiles`` 当日版本，默认交易所标准、不加收；缺 profile /
  坏行 / 节假日规则缺失一律 fail-closed（``R10_DATA_UNAVAILABLE``），不回落
  ``instrument.margin_rate`` 近似值。
- 实盘资金以柜台 ``Available`` / ``CurrMargin`` 为权威：出口预检只做偏差告警
  （``MARGIN_ESTIMATE_DRIFT``，P1，不阻断），不覆盖 ``trades.commission``。

本模块只做配置/计算与只读查询，不写审计、不发状态；拒绝落库与发布由
``processes/trade_gateway.py`` 的出口守卫完成（唯一守卫点）。
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ...common.beijing_time import now_cst, to_cst
from ...common.errors import DomainError, ValidationError
from ...common.instrument_registry import get_instrument
from ...common.order_dto import OrderCommand
from ...common.trading_calendar import (
    TradingCalendarError,
    is_holiday_margin_day,
    trading_day_of,
)
from ...common.types import ZERO
from ..domain.model.order import Offset, PriceType
from ..domain.service.cost_model import CostModel, SlippageConfig
from ..infrastructure.persistence.models import (
    InstrumentCostProfile,
    Order,
    StrategyInstance,
    Trade,
)
from .cost_profile_service import CostProfileError, row_to_profile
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
# Wave RC-D：本地 profile 估算与柜台 CurrMargin 偏差告警阈值（设计 §6）。
MARGIN_ESTIMATE_DRIFT = "MARGIN_ESTIMATE_DRIFT"
MARGIN_DRIFT_THRESHOLD = Decimal("0.10")
MARGIN_DRIFT_AUDIT_ACTION = "strategy.order.margin_estimate_drift"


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
    frozen_at = (now or now_cst()).isoformat()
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


def _instrument_multiplier(symbol: str) -> Decimal:
    """合约乘数（来自 ``Instrument``）；保证金率改由 ``CostProfile`` 提供（RC-D）。"""
    if not symbol:
        raise RiskDataUnavailable("品种符号缺失")
    try:
        instrument = get_instrument(symbol)
    except (KeyError, ValidationError) as exc:
        raise RiskDataUnavailable(f"品种 {symbol} 无乘数元数据") from exc
    return _positive_finite(instrument.multiplier, field=f"品种 {symbol} 乘数")


def _trade_date(now: datetime) -> date:
    """出口交易日（全项目唯一口径：21:00 后归下一交易日）。日历不可用 fail-closed。"""
    try:
        return trading_day_of(now)
    except TradingCalendarError as exc:
        raise RiskDataUnavailable(f"交易日历不可用，无法确定交易日：{exc}") from exc


async def _load_cost_model(
    session: AsyncSession, symbols: set[str], trade_date: date
) -> CostModel:
    """加载 ``symbols`` 在 ``trade_date`` 的当日 profile（缺任一即 fail-closed）。

    版本解析与回测同源：``effective_from <= trade_date`` 取最新；节假日谓词
    注入 ``common.trading_calendar``，回测/实盘读同一份规则。
    """
    if not symbols:
        raise RiskDataUnavailable("委托品种缺失")
    rows = list(
        (
            await session.execute(
                select(InstrumentCostProfile)
                .where(
                    InstrumentCostProfile.symbol.in_(sorted(symbols)),
                    InstrumentCostProfile.effective_from <= trade_date,
                )
                .order_by(
                    InstrumentCostProfile.symbol,
                    InstrumentCostProfile.effective_from,
                )
            )
        ).scalars()
    )
    latest: dict[str, InstrumentCostProfile] = {}
    for row in rows:
        latest[row.symbol] = row
    missing = sorted(symbols - latest.keys())
    if missing:
        raise RiskDataUnavailable(
            f"品种 {', '.join(missing)} 缺少 {trade_date} 适用的成本配置"
            "（COST_PROFILE_NOT_FOUND，已拒绝报单）"
        )
    profiles = []
    for symbol in sorted(latest):
        try:
            profiles.append(row_to_profile(latest[symbol]))
        except CostProfileError as exc:
            raise RiskDataUnavailable(
                f"品种 {symbol} 成本配置非法（{exc.code}）：{exc.message}"
            ) from exc
    try:
        # 实盘不扣滑点（设计 §6）：显式 NONE，避免无关的滑点配置差异阻断保证金风控。
        return CostModel(
            profiles,
            slippage=SlippageConfig(),
            holiday_margin_day=is_holiday_margin_day,
        )
    except DomainError as exc:
        raise RiskDataUnavailable(f"成本配置无法构造 CostModel：{exc}") from exc


def _margin(
    model: CostModel,
    *,
    symbol: str,
    price: Decimal,
    quantity: Decimal,
    multiplier: Decimal,
    trade_date: date,
) -> Decimal:
    """保证金估算唯一出口 ``CostModel.margin_required``（不在此复算费率）。"""
    try:
        value = model.margin_required(
            price, quantity, multiplier, trade_date, symbol=symbol
        )
    except DomainError as exc:
        raise RiskDataUnavailable(f"品种 {symbol} 保证金估算失败：{exc}") from exc
    if not value.is_finite() or value <= ZERO:
        raise RiskDataUnavailable("保证金计算结果非法")
    return Decimal(value)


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
        ts = to_cst(ts).replace(tzinfo=None)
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
    trade_date: date,
    cost_source: str,
    cost_profile_version: int,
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
        "trade_date": trade_date.isoformat(),
        "cost_source": cost_source,
        "cost_profile_version": cost_profile_version,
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
    trade_date = _trade_date(now)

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

    # 先收集成本输入（品种/价格/数量），再一次性解析当日 profile；任一品种
    # 缺 profile 即 fail-closed，不按 registry 近似值继续估算（INV-COST-13）。
    items: list[tuple[str, Decimal, Decimal]] = []
    for position in positions:
        position_symbol = (position.symbol or _symbol_of(position.contract)).strip()
        if position.avg_price is None:
            raise RiskDataUnavailable(f"持仓 {position.contract} 缺少均价")
        items.append(
            (
                position_symbol,
                _positive_finite(
                    position.avg_price, field=f"持仓 {position.contract} 均价"
                ),
                _positive_finite(
                    position.quantity, field=f"持仓 {position.contract} 数量"
                ),
            )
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
        items.append((order_symbol, price, remaining))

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
    quantity = _positive_finite(command.quantity, field="本次委托数量")
    multiplier = _instrument_multiplier(symbol)
    model = await _load_cost_model(
        session, {symbol, *(item[0] for item in items)}, trade_date
    )

    symbol_before = ZERO
    total_before = ZERO
    for item_symbol, item_price, item_quantity in items:
        margin = _margin(
            model,
            symbol=item_symbol,
            price=item_price,
            quantity=item_quantity,
            multiplier=_instrument_multiplier(item_symbol),
            trade_date=trade_date,
        )
        total_before += margin
        if item_symbol == symbol:
            symbol_before += margin

    this_margin = _margin(
        model,
        symbol=symbol,
        price=price,
        quantity=quantity,
        multiplier=multiplier,
        trade_date=trade_date,
    )
    symbol_after = symbol_before + this_margin
    total_after = total_before + this_margin
    try:
        margin_rate, profile = model.effective_margin_rate(symbol, trade_date)
    except DomainError as exc:
        raise RiskDataUnavailable(f"品种 {symbol} 保证金率不可用：{exc}") from exc

    detail = _detail(
        command=command,
        symbol=symbol,
        price=price,
        price_source=price_source,
        multiplier=multiplier,
        margin_rate=margin_rate,
        trade_date=trade_date,
        cost_source=profile.source.value,
        cost_profile_version=profile.version,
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


@dataclass(frozen=True)
class FundsPrecheck:
    """出口资金预检结果（只告警不阻断；柜台 ``Available``/``CurrMargin`` 权威）。

    ``conservative_margin`` = ``max(本地 profile 估算, 柜台 CurrMargin)``；
    ``conservative_available`` = ``min(Balance − 保守占用, 柜台 Available)``。
    两者只用于偏差披露，不改变 R-10 阈值语义。
    """

    local_margin: Decimal
    broker_curr_margin: Decimal
    conservative_margin: Decimal
    broker_available: Decimal | None
    conservative_available: Decimal
    drift_ratio: Decimal | None
    drift_detail: dict[str, Any] | None
    # False = 本地投影无持仓/在途单；此时不拿 0 与柜台比较出 100% 偏差。
    local_data_available: bool = True


def _account_decimal(account: Mapping[str, Any], *keys: str) -> Decimal | None:
    """柜台资金字段：缺失/空/非法返回 None（不拿 0 冒充）。"""
    for key in keys:
        raw = account.get(key)
        if raw in (None, ""):
            continue
        try:
            value = Decimal(str(raw))
        except (InvalidOperation, ValueError):
            continue
        if value.is_finite():
            return value
    return None


async def estimate_account_margin(
    session: AsyncSession,
    account_id: int,
    *,
    trade_date: date,
    quote_payload: Callable[[str, str], Mapping[str, Any] | None],
    main_contract: Callable[[str], str],
    now: datetime,
) -> Decimal:
    """账号级本地保证金估算（持仓 + 在途 OPEN 剩余），按该账号投影。

    INV-COST-11：只读 ``account_id`` 自己的成交/订单，不使用全局/其他账号快照。
    任一品种缺 profile、价格不可得或数据非法都抛 ``RiskDataUnavailable``。
    """
    total, _has_data = await _estimate_account_margin_with_data(
        session,
        account_id,
        trade_date=trade_date,
        quote_payload=quote_payload,
        main_contract=main_contract,
        now=now,
    )
    return total


async def _estimate_account_margin_with_data(
    session: AsyncSession,
    account_id: int,
    *,
    trade_date: date,
    quote_payload: Callable[[str, str], Mapping[str, Any] | None],
    main_contract: Callable[[str], str],
    now: datetime,
) -> tuple[Decimal, bool]:
    """账号级本地保证金 + 本地是否有数据（持仓/在途单任一）。

    ``has_data=False`` 时表示本地投影为空（可能是外部终端仓），调用方不得
    据此判定 100% 偏差告警（P1 噪音）。
    """
    trade_rows = (
        await session.execute(
            select(Trade, Order)
            .join(Order, Trade.order_pk == Order.id)
            .where(Order.account_id == account_id)
        )
    ).all()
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
    items: list[tuple[str, Decimal, Decimal]] = []
    for position in projection.positions:
        quantity = _non_negative_finite(
            position.quantity, field=f"持仓 {position.contract} 数量"
        )
        if quantity == ZERO:
            continue
        if position.avg_price is None:
            raise RiskDataUnavailable(f"持仓 {position.contract} 缺少均价")
        items.append(
            (
                (position.symbol or _symbol_of(position.contract)).strip(),
                _positive_finite(
                    position.avg_price, field=f"持仓 {position.contract} 均价"
                ),
                quantity,
            )
        )

    open_orders = list(
        (
            await session.execute(
                select(Order).where(
                    Order.account_id == account_id,
                    Order.offset == Offset.OPEN.value,
                    Order.status.in_(OPEN_ORDER_STATUSES),
                )
            )
        ).scalars()
    )
    for order in open_orders:
        remaining = _positive_finite(
            order.quantity, field=f"在途订单 {order.order_id} 数量"
        ) - _non_negative_finite(
            order.filled_quantity, field=f"在途订单 {order.order_id} 已成交量"
        )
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
        items.append((order_symbol, price, remaining))

    if not items:
        return ZERO, False
    symbols = {item[0] for item in items}
    model = await _load_cost_model(session, symbols, trade_date)
    total = ZERO
    for item_symbol, item_price, item_quantity in items:
        total += _margin(
            model,
            symbol=item_symbol,
            price=item_price,
            quantity=item_quantity,
            multiplier=_instrument_multiplier(item_symbol),
            trade_date=trade_date,
        )
    return total, True


async def evaluate_funds_precheck(
    command: OrderCommand,
    session: AsyncSession,
    *,
    broker_account: Mapping[str, Any],
    quote_payload: Callable[[str, str], Mapping[str, Any] | None],
    main_contract: Callable[[str], str],
    now: datetime | None = None,
) -> FundsPrecheck | None:
    """出口资金预检：本地 profile 估算 vs 柜台资金（只告警，不阻断）。

    柜台字段缺失/不可用或本地估算失败返回 ``None``（跳过预检，R-10 仍已判定）；
    偏差超过 ``MARGIN_DRIFT_THRESHOLD`` 时给出 ``drift_detail``，由出口写
    ``MARGIN_ESTIMATE_DRIFT`` P1。柜台 ``CurrMargin``/``Available`` 为权威，
    本地值只用于披露“更保守占用/可用”。
    """
    account_id = command.account_id
    if account_id is None or not broker_account:
        return None
    broker_curr = _account_decimal(broker_account, "CurrMargin")
    broker_available = _account_decimal(broker_account, "Available")
    balance = _account_decimal(broker_account, "Balance")
    if broker_curr is None or balance is None or broker_curr < ZERO:
        return None
    now = now or datetime.now()
    trade_date = _trade_date(now)
    try:
        local_margin, local_has_data = await _estimate_account_margin_with_data(
            session,
            int(account_id),
            trade_date=trade_date,
            quote_payload=quote_payload,
            main_contract=main_contract,
            now=now,
        )
    except RiskDataUnavailable:
        return None

    conservative_margin = max(local_margin, broker_curr)
    conservative_available = balance - conservative_margin
    if broker_available is not None:
        conservative_available = min(conservative_available, broker_available)
    # 本地无任何持仓/在途单但柜台有保证金：多为外部终端仓，不是 100% 偏差。
    # 此时只披露保守占用，不写 MARGIN_ESTIMATE_DRIFT（避免告警噪音）。
    drift_ratio: Decimal | None = None
    if local_has_data or broker_curr == ZERO:
        base = max(abs(local_margin), abs(broker_curr))
        drift_ratio = abs(local_margin - broker_curr) / base if base > ZERO else None
    drift_detail: dict[str, Any] | None = None
    if drift_ratio is not None and drift_ratio > MARGIN_DRIFT_THRESHOLD:
        drift_detail = {
            "instance_id": command.instance_id,
            "account_id": account_id,
            "symbol": command.symbol,
            "contract": command.contract,
            "trade_date": trade_date.isoformat(),
            "local_margin": _quantize(local_margin),
            "broker_curr_margin": _quantize(broker_curr),
            "conservative_margin": _quantize(conservative_margin),
            "broker_available": (
                _quantize(broker_available) if broker_available is not None else None
            ),
            "conservative_available": _quantize(conservative_available),
            "drift_ratio": _quantize(drift_ratio),
            "threshold": _plain(MARGIN_DRIFT_THRESHOLD),
            "broker_source": "CTP",
            "result": "WARN",
        }
    return FundsPrecheck(
        local_margin=local_margin,
        broker_curr_margin=broker_curr,
        conservative_margin=conservative_margin,
        broker_available=broker_available,
        conservative_available=conservative_available,
        drift_ratio=drift_ratio,
        drift_detail=drift_detail,
        local_data_available=local_has_data,
    )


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
    "MARGIN_DRIFT_AUDIT_ACTION",
    "MARGIN_DRIFT_THRESHOLD",
    "MARGIN_ESTIMATE_DRIFT",
    "R10_AUDIT_ACTION",
    "R10_DATA_UNAVAILABLE",
    "R10_SYMBOL_MARGIN",
    "R10_TOTAL_MARGIN",
    "RISK_CONFIG_INVALID",
    "FrozenLimits",
    "FundsPrecheck",
    "MarginDenial",
    "RiskConfig",
    "RiskConfigError",
    "RiskDataUnavailable",
    "data_unavailable_denial",
    "describe_risk",
    "estimate_account_margin",
    "evaluate_funds_precheck",
    "evaluate_open_margin",
    "freeze_risk_limits",
    "parse_frozen_limits",
    "parse_risk_config",
]
