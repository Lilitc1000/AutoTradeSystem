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
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from futures_trading.common.order_contract import Offset

from ....common.beijing_time import CST, to_cst
from ....common.types import ZERO

# 北京时间（期货交易日 21:00 切换）；时区常量统一取自 common.beijing_time。
TRADING_DAY_START_HOUR = 21


def trading_day_start(now: datetime) -> datetime:
    """当前时刻所属期货交易日的开始（21:00 界，返回 UTC aware）。"""
    local = to_cst(now)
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


def _trade_date_start(value: object) -> datetime | None:
    """柜台 TradeDate（YYYYMMDD）→ 该交易日起点（21:00 界，UTC aware）。

    仅在 ts 缺失时作为兜底：ts 是成交自然时间，能精确判断成交落在哪个
    21:00 交易日内；TradeDate 是柜台交易日标签，7x24 仿真可能返回虚拟日。
    """
    text = str(value or "").strip()
    if not text:
        return None
    try:
        day = datetime.strptime(text, "%Y%m%d").replace(hour=9, tzinfo=CST)
    except ValueError:
        return None
    return trading_day_start(day)


def _ordered_trades(
    trades: list[dict[str, object]], now_day: datetime
) -> list[dict[str, object]]:
    """成交按 ts 正序（ts 缺失时用柜台 TradeDate，最后用当日兜底）。"""

    def _sort_key(item: tuple[int, dict[str, object]]) -> tuple[int, datetime, int]:
        index, trade = item
        parsed = _parse_ts(trade.get("ts"))
        if parsed is not None:
            return (0, parsed, index)
        fallback = _trade_date_start(trade.get("trade_date")) or now_day
        return (1, fallback, index)

    return [trade for _index, trade in sorted(enumerate(trades), key=_sort_key)]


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

    def rollover(self) -> None:
        """交易日切换：上一交易日的 today 全部转入 yesterday（成本同步结转）。

        期货持仓跨日后只有今/昨两个桶：昨日及更早的仓位都属于 yesterday；
        因此新交易日开始时把 today 合并进 yesterday 即可，不需要按天回放。
        """
        self.yesterday += self.today
        self.yesterday_cost += self.today_cost
        self.today = ZERO
        self.today_cost = ZERO

    def reduce(self, quantity: Decimal, *, offset: str = "CLOSE") -> Decimal:
        """平仓递减，返回本笔扣减的成本额（按桶均价结转）。

        （M10/M11）：按成交 offset 决定扣桶，不能一律先扣昨仓：
        - ``CLOSE_TODAY``：只扣 today，绝不误扣 yesterday；
        - ``CLOSE_YESTERDAY``：只扣 yesterday，绝不误扣 today；
        - ``CLOSE``：按交易所通用规则先昨后今（先开先平）。
        桶内不足时只扣可扣量，剩余量不回退到另一桶（避免平今变成平昨）。
        """
        if quantity <= ZERO or self.quantity <= ZERO:
            return ZERO
        mode = str(offset or "CLOSE").upper()
        cost = ZERO

        def _take_yesterday(remaining: Decimal) -> Decimal:
            nonlocal cost
            if self.yesterday <= ZERO or remaining <= ZERO:
                return remaining
            take = min(remaining, self.yesterday)
            avg = self.yesterday_cost / self.yesterday
            self.yesterday -= take
            self.yesterday_cost = max(self.yesterday_cost - take * avg, ZERO)
            cost += take * avg
            return remaining - take

        def _take_today(remaining: Decimal) -> Decimal:
            nonlocal cost
            if self.today <= ZERO or remaining <= ZERO:
                return remaining
            take = min(remaining, self.today)
            avg = self.today_cost / self.today
            self.today -= take
            self.today_cost = max(self.today_cost - take * avg, ZERO)
            cost += take * avg
            return remaining - take

        remaining = quantity
        if mode == "CLOSE_TODAY":
            _take_today(remaining)
        elif mode == "CLOSE_YESTERDAY":
            _take_yesterday(remaining)
        else:
            remaining = _take_yesterday(remaining)
            _take_today(remaining)
        self.quantity = self.today + self.yesterday
        return cost


