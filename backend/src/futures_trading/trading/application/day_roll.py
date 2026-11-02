"""日切：收盘/新交易日边界写入 DailyPnl，并重置实例当日盈亏。

期货交易日以 21:00 为界；调度器（strategy_core）每 60 秒调用一次，
按交易日起点幂等。持仓的今仓→昨仓由 projections/StrategyRuntime 按
同一 21:00 边界处理，本模块负责持久化日快照。
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select

from ...common.instrument_registry import get_instrument
from ..infrastructure.parquet_store import load_bars_df
from ..infrastructure.persistence.database import database
from ..infrastructure.persistence.models import DailyPnl, Order, StrategyInstance, Trade
from .projections import project_trades, trading_day_start


async def rollover_daily_pnl(now: datetime | None = None) -> dict[str, Any]:
    """为当前交易日写入日快照（幂等），随后把实例 daily_pnl 归零。

    `date` 使用当前交易日起点（21:00 边界）。已有同日快照则跳过，
    避免每 60 秒重复写/重复归零。
    """
    moment = now or datetime.now(UTC)
    if moment.astimezone(ZoneInfo("Asia/Shanghai")).hour < 21:
        # 09:00/16:30 等日盘时段不是日切边界；避免早盘启动时误清当日盈亏。
        return {"date": None, "rolled": 0, "skipped": 0, "reason": "before 21:00 boundary"}
    day = trading_day_start(moment)
    rolled = skipped = 0
    async with database.session() as session:
        instances = (await session.execute(select(StrategyInstance))).scalars().all()
        existing = {
            row.instance_id
            for row in (
                await session.execute(select(DailyPnl).where(DailyPnl.date == day))
            ).scalars().all()
        }
        for instance in instances:
            if instance.instance_id in existing:
                skipped += 1
                continue
            trade_rows = (
                await session.execute(
                    select(Trade, Order)
                    .join(Order, Trade.order_pk == Order.id)
                    .where(Order.instance_id == instance.instance_id)
                    .order_by(Trade.ts)
                )
            ).all()
            trades: list[dict[str, object]] = [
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
            projection = project_trades(trades)
            unrealized = Decimal("0")
            for position in projection.positions:
                if position.instance_id != instance.instance_id or position.quantity <= 0:
                    continue
                symbol = position.symbol or "".join(ch for ch in position.contract if not ch.isdigit())
                df = load_bars_df(symbol, "day")
                if df is None or df.empty:
                    continue
                last = Decimal(str(df["close"].iloc[-1]))
                multiplier = Decimal(str(get_instrument(symbol).multiplier))
                diff = last - Decimal(position.avg_price or 0)
                if position.direction == "SHORT":
                    diff = -diff
                unrealized += diff * Decimal(position.quantity) * multiplier
            realized = Decimal(instance.daily_pnl)
            equity = Decimal(instance.capital_slice) + realized + unrealized
            session.add(
                DailyPnl(
                    instance_id=instance.instance_id,
                    date=day,
                    realized=realized,
                    unrealized=unrealized,
                    equity=equity,
                )
            )
            instance.daily_pnl = Decimal("0")
            instance.updated_at = datetime.now(UTC)
            rolled += 1
    return {
        "date": day.isoformat(),
        "rolled": rolled,
        "skipped": skipped,
    }


__all__ = ["rollover_daily_pnl"]
