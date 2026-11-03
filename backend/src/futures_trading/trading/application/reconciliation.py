"""实盘对账（M4-E A）：本地 PG 投影 vs CTP 柜台快照。

只做纯比较，不碰 CTP/DB：
- 持仓：按 (contract, direction) 比较净数量；今仓/昨仓不一致也报告
- 委托：按 OrderRef 尾号匹配本地 order_id，比较活动委托状态/数量/成交量
- 成交：按 (contract, direction, offset) 聚合数量，比较当日成交

调用方负责从 CTP 查询快照、从 PG 读取本地成交/委托/持仓，并决定
reconciled=False 时是否阻断报单。
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from ...common.types import ZERO


def _dec(value: object) -> Decimal:
    if value in (None, ""):
        return ZERO
    try:
        return Decimal(str(value))
    except ArithmeticError:
        return ZERO


def _direction(value: object) -> str:
    text = str(value or "0").upper()
    # 报单方向：0=买、1=卖；持仓方向：2=多、3=空（CTP PosiDirection）。
    if text in {"0", "2", "LONG", "BUY", "B"}:
        return "LONG"
    return "SHORT"


def _offset(value: object) -> str:
    text = str(value or "0").upper()
    return "OPEN" if text in {"0", "OPEN"} else "CLOSE"


@dataclass(frozen=True)
class BrokerPosition:
    contract: str
    direction: str
    quantity: Decimal
    today_quantity: Decimal
    yesterday_quantity: Decimal


@dataclass(frozen=True)
class BrokerOrder:
    order_ref: str
    contract: str
    status: str
    quantity: Decimal
    filled_quantity: Decimal


@dataclass(frozen=True)
class BrokerTrade:
    trade_id: str
    order_ref: str
    contract: str
    direction: str
    offset: str
    quantity: Decimal


@dataclass(frozen=True)
class ReconciliationReport:
    checked_at: datetime
    position_diffs: tuple[str, ...]
    order_diffs: tuple[str, ...]
    trade_diffs: tuple[str, ...]

    @property
    def ok(self) -> bool:
        return not (self.position_diffs or self.order_diffs or self.trade_diffs)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "checked_at": self.checked_at.isoformat(),
            "position_diffs": list(self.position_diffs),
            "order_diffs": list(self.order_diffs),
            "trade_diffs": list(self.trade_diffs),
        }


def broker_position(payload: dict[str, Any]) -> BrokerPosition:
    return BrokerPosition(
        contract=str(payload.get("InstrumentID", "")),
        direction=_direction(payload.get("PosiDirection") or payload.get("Direction")),
        quantity=_dec(payload.get("Position")),
        today_quantity=_dec(payload.get("TodayPosition")),
        yesterday_quantity=_dec(payload.get("YdPosition")),
    )


def broker_order(payload: dict[str, Any], status: str) -> BrokerOrder:
    return BrokerOrder(
        order_ref=str(payload.get("OrderRef", "")),
        contract=str(payload.get("InstrumentID", "")),
        status=status,
        quantity=_dec(payload.get("VolumeTotalOriginal")),
        filled_quantity=_dec(payload.get("VolumeTraded")),
    )


def broker_trade(payload: dict[str, Any]) -> BrokerTrade:
    return BrokerTrade(
        trade_id=str(payload.get("TradeID", "")),
        order_ref=str(payload.get("OrderRef", "")),
        contract=str(payload.get("InstrumentID", "")),
        direction=_direction(payload.get("Direction")),
        offset=_offset(payload.get("OffsetFlag")),
        quantity=_dec(payload.get("Volume")),
    )


def compare_positions(
    local: list[dict[str, Any]], broker: list[BrokerPosition]
) -> tuple[str, ...]:
    local_agg: dict[tuple[str, str], dict[str, Decimal]] = defaultdict(
        lambda: {"quantity": ZERO, "today": ZERO, "yesterday": ZERO}
    )
    for item in local:
        key = (str(item.get("contract", "")), _direction(item.get("direction")))
        local_agg[key]["quantity"] += _dec(item.get("quantity"))
        local_agg[key]["today"] += _dec(item.get("today_quantity"))
        local_agg[key]["yesterday"] += _dec(item.get("yesterday_quantity"))
    broker_agg: dict[tuple[str, str], dict[str, Decimal]] = defaultdict(
        lambda: {"quantity": ZERO, "today": ZERO, "yesterday": ZERO}
    )
    for broker_row in broker:
        key = (broker_row.contract, broker_row.direction)
        broker_agg[key]["quantity"] += broker_row.quantity
        broker_agg[key]["today"] += broker_row.today_quantity
        broker_agg[key]["yesterday"] += broker_row.yesterday_quantity
    diffs: list[str] = []
    for key in sorted(set(local_agg) | set(broker_agg)):
        lv = local_agg[key]
        bv = broker_agg[key]
        if lv["quantity"] != bv["quantity"]:
            diffs.append(
                f"持仓不一致 {key[0]} {key[1]} 本地={lv['quantity']} 柜台={bv['quantity']}"
            )
        elif lv["today"] != bv["today"] or lv["yesterday"] != bv["yesterday"]:
            diffs.append(
                f"今昨仓不一致 {key[0]} {key[1]} "
                f"本地={lv['today']}/{lv['yesterday']} 柜台={bv['today']}/{bv['yesterday']}"
            )
    return tuple(diffs)


def compare_orders(
    local: list[dict[str, Any]], broker: list[BrokerOrder]
) -> tuple[str, ...]:
    """活动委托必须都能在柜台找到且状态/数量一致。"""
    active = {"PENDING", "SUBMITTED", "PARTIAL"}
    broker_by_ref = {order.order_ref: order for order in broker if order.order_ref}
    diffs: list[str] = []
    matched: set[str] = set()
    for item in local:
        status = str(item.get("status", "")).upper()
        if status not in active:
            continue
        order_id = str(item.get("order_id", ""))
        ref = order_id[-12:]
        matched.add(ref)
        target = broker_by_ref.get(ref)
        if target is None:
            diffs.append(f"本地活动委托柜台不存在 {order_id} {item.get('contract', '')}")
            continue
        if status != target.status:
            diffs.append(f"委托状态不一致 {order_id} 本地={status} 柜台={target.status}")
        if _dec(item.get("filled_quantity")) != target.filled_quantity:
            diffs.append(
                f"委托成交量不一致 {order_id} "
                f"本地={_dec(item.get('filled_quantity'))} 柜台={target.filled_quantity}"
            )
    for ref, order in broker_by_ref.items():
        if ref not in matched and order.status in active:
            diffs.append(f"柜台活动委托本地不存在 {ref} {order.contract}")
    return tuple(diffs)


def compare_trades(
    local: list[dict[str, Any]], broker: list[BrokerTrade]
) -> tuple[str, ...]:
    """按 (contract, direction, offset) 聚合当日成交量。"""
    local_agg: dict[tuple[str, str, str], Decimal] = defaultdict(lambda: ZERO)
    for item in local:
        key = (
            str(item.get("contract", "")),
            _direction(item.get("direction")),
            _offset(item.get("offset")),
        )
        local_agg[key] += _dec(item.get("quantity"))
    broker_agg: dict[tuple[str, str, str], Decimal] = defaultdict(lambda: ZERO)
    for trade in broker:
        broker_agg[(trade.contract, trade.direction, trade.offset)] += trade.quantity
    diffs: list[str] = []
    for key in sorted(set(local_agg) | set(broker_agg)):
        if local_agg[key] != broker_agg[key]:
            diffs.append(
                f"成交数量不一致 {key[0]} {key[1]} {key[2]} "
                f"本地={local_agg[key]} 柜台={broker_agg[key]}"
            )
    return tuple(diffs)


def reconcile(
    *,
    local_positions: list[dict[str, Any]],
    broker_positions: list[BrokerPosition],
    local_orders: list[dict[str, Any]],
    broker_orders: list[BrokerOrder],
    local_trades: list[dict[str, Any]],
    broker_trades: list[BrokerTrade],
    checked_at: datetime | None = None,
) -> ReconciliationReport:
    return ReconciliationReport(
        checked_at=checked_at or datetime.now(UTC),
        position_diffs=compare_positions(local_positions, broker_positions),
        order_diffs=compare_orders(local_orders, broker_orders),
        trade_diffs=compare_trades(local_trades, broker_trades),
    )


__all__ = [
    "BrokerOrder",
    "BrokerPosition",
    "BrokerTrade",
    "ReconciliationReport",
    "broker_order",
    "broker_position",
    "broker_trade",
    "compare_orders",
    "compare_positions",
    "compare_trades",
    "reconcile",
]