# 账号级投影输出的实例标识：账号视角不分策略实例（CTP 层面亦不分）。
ACCOUNT_LEVEL_INSTANCE_ID = "account"


def _group_key(
    trade: dict[str, object], *, account_level: bool
) -> tuple[str, str]:
    """投影分组键 → (实例或账号标识, 合约)。

    实例级（默认）按 instance_id 分组，保持 project_trades 的既有语义；
    账号级把同账号跨实例的成交合并，避免"策略开仓 + 保护/手工平仓"
    分属不同实例时本地投影残留双向持仓。
    """
    contract = str(trade.get("contract") or "")
    if account_level:
        # 调用方通常已按账号取数；若混入多账号，缺失 account_id 的成交
        # 视为同一账号，不与其他显式账号互抵。
        return (str(trade.get("account_id") or ""), contract)
    return (str(trade.get("instance_id") or "manual"), contract)


def _project(
    trades: list[dict[str, object]],
    now: datetime | None,
    *,
    account_level: bool,
) -> Projection:
    """project_trades / project_account_trades 的公共实现（不修改输入）。"""
    now = now or datetime.now(UTC)
    now_day = trading_day_start(now)
    groups: dict[tuple[str, str], dict[str, _Leg]] = {}
    symbols: dict[tuple[str, str], str] = {}
    group_day: dict[tuple[str, str], datetime] = {}
    realized = ZERO

    def _legs(key: tuple[str, str]) -> dict[str, _Leg]:
        if key not in groups:
            groups[key] = {"LONG": _Leg(), "SHORT": _Leg()}
        return groups[key]

    ordered = _ordered_trades(trades, now_day)
    for trade in ordered:
        contract = str(trade.get("contract") or "")
        if not contract:
            continue
        direction = str(trade.get("direction") or "LONG").upper()
        offset = str(trade.get("offset") or "OPEN").upper()
        quantity = _dec(trade.get("quantity"))
        price = _dec(trade.get("price"))
        if quantity <= ZERO:
            continue
        key = _group_key(trade, account_level=account_level)
        symbols.setdefault(key, str(trade.get("symbol") or "".join(ch for ch in contract if not ch.isdigit())))
        legs = _legs(key)
        ts = _parse_ts(trade.get("ts"))
        # 每笔成交按自身所属交易日滚动今昨桶，而不是拿单一 now
        # 判断全部历史成交。历史成交重放（如 11-01/11-02 成交在 11-04
        # 重启时重算）必须先回放交易日边界，否则历史 CLOSE_TODAY 会因
        # today=0 被跳过，凭空残留多头。
        trade_day = trading_day_start(ts) if ts is not None else (
            _trade_date_start(trade.get("trade_date")) or now_day
        )
        last_day = group_day.get(key)
        if last_day is None or trade_day > last_day:
            if last_day is not None:
                for leg in legs.values():
                    leg.rollover()
            group_day[key] = trade_day

        if offset == "OPEN":
            if direction == "LONG":
                # 反手保护：先抵消空头腿（净额法），成本按桶结转
                if legs["SHORT"].quantity > ZERO:
                    offset_qty = min(quantity, legs["SHORT"].quantity)
                    cost = legs["SHORT"].reduce(offset_qty)
                    realized += cost - price * offset_qty
                    quantity -= offset_qty
                if quantity > ZERO:
                    legs["LONG"].add(quantity, price, True)
            else:
                if legs["LONG"].quantity > ZERO:
                    offset_qty = min(quantity, legs["LONG"].quantity)
                    cost = legs["LONG"].reduce(offset_qty)
                    realized += price * offset_qty - cost
                    quantity -= offset_qty
                if quantity > ZERO:
                    legs["SHORT"].add(quantity, price, True)
        else:
            # 平仓：SHORT 平 LONG 腿，LONG 平 SHORT 腿。
            # 按成交 offset 选择扣减桶；平今不扣昨、平昨不扣今。
            leg = legs["LONG"] if direction == "SHORT" else legs["SHORT"]
            if offset == "CLOSE_TODAY":
                available = leg.today
            elif offset == "CLOSE_YESTERDAY":
                available = leg.yesterday
            else:
                available = leg.quantity
            closed = min(quantity, available)
            if closed <= ZERO:
                continue
            # 已实现盈亏按实际扣减桶的成本结转（拆单后每笔通常只消费一个桶，
            # 桶均价即精确成交均价）。
            cost = leg.reduce(closed, offset=offset)
            if leg is legs["LONG"]:
                realized += price * closed - cost
            else:
                realized += cost - price * closed

    # 历史重放结束：若最后一笔成交发生在更早的交易日，后续没有成交的
    # today 桶也应结转成 yesterday（柜台跨日后今仓变成昨仓）。只向前滚动，
    # 当前交易日有成交时保持不变。
    for key, legs in groups.items():
        last_day = group_day.get(key)
        if last_day is not None and now_day > last_day:
            for leg in legs.values():
                leg.rollover()

    positions: list[DerivedPosition] = []
    for (group_id, contract), legs in groups.items():
        for direction, leg in legs.items():
            if leg.quantity <= ZERO:
                continue
            positions.append(
                DerivedPosition(
                    instance_id=(
                        ACCOUNT_LEVEL_INSTANCE_ID if account_level else group_id
                    ),
                    contract=contract,
                    symbol=symbols[(group_id, contract)],
                    direction=direction,
                    quantity=leg.quantity,
                    today_quantity=leg.today,
                    yesterday_quantity=leg.yesterday,
                    avg_price=leg.avg_price,
                )
            )
    positions.sort(key=lambda p: (p.contract, p.direction))
    return Projection(positions=tuple(positions), realized_pnl=realized)


