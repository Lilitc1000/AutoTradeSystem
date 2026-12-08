"""实盘对账（M4-E A）：本地 PG 投影 vs CTP 柜台快照。

只做纯比较，不碰 CTP/DB：
- 持仓：按 (contract, direction) 比较净数量；**总持仓**不一致才阻断报单。
  今仓/昨仓不一致降级为 warning（B8）：7x24 虚拟交易日下本地无法可靠推算
  今昨仓，柜台快照才是权威；展示/平仓拆分以柜台 TodayPosition/YdPosition 为准。
- 委托：按 (FrontID, SessionID, OrderRef) 三件套匹配，比较活动委托状态/数量/成交量；
  本地缺 OrderRef 时明确报错，禁止用 order_id 尾号伪装匹配（M3/Wave 1-A）。
  柜台原始 OrderStatus=5 是 SimNow 7x24 撤单终态，本地活动委托尚未收到终态
  回报时不报状态差异（B7）。
- 成交：按 (contract, direction, offset) 聚合数量，比较同一柜台交易日的成交；
  柜台 TradeDate（7x24 虚拟交易日）优先，本地 trade_date 为空才回退交易日起点

调用方负责从 CTP 查询快照、从 PG 读取本地成交/委托/持仓，并决定
reconciled=False 时是否阻断报单。
"""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from ....common.beijing_time import CST, now_cst
from ....common.contract_key import contract_key
from ....common.types import ZERO
from .order_projection import RESERVATION_REASON
from .projections import trading_day_start

logger = logging.getLogger(__name__)

# P0-4：历史重复行（提交投影失败期间生成的 ctp:* 行）完成合并/标记后，
# 对账必须排除，不能让它阻断活动委托核对。只标记，不删除账本。
LEGACY_DUPLICATE_REASON = "legacy_duplicate"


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
    # CTP 撤单/对账定位三件套（旧数据/测试可缺省为 0）
    front_id: int = 0
    session_id: int = 0
    # B7：柜台原始 OrderStatus。SimNow 7x24 撤单终态为 5，但 5 也可能是
    # 未成交过渡；对账只在“本地已 CANCELLED 且柜台原始状态为 5”时认为一致，
    # 不用本地终态掩盖柜台真实的 2/3 挂单。
    raw_status: str = ""


@dataclass(frozen=True)
class BrokerTrade:
    trade_id: str
    order_ref: str
    contract: str
    direction: str
    offset: str
    quantity: Decimal
    # CTP TradeDate（YYYYMMDD）。7x24 SimNow 会返回虚拟交易日（如 20261102），
    # 与本地自然日不同，对账必须按柜台交易日而不是 datetime.now() 过滤。
    trade_date: str | None = None


@dataclass(frozen=True)
class ReconciliationReport:
    checked_at: datetime
    position_diffs: tuple[str, ...]
    order_diffs: tuple[str, ...]
    trade_diffs: tuple[str, ...]
    # B8：今昨仓不一致只作诊断告警，不进入 position_diffs、不阻断报单。
    position_warnings: tuple[str, ...] = ()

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
            "warnings": list(self.position_warnings),
        }


def first_broker_trade_date(rows: list[dict[str, Any]]) -> str | None:
    """柜台成交快照的首个非空 TradeDate（P0-3 回退路径）。

    7x24 SimNow 返回的 TradeDate 可能是虚拟交易日（如 20261102），与本地
    自然日不同；对账必须以柜台交易日为准，不能再用 ``datetime.now()``
    的自然日过滤本地成交（否则本地当日成交恒为 0，trade_diffs 永久非空）。

    注意：单个成交的 TradeDate 不代表“柜台当前交易日”。331 事件（2026-11-11）
    中 09:20 的成交快照仍返回 11-10 夜盘成交（TradeDate=20261110），若据此
    过滤会连 11-10 日盘成交一起纳入，而柜台不返回它们 → 对账永久失败。
    因此仅在 ``reconcile_trade_date`` 拿不到资金快照 TradingDay 时回退。
    """
    for row in rows:
        text = str(row.get("TradeDate") or "").strip()
        if text:
            return text
    return None


def reconcile_trade_date(
    snapshot: dict[str, Any], broker_trade_rows: list[dict[str, Any]]
) -> str | None:
    """成交对账的柜台交易日口径：资金快照 TradingDay 优先（P0-3 修正）。

    柜台资金快照的 ``TradingDay`` 才是“当前交易日”；成交快照的
    ``TradeDate`` 是单笔成交所属日，可能停留在上一交易日（SimNow）。
    拿不到 TradingDay 时保持旧回退（成交快照首个 TradeDate），
    绝不因缺字段而缩小对账范围（fail-closed）。
    """
    trading_day = str(snapshot.get("trading_day") or "").strip()
    if trading_day:
        return trading_day
    return first_broker_trade_date(broker_trade_rows)


