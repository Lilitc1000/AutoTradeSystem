"""批次 3 A2b：内置回测语义单一实现静态门禁 + 变异探针。

设计页 §D0b.3 / §9.3 A2-E03/E04：
- ``BacktestEngine`` / ``BuiltinSignalRuntime`` 不得再定义换月/成交/复权/
  ATR/裁决/风险等复制方法；源码扫描只允许 ``builtin_semantics`` 命中；
- monkeypatch 共享实现（换月编排 / 成交入账）后，经典与内置输出必须
  **同时**变化；恢复后两侧输出回到基线，证明只有一份实现。
"""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Any

import pytest

from tests.support import backtest_equivalence_baseline as h
from tests.support import builtin_runtime_equivalence as eq

TRADING_ROOT = Path(__file__).resolve().parents[2] / "src" / "futures_trading" / "trading"
SHARED_MODULE = "builtin_semantics.py"
ENGINE_FILE = TRADING_ROOT / "application" / "strategy" / "backtest" / "engine.py"
BUILTIN_FILE = TRADING_ROOT / "application" / "strategy" / "backtest" / "builtin_signal_runtime.py"

# 设计页 §D0b.3 A2-E03：这些复制方法只允许出现在共享模块。
FORBIDDEN_METHODS = frozenset(
    {
        "_apply_fills",
        "_reduce_instance_position",
        "_record_roll_fill",
        "_adjusted_bar",
        "_atr_of",
        "_roll_symbol",
        "_skip_roll",
        "_reject_roll",
        "_derive_verdict",
        "_update_verdicts",
        "_drain_broker_rejections",
        "_record_risk",
        "_belongs_to",
        "_symbol_position",
        "_trading_day_of_event",
        "_maybe_reset_daily_pnl",
    }
)
DEF_RE = re.compile(
    r"^\s*def\s+(" + "|".join(sorted(FORBIDDEN_METHODS)) + r")\s*\(",
    re.MULTILINE,
)
# A2b 不统一 CODE/IR（设计页 §D0b.2）：strategy_runtime 的 `_apply_fills`/
# `_symbol_position` 是 CODE 逐仓语义；main_contract_service 的 `_belongs_to`
# 是更严格的快照校验（3/4 位月份），均非本批复制核心，显式记录以便审计。
OUT_OF_SCOPE_HITS = {
    ("application/strategy/live/strategy_runtime.py", "_apply_fills"),
    ("application/strategy/live/strategy_runtime.py", "_symbol_position"),
    ("application/market_data/main_contracts.py", "_belongs_to"),
}


def _class_method_names(path: Path, class_name: str) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            return {
                child.name
                for child in node.body
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
            }
    raise AssertionError(f"{path} 缺少类 {class_name}")


def test_shared_mechanism_boundary_ast() -> None:
    engine_methods = _class_method_names(ENGINE_FILE, "BacktestEngine")
    builtin_methods = _class_method_names(BUILTIN_FILE, "BuiltinSignalRuntime")
    assert not (engine_methods & FORBIDDEN_METHODS), engine_methods & FORBIDDEN_METHODS
    assert not (builtin_methods & FORBIDDEN_METHODS), builtin_methods & FORBIDDEN_METHODS


def test_shared_mechanism_boundary_single_definition() -> None:
    hits: set[tuple[str, str]] = set()
    for path in TRADING_ROOT.rglob("*.py"):
        if path.name == SHARED_MODULE:
            continue
        relative = str(path.relative_to(TRADING_ROOT))
        for match in DEF_RE.finditer(path.read_text(encoding="utf-8")):
            hits.add((relative, match.group(1)))
    assert hits == OUT_OF_SCOPE_HITS, hits
    shared = (TRADING_ROOT / "application" / "strategy" / "backtest" / SHARED_MODULE).read_text(
        encoding="utf-8"
    )
    for mechanism in (
        "class InstanceFillApplier",
        "class BuiltinRollCoordinator",
        "class AdjustedBarSeries",
        "class VerdictTracker",
        "class RiskEventLog",
        "def belongs_to",
        "def atr_of",
        "def roll_positions_to_new_day",
    ):
        assert mechanism in shared, mechanism


def _roll_case() -> h.Case:
    return next(
        case for case in h.synthetic_cases() if case.name == "roll_with_position"
    )


def test_mutation_probe_roll_coordinator_changes_both_sides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """改共享换月编排：经典与内置报告行必须同时变化，恢复后回基线。"""
    from futures_trading.trading.application.strategy.backtest import builtin_semantics as sem

    case = _roll_case()
    baseline_classic, baseline_builtin, _ = eq.synthetic_fields(case)
    original = sem.BuiltinRollCoordinator._roll_symbol

    def mutated(self: Any, *args: Any, **kwargs: Any) -> dict[str, object]:
        row = original(self, *args, **kwargs)
        row["status"] = "MUTATION_PROBE"
        return row

    monkeypatch.setattr(sem.BuiltinRollCoordinator, "_roll_symbol", mutated)
    mutated_classic, mutated_builtin, _ = eq.synthetic_fields(case)
    assert mutated_classic != baseline_classic
    assert mutated_builtin != baseline_builtin

    monkeypatch.undo()
    restored_classic, restored_builtin, _ = eq.synthetic_fields(case)
    assert restored_classic == baseline_classic
    assert restored_builtin == baseline_builtin


def test_mutation_probe_fill_applier_changes_both_sides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """改共享成交入账：经典与内置 risk_events 必须同时出现探针事件。"""
    from futures_trading.trading.application.strategy.backtest import builtin_semantics as sem

    case = _roll_case()
    baseline_classic, baseline_builtin, _ = eq.synthetic_fields(case)
    original = sem.InstanceFillApplier.apply_fills

    def mutated(
        self: Any, filled: list[Any], bars_now: Any = None
    ) -> None:
        original(self, filled, bars_now)
        if filled:
            self._risk_events.record("MUTATION_PROBE", "fill applier probe")

    monkeypatch.setattr(sem.InstanceFillApplier, "apply_fills", mutated)
    mutated_classic, mutated_builtin, _ = eq.synthetic_fields(case)
    assert "MUTATION_PROBE" in {
        str(row.get("code")) for row in mutated_classic["risk_events"]
    }
    assert "MUTATION_PROBE" in {
        str(row.get("code")) for row in mutated_builtin["risk_events"]
    }
    assert mutated_classic != baseline_classic
    assert mutated_builtin != baseline_builtin

    monkeypatch.undo()
    restored_classic, restored_builtin, _ = eq.synthetic_fields(case)
    assert restored_classic == baseline_classic
    assert restored_builtin == baseline_builtin
