"""A0 对拍门：固定样本 + 真实 rb 基线 + 双周期/共享计划探针。

本模块只采集与断言现状基线，不改任何业务代码。证据写
``backend/data/acceptance/202612/batch3/a0/``（gitignored）。

A0-E09 是采集时点的一次性门禁，已冻结为
``tests/support/equivalence_workspace_snapshot.json``；A1~A4 按设计修改核心文件属预期，
不再以当前工作区 git status 断言 A0 边界。
"""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from tests.support import backtest_equivalence_baseline as harness

WORKSPACE_SNAPSHOT_PATH = Path(__file__).resolve().parents[1] / "support" / "equivalence_workspace_snapshot.json"


@pytest.fixture(scope="module")
def baseline_evidence() -> dict[str, Any]:
    payload = harness.collect_all()
    harness.write_evidence(payload)
    return payload


def test_baseline_definition(baseline_evidence: dict[str, Any]) -> None:
    env = baseline_evidence["env"]
    assert env["commit"], "缺少 commit hash"
    assert env["tz_env"] == "Asia/Shanghai", env["tz_env"]
    assert env["python"].startswith("3.12"), env["python"]
    for interval in harness.REAL_RB_INTERVALS:
        assert env["data_sha256"][f"bars/{interval}/rb.parquet"], interval
    assert env["data_sha256"]["roll_events_validated.json"]
    assert len(env["cost_profile"]["snapshot_hash_sample"] or "") == 64


def test_synthetic_and_code_ir_baseline(baseline_evidence: dict[str, Any]) -> None:
    synthetic = baseline_evidence["synthetic"]
    assert synthetic["count"] >= 8
    assert synthetic["all_repeat_identical"], "固定样本重复运行存在差异"
    for case in synthetic["cases"]:
        payload = case["payload"]
        for key in (
            "metrics",
            "equity_curve",
            "trades",
            "signal_stats",
            "bars_processed",
            "final_equity",
        ):
            assert key in payload, f"{case['case']} 缺少 {key}"
        assert payload["config"]["cost"]["snapshot_hash"]
        assert "roll_events" in payload["config"]
        assert "risk_events" in payload["config"]

    code = baseline_evidence["probes"]["code_multiperiod"]
    assert code["trades"], "CODE MultiPeriod 基线无成交"
    assert code["roll_events"], "CODE MultiPeriod 基线无换月报告行"
    ir = baseline_evidence["probes"]["ir_summary"]
    assert ir["trades"], "IR 摘要无成交"
    assert ir["equity_points"] > 0


def test_scan_baseline(baseline_evidence: dict[str, Any]) -> None:
    scans = baseline_evidence["scans"]
    assert scans["all_repeat_identical"], "旧 grid_scan 重复运行存在差异"
    for case in scans["cases"]:
        assert case["rows"], case["source"]
        for row in case["rows"]:
            assert set(row) == {
                "params",
                "total_return_pct",
                "max_drawdown_pct",
                "sharpe",
                "round_trips",
            }
        # tie 顺序不是保真基准，但必须显式记录，便于 A3 对比。
        assert len(case["tie_order"]) == len(case["rows"])


def test_roll_baseline(baseline_evidence: dict[str, Any]) -> None:
    for case in baseline_evidence["synthetic"]["cases"]:
        assert tuple(case["observed"]["roll_statuses"]) == tuple(case["expected_roll_statuses"]), case["case"]
        assert set(case["observed"]["risk_rules"]) == set(case["expected_risk_rules"]), case["case"]

    real = baseline_evidence["real_rb"]
    assert real["all_available"], "真实 rb 周期数据缺失"
    assert real["executed_roll_count"] >= 1, "真实 rb 区间内没有换月执行"
    for row in real["intervals"]:
        if any(status in {"EXECUTED", "CLOSE_ONLY"} for status in row["roll_statuses"]):
            assert row["anchor_checks"], row["interval"]


def test_cost_date_permission_baseline(baseline_evidence: dict[str, Any]) -> None:
    assert baseline_evidence["date_boundary"]["pass"], baseline_evidence["date_boundary"]
    for row in baseline_evidence["real_rb"]["intervals"]:
        assert row["cost_snapshot_hash"], row["interval"]
    # 扫描权限的 403 基线由既有 tests/processes/test_backtest_router.py 覆盖，
    # A0 不重复实现请求层；本测试只冻结成本/日期/重复性。
    assert baseline_evidence["real_rb"]["all_repeat_identical"]