def project_trades(
    trades: list[dict[str, object]],
    now: datetime | None = None,
) -> Projection:
    """trades → **实例级**净持仓 + 已实现盈亏（默认口径，语义不变）。

    trades 元素字段（与 trade.fill payload / PG 行同构）：
    instance_id / contract / direction / offset / quantity / price / ts。
    offset: OPEN 开仓；其余（CLOSE/CLOSE_TODAY/CLOSE_YESTERDAY）平仓。
    平仓盈亏 = (成交价 - 开仓均价) × 数量 × 方向系数，由本函数累计。
    """
    return _project(trades, now, account_level=False)


def project_account_trades(
    trades: list[dict[str, object]],
    now: datetime | None = None,
) -> Projection:
    """trades → **账号级**净持仓 + 已实现盈亏（账号 + 合约，跨策略实例）。

    与 :func:`project_trades` 共用 ``_Leg`` 成本/今昨桶逻辑，唯一区别是分组
    键不含 instance_id：同一账号同一合约的多实例成交合并到同一对长短腿，
    使"策略开仓 + 保护单实例平仓 / 手工平仓"能真正互抵（实例级投影会残留
    一条反向腿）。方向内多空不互抵，账号之间也不互抵（输入含 account_id
    时按账号隔离）；调用方一般已按账号取数。

    输出的 ``DerivedPosition.instance_id`` 固定为
    ``ACCOUNT_LEVEL_INSTANCE_ID``（账号视角不分实例）。不修改输入。
    """
    return _project(trades, now, account_level=True)


PNL_SOURCE_FIFO = "fifo"
PNL_SOURCE_UNKNOWN = "unknown"
PNL_SOURCE_NOT_APPLICABLE = "not_applicable"


@dataclass(frozen=True)
class RealizedClose:
    """账户级 FIFO 平仓成交（C21 指标的交易级输入）。"""

    contract: str
    direction: str
    offset: str
    quantity: Decimal
    price: Decimal
    pnl: Decimal
    ts: datetime | None


