"""多周期策略回测：15m 信号 + 1m 执行。"""

from __future__ import annotations

import textwrap
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from futures_trading.common.errors import ValidationError
from futures_trading.common.market_data_dto import Bar
from futures_trading.common.order_contract import Direction, Offset, PriceType
from futures_trading.common.order_dto import OrderCommand
from futures_trading.common.types import Money, Price, Quantity
from futures_trading.strategy_sdk import IntentAction
from futures_trading.trading.application.roll import RollBook, RollEvent
from futures_trading.trading.application.strategy.backtest.strategy_backtest import (
    MultiPeriodBacktestConfig,
    MultiPeriodBacktestEngine,
    build_strategy_report,
)
from futures_trading.trading.application.strategy.live.strategy_runtime import StrategyRuntime
from futures_trading.trading.application.strategy.live.strategy_runtime_signal import _protection_price_to_raw
from tests.support.cost import legacy_cost_model

CODE = """
from futures_trading.strategy_sdk import Strategy, Bar

class Demo(Strategy):
    def on_bar(self, ctx, bar: Bar) -> None:
        if ctx.position("rb") is None:
            ctx.open("rb", "LONG", lots=1, reason="15m entry")
"""

CODE_STOP = """
from decimal import Decimal
from futures_trading.strategy_sdk import Strategy, Bar

class Demo(Strategy):
    def on_bar(self, ctx, bar: Bar) -> None:
        if ctx.position("rb") is None:
            ctx.open(
                "rb", "LONG", lots=1, reason="entry",
                stop_loss=Decimal("3400"),
            )
"""

CODE_V2_API = """
from futures_trading.strategy_sdk import Strategy, Bar

class Demo(Strategy):
    def on_bar(self, ctx, bar: Bar) -> None:
        closes = ctx.bars("rb", ctx.interval, 5)
        sma = ctx.indicator("sma", "rb", ctx.interval, period=3)
        if sma is None:
            return
        if not ctx.state().get("seen"):
            ctx.save_state({**ctx.state(), "seen": len(closes)})
        ctx.cancel("rb")
        if ctx.position("rb") is None:
            ctx.open("rb", "LONG", lots=1, reason="v2-api")
"""

CODE_FIXED_LOTS = textwrap.dedent(
    """
    from decimal import Decimal
    from futures_trading.strategy_sdk import Strategy, Bar

    class Demo(Strategy):
        def on_bar(self, ctx, bar: Bar) -> None:
            if ctx.position("rb") is None:
                ctx.open(
                    "rb", "LONG", lots=2, reason="fixed-lots",
                    stop_loss=Decimal("3300"),
                )
    """
)

BASE = datetime(2026, 1, 5, 9, tzinfo=UTC)


def _bar(minutes: int, start: datetime, price: str, contract: str = "rb2510") -> Bar:
    value = Decimal(price)
    return Bar(
        symbol="rb",
        interval_minutes=minutes,
        ts=start,
        open=value,
        high=value + Decimal("5"),
        low=value - Decimal("5"),
        close=value,
        volume=Decimal("100"),
        contract=contract,
    )


def _runtime() -> StrategyRuntime:
    return StrategyRuntime(
        instance_id="si-backtest",
        strategy_code=CODE,
        params={},
        subscriptions=[{"symbol": "rb", "interval": "15m"}],
        mode="BACKTEST",
        capital_slice=Decimal("1000000"),
        slice_peak=Decimal("1000000"),
        daily_pnl=Decimal("0"),
        state={},
        cost_model=legacy_cost_model(),
    )


