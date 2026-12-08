"""批次 3 A0 双周期时序/价格锚探针（只读，不改引擎）。

覆盖设计页 A0-E06/E07：同 ts 换月→执行→信号、下一根执行 bar open 成交、
经典锚（前一根 close / 执行根 open）与 CODE 事件价锚的差异。
"""

from __future__ import annotations

from decimal import Decimal

from tests.support import backtest_equivalence_baseline as harness


def test_roll_exec_signal_same_ts_order() -> None:
    probes = harness.collect_timing_probes()
    assert probes["same_ts_order_ok"]
    for probe in probes["probes"]:
        group = probe["first_group_with_all_three"]
        assert group is not None, probe
        assert group["calls"][:3] == ["roll", "exec", "signal"], probe


def test_signal_fills_next_execution_open() -> None:
    code = harness._code_roll_result()
    assert code["entry_fill_ts"] == "2026-01-05T09:15:00"
    entry = next(trade for trade in code["trades"] if trade["offset"] == "OPEN")
    assert entry["ts"] == "2026-01-05T09:15:00"
    assert Decimal(str(entry["price"])) >= Decimal("3515")

    timing = harness.collect_timing_probes()
    assert timing["supported_directions_ok"], timing["fills"]
    # A0 历史探针：CODE MultiPeriod 仍不支持慢执行；A2c 只让内置
    # BuiltinSignalRuntime 走 pending/revalidation，不改变 CODE 语义。
    assert timing["signal_lt_execution_supported"] is False, timing["fills"]
    lt = next(row for row in timing["fills"] if row["direction"] == "signal<execution")
    assert lt["actual_fill_ts"] < lt["signal_first_close"]
    assert lt["open_count"] > 1


def test_classic_anchor_prev_close_and_exec_open() -> None:
    probe = harness._classic_roll_plan_probe()
    row = probe["roll_row"]
    assert row["price_source"] == "bars"
    assert [op["side"] for op in probe["operations"]] == ["CLOSE", "OPEN"]
    assert probe["operations"][0]["price_anchor"] == "prev_close"
    assert probe["operations"][1]["price_anchor"] == "bar_open"
    assert Decimal(str(row["old_price"])) < Decimal(str(row["new_price"]))


def test_code_anchor_event_price() -> None:
    code = harness._code_roll_result()
    roll = code["roll_events"][0]
    assert Decimal(str(roll["old_price"])) == Decimal("3400")
    assert Decimal(str(roll["new_price"])) == Decimal("3700")
    close_trade = next(trade for trade in code["trades"] if trade["contract"] == "rb2510" and trade["offset"] != "OPEN")
    open_trade = next(trade for trade in code["trades"] if trade["contract"] == "rb2605" and trade["offset"] == "OPEN")
    assert Decimal(str(close_trade["price"])) == Decimal("3400")
    assert Decimal(str(open_trade["price"])) == Decimal("3700")


def test_shared_plan_can_represent_both() -> None:
    plan = harness.collect_shared_plan_probe()
    assert plan["feasible_without_core_copy"]
    assert plan["mechanism_common"]
    assert {item["dimension"] for item in plan["semantic_differences"]} == {
        "price_anchor",
        "decision",
        "report_row",
        "scheduler",
    }
    # 差异是语义注入点，不是机制缺口；计划结构可承载两边。
    assert [op["side"] for op in plan["classic_ops"]] == ["CLOSE", "OPEN"]
    assert plan["code_ops"]


def test_timing_probe_evidence_written() -> None:
    probes = harness.collect_timing_probes()
    path = harness.write_json("timing_probe.json", probes)
    assert path.exists()


def test_builtin_signal_gt_execution_fills_next_execution_open() -> None:
    """A2：内置策略 15m 信号 + 5m 执行，成交只在下一根执行 bar，无未来函数。"""
    from datetime import datetime, timedelta

    from futures_trading.common.instrument_registry import get_instrument
    from futures_trading.trading.application.strategy.backtest.builtin_signal_runtime import (
        BuiltinSignalRuntime,
    )
    from futures_trading.trading.application.strategy.backtest.engine import BacktestConfig
    from futures_trading.trading.application.strategy.backtest.strategy_backtest import (
        MultiPeriodBacktestEngine,
    )
    from futures_trading.trading.domain.model.signal import Direction
    from futures_trading.trading.domain.model.strategy import StrategyType
    from tests.support import builtin_runtime_equivalence as eq
    from tests.support.cost import legacy_cost_model

    start = datetime(2026, 1, 5, 9, 0)
    signal_bars = eq.make_bars(
        interval="15m",
        start=start,
        count=8,
        price=Decimal("3500"),
        step=Decimal("1"),
    )
    execution_bars = eq.make_bars(
        interval="5m",
        start=start,
        count=32,
        price=Decimal("3500"),
        step=Decimal("1"),
    )
    config = BacktestConfig(
        strategy_type=StrategyType.TREND_ATR,
        universe=("rb",),
        params=dict(harness.DEFAULT_PARAMS),
        initial_capital=Decimal("1000000"),
        risk_per_trade_pct=Decimal("0.01"),
        stop_multiplier=Decimal("2"),
        cost_model=legacy_cost_model(symbol="rb"),
        interval="15m",
    )
    runtime = BuiltinSignalRuntime(
        config,
        {"rb": get_instrument("rb")},
        generator=harness.ScriptedGenerator({signal_bars[0].ts: Direction.LONG}),
    )
    result = MultiPeriodBacktestEngine(
        runtime,
        {("rb", 15): signal_bars},
        {"rb": execution_bars},
        roll_book=config.roll_book,
        roll_adjust=config.roll_adjust,
    ).run()
    signal_close = signal_bars[0].ts + timedelta(minutes=15)
    expected_bar = next(bar for bar in execution_bars if bar.ts >= signal_close)
    opens = [trade for trade in result.trades if trade["offset"] == "OPEN"]
    assert len(opens) == 1
    assert opens[0]["ts"] == expected_bar.ts
    assert opens[0]["ts"] >= signal_close
    assert all(trade["ts"] >= signal_close for trade in result.trades)