def close_trade_pnls(
    trades: list[dict[str, object]],
    now: datetime | None = None,
) -> list[RealizedClose]:
    """按**合约**重放成交，返回每笔平仓成交的 FIFO（今昨）盈亏。

    与 ``trade_pnl``/``project_trades`` 共用 ``_Leg`` 成本结转口径，但分组键
    是合约而非实例：结算权益曲线按账号统计，策略实例切换不应让同账号同
    合约的开平仓失去配对。只返回 ``offset != OPEN`` 且实际有可平量的成交；
    开仓单（含反手开仓）不进入交易级统计。
    """
    now = now or datetime.now(UTC)
    now_day = trading_day_start(now)
    ordered = _ordered_trades(trades, now_day)
    groups: dict[str, dict[str, _Leg]] = {}
    group_day: dict[str, datetime] = {}
    out: list[RealizedClose] = []
    for trade in ordered:
        contract = str(trade.get("contract") or "")
        if not contract:
            continue
        direction = str(trade.get("direction") or "LONG").upper()
        offset = str(trade.get("offset") or "OPEN").upper()
        quantity = _dec(trade.get("quantity"))
        price = _dec(trade.get("price"))
        if quantity <= ZERO:
            continue
        legs = groups.setdefault(contract, {"LONG": _Leg(), "SHORT": _Leg()})
        ts = _parse_ts(trade.get("ts"))
        trade_day = trading_day_start(ts) if ts is not None else (
            _trade_date_start(trade.get("trade_date")) or now_day
        )
        last_day = group_day.get(contract)
        if last_day is None or trade_day > last_day:
            if last_day is not None:
                for leg in legs.values():
                    leg.rollover()
            group_day[contract] = trade_day

        if offset == "OPEN":
            # 反手开仓会抵消反向腿，但本函数只输出平仓成交（C06b 口径：
            # 开仓单 pnl 不适用），因此这里只维护持仓。
            if direction == "LONG":
                if legs["SHORT"].quantity > ZERO:
                    offset_qty = min(quantity, legs["SHORT"].quantity)
                    legs["SHORT"].reduce(offset_qty)
                    quantity -= offset_qty
                if quantity > ZERO:
                    legs["LONG"].add(quantity, price, True)
            else:
                if legs["LONG"].quantity > ZERO:
                    offset_qty = min(quantity, legs["LONG"].quantity)
                    legs["LONG"].reduce(offset_qty)
                    quantity -= offset_qty
                if quantity > ZERO:
                    legs["SHORT"].add(quantity, price, True)
            continue

        leg = legs["LONG"] if direction == "SHORT" else legs["SHORT"]
        if offset == "CLOSE_TODAY":
            available = leg.today
        elif offset == "CLOSE_YESTERDAY":
            available = leg.yesterday
        else:
            available = leg.quantity
        closed = min(quantity, available)
        if closed <= ZERO:
            continue
        cost = leg.reduce(closed, offset=offset)
        pnl = price * closed - cost if leg is legs["LONG"] else cost - price * closed
        out.append(
            RealizedClose(
                contract=contract,
                direction=direction,
                offset=offset,
                quantity=closed,
                price=price,
                pnl=pnl,
                ts=ts,
            )
        )
    return out



@dataclass(frozen=True)
class TradePnl:
    """单笔成交的平仓盈亏（C06b 成交详情）。

    source: ``fifo`` 可靠配对的平仓盈亏；``unknown`` 配对不可靠（按"未知"
    展示，不猜 0/均价）；``not_applicable`` 开仓单（不适用）。
    """

    pnl: Decimal | None
    source: str