class TestMultiPeriod:
    def test_signal_on_15m_fills_on_next_1m(self) -> None:
        runtime = _runtime()
        signal_bars = {
            ("rb", 15): [
                _bar(15, BASE, "3500"),
                _bar(15, BASE + timedelta(minutes=15), "3510"),
            ]
        }
        execution_bars = {"rb": [_bar(1, BASE + timedelta(minutes=i), str(3500 + i)) for i in range(20)]}
        engine = MultiPeriodBacktestEngine(runtime, signal_bars, execution_bars)
        result = engine.run()
        assert result.trades
        trade = result.trades[0]
        # 15m 09:15 收盘出信号，下一根 1m（09:15 起点）开盘成交
        assert trade["ts"] == BASE + timedelta(minutes=15)
        assert trade["offset"] == "OPEN"
        assert result.equity_curve
        assert result.final_equity > 0
        # CODE 回测成本走 CostModel（报告可复核快照 hash），不再静默 1 tick/10 元。
        assert runtime.broker is not None
        cost = runtime.broker.cost_summary()
        assert len(str(cost["snapshot_hash"])) == 64
        assert Decimal(str(cost["commission_total"])) > 0

    def test_backtest_protective_stop_closes_position(self) -> None:
        runtime = StrategyRuntime(
            instance_id="si-stop",
            strategy_code=CODE_STOP,
            params={},
            subscriptions=[{"symbol": "rb", "interval": "15m"}],
            mode="BACKTEST",
            capital_slice=Decimal("1000000"),
            slice_peak=Decimal("1000000"),
            daily_pnl=Decimal("0"),
            state={},
            cost_model=legacy_cost_model(),
        )
        signal_bars = {("rb", 15): [_bar(15, BASE, "3500")]}
        execution_bars = {}
        bars = []
        for i in range(20):
            value = Decimal("3500") if i < 2 else Decimal("3405")
            low = Decimal("3390") if i == 3 else value - Decimal("5")
            bars.append(
                Bar(
                    symbol="rb",
                    interval_minutes=1,
                    ts=BASE + timedelta(minutes=15 + i),
                    open=value,
                    high=value + Decimal("5"),
                    low=low,
                    close=value,
                    volume=Decimal("100"),
                    contract="rb2510",
                )
            )
        execution_bars["rb"] = bars
        engine = MultiPeriodBacktestEngine(runtime, signal_bars, execution_bars)
        result = engine.run()
        assert any(trade["offset"] == "OPEN" for trade in result.trades)
        assert any(trade["offset"] == "CLOSE" for trade in result.trades)

    def test_code_context_v2_readonly_api_and_actions(self) -> None:
        """回测与实盘共用 CodeContext：bars/indicator/state/cancel/open 全可用。"""
        runtime = StrategyRuntime(
            instance_id="si-v2-api",
            strategy_code=CODE_V2_API,
            params={},
            subscriptions=[{"symbol": "rb", "interval": "15m"}],
            mode="BACKTEST",
            capital_slice=Decimal("1000000"),
            slice_peak=Decimal("1000000"),
            daily_pnl=Decimal("0"),
            state={},
            cost_model=legacy_cost_model(),
        )
        signal_bars = {
            ("rb", 15): [_bar(15, BASE + timedelta(minutes=15 * index), str(3500 + index)) for index in range(4)]
        }
        execution_bars = {"rb": [_bar(1, BASE + timedelta(minutes=index), str(3500 + index)) for index in range(80)]}
        engine = MultiPeriodBacktestEngine(runtime, signal_bars, execution_bars)
        result = engine.run()

        assert any(trade["offset"] == "OPEN" for trade in result.trades)
        # ctx.bars 返回只读闭合 bar；ctx.save_state 经适配器写回 runtime.state。
        assert runtime.state["seen"] == 3

    def test_report_contains_intervals(self) -> None:
        runtime = _runtime()
        signal_bars = {("rb", 15): [_bar(15, BASE, "3500")]}
        execution_bars = {"rb": [_bar(1, BASE + timedelta(minutes=i), "3500") for i in range(15)]}
        engine = MultiPeriodBacktestEngine(runtime, signal_bars, execution_bars)
        result = engine.run()
        report = build_strategy_report(
            run_id="r1",
            config=MultiPeriodBacktestConfig(
                strategy_name="demo",
                code_hash="abc",
                params={},
                signal_intervals=("15m",),
                execution_interval="1m",
                subscriptions=(("rb", "15m"),),
                roll_events=(
                    {
                        "symbol": "rb",
                        "ts": BASE.isoformat(),
                        "old_contract": "rb2510",
                        "new_contract": "rb2605",
                        "old_price": "3500",
                        "new_price": "3600",
                    },
                ),
            ),
            result=result,
            initial_capital=Decimal("1000000"),
            risk_per_trade_pct=Decimal("0.01"),
        )
        data = report.to_dict()
        assert data["config"]["execution_interval"] == "1m"
        assert data["config"]["signal_intervals"] == ["15m"]
        assert data["config"]["strategy_type"] == "USER"
        assert data["config"]["roll_events"][0]["symbol"] == "rb"