def position_direction(payload: dict[str, Any]) -> str:
    """CTP 持仓方向：2=多、3=空；兼容测试/旧快照的 LONG/SHORT。"""
    raw = str(payload.get("PosiDirection") or payload.get("Direction") or "2").upper()
    return "SHORT" if raw in {"3", "SHORT", "SELL", "S"} else "LONG"


def broker_scope_totals(
    rows: Iterable[Mapping[str, Any]],
) -> dict[tuple[str, str], Decimal]:
    """成功柜台持仓快照 → ``(contract_key, direction) → 累计持仓``（含 0）。

    同一 (contract, direction) 的多行（今/昨仓或分笔持仓）按 ``Position``
    累加；查询失败不走此函数（调用方只在拿到成功快照后调用），绝不把不可用
    当成 flat。金额口径只用于 B-020 缩量，不替代订单级保护量计算。
    """
    totals: dict[tuple[str, str], Decimal] = {}
    for raw in rows:
        position = broker_position(dict(raw))
        if not position.contract:
            continue
        key = (contract_key(position.contract), position.direction)
        totals[key] = totals.get(key, ZERO) + position.quantity
    return totals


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
        front_id=_int(payload.get("FrontID")),
        session_id=_int(payload.get("SessionID")),
        raw_status=str(payload.get("OrderStatus") or "").strip(),
    )


def _int(value: object) -> int:
    try:
        return int(str(value or 0))
    except (TypeError, ValueError):
        return 0


def broker_trade(payload: dict[str, Any]) -> BrokerTrade:
    return BrokerTrade(
        trade_id=str(payload.get("TradeID", "")),
        order_ref=str(payload.get("OrderRef", "")),
        contract=str(payload.get("InstrumentID", "")),
        direction=_direction(payload.get("Direction")),
        offset=_offset(payload.get("OffsetFlag")),
        quantity=_dec(payload.get("Volume")),
        trade_date=str(payload.get("TradeDate") or "").strip() or None,
    )


