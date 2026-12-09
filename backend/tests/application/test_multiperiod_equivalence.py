"""A2：内置双周期 signal==execution 与经典单周期逐项对拍。

A2 的放行门是「信号=执行」对拍 A0 基线不变。本文件用同一份 BacktestConfig/
行情/成本，分别跑经典 ``run_backtest`` 与 ``BuiltinSignalRuntime +
MultiPeriodBacktestEngine``，比较 metrics/equity/trades/roll/risk/cost/
signal/bars 全部业务字段。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests.support import backtest_equivalence_baseline as h
from tests.support import builtin_runtime_equivalence as eq
from tests.support import multiperiod_equivalence as equivalence

SIX_DOMAIN_FIXTURE = (
    Path(__file__).resolve().parents[1] / "support" / "six_domain_baseline.json"
)


def test_builtin_signal_equals_execution_matches_classic_synthetic() -> None:
    failures: dict[str, Any] = {}
    for case in h.synthetic_cases():
        diffs, _result, _actual = eq.synthetic_diffs(case)
        if diffs:
            failures[case.name] = diffs[:20]
    assert not failures, failures


def test_builtin_ratio_adjust_matches_classic_with_trend_atr() -> None:
    """真实 TrendATR + ratio 复权换月：adj 指标与 raw sizing 不得混用。"""
    case = eq.trend_roll_case()
    diffs, _result, _actual = eq.synthetic_diffs(case)
    assert not diffs, diffs[:20]


@pytest.mark.parametrize("interval", ["5m", "15m", "60m", "day", "1m"])
def test_builtin_signal_equals_execution_matches_classic_real_rb(
    interval: str,
) -> None:
    if eq.real_data_missing(interval):
        pytest.skip(f"真实 rb {interval} 数据缺失（A2 BLOCKED）")
    diffs, _classic, _result = eq.real_diffs(interval)
    assert not diffs, diffs[:20]


def test_real_rb_60m_position_mismatch_is_preserved() -> None:
    """A0 已知基线异常（60m 两处 POSITION_MISMATCH）必须在双周期路径保持。"""
    if eq.real_data_missing("60m"):
        pytest.skip("真实 rb 60m 数据缺失（A2 BLOCKED）")
    diffs, classic, result = eq.real_diffs("60m")
    assert not diffs, diffs[:20]
    classic_rules = [str(row["code"]) for row in classic.config["risk_events"]]
    builtin_rules = [str(row["code"]) for row in result.risk_events]
    assert builtin_rules == classic_rules
    assert "POSITION_MISMATCH" in builtin_rules
    rejected = [
        row for row in result.roll_events if row.get("status") == "REJECTED"
    ]
    assert rejected
    assert all(
        "POSITION_MISMATCH" in list(row.get("blocked_reasons") or [])
        for row in rejected
    )


def test_real_rb_day_has_executed_roll() -> None:
    """真实 rb day 区间必须覆盖至少一次 EXECUTED 换月（A0 基线同口径）。"""
    if eq.real_data_missing("day"):
        pytest.skip("真实 rb day 数据缺失（A2 BLOCKED）")
    diffs, _classic, result = eq.real_diffs("day")
    assert not diffs, diffs[:20]
    assert any(row.get("status") == "EXECUTED" for row in result.roll_events)


def test_six_domains_match_frozen_baseline() -> None:
    """A2-E02：A2b 去重前后六域业务摘要必须与冻结基线逐位一致。"""
    fixture = json.loads(SIX_DOMAIN_FIXTURE.read_text(encoding="utf-8"))
    payload = equivalence.collect_six_domains()
    assert equivalence.business_digest(payload) == fixture["six_domain_sha256"]
    equivalence.write_evidence(payload, "after_pytest.json")