def trade_pnl(
    trades: list[dict[str, object]],
    trade_pk: int,
    now: datetime | None = None,
) -> TradePnl:
    """按账号 FIFO（今昨）重放，计算指定成交（``trades.id`` 主键）的盈亏。

    输入必须是**同一账号同一合约**的成交（字段与 ``project_trades`` 同构，
    额外要求 ``id``），由调用方从 DB 取出。盈亏口径与 ``project_trades``
    的已实现盈亏一致（价差 × 数量，不含合约乘数与手续费），保证同一套账本
    在不同视图上不打架。

    配对量不足（如 CLOSE_TODAY 无今仓、历史成交从中间截断）或目标不在列表
    时返回 ``unknown``；开仓单返回 ``not_applicable``——不返回 0 冒充有效值。
    """
    now = now or datetime.now(UTC)
    now_day = trading_day_start(now)
    ordered = _ordered_trades(trades, now_day)
    legs: dict[str, _Leg] = {"LONG": _Leg(), "SHORT": _Leg()}
    last_day: datetime | None = None

    for trade in ordered:
        contract = str(trade.get("contract") or "")
        if not contract:
            continue
        direction = str(trade.get("direction") or "LONG").upper()
        offset = str(trade.get("offset") or "OPEN").upper()
        quantity = _dec(trade.get("quantity"))
        price = _dec(trade.get("price"))
        if quantity <= ZERO:
            continue
        ts = _parse_ts(trade.get("ts"))
        trade_day = trading_day_start(ts) if ts is not None else (
            _trade_date_start(trade.get("trade_date")) or now_day
        )
        if last_day is None or trade_day > last_day:
            if last_day is not None:
                for leg in legs.values():
                    leg.rollover()
            last_day = trade_day

        is_target = str(trade.get("id") or "") == str(trade_pk)
        if offset == "OPEN":
            if is_target:
                return TradePnl(pnl=None, source=PNL_SOURCE_NOT_APPLICABLE)
            # 反手保护与 project_trades 一致：先抵消反向腿，余量开新仓。
            if direction == "LONG":
                if legs["SHORT"].quantity > ZERO:
                    offset_qty = min(quantity, legs["SHORT"].quantity)
                    legs["SHORT"].reduce(offset_qty)
                    quantity -= offset_qty
                if quantity > ZERO:
                    legs["LONG"].add(quantity, price, True)
            else:
                if legs["LONG"].quantity > ZERO:
                    offset_qty = min(quantity, legs["LONG"].quantity)
                    legs["LONG"].reduce(offset_qty)
                    quantity -= offset_qty
                if quantity > ZERO:
                    legs["SHORT"].add(quantity, price, True)
            continue

        # 平仓：SHORT 平 LONG 腿，LONG 平 SHORT 腿；按 offset 选桶。
        leg = legs["LONG"] if direction == "SHORT" else legs["SHORT"]
        if offset == "CLOSE_TODAY":
            available = leg.today
        elif offset == "CLOSE_YESTERDAY":
            available = leg.yesterday
        else:
            available = leg.quantity
        closed = min(quantity, available)
        if closed < quantity:
            # 目标单配对不足 → 未知；非目标单只扣可扣量（与 project_trades 一致）。
            if is_target:
                return TradePnl(pnl=None, source=PNL_SOURCE_UNKNOWN)
            if closed <= ZERO:
                continue
        cost = leg.reduce(closed, offset=offset)
        if is_target:
            pnl = price * closed - cost if leg is legs["LONG"] else cost - price * closed
            return TradePnl(pnl=pnl, source=PNL_SOURCE_FIFO)
    return TradePnl(pnl=None, source=PNL_SOURCE_UNKNOWN)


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
    "ACCOUNT_LEVEL_INSTANCE_ID",
    "AccountEstimate",
    "DerivedPosition",
    "PNL_SOURCE_FIFO",
    "PNL_SOURCE_NOT_APPLICABLE",
    "PNL_SOURCE_UNKNOWN",
    "Projection",
    "TradePnl",
    "account_positions",
    "closeable_quantity",
    "estimate_account",
    "project_account_trades",
    "project_trades",
    "split_close_plans",
    "trade_pnl",
    "trading_day_start",
]