def test_price_anchor(baseline_evidence: dict[str, Any]) -> None:
    real = baseline_evidence["real_rb"]
    assert real["all_anchor_pass"], "真实换月锚断言失败"

    classic = next(case for case in baseline_evidence["synthetic"]["cases"] if case["case"] == "roll_with_position")
    row = classic["payload"]["config"]["roll_events"][0]
    assert row["price_source"] == "bars"
    assert classic["anchor_all_pass"], classic["anchor_checks"]
    for check in classic["anchor_checks"]:
        assert check["pass"], check
        assert check["expected_old"] != check["expected_new"]

    code = baseline_evidence["probes"]["code_multiperiod"]
    code_roll = code["roll_events"][0]
    assert Decimal(str(code_roll["old_price"])) == Decimal("3400")
    assert Decimal(str(code_roll["new_price"])) == Decimal("3700")


def test_timing(baseline_evidence: dict[str, Any]) -> None:
    timing = baseline_evidence["probes"]["timing"]
    assert timing["same_ts_order_ok"], timing
    for probe in timing["probes"]:
        group = probe["first_group_with_all_three"]
        assert group is not None, probe
        assert group["calls"][:3] == ["roll", "exec", "signal"], probe

    # A0 历史证据原样冻结：当时 CODE 路径的 signal<execution 会回填到
    # 信号收盘前；2026-12-04 A2c 已让内置慢执行走 pending/revalidation，
    # 不改变 CODE 探针与 A0 结论。
    assert timing["supported_directions_ok"], timing["fills"]
    assert timing["signal_lt_execution_supported"] is False, timing["fills"]
    assert "422" in timing["boundary_conclusion"]

    code = baseline_evidence["probes"]["code_multiperiod"]
    assert code["entry_fill_ts"] == "2026-01-05T09:15:00"
    entry = next(trade for trade in code["trades"] if trade["offset"] == "OPEN")
    # 15m 信号 09:15 收盘，下一根 1m（09:15 起点）开盘成交；同 bar 不成交。
    assert entry["ts"] == "2026-01-05T09:15:00"
    assert Decimal(str(entry["price"])) >= Decimal("3515")


def test_shared_plan_probe(baseline_evidence: dict[str, Any]) -> None:
    plan = baseline_evidence["probes"]["shared_plan"]
    assert plan["feasible_without_core_copy"]
    assert [op["side"] for op in plan["classic_ops"]] == ["CLOSE", "OPEN"]
    assert [op["side"] for op in plan["code_ops"]] == ["OPEN", "CLOSE", "OPEN"]
    assert {item["dimension"] for item in plan["semantic_differences"]} >= {
        "price_anchor",
        "decision",
        "report_row",
        "scheduler",
    }
    assert plan["mechanism_common"]


def test_code_boundary(baseline_evidence: dict[str, Any]) -> None:
    """校验 A0 采集时点冻结的边界结论，不以当前工作区改动为准。

    A0（2026-12-03）采集时核心文件未改动是当时的一次性放行门；后续 A1~A4
    按设计修改 runner/engine/runtime 属预期，若仍断言当前 git status 会把
    后续批次误判为回归。历史证据仍保留在 A0_REPORT 与证据目录。
    """
    snapshot = json.loads(WORKSPACE_SNAPSHOT_PATH.read_text(encoding="utf-8"))
    assert snapshot["phase"] == "A0"
    assert snapshot["workspace_boundary"] == "PASS", snapshot
    assert snapshot["completed_at"] == "2026-12-03"
    assert len(snapshot["baseline_commit"]) == 40, snapshot
    assert "后续批次" in snapshot["policy"]
    assert snapshot["evidence_report"].endswith("batch3/a0/A0_REPORT.md")

    # 证据仍随每次采集刷新，并明确标注 E09 为采集时点门禁。
    report = baseline_evidence["report_markdown"]
    assert "A0-E09 工作区边界（采集时点）" in report, report
    assert "后续批次" in report, report


def test_conclusion(baseline_evidence: dict[str, Any]) -> None:
    report = baseline_evidence["report_markdown"]
    assert "结论：**PASS**" in report, report
    paths = harness.write_evidence(baseline_evidence)
    assert paths["report"].exists()
    assert paths["synthetic"].exists()
    assert paths["real_rb"].exists()
    assert paths["scans"].exists()
    assert paths["probes"].exists()
