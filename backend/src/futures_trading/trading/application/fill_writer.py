"""成交落库协程（P1）：trade.fill → PG orders/trades。

为什么需要：实盘链路此前只把成交应用到 strategy_core 内存组合，PG 的
orders/trades 表无人写——持仓表、成交明细、账户摘要全部无数据源。
本协程消费 trade.fill（单一交易出口广播），把成交投影落库；持仓/账户
一律从 trades 推导（projections.py），双写不一致无从发生。

Wave 1-A 修正（M1/M16/M3）：
- trade.fill 的 ``quantity`` 是**本笔**成交量，``filled_quantity`` 是订单
  **累计**成交量——Trade.quantity 必须落本笔量，订单累计量由 trades 聚合；
- ``trade_id`` 是柜台成交唯一号，重复投递（重启补拉/重复对账/网络重发）
  不得重复插入，也不得重复增加订单成交量；
- 成交时间用 CTP ``TradeDate + TradeTime`` 组合，跨零点不再用“收到当天”补日期。

Wave 1-B（P0-3）：
- ``orders.quantity`` 是委托量，只能来自提交投影/委托回报；成交回报不得
  用累计成交量冒充委托量；
- 提交投影缺失时仍要落成交（不能丢），但订单以本笔成交量作占位、状态置
  PARTIAL、reject_reason 显式标记“委托量未知”并告警，绝不显示为正常 FILLED；
- 同时落库的提交投影（quantity=3）优先：两笔成交 1+2 后 quantity=3、filled=3。

已知边界（P1 接受，文档注明）：trade.fill 是 Redis pub/sub——api_dashboard
停机期间的成交会丢失（对账补齐走 CTP ReqQryOrder，属 Wave 2 修复通道）。
"""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from ..infrastructure.messaging.bus import MessageBus
from ..infrastructure.persistence.database import database
from ..infrastructure.persistence.models import Order, RiskEvent, Trade
from .order_projection import (
    MISSING_SUBMIT_PROJECTION,
    insert_trade_if_new,
    refresh_order_fill,
    upsert_order,
)
from .protective_order_service import upsert_bracket_from_fill

logger = logging.getLogger(__name__)

# P1-3：成交回报账号与已有订单归属不一致时的 P0 风险事件规则名。
FILL_ACCOUNT_MISMATCH_RULE = "FILL_ACCOUNT_MISMATCH"


def _dec(value: object) -> Decimal:
    if value in (None, ""):
        return Decimal("0")
    try:
        return Decimal(str(value))
    except ArithmeticError:
        return Decimal("0")


def _warn_commission(
    *,
    order_id: str,
    trade_id: str | None,
    contract: str,
    trade_date: str | None,
    commission: Decimal,
    source: str,
    has_value: bool,
) -> None:
    """W2-07：手续费缺失/非法/为 0 时告警（trades.commission 仍按 0 落库）。

    来源标记由 CTP mapping 透传（ctp/ctp_zero/missing/invalid）。不新增
    schema：来源只进日志，金额仍以 ``trades.commission`` 为准；结算/对账
    可用 ``SUM(trades.commission)`` 汇总，缺失笔数靠日志追溯。
    """
    if not has_value or source == "missing":
        logger.warning(
            "成交手续费缺失（来源=%s），按 0 落库，需用结算单/资金流水核对："
            "order_id=%s trade_id=%s contract=%s trade_date=%s",
            "missing",
            order_id,
            trade_id,
            contract,
            trade_date,
        )
        return
    if source == "invalid":
        logger.warning(
            "成交手续费非法（无法解析），按 0 落库：order_id=%s trade_id=%s "
            "contract=%s trade_date=%s",
            order_id,
            trade_id,
            contract,
            trade_date,
        )
        return
    if commission == Decimal("0"):
        logger.warning(
            "成交手续费为 0（来源=%s），请用结算单/资金流水核对，勿静默视为真实 0："
            "order_id=%s trade_id=%s contract=%s trade_date=%s",
            source or "unknown",
            order_id,
            trade_id,
            contract,
            trade_date,
        )


_BEIJING = ZoneInfo("Asia/Shanghai")


def _parse_trade_date(value: object) -> date | None:
    """CTP TradeDate（YYYYMMDD）→ date；空/非法 → None。"""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.strptime(text, "%Y%m%d").date()
    except ValueError:
        return None


def _parse_fill_ts(value: object, trade_date: object = None) -> datetime:
    """CTP TradeDate + TradeTime（北京时间）→ UTC aware datetime。

    - 有 TradeDate 必须用成交日期组合，跨零点（夜盘 00:30）不会补成“收到当天”；
    - 缺 TradeDate 才回退北京时间当天，保持旧行为；
    - 时间解析失败 → now。CTP 时间是北京时间，不能直接贴 UTC 标签。
    """
    now = datetime.now(_BEIJING)
    day = _parse_trade_date(trade_date) or now.date()
    try:
        parsed = datetime.strptime(str(value or ""), "%H:%M:%S")
    except ValueError:
        return datetime.now(UTC)
    return datetime.combine(day, parsed.time(), tzinfo=_BEIJING).astimezone(UTC)


