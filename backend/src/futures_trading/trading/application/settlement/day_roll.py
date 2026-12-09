"""日切：收盘/新交易日边界写入 DailyPnl，并重置实例当日盈亏。

期货交易日以 21:00 为界；调度器（strategy_core）每 60 秒调用一次，
按交易日起点幂等。持仓的今仓→昨仓由 projections/StrategyRuntime 按
同一 21:00 边界处理，本模块负责持久化日快照。
"""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import select

from futures_trading.common.risk_severity import RiskSeverity

from ....common.beijing_time import to_cst
from ....common.instrument_registry import get_instrument
from ...infrastructure.market_data.parquet_store import load_bars_df
from ...infrastructure.persistence.database import database
from ...infrastructure.persistence.models import (
    AuditLog,
    DailyPnl,
    Order,
    RiskEvent,
    StrategyInstance,
    Trade,
    TradeAccount,
)
from ..execution import project_trades, trading_day_start

# 实例成交跨多个账号，日切无法唯一归属时写入的 P0 风险事件。
DAY_ROLL_ACCOUNT_AMBIGUOUS_RULE = "DAY_ROLL_ACCOUNT_AMBIGUOUS"


async def rollover_daily_pnl(now: datetime | None = None) -> dict[str, Any]:
    """为当前交易日写入日快照（幂等），随后把实例 daily_pnl 归零。

    `date` 使用当前交易日起点（21:00 边界）。已有同日快照则跳过，
    避免每 60 秒重复写/重复归零。
    """
    moment = now or datetime.now(UTC)
    if to_cst(moment).hour < 21:
        # 09:00/16:30 等日盘时段不是日切边界；避免早盘启动时误清当日盈亏。
        return {"date": None, "rolled": 0, "skipped": 0, "reason": "before 21:00 boundary"}
    day = trading_day_start(moment)
    rolled = skipped = 0
    ambiguous: list[str] = []
    stopped: list[str] = []
    async with database.session() as session:
        instances = (await session.execute(select(StrategyInstance))).scalars().all()
        existing = {
            (row.account_id, row.instance_id)
            for row in (
                await session.execute(select(DailyPnl).where(DailyPnl.date == day))
            ).scalars().all()
        }
        # 实例归属账号：历史订单里唯一非空账号优先；否则用 owner 的激活账号；
        # 同一实例出现多个非空账号视为歧义（不混算，显式跳过并回报）。
        order_rows = (
            await session.execute(
                select(Order.instance_id, Order.account_id).order_by(Order.id)
            )
        ).all()
        accounts_by_instance: dict[str, set[int]] = defaultdict(set)
        latest_account: dict[str, int | None] = {}
        for instance_id, row_account_id in order_rows:
            latest_account[instance_id] = row_account_id
            if row_account_id is not None:
                accounts_by_instance[instance_id].add(int(row_account_id))
        active_by_owner = {
            owner_id: int(account_id)
            for owner_id, account_id in (
                await session.execute(
                    select(TradeAccount.owner_id, TradeAccount.id)
                    .where(TradeAccount.is_active.is_(True))
                    .order_by(TradeAccount.id)
                )
            ).all()
        }

        def _resolve_account(instance: StrategyInstance) -> int | None | str:
            candidates = accounts_by_instance.get(instance.instance_id, set())
            if len(candidates) == 1:
                return next(iter(candidates))
            if len(candidates) > 1:
                return "ambiguous"
            if instance.instance_id in latest_account and latest_account[instance.instance_id] is None:
                return None
            return active_by_owner.get(instance.owner_id)

        for instance in instances:
            account_id = _resolve_account(instance)
            if account_id == "ambiguous":
                ambiguous.append(instance.instance_id)
                skipped += 1
                # fail-closed：跨账号实例既不写 DailyPnl、也不清零，
                # 同时停止实例并写 P0 风险事件——不允许“DB 跳过写、运行期
                # 清零”双轨继续跑（会丢失真实盈亏归属）。
                ambiguous_error = (
                    "成交跨多个交易账号，日切无法唯一归属；实例已停止（P0 风险事件）"
                )
                if instance.status != "STOPPED" or instance.last_error != ambiguous_error:
                    instance.status = "STOPPED"
                    instance.last_error = ambiguous_error
                    instance.updated_at = datetime.now(UTC)
                    detail = {
                        "instance_id": instance.instance_id,
                        "account_ids": sorted(
                            int(item)
                            for item in accounts_by_instance.get(instance.instance_id, set())
                        ),
                        "reason": "daily_roll_multiple_accounts",
                    }
                    session.add(
                        RiskEvent(
                            rule=DAY_ROLL_ACCOUNT_AMBIGUOUS_RULE,
                            severity=RiskSeverity.CRITICAL,
                            instance_id=instance.instance_id,
                            detail=detail,
                        )
                    )
                    session.add(
                        AuditLog(
                            action="strategy.day_roll_account_ambiguous",
                            actor="system",
                            detail=detail,
                        )
                    )
                    stopped.append(instance.instance_id)
                continue
            if (account_id, instance.instance_id) in existing:
                skipped += 1
                continue
            trade_stmt = (
                select(Trade, Order)
                .join(Order, Trade.order_pk == Order.id)
                .where(Order.instance_id == instance.instance_id)
                .order_by(Trade.ts)
            )
            if account_id is None:
                trade_stmt = trade_stmt.where(Order.account_id.is_(None))
            else:
                trade_stmt = trade_stmt.where(Order.account_id == account_id)
            trade_rows = (await session.execute(trade_stmt)).all()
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
                    account_id=account_id,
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
        # 多账号歧义实例：未写任何行、未清零 daily_pnl，已停止并写 P0 风险事件。
        "ambiguous": ambiguous,
        "stopped": stopped,
    }


__all__ = ["rollover_daily_pnl"]