class TestP0Fixes:
    """交易日记账/保护单清理/复权价换算回归。"""

    def test_backtest_trading_day_roll_resets_daily_pnl(self) -> None:
        runtime = _runtime()
        runtime.instance.daily_pnl = Money(Decimal("-500"))
        runtime.portfolio.equity = Money(Decimal("999500"))
        runtime.roll_to_new_trading_day()
        assert runtime.instance.daily_pnl == Money(Decimal("0"))
        assert runtime.portfolio.equity == Money(Decimal("1000000"))

    def test_close_to_flat_clears_contract_protections(self) -> None:
        runtime = _runtime()
        open_order = SimpleNamespace(
            order_id="OPEN-1",
            offset=Offset.OPEN,
            direction=Direction.LONG,
            contract="rb2510",
            symbol="rb",
            filled_quantity=Decimal("1"),
            avg_fill_price=Decimal("3500"),
            stop_loss_price=Decimal("3400"),
            take_profit_price=Decimal("3600"),
        )
        runtime._apply_fills([open_order])
        assert len(runtime._protections) == 2
        # 换月平旧：parent 不是旧保护单，仍必须清掉该合约全部保护单。
        close_order = SimpleNamespace(
            order_id="ROLL-C-1",
            offset=Offset.CLOSE,
            direction=Direction.SHORT,
            contract="rb2510",
            symbol="rb",
            filled_quantity=Decimal("1"),
            avg_fill_price=Decimal("3490"),
        )
        runtime._apply_fills([close_order])
        assert runtime._protections == []

    def test_ratio_protection_price_is_converted_to_raw(self) -> None:
        raw = _bar(15, BASE, "3000", "rb2510")
        raw_bar = replace(raw, close=Price(Decimal("3100")), high=Price(Decimal("3105")), low=Price(Decimal("3095")))
        factor = Decimal("3200") / Decimal("3100")
        adj_bar = replace(
            raw_bar,
            close=Price(Decimal("3100") * factor),
            high=Price(Decimal("3105") * factor),
            low=Price(Decimal("3095") * factor),
            adj=True,
            adj_factor=factor,
        )
        raw_stop = Decimal("2990")
        assert _protection_price_to_raw(raw_stop * factor, adj_bar, raw_bar) == raw_stop

    def test_protective_update_moves_stop_to_breakeven(self) -> None:
        """PROTECTIVE_UPDATE 在回测本地保护单生效，且复权 trigger 换算回真实价。

        PDF 核心退出规则是 +1R 后止损移到成本价；旧回测直接忽略该动作，
        导致无法验证保本规则。这里验证：复权空间 trigger=7000（ratio=2）
        → 真实 3500；随后 bar 跌破 3500 但未到旧止损 3400，应按保本价 3500 平仓。
        """
        runtime = _runtime()
        raw_bar = _bar(15, BASE, "3500")
        assert runtime.broker is not None
        runtime.broker.submit(
            OrderCommand(
                instance_id=runtime.instance_id,
                contract="rb2510",
                symbol="rb",
                direction=Direction.LONG,
                offset=Offset.OPEN,
                quantity=Quantity(Decimal("1")),
                price_type=PriceType.LIMIT,
                limit_price=Price(Decimal("3500")),
                signal_id="sig-open",
                stop_loss_price=Price(Decimal("3400")),
            )
        )
        filled = runtime.broker.on_bar(raw_bar)
        assert len(filled) == 1
        runtime._apply_fills(filled)
        assert len(runtime._protections) == 1
        assert runtime._protections[0].trigger == Decimal("3400")
        adj_bar = replace(
            raw_bar,
            open=Price(Decimal("7000")),
            high=Price(Decimal("7010")),
            low=Price(Decimal("6990")),
            close=Price(Decimal("7000")),
            adj=True,
            adj_factor=Decimal("2"),
        )
        out = runtime._signals_from_actions(
            [
                IntentAction(
                    action="PROTECTIVE_UPDATE",
                    symbol="rb",
                    kind="STOP_LOSS",
                    trigger_price=Decimal("7000"),
                    reason="be at 1R",
                )
            ],
            adj_bar,
            raw_bar=raw_bar,
        )
        assert out == []
        assert runtime._protections[0].trigger == Decimal("3500")

        trigger_bar = replace(
            raw_bar,
            open=Price(Decimal("3502")),
            high=Price(Decimal("3510")),
            low=Price(Decimal("3490")),
            close=Price(Decimal("3495")),
        )
        runtime._process_protections(trigger_bar)
        assert runtime.position("rb") is None
        assert runtime.broker.trade_log[-1]["pnl"] == Decimal("0")
        assert runtime._protections == []

    def test_fixed_lots_are_not_resized_by_atr(self) -> None:
        """CODE 策略 lots=2 在回测按 2 手成交，不再被 ATR/1% 风险预算重算。"""
        runtime = StrategyRuntime(
            instance_id="si-fixed-lots",
            strategy_code=CODE_FIXED_LOTS,
            params={},
            subscriptions=[{"symbol": "rb", "interval": "15m"}],
            mode="BACKTEST",
            capital_slice=Decimal("1000000"),
            slice_peak=Decimal("1000000"),
            daily_pnl=Decimal("0"),
            state={},
            cost_model=legacy_cost_model(),
        )
        signal_bars = {("rb", 15): [_bar(15, BASE, "3500")]}
        execution_bars = {"rb": [_bar(1, BASE + timedelta(minutes=15 + i), str(3500 + i)) for i in range(5)]}
        result = MultiPeriodBacktestEngine(runtime, signal_bars, execution_bars).run()
        opens = [trade for trade in result.trades if trade["offset"] == "OPEN"]
        assert opens, result.trades
        assert Decimal(str(opens[0]["quantity"])) == Decimal("2")

    def test_runtime_receives_risk_limits(self) -> None:
        """回测 runtime 的 RiskEngine 使用任务传入的软阈值（研究模式可放宽）。"""
        from futures_trading.trading.domain.service.risk_engine import RiskLimits

        limits = RiskLimits(
            daily_loss_limit_pct=Decimal("1.0"),
            slice_drawdown_limit_pct=Decimal("1.0"),
            portfolio_drawdown_limit_pct=Decimal("1.0"),
        )
        runtime = StrategyRuntime(
            instance_id="si-risk-limits",
            strategy_code=CODE,
            params={},
            subscriptions=[{"symbol": "rb", "interval": "15m"}],
            mode="BACKTEST",
            capital_slice=Decimal("1000000"),
            slice_peak=Decimal("1000000"),
            daily_pnl=Decimal("0"),
            state={},
            cost_model=legacy_cost_model(),
            risk_limits=limits,
        )
        assert runtime.risk_limits == limits
        # SignalPipeline/RiskEngine 是 runtime 内部协作对象；此处验证阈值确实
        # 传到组合回撤/实例回撤/日亏检查所读取的 limits，而不是被默认值覆盖。
        assert runtime.pipeline._risk._limits == limits

    def test_report_includes_signal_reject_reasons(self) -> None:
        from futures_trading.trading.application.strategy.backtest.engine import BacktestResult
        from futures_trading.trading.application.strategy.backtest.signal_pipeline import SignalOutcome
        from futures_trading.trading.domain.model.signal import Signal

        sig = Signal(instance_id="i", symbol="rb", direction=Direction.LONG, ts=BASE, reason="test")
        result = BacktestResult(
            outcomes=[
                SignalOutcome(sig, "REJECTED", "R05_PORTFOLIO_DRAWDOWN: 组合回撤 10.0% 触及熔断线"),
                SignalOutcome(sig, "REJECTED", "R07_DAILY_LOSS_LIMIT: 当日亏损 2.0% 触及限额"),
                SignalOutcome(sig, "IGNORED", "组合已持有同向净敞口"),
                SignalOutcome(sig, "SIZED_OUT", "四层约束不足最小手数"),
                SignalOutcome(sig, "EXECUTED", lots=1, order_id="O-1"),
            ]
        )
        config = MultiPeriodBacktestConfig(
            strategy_name="s",
            code_hash="h",
            params={},
            signal_intervals=("15m",),
            execution_interval="1m",
            subscriptions=(("rb", "15m"),),
        )
        report = build_strategy_report(
            run_id="r",
            config=config,
            result=result,
            initial_capital=Decimal("1000000"),
            risk_per_trade_pct=Decimal("0.01"),
        )
        expected = {
            "IGNORED:组合已持有同向净敞口": 1,
            "REJECTED:R05_PORTFOLIO_DRAWDOWN": 1,
            "REJECTED:R07_DAILY_LOSS_LIMIT": 1,
            "SIZED_OUT:四层约束不足最小手数": 1,
        }
        assert report.signal_reject_reasons == expected
        assert report.to_dict()["signal_reject_reasons"] == expected

    def test_difference_protection_price_is_converted_to_raw(self) -> None:
        raw_bar = _bar(15, BASE, "3000", "rb2510")
        adj_bar = replace(
            raw_bar,
            open=Price(Decimal("3100")),
            high=Price(Decimal("3110")),
            low=Price(Decimal("3090")),
            close=Price(Decimal("3100")),
            adj=True,
            adj_factor=Decimal("1"),
        )
        # difference: adj = raw + gap(100)
        assert _protection_price_to_raw(Decimal("3090"), adj_bar, raw_bar) == Decimal("2990")


