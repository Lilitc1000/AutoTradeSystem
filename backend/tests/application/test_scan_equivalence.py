"""批次 3 A3：单周期等价性——新扫描对拍 A0 旧 grid_scan 基线。

``signal_intervals=[旧 interval]`` 且 ``execution_interval=旧 interval`` 时，
新 ``scan_candidates`` 的业务数值必须与 A0 旧 ``grid_scan`` 逐项一致；
仅允许同 sharpe 的展示顺序不同（A0 明确允许展示差异）。
"""

from __future__ import annotations

from typing import Any

from futures_trading.common.instrument_registry import get_instrument
from futures_trading.trading.application.roll import RollBook
from futures_trading.trading.application.strategy.backtest import scan as scan_service
from futures_trading.trading.application.strategy.backtest.scan import ScanData
from tests.support import backtest_equivalence_baseline as harness


def test_single_interval_scan_matches_a0_grid_scan() -> None:
    case = next(item for item in harness.synthetic_cases() if item.name == "trend_up")
    config = harness._case_config(case)
    grid = {"fast_window": [5, 10]}
    legacy = harness._scan_rows(
        config,
        {"rb": list(case.bars)},
        {"rb": get_instrument("rb")},
        grid,
    )
    plan = scan_service.normalize_scan(
        {
            "symbols": ["rb"],
            "signal_intervals": [case.interval],
            "execution_interval": case.interval,
            "params": dict(case.params),
            "grid": grid,
            "initial_capital": str(config.initial_capital),
            "risk_per_trade_pct": str(config.risk_per_trade_pct),
            "stop_multiplier": str(config.stop_multiplier),
        }
    )
    minutes = scan_service._interval_minutes(case.interval)
    data = ScanData(
        signal_bars={("rb", minutes): list(case.bars)},
        execution_bars={"rb": list(case.bars)},
        instruments={"rb": get_instrument("rb")},
        roll_book=RollBook({}),
    )
    execution = scan_service.scan_candidates(plan, data, config.cost_model)
    assert len(execution.results) == len(legacy) == 2

    new_by_fast = {row["params"]["fast_window"]: row for row in execution.results}
    old_by_fast = {str(row["params"]["fast_window"]): row for row in legacy}
    assert set(new_by_fast) == set(old_by_fast)
    for fast, new_row in new_by_fast.items():
        old_row: dict[str, Any] = old_by_fast[fast]
        for key in (
            "total_return_pct",
            "max_drawdown_pct",
            "sharpe",
            "round_trips",
        ):
            assert new_row[key] == old_row[key], (fast, key, new_row[key], old_row[key])
        assert new_row["signal_interval"] == case.interval
        assert new_row["execution_interval"] == case.interval
