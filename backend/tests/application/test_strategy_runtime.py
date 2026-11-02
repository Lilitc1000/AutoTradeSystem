"""StrategyRuntime：用户策略意图、恢复模式、合约匹配。"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

from futures_trading.common.types import Money
from futures_trading.trading.application.dtos import Bar
from futures_trading.trading.application.projections import trading_day_start
from futures_trading.trading.application.strategy_runtime import StrategyRuntime
from futures_trading.trading.domain.model.order import Offset
from futures_trading.trading.domain.model.signal import Direction

BUY_CODE = """
from futures_trading.strategy_sdk import Strategy, Context, Bar

class Demo(Strategy):
    def on_bar(self, ctx: Context, bar: Bar) -> None:
        if ctx.position("rb") is None:
            ctx.buy("rb", reason="entry")
"""

CLOSE_CODE = """
from futures_trading.strategy_sdk import Strategy, Context, Bar

class Demo(Strategy):
    def on_bar(self, ctx: Context, bar: Bar) -> None:
        if ctx.position("rb") is not None:
            ctx.close("rb", reason="exit")
"""


def _bar(close: str = "3500", contract: str = "rb2510") -> Bar:
    price = Decimal(close)
    return Bar(
        symbol="rb",
        interval_minutes=15,
        ts=datetime(2026, 1, 5, 9, tzinfo=UTC),
        open=price,
        high=price + Decimal("10"),
        low=price - Decimal("10"),
        close=price,
        volume=Decimal("100"),
        contract=contract,
    )


def _runtime(code: str, mode: str = "SHADOW") -> StrategyRuntime:
    return StrategyRuntime(
        instance_id="si-test",
        strategy_code=code,
        params={},
        subscriptions=[{"symbol": "rb", "interval": "15m"}],
        mode=mode,
        capital_slice=Decimal("1000000"),
        slice_peak=Decimal("1000000"),
        daily_pnl=Decimal("0"),
        state={},
    )


class TestShadowRuntime:
    def test_buy_creates_position(self) -> None:
        runtime = _runtime(BUY_CODE)
        runtime.preload({("rb", 15): [_bar()]})
        runtime.start()
        outcomes = runtime.on_bar(_bar("3510"))
        assert outcomes
        assert outcomes[0].status == "EXECUTED"
        assert runtime.position("rb") is not None
        assert runtime.broker is not None

    def test_wrong_interval_ignored(self) -> None:
        runtime = _runtime(BUY_CODE)
        bar = _bar()
        object.__setattr__(bar, "interval_minutes", 5)  # frozen dataclass，测试专用
        assert runtime.on_bar(bar) == []


class TestDayRoll:
    def test_live_bar_crossing_21_resets_today_and_daily_pnl(self) -> None:
        runtime = _runtime(BUY_CODE, mode="SIM")
        runtime.preload({("rb", 15): [_bar()]})
        runtime.restore_positions(
            [
                {
                    "symbol": "rb",
                    "contract": "rb2510",
                    "direction": "LONG",
                    "quantity": "1",
                    "avg_price": "3450",
                    "today_quantity": "1",
                    "yesterday_quantity": "0",
                }
            ]
        )
        runtime.instance.daily_pnl = Money(Decimal("100"))
        runtime._trading_day = trading_day_start(datetime(2026, 1, 4, 13, tzinfo=UTC))
        bar = Bar(
            symbol="rb",
            interval_minutes=15,
            ts=datetime(2026, 1, 5, 13, tzinfo=UTC),
            open=Decimal("3500"),
            high=Decimal("3510"),
            low=Decimal("3490"),
            close=Decimal("3500"),
            volume=Decimal("100"),
            contract="rb2510",
        )
        runtime.on_bar(bar)
        position = runtime.instance.positions["rb2510"]
        assert position.today_quantity == Decimal("0")
        assert runtime.instance.daily_pnl == Money(Decimal("0"))


class TestRecovery:
    def test_restore_and_close_in_recovery(self) -> None:
        runtime = _runtime(CLOSE_CODE, mode="SIM")
        runtime.preload({("rb", 15): [_bar()]})
        runtime.restore_positions(
            [
                {
                    "symbol": "rb",
                    "contract": "rb2510",
                    "direction": "LONG",
                    "quantity": "1",
                    "avg_price": "3450",
                    "today_quantity": "1",
                    "yesterday_quantity": "0",
                }
            ]
        )
        assert runtime.position("rb") is not None
        outcomes = runtime.recover()
        assert outcomes
        assert outcomes[0].status == "EXECUTED"
        commands = runtime.drain_orders()
        assert len(commands) == 1
        assert commands[0].contract == "rb2510"
        assert commands[0].direction is Direction.SHORT
        assert commands[0].offset in {Offset.CLOSE, Offset.CLOSE_TODAY, Offset.CLOSE_YESTERDAY}

    def test_recovering_suppresses_new_entry(self) -> None:
        runtime = _runtime(BUY_CODE, mode="SIM")
        runtime.preload({("rb", 15): [_bar()]})
        outcomes = runtime.recover()
        assert outcomes == []
        assert runtime.drain_orders() == []