class TestRollOver:
    def test_roll_closes_old_opens_new(self) -> None:
        from futures_trading.trading.application.roll import RollBook, RollEvent

        runtime = _runtime()
        signal_bars = {
            ("rb", 15): [
                _bar(15, BASE, "3500", "rb2510"),
                _bar(15, BASE + timedelta(minutes=15), "3510", "rb2605"),
            ]
        }
        execution_bars = {
            "rb": [
                _bar(1, BASE + timedelta(minutes=i), str(3500 + i), "rb2510" if i < 18 else "rb2605") for i in range(20)
            ]
        }
        roll_book = RollBook(
            {
                "rb": [
                    RollEvent(
                        symbol="rb",
                        ts=BASE + timedelta(minutes=18),
                        old_contract="rb2510",
                        new_contract="rb2605",
                        old_price=Decimal("3510"),
                        new_price=Decimal("3600"),
                    )
                ]
            }
        )
        engine = MultiPeriodBacktestEngine(
            runtime,
            signal_bars,
            execution_bars,
            roll_book=roll_book,
            roll_pause_bars=1,
        )
        result = engine.run()
        offsets = [trade["offset"] for trade in result.trades]
        assert "OPEN" in offsets
        assert "CLOSE" in offsets
        contracts = [trade["contract"] for trade in result.trades]
        assert "rb2510" in contracts and "rb2605" in contracts
        assert runtime.position("rb") is not None

    def test_roll_recreates_stop_on_new_contract_shifted_by_gap(self) -> None:
        """换月开新腿必须重建保护单；触发价按旧/新合约价差平移，不能裸奔。"""
        from futures_trading.trading.application.roll import RollBook, RollEvent

        runtime = StrategyRuntime(
            instance_id="si-roll-protect",
            strategy_code=CODE_STOP,
            params={},
            subscriptions=[{"symbol": "rb", "interval": "15m"}],
            mode="BACKTEST",
            capital_slice=Decimal("1000000"),
            slice_peak=Decimal("1000000"),
            daily_pnl=Decimal("0"),
            state={},
            cost_model=legacy_cost_model(),
        )
        signal_bars = {("rb", 15): [_bar(15, BASE, "3500", "rb2510")]}
        execution_bars = {
            "rb": [
                _bar(1, BASE + timedelta(minutes=i), str(3500 + i), "rb2510" if i < 18 else "rb2605") for i in range(25)
            ]
        }
        roll_book = RollBook(
            {
                "rb": [
                    RollEvent(
                        symbol="rb",
                        ts=BASE + timedelta(minutes=18),
                        old_contract="rb2510",
                        new_contract="rb2605",
                        old_price=Decimal("3510"),
                        new_price=Decimal("3600"),
                    )
                ]
            }
        )
        MultiPeriodBacktestEngine(
            runtime,
            signal_bars,
            execution_bars,
            roll_book=roll_book,
            roll_pause_bars=1,
        ).run()
        assert runtime.position("rb") is not None
        protects = runtime._protections
        assert protects
        assert all(p.contract == "rb2605" for p in protects)
        # 旧 stop=3400；gap=3600-3510=90；新 stop=3490。
        stops = [p for p in protects if p.kind == "STOP_LOSS"]
        assert len(stops) == 1
        assert stops[0].trigger == Decimal("3490")

    def test_uppercase_event_file_key_matches_lowercase_user_symbol(self) -> None:
        """B-2：事件文件 key 大写 RB、用户策略 symbol 小写 rb，换月必须完整执行。

        ``RollBook._key_for`` 兜底只能保证 ``events("rb")`` 取到事件；CODE
        路径若直接用事件文件原始 key（RB）驱动 ``runtime.roll_position``，
        verdict 缓存按小写 bar symbol 存储 → 查不到 → 被误判
        ``VERDICT_MISSING`` 只平旧不开新，且报告 symbol 与用户路径不一致。
        """
        from futures_trading.trading.application.roll import RollBook, RollEvent

        runtime = _runtime()
        signal_bars = {
            ("rb", 15): [
                _bar(15, BASE, "3500", "rb2510"),
                _bar(15, BASE + timedelta(minutes=15), "3510", "rb2605"),
            ]
        }
        execution_bars = {
            "rb": [
                _bar(
                    1,
                    BASE + timedelta(minutes=i),
                    str(3500 + i),
                    "rb2510" if i < 18 else "rb2605",
                )
                for i in range(20)
            ]
        }
        roll_book = RollBook(
            {
                "RB": [
                    RollEvent(
                        symbol="RB",
                        ts=BASE + timedelta(minutes=18),
                        old_contract="rb2510",
                        new_contract="rb2605",
                        old_price=Decimal("3510"),
                        new_price=Decimal("3600"),
                    )
                ]
            }
        )
        engine = MultiPeriodBacktestEngine(
            runtime,
            signal_bars,
            execution_bars,
            roll_book=roll_book,
            roll_pause_bars=1,
        )
        result = engine.run()

        assert len(result.roll_events) == 1
        row = result.roll_events[0]
        assert row["status"] == "EXECUTED"
        assert row["symbol"] == "rb"
        offsets = [trade["offset"] for trade in result.trades]
        assert "OPEN" in offsets and "CLOSE" in offsets
        # 完整换月后归属到新合约，而不是只平旧留下空仓。
        position = runtime.position("rb")
        assert position is not None
        assert position.contract == "rb2605"


