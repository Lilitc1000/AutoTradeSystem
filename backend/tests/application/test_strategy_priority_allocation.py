"""Single-account priority allocation: ordering, sector cap, pending reservations."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from futures_trading.common.market_data_dto import Bar
from futures_trading.trading.application.strategy.backtest.strategy_backtest import (
    MultiPeriodBacktestEngine,
)
from futures_trading.trading.application.strategy.live.strategy_runtime import StrategyRuntime
from tests.support.cost import legacy_cost_model

BASE = datetime(2025, 5, 26, 1, 0, tzinfo=UTC)


def _priority_bar(symbol: str, minutes: int, ts: datetime, price: str, contract: str) -> Bar:
    value = Decimal(price)
    return Bar(
        symbol=symbol,
        interval_minutes=minutes,
        ts=ts,
        open=value,
        high=value + Decimal("5"),
        low=value - Decimal("5"),
        close=value,
        volume=Decimal("100"),
        contract=contract,
    )


CODE = """
from futures_trading.strategy_sdk import Strategy, Bar

class PriorityDemo(Strategy):
    def on_bar(self, ctx, bar: Bar) -> None:
        if bar.interval_minutes != 30:
            return
        if bar.symbol == "rb" and bar.ts == TARGET_RB:
            ctx.open("rb", "LONG", lots=1, reason=f"higher-priority-{ctx.equity}", priority=2.0)
        elif bar.symbol == "hc" and bar.ts == TARGET_HC:
            ctx.open("hc", "LONG", lots=1, reason="lower-priority", priority=1.0)
"""


def _priority_runtime(params: dict, *, hc_target: datetime = BASE) -> StrategyRuntime:
    code = (
        CODE.replace("TARGET_RB", f"datetime.fromisoformat({BASE.isoformat()!r})")
        .replace("TARGET_HC", f"datetime.fromisoformat({hc_target.isoformat()!r})")
        .replace(
            "from futures_trading.strategy_sdk import Strategy, Bar",
            "from datetime import datetime\nfrom futures_trading.strategy_sdk import Strategy, Bar",
        )
    )
    return StrategyRuntime(
        instance_id="si-priority",
        strategy_code=code,
        params=params,
        subscriptions=[
            {"symbol": "rb", "interval": "30m"},
            {"symbol": "hc", "interval": "30m"},
        ],
        mode="BACKTEST",
        capital_slice=Decimal("1000000"),
        slice_peak=Decimal("1000000"),
        daily_pnl=Decimal("0"),
        state={},
        cost_model=legacy_cost_model(),
    )


def _run_priority_scenario(runtime: StrategyRuntime, *, start_exec_offset_minutes: int) -> list[dict]:
    signal_bars = {
        ("rb", 30): [
            _priority_bar("rb", 30, BASE, "3000", "rb2510"),
            _priority_bar("rb", 30, BASE + timedelta(minutes=30), "3010", "rb2510"),
        ],
        ("hc", 30): [
            _priority_bar("hc", 30, BASE, "3100", "hc2510"),
            _priority_bar("hc", 30, BASE + timedelta(minutes=30), "3110", "hc2510"),
        ],
    }
    execution_bars = {}
    for symbol, contract, price in (("rb", "rb2510", "3000"), ("hc", "hc2510", "3100")):
        execution_bars[symbol] = [
            _priority_bar(
                symbol,
                5,
                BASE + timedelta(minutes=start_exec_offset_minutes + i * 5),
                price,
                contract,
            )
            for i in range(24)
        ]
    result = MultiPeriodBacktestEngine(runtime, signal_bars, execution_bars).run()
    return [trade for trade in result.trades if trade["offset"] == "OPEN"]


def test_priority_orders_same_batch_and_sector_cap_blocks_second() -> None:
    runtime = _priority_runtime({"allocation_mode": "priority", "sector_cap": 1, "max_positions": 0})
    # Same-sector rb/hc signals at the same 30m timestamp; sector cap keeps one.
    opens = _run_priority_scenario(runtime, start_exec_offset_minutes=30)
    assert [t["symbol"] for t in opens] == ["rb"]


def test_pending_open_reservation_across_signal_batches() -> None:
    runtime = _priority_runtime(
        {"allocation_mode": "priority", "sector_cap": 1, "max_positions": 0},
        hc_target=BASE + timedelta(minutes=30),
    )
    # Only rb has a signal at BASE; hc signals at BASE+30. No execution bar
    # until BASE+60, so rb's accepted order is still pending when hc signals.
    opens = _run_priority_scenario(runtime, start_exec_offset_minutes=60)
    assert [t["symbol"] for t in opens] == ["rb"]


def test_priority_uses_descending_priority_under_max_positions() -> None:
    runtime = _priority_runtime({"allocation_mode": "priority", "sector_cap": 0, "max_positions": 1})
    # rb and hc signal at the same timestamp with priorities 2.0 vs 1.0; the
    # single position slot goes to rb regardless of symbol order.
    opens = _run_priority_scenario(runtime, start_exec_offset_minutes=30)
    assert [t["symbol"] for t in opens] == ["rb"]