def compare_position_buckets(
    local: list[dict[str, Any]], broker: list[BrokerPosition]
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """比较持仓 → (阻断差异, 诊断告警)。

    B8：只有**总持仓**不一致才阻断对账；今昨仓不一致只作 warning。原因：
    SimNow 7x24 的成交 TradeDate 是虚拟交易日（如 20261102），本地按自然
    时间投影无法可靠判断“今仓”，柜台 TodayPosition/YdPosition 才是权威。
    完全忽略今昨差异会让展示口径失真，因此保留 warning 供定位；但不能
    因为它 fail-closed 阻断所有报单（含只减仓平仓）。
    """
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
    warnings: list[str] = []
    for key in sorted(set(local_agg) | set(broker_agg)):
        lv = local_agg[key]
        bv = broker_agg[key]
        if lv["quantity"] != bv["quantity"]:
            diffs.append(
                f"持仓不一致 {key[0]} {key[1]} 本地={lv['quantity']} 柜台={bv['quantity']}"
            )
        elif lv["today"] != bv["today"] or lv["yesterday"] != bv["yesterday"]:
            warnings.append(
                f"今昨仓不一致 {key[0]} {key[1]} "
                f"本地={lv['today']}/{lv['yesterday']} 柜台={bv['today']}/{bv['yesterday']}"
                "（以柜台快照为准，不阻断报单）"
            )
    return tuple(diffs), tuple(warnings)


def compare_positions(
    local: list[dict[str, Any]], broker: list[BrokerPosition]
) -> tuple[str, ...]:
    """只返回阻断性持仓差异（总持仓）；今昨仓差异见 compare_position_buckets。"""
    diffs, _warnings = compare_position_buckets(local, broker)
    return diffs


def compare_orders(
    local: list[dict[str, Any]], broker: list[BrokerOrder]
) -> tuple[str, ...]:
    """活动委托必须都能在柜台按三件套找到且状态/数量一致。

    M3：本地订单必须保存真实 OrderRef/FrontID/SessionID；旧实现用
    ``order_id[-12:]`` 当 OrderRef 永不匹配（order_id 是 hash，OrderRef 是
    会话递增数字），且会串单。本地缺三件套时明确报错，不伪装匹配。

    B7：柜台原始 ``OrderStatus=5`` 是 SimNow 7x24 撤单终态。本地活动委托
    与柜台 5 匹配时视为“已撤/一致”，不报状态差异；数量和成交量仍必须
    一致（不能借撤单掩盖超量/漏成交）。
    """
    active = {"PENDING", "SUBMITTED", "PARTIAL"}
    broker_by_key = {
        (int(order.front_id), int(order.session_id), order.order_ref): order
        for order in broker
        if order.order_ref
    }
    # B7：本地已撤单的三件套。柜台 OrderStatus=5 在 SimNow 7x24 上既是
    # 撤单终态也是可能的过渡态；只有本地明确 CANCELLED 时才把柜台的 5
    # 视为已撤，避免“本地已撤、柜台 5”被误报为活动委托不一致。
    local_cancelled: set[tuple[int, int, str]] = set()
    for item in local:
        if str(item.get("status", "")).upper() != "CANCELLED":
            continue
        ref = str(item.get("order_ref") or "").strip()
        raw_front = item.get("front_id")
        raw_session = item.get("session_id")
        if not ref or raw_front in (None, "") or raw_session in (None, ""):
            continue
        local_cancelled.add((int(raw_front), int(raw_session), ref))
    diffs: list[str] = []
    matched: set[tuple[int, int, str]] = set()
    for item in local:
        status = str(item.get("status", "")).upper()
        if status not in active:
            continue
        # P0-4：已合并/标记的遗留重复行不参与对账（账本行仍保留）。
        if str(item.get("reject_reason") or "").strip() == LEGACY_DUPLICATE_REASON:
            continue
        order_id = str(item.get("order_id", ""))
        contract = str(item.get("contract", ""))
        ref = str(item.get("order_ref") or "").strip()
        if (
            not ref
            and str(item.get("reject_reason") or "").startswith(RESERVATION_REASON)
        ):
            # F-82：幂等占位行尚未下发柜台（无 OrderRef）——它是出口内部
            # 占位，不是“缺三件套的柜台委托”，不得永久阻断账号对账。
            # 一旦投影补上 OrderRef，本分支不再命中，仍按三件套正常核对；
            # 未下发即失败的行会被置 REJECTED（不再处于 active）。
            continue
        if not ref:
            diffs.append(f"本地订单缺 OrderRef {order_id} {contract}")
            continue
        raw_front = item.get("front_id")
        raw_session = item.get("session_id")
        if raw_front in (None, "") or raw_session in (None, ""):
            diffs.append(f"本地订单缺 FrontID/SessionID {order_id} {contract} OrderRef={ref}")
            continue
        key = (int(raw_front), int(raw_session), ref)
        matched.add(key)
        target = broker_by_key.get(key)
        if target is None:
            diffs.append(
                f"本地活动委托柜台不存在 {order_id} {contract} "
                f"FrontID={key[0]} SessionID={key[1]} OrderRef={key[2]}"
            )
            continue
        if status != target.status and not (
            target.raw_status == "5" and status in active
        ):
            diffs.append(
                f"委托状态不一致 {order_id} OrderRef={ref} 本地={status} 柜台={target.status}"
            )
        # P1-1：委托量必须与柜台 VolumeTotalOriginal 一致；本地委托量被成交
        # 累计量撑大时在这里暴露，而不是静默通过。
        local_quantity = _dec(item.get("quantity"))
        if local_quantity != target.quantity:
            diffs.append(
                f"委托数量不一致 {order_id} OrderRef={ref} "
                f"本地={local_quantity} 柜台={target.quantity}"
            )
        if _dec(item.get("filled_quantity")) != target.filled_quantity:
            diffs.append(
                f"委托成交量不一致 {order_id} OrderRef={ref} "
                f"本地={_dec(item.get('filled_quantity'))} 柜台={target.filled_quantity}"
            )
    for key, order in broker_by_key.items():
        if key not in matched and order.status in active:
            if key in local_cancelled and order.raw_status == "5":
                continue
            diffs.append(
                f"柜台活动委托本地不存在 FrontID={key[0]} SessionID={key[1]} "
                f"OrderRef={key[2]} {order.contract}"
            )
    return tuple(diffs)


def _parse_ts(value: object) -> datetime | None:
    """ISO 时间字符串 → aware datetime；naive 按 UTC（与 projections 一致）。"""
    if value in (None, ""):
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def _trade_day_start(trade_date: str) -> datetime | None:
    """柜台交易日（YYYYMMDD）→ 该交易日的起点（UTC aware）。

    以当天 09:00（日盘）作为 ``trading_day_start`` 的输入：交易日 20261102
    的起点是 20261101 21:00（夜盘归属该交易日），覆盖日盘与跨零点夜盘。
    """
    try:
        day = datetime.strptime(trade_date, "%Y%m%d")
    except ValueError:
        return None
    return trading_day_start(day.replace(hour=9, tzinfo=CST))


def _local_trade_in_day(
    item: dict[str, Any], trade_date: str, day_start: datetime
) -> bool:
    """本地成交是否属于柜台交易日。

    - 有 trade_date：必须等于柜台交易日（CTP TradeDate 原始值）；
    - trade_date 为空（旧数据/手工导入）：回退到交易日起点，ts >= day_start。
    """
    local_date = str(item.get("trade_date") or "").strip()
    if local_date:
        return local_date == trade_date
    ts = _parse_ts(item.get("ts"))
    return ts is not None and ts >= day_start


def compare_trades(
    local: list[dict[str, Any]],
    broker: list[BrokerTrade],
    trade_date: str | None = None,
) -> tuple[str, ...]:
    """按 (contract, direction, offset) 聚合成交量。

    ``trade_date`` 为柜台快照的 TradeDate（首个非空值）时，只比较该柜台
    交易日的成交；本地 trade_date 为空时回退交易日起点。柜台成交自身
    trade_date 为空（无法判定）时保留，宁可报 diff 也不漏算（fail-closed）。
    ``trade_date`` 为空时保持旧行为：调用方已按本地自然日筛选。
    """
    day_start: datetime | None = None
    if trade_date:
        day_start = _trade_day_start(trade_date)
        if day_start is None:
            logger.warning(
                "柜台成交 TradeDate 非法（%r），回退调用方给定的成交范围", trade_date
            )
            trade_date = None

    local_agg: dict[tuple[str, str, str], Decimal] = defaultdict(lambda: ZERO)
    for item in local:
        if (
            trade_date
            and day_start is not None
            and not _local_trade_in_day(item, trade_date, day_start)
        ):
            continue
        key = (
            str(item.get("contract", "")),
            _direction(item.get("direction")),
            _offset(item.get("offset")),
        )
        local_agg[key] += _dec(item.get("quantity"))
    broker_agg: dict[tuple[str, str, str], Decimal] = defaultdict(lambda: ZERO)
    for trade in broker:
        if trade_date and trade.trade_date and trade.trade_date != trade_date:
            continue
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
    trade_date: str | None = None,
) -> ReconciliationReport:
    position_diffs, position_warnings = compare_position_buckets(
        local_positions, broker_positions
    )
    return ReconciliationReport(
        checked_at=checked_at or datetime.now(UTC),
        position_diffs=position_diffs,
        order_diffs=compare_orders(local_orders, broker_orders),
        trade_diffs=compare_trades(local_trades, broker_trades, trade_date=trade_date),
        position_warnings=position_warnings,
    )