class TestRollAdjust:
    """路 A Q5：平移边界 = 交易日比较（换月交易日起不平移，夜盘段同理）。"""

    def test_difference_and_ratio(self) -> None:
        from futures_trading.trading.application.roll import RollBook, RollEvent

        # 事件在 01-07（td=01-07）；01-05/01-06 的 bar 平移，01-07 起不平移。
        bars = [
            _bar(15, BASE, "3000", "rb2510"),  # td 01-05 → +100
            _bar(15, BASE + timedelta(days=1, minutes=15), "3100", "rb2605"),  # td 01-06 → +100
            _bar(15, BASE + timedelta(days=2), "3200", "rb2605"),  # 换月日首根 → 不平移
        ]
        book = RollBook(
            {
                "rb": [
                    RollEvent(
                        symbol="rb",
                        ts=BASE + timedelta(days=2),
                        old_contract="rb2510",
                        new_contract="rb2605",
                        old_price=Decimal("3100"),
                        new_price=Decimal("3200"),
                    )
                ]
            }
        )
        diff = book.adjust_bars(bars, mode="difference")
        assert diff[0].close == Decimal("3100")  # 3000 + 100
        assert diff[0].adj is True
        assert diff[1].close == Decimal("3200")  # 3100 + 100
        assert diff[1].adj is True
        assert diff[2].close == Decimal("3200")  # 换月交易日首根保持真实新价
        assert diff[2].adj is False
        ratio = book.adjust_bars(bars, mode="ratio")
        assert ratio[0].close == Decimal("3096.774193548387096774193548")  # 3000 × 3200/3100
        assert ratio[0].adj is True
        assert ratio[2].close == Decimal("3200")
        assert ratio[2].adj is False

    def test_night_session_boundary_not_shifted(self) -> None:
        """夜盘品种换月日 21:00（td 已属换月交易日）不平移（Q5 核心）。

        前一自然日日盘（td=换月日前一交易日）平移；21:00 夜盘段虽自然时间
        在前，但交易日归属换月日 → 不平移，避免 -gap 人工跳变。
        """
        from futures_trading.trading.application.roll import RollBook, RollEvent

        roll_day = BASE + timedelta(days=2)  # 2026-01-07（周三）
        bars = [
            _bar(15, BASE + timedelta(days=1, hours=6), "3100", "rb2510"),  # 01-06 15:00
            _bar(15, BASE + timedelta(days=1, hours=12), "3110", "rb2605"),  # 01-06 21:00 夜盘
            _bar(15, roll_day, "3120", "rb2605"),  # 01-07 09:00 日盘
        ]
        book = RollBook(
            {
                "rb": [
                    RollEvent(
                        symbol="rb",
                        ts=roll_day,
                        old_contract="rb2510",
                        new_contract="rb2605",
                        old_price=Decimal("3110"),
                        new_price=Decimal("3200"),
                    )
                ]
            }
        )
        adjusted = book.adjust_bars(bars, mode="difference")
        # gap = 3200 - 3110 = 90：日盘段平移，夜盘段/次日日盘不平移
        assert adjusted[0].close == Decimal("3190")
        assert adjusted[0].adj is True
        assert adjusted[1].close == Decimal("3110")
        assert adjusted[1].adj is False
        assert adjusted[2].close == Decimal("3120")
        assert adjusted[2].adj is False

    def test_calendar_unavailable_fail_closed(self) -> None:
        """交易日历不可用时 adjust fail-closed（不静默退化，Q5）。"""
        from futures_trading.common.trading_calendar import TradingCalendarError
        from futures_trading.trading.application.roll import RollBook, RollEvent

        book = RollBook(
            {
                "rb": [
                    RollEvent(
                        symbol="rb",
                        ts=BASE,
                        old_contract="rb2510",
                        new_contract="rb2605",
                        old_price=Decimal("3100"),
                        new_price=Decimal("3200"),
                    )
                ]
            }
        )
        with (
            patch(
                "futures_trading.trading.application.roll.book.trading_day_of",
                side_effect=TradingCalendarError("日历不可用"),
            ),
            pytest.raises(ValidationError, match="fail-closed"),
        ):
            book.adjust_bars([_bar(15, BASE, "3000")], mode="difference")


