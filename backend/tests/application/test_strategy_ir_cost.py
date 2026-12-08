"""IR 回测成本接入（Wave RC-A2）：默认滑点 0、计费、保证金、报告口径。

与经典回测共用 ``CostModel``（W-RC-C06 同口径）。复用 IR 运行时测试的
PLAN/IR/驱动 helpers，避免两套夹具漂移。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from futures_trading.common.errors import ValidationError
from futures_trading.common.instrument_registry import get_instrument
from futures_trading.common.market_data_dto import Bar
from futures_trading.common.order_dto import OrderCommand
from futures_trading.common.types import Money, Price, Quantity
from futures_trading.trading.application.strategy.live.strategy_ir_runtime import IrRuntime
from futures_trading.trading.domain.model.order import Offset, PriceType
from futures_trading.trading.domain.model.signal import Direction
from futures_trading.trading.domain.service.cost_model import CostModel
from futures_trading.trading.domain.strategy_ir.validator import validate_ir
from futures_trading.trading.infrastructure.backtest.backtest_broker import BacktestBroker
from tests.application.test_strategy_ir_runtime import (
    BASE,
    _bar,
    _drive_signal,
    _ir,
    _plan,
)
from tests.support.cost import bucket_cost_model, default_cost_model


def _runtime(
    cost_model=None,
    *,
    capital: str = "1000000",
    symbols: tuple[str, ...] = ("rb",),
    bars: dict[tuple[str, str], list[Bar]] | None = None,
) -> IrRuntime:
    plan = _plan(symbols=list(symbols))
    ir = _ir(symbols=list(symbols))
    normalized = validate_ir(ir, plan=plan).normalized_ir
    return IrRuntime(
        instance_id="bt-ir-cost",
        ir=normalized,
        plan=plan,
        bars=bars or {},
        instruments={symbol: get_instrument(symbol) for symbol in symbols},
        initial_capital=Decimal(capital),
        risk_per_trade_pct=Decimal("0.01"),
        cost_model=cost_model,
    )


def _signal_and_execution() -> tuple[Bar, list[Bar]]:
    # 执行 bar 固定 3500，便于断言默认滑点 0 与保证金边界。
    execution = [
        _bar("rb", 1, BASE + timedelta(minutes=index), "3500") for index in range(20)
    ]
    return _bar("rb", 15, BASE, "3500"), execution


def _bars(signal: Bar, execution: list[Bar]) -> dict[tuple[str, str], list[Bar]]:
    return {("rb", "15m"): [signal], ("rb", "1m"): execution}


class TestIrCommission:
    def test_default_slippage_zero_and_per_lot_fee(self) -> None:
        signal, execution = _signal_and_execution()
        runtime = _runtime(default_cost_model(), bars=_bars(signal, execution))
        _drive_signal(runtime, signal, execution)
        trade = runtime.trades[0]
        assert Decimal(trade["price"]) == Decimal("3500")  # NONE 滑点
        assert Decimal(trade["commission"]) == Decimal("10.01")
        report = runtime.cost_report()
        assert report["slippage_mode"] == "NONE"
        assert Decimal(str(report["slippage_total"])) == Decimal("0")
        assert Decimal(str(report["commission_total"])) == Decimal("10.01")

    def test_close_bucket_today_uses_today_rate(self) -> None:
        signal, execution = _signal_and_execution()
        runtime = _runtime(default_cost_model(), bars=_bars(signal, execution))
        _drive_signal(runtime, signal, execution)
        closed = runtime.manual_close("rb")
        assert closed == Decimal("1")
        # 开 10.01 + 平今 10.01（同一交易日 → TODAY）
        assert Decimal(str(runtime.cost_report()["commission_total"])) == Decimal("20.02")
        assert [trade["offset"] for trade in runtime.trades] == ["OPEN", "CLOSE"]

    def test_missing_cost_model_fails_closed(self) -> None:
        signal, execution = _signal_and_execution()
        runtime = _runtime(None, bars=_bars(signal, execution))
        with pytest.raises(ValidationError, match="CostModel"):
            _drive_signal(runtime, signal, execution)


def _bucket_model() -> CostModel:
    """平今 20 / 平昨 10（券商每手 0.01），用于验证今昨桶口径。"""
    return bucket_cost_model()


def _open_one(runtime: IrRuntime) -> None:
    signal, execution = _signal_and_execution()
    _drive_signal(runtime, signal, execution)


class TestIrTradingDayBucket:
    def test_friday_night_and_after_midnight_are_same_trading_day(self) -> None:
        signal, execution = _signal_and_execution()
        runtime = _runtime(_bucket_model(), bars=_bars(signal, execution))
        _open_one(runtime)
        runtime.ownership["rb"].acquired_at = datetime(2026, 11, 13, 21, 0)
        # 周五 21:00 归下周一；周一 00:30 仍属同一交易日 → 平今 20.01。
        runtime.manual_close("rb", ts=datetime(2026, 11, 16, 0, 30))
        assert Decimal(str(runtime.cost_report()["commission_total"])) == Decimal("30.02")

    def test_next_night_session_is_yesterday_bucket(self) -> None:
        signal, execution = _signal_and_execution()
        runtime = _runtime(_bucket_model(), bars=_bars(signal, execution))
        _open_one(runtime)
        runtime.ownership["rb"].acquired_at = datetime(2026, 11, 13, 21, 0)
        # 周一 21:00 已进入周二交易日 → 平昨 10.01。
        runtime.manual_close("rb", ts=datetime(2026, 11, 16, 21, 0))
        assert Decimal(str(runtime.cost_report()["commission_total"])) == Decimal("20.02")


class TestIrMargin:
    def test_insufficient_margin_rejects_and_counts(self) -> None:
        signal, execution = _signal_and_execution()
        runtime = _runtime(
            default_cost_model(), capital="1000", bars=_bars(signal, execution)
        )
        _drive_signal(runtime, signal, execution)
        assert runtime.trades == []
        assert runtime.cancelled_reasons.get("MARGIN_INSUFFICIENT") == 1
        report = runtime.cost_report()
        assert report["margin_insufficient_rejects"] == 1
        assert Decimal(str(report["margin_peak"])) == Decimal("0")

    def test_exact_boundary_passes(self) -> None:
        # 保证金 4200 + 手续费 10.01，可用恰好等于二者之和。
        signal, execution = _signal_and_execution()
        runtime = _runtime(
            default_cost_model(), capital="4210.01", bars=_bars(signal, execution)
        )
        _drive_signal(runtime, signal, execution)
        assert len(runtime.trades) == 1
        assert Decimal(str(runtime.cost_report()["margin_peak"])) == Decimal("4200")

    def test_margin_peak_revalues_while_holding(self) -> None:
        signal, execution = _signal_and_execution()
        runtime = _runtime(default_cost_model(), bars=_bars(signal, execution))
        _drive_signal(runtime, signal, execution)
        assert Decimal(str(runtime.cost_report()["margin_peak"])) == Decimal("4200")
        # 持仓期间执行 bar close 抬升到 4000：峰值按 4000 重估为 4800。
        runtime.on_execution_bar(
            _bar("rb", 1, BASE + timedelta(minutes=30), "4000")
        )
        assert Decimal(str(runtime.cost_report()["margin_peak"])) == Decimal("4800")


class TestSameCostBasisAsClassic:
    def test_open_commission_matches_classic_broker(self) -> None:
        signal, execution = _signal_and_execution()
        runtime = _runtime(default_cost_model(), bars=_bars(signal, execution))
        _drive_signal(runtime, signal, execution)

        from futures_trading.common.instrument_registry import get_instrument

        instrument = get_instrument("rb")
        broker = BacktestBroker(
            initial_capital=Money(Decimal("1000000")),
            cost_model=default_cost_model(),
            instruments={"rb": instrument},
        )
        broker.submit(
            OrderCommand(
                instance_id="classic",
                contract="rb2510",
                symbol="rb",
                direction=Direction.LONG,
                offset=Offset.OPEN,
                quantity=Quantity(Decimal("1")),
                price_type=PriceType.MARKET,
                signal_id="classic",
            )
        )
        broker.on_bar(
            Bar(
                symbol="rb",
                interval_minutes=1,
                ts=BASE,
                open=Price(Decimal("3500")),
                high=Price(Decimal("3505")),
                low=Price(Decimal("3495")),
                close=Price(Decimal("3500")),
                volume=Quantity(Decimal("100")),
                contract="rb2510",
            )
        )
        assert Decimal(str(broker.cost_summary()["commission_total"])) == Decimal("10.01")
        assert Decimal(str(runtime.cost_report()["commission_total"])) == Decimal("10.01")

    def test_roll_cost_surfaces_internally(self) -> None:
        from tests.application.test_strategy_ir_roll import _run_ir

        runtime, result = _run_ir(roll_mode="auto", cost_model=_bucket_model())
        assert len(result.roll_events) == 1
        # 换月同日平旧按平今 20.01 + 开新 10.01；等费率 profile 无法掩盖桶错误。
        assert Decimal(str(result.roll_events[0]["cost"])) == Decimal("30.02")
        assert Decimal(str(result.cost["roll_cost"])) == Decimal("30.02")
        assert Decimal(str(result.cost["commission_total"])) == Decimal("40.03")
        # 换月后同日平仓必须按平今（acquired_at 随新仓成交更新），
        # 否则旧实现会把 acquired_at 留在旧仓日期 → 误按平昨 10.01。
        runtime.manual_close("rb", ts=BASE + timedelta(minutes=22))
        assert Decimal(str(runtime.cost_report()["commission_total"])) == Decimal("60.04")
