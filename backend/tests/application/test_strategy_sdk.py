"""策略 SDK：代码校验/加载与订阅解析。"""

from __future__ import annotations

import pytest

from futures_trading.common.errors import ValidationError
from futures_trading.strategy_sdk import (
    code_hash,
    load_strategy,
    validate_strategy_code,
)
from futures_trading.trading.application.strategy.contract.prepare import parse_subscriptions

STRATEGY_CODE = """
from futures_trading.strategy_sdk import Strategy, CodeContext, Bar


class DemoStrategy(Strategy):
    name = "demo"
    supported_intervals = ("15m", "60m")
    params_schema = {"fast": {"type": "int", "default": 10}}

    def on_bar(self, ctx: CodeContext, bar: Bar) -> None:
        if ctx.position("rb") is None:
            ctx.open("rb", "LONG", lots=1, reason="demo")
"""


class TestCodeValidation:
    def test_valid_code(self) -> None:
        validate_strategy_code(STRATEGY_CODE)
        loaded = load_strategy(STRATEGY_CODE)
        assert loaded.class_name == "DemoStrategy"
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