class TestRollStats:
    def test_verified_counts(self) -> None:
        from futures_trading.trading.application.roll import RollBook, RollEvent

        event = RollEvent(
            symbol="rb",
            ts=BASE,
            old_contract="rb2510",
            new_contract="rb2605",
            old_price=Decimal("3100"),
            new_price=Decimal("3200"),
            verified=True,
        )
        book = RollBook({"rb": [event]})
        assert book.stats(["rb"]) == {
            "roll_count": 1,
            "roll_verified": 1,
            "roll_unverified": 0,
            "roll_tq_daily": 0,
            "roll_tdx": 1,
            "roll_tqsdk": 0,
            "roll_mapping_exceptions": 0,
        }

    def test_tq_daily_events_not_counted_as_tdx(self) -> None:
        """生产事件 source=tq_daily 不能被误计入 roll_tdx（旧实现用 != tqsdk）。"""
        from futures_trading.trading.application.roll import RollBook, RollEvent

        event = RollEvent(
            symbol="jd",
            ts=BASE,
            old_contract="jd2612",
            new_contract="jd2701",
            old_price=Decimal("3589"),
            new_price=Decimal("3216"),
            source="tq_daily",
        )
        book = RollBook({"jd": [event]})
        stats = book.stats(["jd"])
        assert stats["roll_tq_daily"] == 1
        assert stats["roll_tdx"] == 0
        assert stats["roll_tqsdk"] == 0