async def _find_trade(session: Any, *, account_id: int | None, trade_id: str) -> int | None:
    """按 (account_id, trade_id) 查成交。

    account_id 为空时只匹配历史 NULL 行；account_id 已知时额外把「成交行
    account_id 为空但订单归属该账号」的迁移前旧行视为重复，避免补拉成交
    在迁移后重复落库、重复累计订单成交量。
    """
    stmt = select(Trade.id).where(Trade.trade_id == trade_id)
    account_filter = (
        Trade.account_id.is_(None) if account_id is None else Trade.account_id == account_id
    )
    row = (await session.execute(stmt.where(account_filter).limit(1))).scalar_one_or_none()
    if row is not None:
        return int(row)
    if account_id is None:
        return None
    legacy = (
        await session.execute(
            select(Trade.id)
            .join(Order, Trade.order_pk == Order.id)
            .where(
                Trade.trade_id == trade_id,
                Trade.account_id.is_(None),
                Order.account_id == account_id,
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    return int(legacy) if legacy is not None else None


class FillWriter:
    """消费 trade.fill → upsert orders + append trades（account+trade_id 幂等）。"""

    def __init__(self, bus: MessageBus | None = None) -> None:
        self._bus = bus or MessageBus()

    async def run(self) -> None:
        logger.info("成交落库协程启动（trade.fill → PG）")
        try:
            async for _channel, payload in self._bus.subscribe("trade.fill"):
                try:
                    await self.persist(payload)
                except Exception as exc:  # noqa: BLE001  # 单条失败不杀死协程
                    logger.warning("成交落库失败: %s payload=%s", exc, payload)
        finally:
            await self._bus.close()

    async def persist(self, fill: dict[str, object]) -> bool:
        """落一条成交；缺 order_id/重复 trade_id 返回 False。"""
        order_id = str(fill.get("order_id") or "")
        if not order_id:
            return False
        contract = str(fill.get("contract") or "")
        symbol = str(fill.get("symbol") or "".join(ch for ch in contract if not ch.isdigit()))
        direction = str(fill.get("direction") or "LONG")
        offset = str(fill.get("offset") or "OPEN")
        # M1：本笔成交量是 quantity；filled_quantity 是订单累计量（不能落进 Trade.quantity）
        per_fill = _dec(fill.get("quantity") or fill.get("filled_quantity"))
        cumulative = _dec(fill.get("filled_quantity") or fill.get("quantity"))
        if per_fill <= 0:
            return False
        cumulative = max(cumulative, per_fill)
        price = _dec(fill.get("price"))
        commission = _dec(fill.get("commission"))
        avg = _dec(fill.get("avg_fill_price")) or price
        status = str(fill.get("status") or "FILLED")
        instance_id = str(fill.get("instance_id") or "manual")
        raw_account_id = fill.get("account_id")
        account_id = int(str(raw_account_id)) if raw_account_id not in (None, "") else None
        raw_stop = fill.get("stop_loss_price")
        raw_take = fill.get("take_profit_price")
        stop_loss = Decimal(str(raw_stop)) if raw_stop not in (None, "") else None
        take_profit = Decimal(str(raw_take)) if raw_take not in (None, "") else None
        trailing_mode = str(fill.get("trailing_mode") or "NONE")
        raw_trail = fill.get("trail_distance")
        trail_distance = Decimal(str(raw_trail)) if raw_trail not in (None, "") else None
        trade_id = str(fill.get("trade_id") or "").strip() or None
        trade_date = str(fill.get("trade_date") or "").strip() or None
        ts = _parse_fill_ts(fill.get("ts"), trade_date)

        async with database.session() as session:
            try:
                existing_order = (
                    await session.execute(select(Order).where(Order.order_id == order_id))
                ).scalar_one_or_none()
                if account_id is None and existing_order is not None:
                    # 成交 payload 缺 account_id（旧网关/兼容路径）时以订单归属为准。
                    account_id = existing_order.account_id
                if (
                    existing_order is not None
                    and existing_order.account_id is not None
                    and account_id is not None
                    and int(existing_order.account_id) != int(account_id)
                ):
                    # P1-3 fail-closed：成交账号与订单归属不一致时拒绝落库，
                    # 不得写出跨账号成交行；写 P0 风险事件供对账/人工处置。
                    logger.error(
                        "成交账号与订单归属不一致，拒绝落库：order_id=%s trade_id=%s "
                        "order_account=%s fill_account=%s",
                        order_id,
                        trade_id,
                        existing_order.account_id,
                        account_id,
                    )
                    session.add(
                        RiskEvent(
                            rule=FILL_ACCOUNT_MISMATCH_RULE,
                            severity="P0",
                            instance_id=existing_order.instance_id,
                            detail={
                                "order_id": order_id,
                                "trade_id": trade_id or "",
                                "order_account_id": str(existing_order.account_id),
                                "fill_account_id": str(account_id),
                            },
                        )
                    )
                    return False
                if trade_id is not None:
                    existing_trade = await _find_trade(
                        session, account_id=account_id, trade_id=trade_id
                    )
                    if existing_trade is not None:
                        return False  # M16：重复回报不落库、不加订单成交量
                if existing_order is None:
                    # P0-3：提交投影缺失。成交仍必须落库，但委托量未知——用本笔
                    # 成交量作占位数量、强制 PARTIAL + reject_reason 标记并告警，
                    # 绝不让 filled_quantity == quantity 显示成正常 FILLED。
                    order_quantity = per_fill
                    order_status = "PARTIAL"
                    filled_value = per_fill
                    reject_reason = MISSING_SUBMIT_PROJECTION
                    logger.warning(
                        "成交落库时提交投影缺失：order_id=%s trade_id=%s 委托量未知，"
                        "以本笔成交量占位并标记（不冒充委托量）",
                        order_id,
                        trade_id,
                    )
                else:
                    # 已有委托量（提交投影/委托回报）：成交只推进成交量，不动 quantity。
                    order_quantity = Decimal(str(existing_order.quantity))
                    order_status = status
                    filled_value = min(cumulative, order_quantity)
                    reject_reason = None
                # W2-07：手续费缺失/非法/为 0 必须可观测（不新增 schema）。
                # 放在重复成交检查之后，避免同一笔重复投递反复告警。
                _warn_commission(
                    order_id=order_id,
                    trade_id=trade_id,
                    contract=contract,
                    trade_date=trade_date,
                    commission=commission,
                    source=str(fill.get("commission_source") or "").strip(),
                    has_value=fill.get("commission") not in (None, ""),
                )
                order_pk = await upsert_order(
                    session,
                    {
                        "order_id": order_id,
                        "idempotency_key": f"fill:{order_id}",
                        "account_id": account_id,
                        "instance_id": instance_id,
                        "signal_id": (str(fill["signal_id"]) if fill.get("signal_id") else None),
                        "contract": contract,
                        "symbol": symbol,
                        "direction": direction,
                        "offset": offset,
                        # 委托量：已有订单保持原值（更新不修改 quantity）；缺失投影
                        # 时本笔成交量只是占位，不是委托量语义。
                        "quantity": order_quantity,
                        "price_type": "LIMIT",
                        "limit_price": price if price > 0 else None,
                        "status": order_status,
                        "filled_quantity": filled_value,
                        "avg_fill_price": avg if avg > 0 else None,
                        "reject_reason": reject_reason,
                        # P2-05：成交回报的柜台成交日期（TradeDate 原样）可补订单
                        # 的 broker_trading_day；成交回报没有 InsertTime，不写报单时间。
                        "broker_trading_day": trade_date,
                    },
                )
                inserted = await insert_trade_if_new(
                    session,
                    order_pk=order_pk,
                    account_id=account_id,
                    quantity=per_fill,
                    price=price,
                    commission=commission,
                    trade_id=trade_id,
                    trade_date=trade_date,
                    ts=ts,
                )
                if not inserted:
                    return False
                total_filled = await refresh_order_fill(session, order_pk, status=order_status)
                if account_id is not None and offset == "OPEN":
                    # 与成交落库同事务：保护单创建失败会回滚成交，不再出现
                    # “成交已落库、保护单静默丢失”（P1-10）。
                    await upsert_bracket_from_fill(
                        parent_order_id=order_id,
                        account_id=account_id,
                        instance_id=instance_id,
                        contract=contract,
                        symbol=symbol,
                        direction=direction,
                        quantity=total_filled,
                        stop_loss_price=stop_loss,
                        take_profit_price=take_profit,
                        trailing_mode=trailing_mode,
                        trail_distance=trail_distance,
                        db_session=session,
                    )
            except IntegrityError as exc:
                # P1-1：并发重复成交/订单投影冲突。显式回滚后按重复处理，
                # 不让单条冲突打断 trade.fill 消费协程。
                await session.rollback()
                logger.warning(
                    "成交落库唯一键冲突，已忽略重复：order_id=%s trade_id=%s err=%s",
                    order_id,
                    trade_id,
                    exc,
                )
                return False
        return True


__all__ = ["FillWriter"]