def reconcile_log_day(trading_day: str | None) -> str:
    """周期对账日志的交易日键：柜台资金快照 TradingDay 优先，缺失回退北京自然日。

    不复用 ``reconcile_trade_date``：它缺失 TradingDay 时会回退到单笔成交的
    TradeDate（可能是上一交易日），不适合作为日志跨日重置的键。
    """
    text = str(trading_day or "").strip()
    if text:
        return text
    return now_cst().strftime("%Y%m%d")


def reconcile_failure_signature(report: ReconciliationReport) -> str:
    """失败日志的稳定签名：只由差异内容构成，不含时间戳/检查时刻。"""
    return " ".join(
        [
            "position=" + "|".join(sorted(report.position_diffs)),
            "order=" + "|".join(sorted(report.order_diffs)),
            "trade=" + "|".join(sorted(report.trade_diffs)),
        ]
    )


def reconcile_warning_signature(report: ReconciliationReport) -> str:
    """今昨仓诊断日志的稳定签名：诊断内容不变则不重复输出。"""
    return "|".join(sorted(report.position_warnings))


__all__ = [
    "LEGACY_DUPLICATE_REASON",
    "BrokerOrder",
    "BrokerPosition",
    "BrokerTrade",
    "ReconciliationReport",
    "broker_order",
    "broker_position",
    "broker_scope_totals",
    "broker_trade",
    "compare_orders",
    "compare_position_buckets",
    "compare_positions",
    "compare_trades",
    "first_broker_trade_date",
    "position_direction",
    "reconcile",
    "reconcile_failure_signature",
    "reconcile_log_day",
    "reconcile_trade_date",
    "reconcile_warning_signature",
]