class TestRollScopedRange:
    """区间裁剪后复权只依赖区间内后续事件，无需保留区间前基准。"""

    def _book(self) -> RollBook:
        return RollBook(
            {
                "rb": [
                    RollEvent(
                        symbol="rb",
                        ts=BASE - timedelta(days=16),
                        old_contract="rb2510",
                        new_contract="rb2601",
                        old_price=Decimal("3000"),
                        new_price=Decimal("3100"),
                    ),
                    RollEvent(
                        symbol="rb",
                        ts=BASE + timedelta(days=2),
                        old_contract="rb2601",
                        new_contract="rb2605",
                        old_price=Decimal("3100"),
                        new_price=Decimal("3110"),
                    ),
                ]
            }
        )

    def test_within_drops_events_outside_days(self) -> None:
        book = self._book()
        scoped = book.within(date(2026, 1, 5), date(2026, 1, 7))
        assert [event.ts for event in scoped.events("rb")] == [BASE + timedelta(days=2)]
        assert scoped.stats(["rb"])["roll_count"] == 1

    def test_without_range_keeps_full_history(self) -> None:
        book = self._book()
        assert book.within(None, None) is book
        assert book.stats(["rb"])["roll_count"] == 2

    def test_adjust_uses_only_later_in_range_events(self) -> None:
        bars = [
            _bar(15, BASE, "3000", "rb2601"),  # td 01-05
            _bar(15, BASE + timedelta(days=2), "3100", "rb2605"),  # td 01-07
        ]
        scoped = self._book().within(date(2026, 1, 5), date(2026, 1, 7))
        adjusted = scoped.adjust_bars(bars, mode="difference")
        # 只加区间内换月 gap 10（01-05 的 bar td < 01-07）；区间前 gap 100
        # 已被区间裁剪挡掉；换月日（01-07）当根不平移。
        assert adjusted[0].close == Decimal("3010")
        assert adjusted[0].adj is True
        assert adjusted[1].close == Decimal("3100")
        assert adjusted[1].adj is False


CODE_FLIP = """
from futures_trading.strategy_sdk import Strategy, Bar


class Demo(Strategy):
    sold = False

    def on_bar(self, ctx, bar: Bar) -> None:
        pos = ctx.position("rb")
        if pos is None:
            ctx.open("rb", "LONG", lots=1, reason="entry")
        elif not self.sold:
            self.sold = True
            ctx.close("rb", reason="flip")
"""


