"""结算权益曲线与指标（W12-B1-C21）。

数据源与口径（B1 §8.1.9）：

- 日权益只取 ``settlements.diff_summary.equity``（导入时写入的客户权益），
  **不插值、不从前值填充**；同一天多来源时取 ``imported_at`` 最新的一条。
- 资金曲线类指标由 ``empyrical-reloaded`` 计算：日频、年度化 252 天、
  无风险利率 0；数据点数不足时返回 None，并在 ``missing`` 中标注。
- 交易级指标（胜率/盈亏比/期望值/交易次数/最大连续亏损）按账号的平仓
  成交 FIFO（今昨）口径，与成交详情 C06b 共用 ``close_trade_pnls``。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from zoneinfo import ZoneInfo

import empyrical
import numpy as np
from sqlalchemy import func, select

from ...common.instrument_registry import get_instrument
from ..infrastructure.persistence.database import database
from ..infrastructure.persistence.models import Order, Settlement, Trade
from .projections import RealizedClose, close_trade_pnls

ANNUALIZATION = 252
_RISK_FREE = 0.0
_QUANT = Decimal("0.000001")
# 结算日期是自然日（导入时按北京时间零点写库，DB 存 UTC）；取日期必须转回
# 北京时间，否则 CST 00:00 会退到 UTC 前一日，权益点整体错一天。
_CST = ZoneInfo("Asia/Shanghai")
METRIC_FIELDS: tuple[str, ...] = (
    "total_return",
    "annual_return",
    "max_drawdown",
    "max_drawdown_duration_days",
    "sharpe",
    "sortino",
    "calmar",
    "profit_factor",
    "win_rate",
    "expectancy",
    "trade_count",
    "max_consecutive_losses",
)


@dataclass(frozen=True)
class EquitySeries:
    """按日聚合的权益点（升序，一天一个点）。"""

    days: tuple[date, ...]
    equities: tuple[Decimal, ...]


def _ratio(value: object) -> Decimal | None:
    """empyrical/numpy 数值 → Decimal；nan/inf/异常视为不可用。"""
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if not np.isfinite(number):
        return None
    return Decimal(str(number)).quantize(_QUANT, rounding=ROUND_HALF_UP)


def _equity_metrics(series: EquitySeries) -> dict[str, Any]:
    days = series.days
    equities = series.equities
    empty = {name: None for name in METRIC_FIELDS}
    if len(equities) < 2:
        return empty

    returns: list[float] = []
    for previous, current in zip(equities[:-1], equities[1:], strict=True):
        if previous > 0:
            returns.append(float(current / previous - 1))
    if not returns:
        return empty
    array = np.asarray(returns, dtype=float)

    # 最大回撤持续期（自然日）：峰值到恢复/区间末的最大长度。
    peak = equities[0]
    peak_day = days[0]
    max_duration = 0
    for day, equity in zip(days[1:], equities[1:], strict=True):
        if equity >= peak:
            peak = equity
            peak_day = day
        else:
            max_duration = max(max_duration, (day - peak_day).days)
    max_duration = max(max_duration, (days[-1] - peak_day).days)

    return {
        "total_return": _ratio(empyrical.cum_returns_final(array)),
        "annual_return": _ratio(
            empyrical.annual_return(array, period="daily", annualization=ANNUALIZATION)
        ),
        "max_drawdown": _ratio(empyrical.max_drawdown(array)),
        "max_drawdown_duration_days": max_duration,
        "sharpe": _ratio(
            empyrical.sharpe_ratio(
                array,
                risk_free=_RISK_FREE,
                period="daily",
                annualization=ANNUALIZATION,
            )
        ),
        "sortino": _ratio(
            empyrical.sortino_ratio(
                array,
                required_return=_RISK_FREE,
                period="daily",
                annualization=ANNUALIZATION,
            )
        ),
        "calmar": _ratio(
            empyrical.calmar_ratio(
                array, period="daily", annualization=ANNUALIZATION
            )
        ),
        "profit_factor": None,
        "win_rate": None,
        "expectancy": None,
        "trade_count": None,
        "max_consecutive_losses": None,
    }


def _multiplier(contract: str) -> Decimal:
    symbol = "".join(ch for ch in contract if not ch.isdigit())
    try:
        return get_instrument(symbol).multiplier
    except KeyError:
        # 未注册品种不影响交易级指标：按每点 1 元计，仅用于胜率/盈亏比等
        # 相对指标；期望值会偏小，故不臆造乘数。
        return Decimal("1")


def _trade_metrics(closed: list[RealizedClose]) -> dict[str, Any]:
    if not closed:
        return {
            "profit_factor": None,
            "win_rate": None,
            "expectancy": None,
            "trade_count": None,
            "max_consecutive_losses": None,
        }
    amounts = [item.pnl * _multiplier(item.contract) for item in closed]
    wins = [value for value in amounts if value > 0]
    losses = [value for value in amounts if value < 0]
    gross_profit = sum(wins, Decimal("0"))
    gross_loss = -sum(losses, Decimal("0"))
    total = sum(amounts, Decimal("0"))
    max_streak = 0
    streak = 0
    for value in amounts:
        if value < 0:
            streak += 1
            max_streak = max(max_streak, streak)
        else:
            streak = 0
    return {
        "profit_factor": (
            _ratio(gross_profit / gross_loss) if gross_loss > 0 else None
        ),
        "win_rate": _ratio(Decimal(len(wins)) / Decimal(len(amounts))),
        "expectancy": _ratio(total / Decimal(len(amounts))),
        "trade_count": len(amounts),
        "max_consecutive_losses": max_streak,
    }


def _serialize(value: Any) -> Any:
    if isinstance(value, Decimal):
        return format(value, "f")
    return value


async def build_equity_curve(
    account_id: int,
    *,
    start: date | None = None,
    end: date | None = None,
) -> dict[str, Any]:
    """构建 C21 响应；无数据时返回空点 + null 指标 + missing 标记。"""
    async with database.session() as session:
        settlements = (
            (
                await session.execute(
                    select(Settlement)
                    .where(Settlement.account_id == account_id)
                    .order_by(Settlement.date, Settlement.imported_at)
                )
            )
            .scalars()
            .all()
        )
        rows = (
            await session.execute(
                select(Trade, Order)
                .join(Order, Trade.order_pk == Order.id)
                .where(func.coalesce(Trade.account_id, Order.account_id) == account_id)
                .order_by(Trade.ts, Trade.id)
            )
        ).all()

    all_days = [row.date.astimezone(_CST).date() for row in settlements]
    effective_start = start or (min(all_days) if all_days else None)
    effective_end = end or (max(all_days) if all_days else None)

    in_range = [
        row
        for row in settlements
        if (effective_start is None or row.date.astimezone(_CST).date() >= effective_start)
        and (effective_end is None or row.date.astimezone(_CST).date() <= effective_end)
    ]
    by_day: dict[date, Decimal] = {}
    missing_days: set[date] = set()
    for row in in_range:
        day = row.date.astimezone(_CST).date()
        raw = (row.diff_summary or {}).get("equity")
        if raw in (None, ""):
            missing_days.add(day)
            continue
        try:
            equity = Decimal(str(raw))
        except ArithmeticError:
            missing_days.add(day)
            continue
        if not equity.is_finite() or equity <= 0:
            missing_days.add(day)
            continue
        # rows 已按 imported_at 升序：后写覆盖，取每天最新导入值。
        by_day[day] = equity
        missing_days.discard(day)

    ordered_days = sorted(by_day)
    series = EquitySeries(
        days=tuple(ordered_days),
        equities=tuple(by_day[day] for day in ordered_days),
    )
    metrics = _equity_metrics(series)

    trade_rows: list[dict[str, object]] = []
    for trade, order in rows:
        day = trade.ts.astimezone(_CST).date()
        if effective_start is not None and day < effective_start:
            continue
        if effective_end is not None and day > effective_end:
            continue
        trade_rows.append(
            {
                "contract": order.contract,
                "symbol": order.symbol,
                "direction": order.direction,
                "offset": order.offset,
                "quantity": str(trade.quantity),
                "price": str(trade.price),
                "ts": trade.ts.isoformat(),
                "trade_date": trade.trade_date,
            }
        )
    metrics.update(_trade_metrics(close_trade_pnls(trade_rows)))

    points = [
        {"date": day.isoformat(), "equity": _serialize(by_day[day])}
        for day in ordered_days
    ]
    return {
        "account_id": account_id,
        "range": {
            "start": effective_start.isoformat() if effective_start else None,
            "end": effective_end.isoformat() if effective_end else None,
        },
        "points": points,
        "metrics": {name: _serialize(metrics.get(name)) for name in METRIC_FIELDS},
        "missing": {
            "days_without_equity": len(missing_days),
            "insufficient_points": len(series.equities) < 2,
        },
        "metrics_source": "settlements",
    }


__all__ = ["METRIC_FIELDS", "build_equity_curve"]
