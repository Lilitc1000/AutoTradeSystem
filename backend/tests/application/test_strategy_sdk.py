"""策略 SDK：代码校验/加载、Context 意图与恢复模式。"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest

from futures_trading.common.errors import ValidationError
from futures_trading.strategy_sdk import (
    Bar,
    Context,
    PositionView,
    code_hash,
    load_strategy,
    validate_strategy_code,
)
from futures_trading.trading.application.strategy_contract_prepare import parse_subscriptions
from futures_trading.trading.domain.model.signal import Direction

STRATEGY_CODE = """
from futures_trading.strategy_sdk import Strategy, Context, Bar


class Demo(Strategy):
    name = "demo"
    supported_intervals = ("15m", "60m")
    params_schema = {"fast": {"type": "int", "default": 10}}

    def on_bar(self, ctx: Context, bar: Bar) -> None:
        if ctx.position("rb") is None:
            ctx.buy("rb", reason="demo")
"""


class TestCodeValidation:
    def test_valid_code(self) -> None:
        validate_strategy_code(STRATEGY_CODE)
        loaded = load_strategy(STRATEGY_CODE)
        assert loaded.class_name == "Demo"
        assert loaded.supported_intervals == ("15m", "60m")
        assert loaded.params_schema["fast"]["default"] == 10
        assert loaded.code_hash == code_hash(STRATEGY_CODE)

    def test_forbidden_import(self) -> None:
        code = "import numpy as np\nfrom futures_trading.strategy_sdk import Strategy\n"
        with pytest.raises(ValidationError, match="不允许的模块"):
            validate_strategy_code(code)

    def test_syntax_error(self) -> None:
        with pytest.raises(ValidationError, match="语法错误"):
            validate_strategy_code("def broken(:\n")

    def test_must_define_exactly_one_strategy(self) -> None:
        code = "from futures_trading.strategy_sdk import Strategy\n"
        with pytest.raises(ValidationError, match="必须且只能定义"):
            load_strategy(code)


class _FakeRuntime:
    def __init__(self) -> None:
        self.instance_id = "si-test"
        self.equity = Decimal("1000000")
        self.available_margin = Decimal("500000")
        self.history_calls: list[tuple[str, int, int]] = []
        self.logs: list[tuple[str, str]] = []
        self.state: dict[str, Any] = {}
        self._positions = [
            PositionView(
                symbol="rb",
                contract="rb2510",
                direction=Direction.LONG,
                quantity=Decimal("1"),
                avg_price=Decimal("3500"),
            )
        ]

    def history(self, symbol: str, minutes: int, n: int):  # noqa: ANN201
        self.history_calls.append((symbol, minutes, n))
        return [
            Bar(
                symbol=symbol,
                interval_minutes=minutes,
                ts=datetime(2026, 1, 5, 9, tzinfo=UTC),
                open=Decimal("3500"),
                high=Decimal("3510"),
                low=Decimal("3490"),
                close=Decimal("3500"),
                volume=Decimal("10"),
            )
            for _ in range(n)
        ]

    def position(self, symbol: str):  # noqa: ANN201
        return next((p for p in self._positions if p.symbol == symbol), None)

    def positions(self):  # noqa: ANN201
        return list(self._positions)

    def log(self, message: str, level: str) -> None:
        self.logs.append((level, message))

    def save_state(self, state: dict[str, Any]) -> None:
        self.state = dict(state)


def _bar() -> Bar:
    return Bar(
        symbol="rb",
        interval_minutes=15,
        ts=datetime(2026, 1, 5, 9, tzinfo=UTC),
        open=Decimal("3500"),
        high=Decimal("3510"),
        low=Decimal("3490"),
        close=Decimal("3500"),
        volume=Decimal("10"),
    )


class TestContext:
    def test_buy_and_close_emit_signals(self) -> None:
        runtime = _FakeRuntime()
        ctx = Context(
            runtime=runtime,
            bar=_bar(),
            params={"fast": 10},
            state={},
            recovering=False,
            now=datetime(2026, 1, 5, 9, 15, tzinfo=UTC),
        )
        ctx.buy("hc", reason="entry")
        ctx.close("rb", reason="exit")
        assert [s.direction for s in ctx.signals] == [Direction.LONG, Direction.SHORT]
        assert ctx.signals[1].symbol == "rb"
        assert ctx.sma("rb", "15m", 2) == Decimal("3500")
        assert ctx.atr("rb", "15m", 2) is not None

    def test_buy_carries_optional_stop_and_take_profit(self) -> None:
        ctx = Context(
            runtime=_FakeRuntime(), bar=_bar(), params={}, state={},
            recovering=False, now=datetime(2026, 1, 5, 9, 15, tzinfo=UTC),
        )
        ctx.buy(
            "rb", lots=1, stop_loss=Decimal("3400"), take_profit=None,
            trailing_ticks=Decimal("10"),
        )
        assert ctx.signals[0].stop_loss == Decimal("3400")
        assert ctx.signals[0].take_profit is None
        assert ctx.signals[0].trailing_mode == "TICKS"
        assert ctx.signals[0].trail_distance == Decimal("10")

    def test_recovering_suppresses_entries(self) -> None:
        runtime = _FakeRuntime()
        ctx = Context(
            runtime=runtime,
            bar=_bar(),
            params={},
            state={},
            recovering=True,
            now=datetime(2026, 1, 5, 9, 15, tzinfo=UTC),
        )
        ctx.buy("hc", reason="entry")
        assert ctx.signals == []
        assert runtime.logs

    def test_save_state(self) -> None:
        runtime = _FakeRuntime()
        ctx = Context(
            runtime=runtime,
            bar=_bar(),
            params={},
            state={},
            recovering=False,
            now=datetime(2026, 1, 5, 9, 15, tzinfo=UTC),
        )
        ctx.save_state({"stop": "3500"})
        assert runtime.state == {"stop": "3500"}


class TestSubscriptions:
    def test_parse_dict_and_string(self) -> None:
        assert parse_subscriptions([{"symbol": "rb", "interval": "15m"}, "hc@60m"]) == [
            {"symbol": "rb", "interval": "15m"},
            {"symbol": "hc", "interval": "60m"},
        ]

    def test_dedup(self) -> None:
        assert parse_subscriptions(["rb@15m", {"symbol": "rb", "interval": "15m"}]) == [
            {"symbol": "rb", "interval": "15m"}
        ]

    def test_invalid_rejected(self) -> None:
        with pytest.raises(ValidationError):
            parse_subscriptions([])
        with pytest.raises(ValidationError):
            parse_subscriptions(["bad-format"])