class TestConditionalRollB6:
    """B-6：CODE 内核换月条件换月（最近信号裁决检查）。

    场景：15m 信号 09:00 收线买入 → 09:15 收线反向卖出（裁决 FLAT，但平仓
    挂单未及成交）→ 换月事件 09:31 执行：持仓仍在 + 裁决平仓 → 只平旧
    （CLOSE_ONLY），09:30 收线信号以新合约重开。
    """

    def _run_flip(self) -> tuple[StrategyRuntime, object]:
        runtime = StrategyRuntime(
            instance_id="si-flip",
            strategy_code=CODE_FLIP,
            params={},
            subscriptions=[{"symbol": "rb", "interval": "15m"}],
            mode="BACKTEST",
            capital_slice=Decimal("1000000"),
            slice_peak=Decimal("1000000"),
            daily_pnl=Decimal("0"),
            state={},
            cost_model=legacy_cost_model(),
        )

        def signal_bar(ts: datetime, price: str, contract: str) -> Bar:
            return _bar(15, ts, price, contract)

        def exec_bar(index: int) -> Bar:
            ts = BASE + timedelta(minutes=index)
            contract = "rb2510" if index < 30 else "rb2605"
            return _bar(1, ts, str(3500 + index), contract)

        signal_bars = {
            ("rb", 15): [
                signal_bar(BASE, "3500", "rb2510"),
                signal_bar(BASE + timedelta(minutes=15), "3510", "rb2510"),
                signal_bar(BASE + timedelta(minutes=30), "3520", "rb2605"),
            ]
        }
        execution_bars = {"rb": [exec_bar(i) for i in range(50)]}
        roll_book = RollBook(
            {
                "rb": [
                    RollEvent(
                        symbol="rb",
                        ts=BASE + timedelta(minutes=31),
                        old_contract="rb2510",
                        new_contract="rb2605",
                        old_price=Decimal("3510"),
                        new_price=Decimal("3600"),
                    )
                ]
            }
        )
        engine = MultiPeriodBacktestEngine(
            runtime,
            signal_bars,
            execution_bars,
            roll_book=roll_book,
            roll_pause_bars=0,
        )
        return runtime, engine.run()

    def test_verdict_exit_closes_only_then_reopens_on_new_contract(self) -> None:
        runtime, result = self._run_flip()

        assert len(result.roll_events) == 1
        row = result.roll_events[0]
        # 旧码（无条件换月）下该行是 EXECUTED 且会开 rb2605 新腿 → 必 FAIL
        assert row["status"] == "CLOSE_ONLY"
        assert row["reason"] == "SIGNAL_EXIT"
        assert row["verdict_action"] == "FLAT"
        assert int(row["qty"]) > 0  # 平旧腿是真实成交
        # 平旧价 = 事件旧价（CODE 内核价格口径不变），无开新腿成交
        close_trades = [t for t in result.trades if t["contract"] == "rb2510" and t["offset"] == "CLOSE"]
        assert close_trades and all(Decimal(str(t["price"])) == Decimal("3510") for t in close_trades)
        reopen = [t for t in result.trades if t["contract"] == "rb2605" and t["offset"] == "OPEN"]
        assert len(reopen) == 1  # 下一信号 bar 重开一次（旧码会在换月时点先开）
        assert reopen[0]["ts"] >= BASE + timedelta(minutes=45)
        # 重开后持仓在新合约上
        assert runtime.instruments["rb"].contract == "rb2605"
        assert [p.contract for p in runtime.instance.open_positions()] == ["rb2605"]
        # INFO 留痕，无裁决缺失 P1
        rules = [str(obs["rule"]) for obs in runtime.observations]
        assert "ROLL_CLOSE_ONLY" in rules
        assert "RISK_ROLL_VERDICT_MISSING" not in rules

    def test_report_close_only_count_and_status_passthrough(self) -> None:
        runtime, result = self._run_flip()
        report = build_strategy_report(
            run_id="b6-code-close-only",
            config=MultiPeriodBacktestConfig(
                strategy_name="flip",
                code_hash="abc",
                params={},
                signal_intervals=("15m",),
                execution_interval="1m",
                subscriptions=(("rb", "15m"),),
                roll_events=(
                    {
                        "symbol": "rb",
                        "ts": (BASE + timedelta(minutes=31)).isoformat(),
                        "old_contract": "rb2510",
                        "new_contract": "rb2605",
                        "old_price": "3510",
                        "new_price": "3600",
                    },
                ),
            ),
            result=result,
            initial_capital=Decimal("1000000"),
            risk_per_trade_pct=Decimal("0.01"),
        )
        data = report.to_dict()
        assert data["config"]["roll_close_only_count"] == 1
        assert data["config"]["roll_executed_count"] == 0
        row = data["config"]["roll_events"][0]
        assert row["status"] == "CLOSE_ONLY"
        assert row["verdict_action"] == "FLAT"
        assert row["reason"] == "SIGNAL_EXIT"
