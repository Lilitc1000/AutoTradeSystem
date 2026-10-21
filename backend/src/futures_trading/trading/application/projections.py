"""成交投影（P1）：trades → 持仓 / 账户摘要 / 平仓拆分。

背景：实盘链路此前只把成交应用到 strategy_core 内存组合，PG 的
trades/positions 表无人写（观测页与账户摘要无数据源）。P1 起由
api_dashboard 的落库协程消费 trade.fill 写 trades/orders 表；持仓、
账户摘要、可平量一律**从 trades 推导**（models.py Position 注释即
"由 trades 推导，可重建"）——单一事实来源，杜绝双写不一致。

今夕划分：期货交易日以 **21:00** 为界（夜盘归属次日交易日）——
trading_day_start()。SHFE 平仓按今夕构成拆平昨+平今（先开先平：
昨仓开在更早，先平昨）；非 SHFE 用通用 CLOSE。

本模块全部为纯函数（输入 dict 列表），可脱离 DB/Redis 单测。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal

from ...common.types import ZERO
from ..domain.model.order import Offset

# 北京时间（期货交易日 21:00 切换）
_CST = timezone(timedelta(hours=8), name="CST")
TRADING_DAY_START_HOUR = 21


def trading_day_start(now: datetime) -> datetime:
    """当前时刻所属期货交易日的开始（21:00 界，返回 UTC aware）。"""
    local = now.astimezone(_CST)
    boundary = local.replace(hour=TRADING_DAY_START_HOUR, minute=0, second=0, microsecond=0)
    if local.hour < TRADING_DAY_START_HOUR:
        boundary -= timedelta(days=1)
    return boundary.astimezone(UTC)


def _dec(value: object) -> Decimal:
    if value is None or value == "":
        return ZERO
    try:
        return Decimal(str(value))
    except ArithmeticError:
        return ZERO


def _parse_ts(value: object) -> datetime | None:
    """成交时间 → aware datetime。

    落库格式两种：ISO 字符串（api_dashboard 写库时补齐日期）或
    "HH:MM:SS"（CTP TradeTime 原样）——后者按传入日期的当天解析。
    """
    if value is None or value == "":
        return None
    text = str(value)
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        try:
            parsed = datetime.strptime(text, "%H:%M:%S")
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


@dataclass(frozen=True)
class DerivedPosition:
    """由 trades 推导的净持仓（今夕拆分）。"""

    instance_id: str
    contract: str
    symbol: str
    direction: str  # LONG / SHORT
    quantity: Decimal
    today_quantity: Decimal
    yesterday_quantity: Decimal
    avg_price: Decimal | None


@dataclass(frozen=True)
class Projection:
    """持仓 + 已实现盈亏（由同一批 trades 推导）。"""

    positions: tuple[DerivedPosition, ...]
    realized_pnl: Decimal


class _Leg:
    """单方向腿（数量/今夕桶/桶内成本——成本按桶结转，保证 FIFO 均价正确）。"""

    __slots__ = ("quantity", "today", "yesterday", "today_cost", "yesterday_cost")

    def __init__(self) -> None:
        self.quantity = Decimal("0")
        self.today = Decimal("0")
        self.yesterday = Decimal("0")
        self.today_cost = Decimal("0")
        self.yesterday_cost = Decimal("0")

    @property
    def avg_price(self) -> Decimal | None:
        if self.quantity <= ZERO:
            return None
        return (self.today_cost + self.yesterday_cost) / self.quantity

    def add(self, quantity: Decimal, price: Decimal, is_today: bool) -> None:
        self.quantity += quantity
        if is_today:
            self.today += quantity
            self.today_cost += quantity * price
        else:
            self.yesterday += quantity
            self.yesterday_cost += quantity * price

    def reduce(self, quantity: Decimal) -> None:
        """平仓递减：先扣昨仓（先开先平），成本按桶均价结转。"""
        if quantity <= ZERO or self.quantity <= ZERO:
            return
        remaining = quantity
        if self.yesterday > ZERO and remaining > ZERO:
            take = min(remaining, self.yesterday)
            avg = self.yesterday_cost / self.yesterday
            self.yesterday -= take
            self.yesterday_cost = max(self.yesterday_cost - take * avg, ZERO)
            remaining -= take
        if self.today > ZERO and remaining > ZERO:
            take = min(remaining, self.today)
            avg = self.today_cost / self.today
            self.today -= take
            self.today_cost = max(self.today_cost - take * avg, ZERO)
            remaining -= take
        self.quantity = self.today + self.yesterday


def project_trades(
    trades: list[dict[str, object]],
    now: datetime | None = None,
) -> Projection:
    """trades → 净持仓 + 已实现盈亏。

    trades 元素字段（与 trade.fill payload / PG 行同构）：
    instance_id / contract / direction / offset / quantity / price / ts。
    offset: OPEN 开仓；其余（CLOSE/CLOSE_TODAY/CLOSE_YESTERDAY）平仓。
    平仓盈亏 = (成交价 - 开仓均价) × 数量 × 方向系数，由本函数累计。
    """
    now = now or datetime.now(UTC)
    day_start = trading_day_start(now)
    groups: dict[tuple[str, str], dict[str, _Leg]] = {}
    symbols: dict[tuple[str, str], str] = {}
    realized = ZERO

    def _legs(key: tuple[str, str]) -> dict[str, _Leg]:
        if key not in groups:
            groups[key] = {"LONG": _Leg(), "SHORT": _Leg()}
        return groups[key]

    ordered = sorted(trades, key=lambda t: str(t.get("ts") or ""))
    for trade in ordered:
        instance_id = str(trade.get("instance_id") or "manual")
        contract = str(trade.get("contract") or "")
        if not contract:
            continue
        direction = str(trade.get("direction") or "LONG").upper()
        offset = str(trade.get("offset") or "OPEN").upper()
        quantity = _dec(trade.get("quantity"))
        price = _dec(trade.get("price"))
        if quantity <= ZERO:
            continue
        key = (instance_id, contract)
        symbols.setdefault(key, str(trade.get("symbol") or "".join(ch for ch in contract if not ch.isdigit())))
        legs = _legs(key)
        ts = _parse_ts(trade.get("ts"))
        is_today = ts is not None and ts >= day_start

        if offset == "OPEN":
            if direction == "LONG":
                # 反手保护：先抵消空头腿（净额法）
                if legs["SHORT"].quantity > ZERO:
                    offset_qty = min(quantity, legs["SHORT"].quantity)
                    realized += (legs["SHORT"].avg_price or ZERO - price) * offset_qty
                    legs["SHORT"].reduce(offset_qty)
                    quantity -= offset_qty
                if quantity > ZERO:
                    legs["LONG"].add(quantity, price, is_today)
            else:
                if legs["LONG"].quantity > ZERO:
                    offset_qty = min(quantity, legs["LONG"].quantity)
                    realized += (price - (legs["LONG"].avg_price or ZERO)) * offset_qty
                    legs["LONG"].reduce(offset_qty)
                    quantity -= offset_qty
                if quantity > ZERO:
                    legs["SHORT"].add(quantity, price, is_today)
        else:
            # 平仓：SHORT 平 LONG 腿，LONG 平 SHORT 腿
            leg = legs["LONG"] if direction == "SHORT" else legs["SHORT"]
            if leg.quantity <= ZERO:
                continue
            closed = min(quantity, leg.quantity)
            # FIFO：先扣昨仓——已实现盈亏按先消费桶的均价计（拆单后每笔
            # 通常只消费一个桶，桶均价即精确成交均价）
            if leg.yesterday > ZERO:
                avg = leg.yesterday_cost / leg.yesterday
            elif leg.today > ZERO:
                avg = leg.today_cost / leg.today
            else:
                avg = ZERO
            if leg is legs["LONG"]:
                realized += (price - avg) * closed
            else:
                realized += (avg - price) * closed
            leg.reduce(closed)

    positions: list[DerivedPosition] = []
    for (instance_id, contract), legs in groups.items():
        for direction, leg in legs.items():
            if leg.quantity <= ZERO:
                continue
            positions.append(
                DerivedPosition(
                    instance_id=instance_id,
                    contract=contract,
                    symbol=symbols[(instance_id, contract)],
                    direction=direction,
                    quantity=leg.quantity,
                    today_quantity=leg.today,
                    yesterday_quantity=leg.yesterday,
                    avg_price=leg.avg_price,
                )
            )
    positions.sort(key=lambda p: (p.contract, p.direction))
    return Projection(positions=tuple(positions), realized_pnl=realized)


def account_positions(positions: list[DerivedPosition]) -> dict[str, list[DerivedPosition]]:
    """按合约聚合跨实例持仓（账户视角——CTP 层面不分策略实例）。"""
    merged: dict[str, list[DerivedPosition]] = {}
    for position in positions:
        merged.setdefault(position.contract, []).append(position)
    return merged


def closeable_quantity(
    positions: list[DerivedPosition],
    contract: str,
    position_direction: str,
) -> tuple[Decimal, Decimal]:
    """账户某合约某方向的可平量 → (可平今, 可平昨)。"""
    today = ZERO
    yesterday = ZERO
    for position in positions:
        if position.contract == contract and position.direction == position_direction:
            today += position.today_quantity
            yesterday += position.yesterday_quantity
    return today, yesterday


def split_close_plans(
    contract: str,
    close_direction: str,
    quantity: Decimal,
    positions: list[DerivedPosition],
    is_shfe: bool,
) -> list[tuple[Offset, Decimal]]:
    """平仓拆单计划（先开先平）。

    返回 [(offset, lots), ...]；可平不足返回空列表（调用方 400）。
    非 SHFE：[(CLOSE, quantity)]；SHFE：先平昨后平今。
    """
    position_direction = "SHORT" if close_direction == "LONG" else "LONG"
    today, yesterday = closeable_quantity(positions, contract, position_direction)
    total = today + yesterday
    if quantity <= ZERO or quantity > total:
        return []
    if not is_shfe:
        return [(Offset.CLOSE, quantity)]
    plans: list[tuple[Offset, Decimal]] = []
    remaining = quantity
    take_yesterday = min(remaining, yesterday)
    if take_yesterday > ZERO:
        plans.append((Offset.CLOSE_YESTERDAY, take_yesterday))
        remaining -= take_yesterday
    if remaining > ZERO:
        plans.append((Offset.CLOSE_TODAY, remaining))
    return plans


@dataclass(frozen=True)
class AccountEstimate:
    """账户摘要（本地估算——标注"估算"，CTP 账户查询为后续升级）。"""

    equity: Decimal
    available: Decimal
    margin_used: Decimal
    risk_ratio: Decimal
    realized: Decimal
    unrealized: Decimal


def estimate_account(
    projection: Projection,
    last_prices: dict[str, Decimal],
    instruments: dict[str, tuple[Decimal, Decimal]],  # symbol -> (multiplier, margin_rate)
    initial_capital: Decimal,
) -> AccountEstimate:
    """本地估算账户摘要。

    equity = initial + realized + unrealized
    unrealized = Σ (last - avg) × qty × multiplier × 方向
    margin_used = Σ qty × last × multiplier × margin_rate
    risk_ratio = margin_used / equity
    """
    unrealized = ZERO
    margin_used = ZERO
    for position in projection.positions:
        last = last_prices.get(position.contract) or last_prices.get(position.symbol)
        avg = position.avg_price
        if last is None or avg is None:
            continue
        multiplier, margin_rate = instruments.get(position.symbol, (Decimal("1"), Decimal("0.1")))
        sign = Decimal("1") if position.direction == "LONG" else Decimal("-1")
        unrealized += (last - avg) * position.quantity * multiplier * sign
        margin_used += position.quantity * last * multiplier * margin_rate
    equity = initial_capital + projection.realized_pnl + unrealized
    risk_ratio = margin_used / equity if equity > ZERO else ZERO
    return AccountEstimate(
        equity=equity,
        available=equity - margin_used,
        margin_used=margin_used,
        risk_ratio=risk_ratio,
        realized=projection.realized_pnl,
        unrealized=unrealized,
    )


__all__ = [
    "AccountEstimate",
    "DerivedPosition",
    "Projection",
    "account_positions",
    "closeable_quantity",
    "estimate_account",
    "project_trades",
    "split_close_plans",
    "trading_day_start",
]
