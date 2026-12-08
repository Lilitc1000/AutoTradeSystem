"""回测报告 cost 块（Wave RC-A2）：字段齐全、无旧成本键、经典/IR 同构。"""

from __future__ import annotations

from decimal import Decimal

import pytest

from futures_trading.common.errors import ValidationError
from futures_trading.trading.application.strategy.backtest.engine import BacktestConfig
from futures_trading.trading.application.strategy.backtest.ir_backtest import (
    IrBacktestConfig,
    build_ir_report,
)
from futures_trading.trading.application.strategy.backtest.runner import run_backtest
from tests.application.test_runner import make_config, synthesize
from tests.application.test_strategy_ir_roll import _run_ir

_COST_KEYS = {
    "snapshot_hash",
    "profile_versions",
    "commission_mode",
    "broker_per_lot_fee",
    "commission_total",
    "slippage_mode",
    "slippage_total",
    "roll_cost",
    "margin_peak",
    "margin_peak_utilization_pct",
    "margin_insufficient_rejects",
    "comparable",
}


def _classic_report():
    from futures_trading.common.instrument_registry import get_instrument

    return run_backtest(
        make_config(),
        {"rb": synthesize("rb")},
        {"rb": get_instrument("rb")},
        run_id="cost-report",
    )


class TestClassicCostReport:
    def test_report_has_cost_block_and_no_legacy_keys(self) -> None:
        report = _classic_report()
        cost = report.config["cost"]
        assert isinstance(cost, dict)
        assert set(cost) == _COST_KEYS
        assert Decimal(str(cost["commission_total"])) > Decimal("0")
        assert cost["slippage_mode"] == "TICKS"  # 测试夹具口径
        assert cost["comparable"] is False
        assert cost["profile_versions"][0]["symbol"] == "rb"
        assert len(str(cost["snapshot_hash"])) == 64  # SHA-256，稳定可复核
        assert cost["commission_mode"] == "PER_LOT"
        assert Decimal(str(cost["broker_per_lot_fee"])) == Decimal("0")
        assert Decimal(str(cost["margin_peak_utilization_pct"])) >= Decimal("0")
        assert cost["margin_insufficient_rejects"] == 0
        # 旧成本参数不再出现在报告（INV-COST-16）。
        assert "slippage_ticks" not in report.config
        assert "commission_per_lot" not in report.config

    def test_missing_cost_model_fails_closed(self) -> None:
        from futures_trading.common.instrument_registry import get_instrument

        config = BacktestConfig(universe=("rb",), params={"fast_window": 5, "slow_window": 20})
        with pytest.raises(ValidationError, match="CostModel"):
            run_backtest(config, {"rb": synthesize("rb")}, {"rb": get_instrument("rb")})


class TestIrCostReport:
    def test_ir_report_cost_has_same_shape(self) -> None:
        runtime, result = _run_ir(roll_mode="none")
        report = build_ir_report(
            config=IrBacktestConfig(
                run_id="ir-cost-report",
                plan=runtime.plan,
                ir=runtime.ir,
            ),
            result=result,
        )
        cost = report.config["cost"]
        assert isinstance(cost, dict)
        assert set(cost) == _COST_KEYS
        assert cost["slippage_mode"] == "TICKS"  # 测试夹具口径
        assert Decimal(str(cost["roll_cost"])) == Decimal("0")

    def test_ir_roll_cost_is_reported_separately(self) -> None:
        runtime, result = _run_ir(roll_mode="auto")
        report = build_ir_report(
            config=IrBacktestConfig(
                run_id="ir-roll-cost",
                plan=runtime.plan,
                ir=runtime.ir,
            ),
            result=result,
        )
        cost = report.config["cost"]
        assert Decimal(str(cost["roll_cost"])) == Decimal("20")
        assert Decimal(str(cost["commission_total"])) >= Decimal("20")
