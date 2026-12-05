"""B8-C3：SDK v2 只读 API、私有属性防护与 CODE 入口校验。"""

from __future__ import annotations

from dataclasses import FrozenInstanceError, replace
from datetime import datetime
from decimal import Decimal
from types import MappingProxyType
from typing import Any

import pytest

from futures_trading.common.errors import ValidationError
from futures_trading.strategy_sdk import (
    Bar,
    CodeContext,
    Context,
    IndicatorValue,
    IntentAction,
    OrderView,
    PositionView,
    SdkPrivateAccessError,
    load_code_entrypoints,
    validate_strategy_code,
)
from futures_trading.trading.domain.model.signal import Direction

V2_CODE = """
from futures_trading.strategy_sdk import Strategy

class S(Strategy):
    def on_bar(self, ctx, bar):
        ctx.set_phase("ARMED")
        ctx.open(bar.symbol, "LONG", lots=1, reason="breakout")
"""

BAR = Bar(
    symbol="rb",
    interval_minutes=1,
    ts=datetime(2026, 11, 17, 9, 0),
    open=Decimal("3500"),
    high=Decimal("3510"),
    low=Decimal("3490"),
    close=Decimal("3505"),
    volume=Decimal("10"),
)


class _Runtime:
    instance_id = "si-sdk-v2"

    def __init__(self) -> None:
        self.phase: tuple[str, str] | None = None
        self.reason: tuple[str, str] | None = None
        self.saved: dict[str, Any] | None = None
        self.logs: list[tuple[str, str]] = []
        self._state = {"phase": "IDLE", "custom": 1}

    def bars(self, symbol: str, timeframe: str, n: int) -> list[Bar]:
        return [BAR][-n:]

    def indicator(
        self, name: str, symbol: str, timeframe: str, params: dict[str, Any]
    ) -> IndicatorValue | None:
        return IndicatorValue(
            value=Decimal("1"),
            prev=None,
            bar_close_ts=datetime(2026, 11, 17, 9, 1),
        )

    def position(self, symbol: str) -> PositionView | None:
        return PositionView(
            symbol=symbol,
            contract="rb2601",
            direction=Direction.LONG,
            quantity=Decimal("2"),
            avg_price=Decimal("3500"),
            ownership_rule="s1",
        )

    def positions(self) -> list[PositionView]:
        return [self.position("rb")]

    def orders(self) -> list[OrderView]:
        return [
            OrderView(
                intent_id="intent-1",
                intent_key="key-1",
                symbol="rb",
                action="OPEN",
                direction="LONG",
                quantity=Decimal("1"),
                status="PENDING",
                reason="r",
            )
        ]

    def state(self, symbol: str | None) -> MappingProxyType:
        return MappingProxyType(dict(self._state))

    def set_phase(self, value: str, symbol: str) -> None:
        self.phase = (value, symbol)

    def set_reason(self, value: str, symbol: str) -> None:
        self.reason = (value, symbol)

    def log(self, message: str, level: str) -> None:
        self.logs.append((level, message))

    def save_state(self, state: dict[str, Any]) -> None:
        self.saved = state


def _ctx(runtime: _Runtime | None = None) -> CodeContext:
    return CodeContext(
        runtime=runtime or _Runtime(),
        bar=BAR,
        params={"fast": 5},
        state={"phase": "IDLE"},
        recovering=False,
        now=datetime(2026, 11, 17, 9, 1),
    )


class TestStaticValidation:
    def test_valid_v2_code_passes(self) -> None:
        validate_strategy_code(V2_CODE, sdk_version=2)
        loaded = load_code_entrypoints(V2_CODE, {"s1": "S"})
        assert type(loaded["s1"]).__name__ == "S"

    def test_update_protective_code_passes_static_validation(self) -> None:
        code = (
            "from futures_trading.strategy_sdk import Strategy\n"
            "\n"
            "class S(Strategy):\n"
            "    def on_bar(self, ctx, bar):\n"
            "        ctx.update_protective(\n"
            "            bar.symbol, 'STOP_LOSS', trigger_price=3490, quantity=1\n"
            "        )\n"
        )
        validate_strategy_code(code, sdk_version=2)

    def test_private_attribute_is_422(self) -> None:
        code = "class S:\n    def on_bar(self, ctx, bar):\n        ctx._runtime\n"
        with pytest.raises(SdkPrivateAccessError, match="SDK_PRIVATE_ACCESS"):
            validate_strategy_code(code, sdk_version=2)

    def test_dynamic_access_and_file_open_are_rejected(self) -> None:
        for expression in (
            "getattr(ctx, 'x')",
            "setattr(ctx, 'x', 1)",
            "open('/tmp/x', 'w')",
            "eval('1+1')",
            "vars(ctx)",
        ):
            code = f"class S:\n    def on_bar(self, ctx, bar):\n        {expression}\n"
            with pytest.raises(SdkPrivateAccessError, match="SDK_PRIVATE_ACCESS"):
                validate_strategy_code(code, sdk_version=2)

    def test_legacy_buy_sell_is_rejected_for_code(self) -> None:
        code = "class S:\n    def on_bar(self, ctx, bar):\n        ctx.buy(bar.symbol)\n"
        with pytest.raises(ValidationError, match="旧 SDK API"):
            validate_strategy_code(code, sdk_version=2)

    @pytest.mark.parametrize(
        "body",
        [
            "f = getattr\n",
            "g = eval\n",
            "o = object\n",
            "t = type(ctx)\n",
            "__builtins__\n",
            "'{0.__class__}'.format(ctx)\n",
            "'{0.__class__}'.format_map({})\n",
        ],
    )
    def test_sensitive_names_are_rejected_even_as_aliases(self, body: str) -> None:
        """别名/赋值/字符串格式化都不能绕过静态门禁（保存 422）。"""
        code = f"class S:\n    def on_bar(self, ctx, bar):\n        {body}"
        with pytest.raises(SdkPrivateAccessError, match="SDK_PRIVATE_ACCESS"):
            validate_strategy_code(code, sdk_version=2)

    def test_sensitive_name_as_parameter_is_rejected(self) -> None:
        code = (
            "def helper(open):\n"
            "    return open\n"
            "class S:\n"
            "    def on_bar(self, ctx, bar):\n"
            "        pass\n"
        )
        with pytest.raises(SdkPrivateAccessError, match="SDK_PRIVATE_ACCESS"):
            validate_strategy_code(code, sdk_version=2)

    def test_open_lots_contract_is_rejected_at_save(self) -> None:
        for expression in (
            'ctx.open(bar.symbol, "LONG", lots=0)',
            'ctx.open(bar.symbol, "LONG", lots=-1)',
            'ctx.open(bar.symbol, "LONG", lots="all")',
            'ctx.open(bar.symbol, "LONG")',
            'ctx.open(bar.symbol, "LONG", stop_loss=None)',
        ):
            code = (
                "class S:\n"
                "    def on_bar(self, ctx, bar):\n"
                f"        {expression}\n"
            )
            with pytest.raises(ValidationError, match="lots"):
                validate_strategy_code(code, sdk_version=2)

    def test_open_lots_and_stop_loss_pass_validation(self) -> None:
        for expression in (
            'ctx.open(bar.symbol, "LONG", lots=1)',
            'ctx.open(bar.symbol, "LONG", lots=2, stop_loss=bar.close - 10)',
            'ctx.open(bar.symbol, "LONG", stop_loss=bar.close - 10)',
        ):
            code = (
                "class S:\n"
                "    def on_bar(self, ctx, bar):\n"
                f"        {expression}\n"
            )
            validate_strategy_code(code, sdk_version=2)


    def test_old_sdk_version_keeps_legacy_api(self) -> None:
        code = "class S:\n    def on_bar(self, ctx, bar):\n        ctx.buy(bar.symbol)\n"
        validate_strategy_code(code)  # v1 兼容旧运行时，B8-E 删除
        with pytest.raises(ValidationError):
            validate_strategy_code("import os\n", sdk_version=2)


class TestReadOnlyApi:
    def test_position_orders_bars_are_frozen(self) -> None:
        ctx = _ctx()
        position = ctx.position("rb")
        assert position is not None and position.ownership_rule == "s1"
        with pytest.raises(FrozenInstanceError):
            position.quantity = Decimal("99")  # type: ignore[misc]
        order = ctx.orders("rb")[0]
        with pytest.raises(FrozenInstanceError):
            order.status = "CANCELLED"  # type: ignore[misc]
        assert isinstance(ctx.bars("rb", "1m", 1), tuple)

    def test_state_is_read_only_copy(self) -> None:
        runtime = _Runtime()
        ctx = _ctx(runtime)
        snapshot = ctx.state()
        assert snapshot["custom"] == 1
        with pytest.raises(TypeError):
            snapshot["custom"] = 2  # type: ignore[index]
        assert runtime._state["custom"] == 1

    def test_indicator_returns_frozen_value(self) -> None:
        value = _ctx().indicator("sma", "rb", "1m", period=5)
        assert value is not None and value.value == Decimal("1")
        with pytest.raises(FrozenInstanceError):
            value.value = Decimal("2")  # type: ignore[misc]

    def test_private_runtime_is_not_reachable(self) -> None:
        ctx = _ctx()
        with pytest.raises(SdkPrivateAccessError, match="SDK_PRIVATE_ACCESS"):
            ctx._runtime  # noqa: B018 - 断言私有访问被拦截
        with pytest.raises(SdkPrivateAccessError):
            ctx._runtime
        with pytest.raises(SdkPrivateAccessError):
            ctx._runtime = object()  # type: ignore[attr-defined]
        with pytest.raises(SdkPrivateAccessError):
            ctx.__dict__  # type: ignore[attr-defined]

    def test_object_and_getattr_paths_cannot_reach_runtime(self) -> None:
        """运行时别名/object 路径同样被拦截；实例/ops 里都没有 runtime。"""
        ctx = _ctx()
        with pytest.raises(SdkPrivateAccessError, match="SDK_PRIVATE_ACCESS"):
            getattr(ctx, "_runtime")  # noqa: B009 - 验证动态访问路径
        with pytest.raises(SdkPrivateAccessError, match="SDK_PRIVATE_ACCESS"):
            object.__getattribute__(ctx, "_runtime")
        with pytest.raises(AttributeError):
            object.__getattribute__(ctx, "__dict__")
        ops = object.__getattribute__(ctx, "_ops")
        assert not hasattr(ops, "runtime")
        assert not hasattr(ops, "_runtime")

    def test_open_carries_lots_and_protection(self) -> None:
        ctx = _ctx()
        ctx.open(
            "rb",
            "LONG",
            lots=3,
            stop_loss=Decimal("3400"),
            take_profit=Decimal("3600"),
        )
        action = ctx.actions[0]
        assert action.lots == 3
        assert action.stop_loss == Decimal("3400")
        assert action.take_profit == Decimal("3600")
        with pytest.raises(ValidationError, match="lots"):
            ctx.open("rb", "LONG", lots="all")  # type: ignore[arg-type]
        with pytest.raises(ValidationError, match="stop_loss"):
            ctx.open("rb", "LONG", lots=1, stop_loss="bad")  # type: ignore[arg-type]


class TestIntentActions:
    def test_set_phase_and_reason_forward_to_runtime(self) -> None:
        runtime = _Runtime()
        ctx = _ctx(runtime)
        ctx.set_phase("HOLDING")
        ctx.set_reason("trail")
        assert runtime.phase == ("HOLDING", "rb")
        assert runtime.reason == ("trail", "rb")

    def test_open_close_cancel_are_declared_actions(self) -> None:
        ctx = _ctx()
        ctx.open("rb", Direction.LONG, lots=1, reason="breakout")
        ctx.close("rb", reason="exit")
        ctx.cancel("rb", intent_id="intent-1")
        assert [item.action for item in ctx.actions] == ["OPEN", "CLOSE", "CANCEL"]
        assert ctx.actions[0].direction == "LONG"
        assert ctx.actions[2].intent_id == "intent-1"

    def test_invalid_direction_and_scope(self) -> None:
        ctx = _ctx()
        with pytest.raises(ValidationError, match="direction"):
            ctx.open("rb", "SIDEWAYS")
        with pytest.raises(ValidationError, match="scope"):
            ctx.close("rb", scope="all")
        with pytest.raises(ValidationError, match="scope"):
            ctx.cancel("rb", scope="symbol")

    def test_unknown_indicator_is_rejected(self) -> None:
        with pytest.raises(ValidationError, match="不支持的指标"):
            _ctx().indicator("supertrend", "rb", "1m")

    def test_update_protective_is_declarative_and_carries_no_identity(self) -> None:
        ctx = _ctx()
        ctx.update_protective(
            "rb",
            "stop_loss",
            trigger_price=3490,
            quantity=2,
            reason="tighten",
        )
        action = ctx.actions[0]
        assert action.action == "PROTECTIVE_UPDATE"
        assert action.kind == "STOP_LOSS"
        assert action.trigger_price == Decimal("3490")
        assert action.quantity == 2
        assert action.reason == "tighten"
        assert action.error is None
        assert not hasattr(action, "instance_id")
        assert not hasattr(action, "account_id")
        assert not hasattr(action, "protective_id")
        assert not hasattr(action, "contract")

    @pytest.mark.parametrize(
        "kwargs",
        [
            {},
            {"kind": "BREAKEVEN", "trigger_price": Decimal("3490")},
            {"trigger_price": Decimal("0")},
            {"trigger_price": Decimal("-1")},
            {"quantity": 0},
            {"quantity": -1},
            {"quantity": True},
            {"quantity": Decimal("1")},
            {"quantity": "2"},
        ],
    )
    def test_update_protective_records_invalid_arguments_without_raising(
        self, kwargs: dict[str, Any]
    ) -> None:
        """P1：非法参数不抛异常，只记录带 error 的动作，保留同 bar 合法动作。"""
        ctx = _ctx()
        ctx.open("rb", "LONG", lots=1)
        kind = kwargs.pop("kind", "STOP_LOSS")
        ctx.update_protective("rb", kind, **kwargs)
        assert len(ctx.actions) == 2
        assert ctx.actions[0].action == "OPEN"
        action = ctx.actions[1]
        assert action.action == "PROTECTIVE_UPDATE"
        assert action.error

    def test_sdk_v1_does_not_expose_update_protective(self) -> None:
        assert not hasattr(Context, "update_protective")


class TestEntrypoints:
    def test_missing_class_is_rejected(self) -> None:
        with pytest.raises(ValidationError, match="不存在"):
            load_code_entrypoints(V2_CODE, {"s1": "Missing"})

    def test_non_strategy_class_is_rejected(self) -> None:
        code = "class S:\n    def on_bar(self, ctx, bar):\n        pass\n"
        with pytest.raises(ValidationError, match="不是 Strategy 子类"):
            load_code_entrypoints(code, {"s1": "S"})

    def test_entrypoint_alignment_by_rule(self) -> None:
        code = (
            "from futures_trading.strategy_sdk import Strategy\n"
            "class A(Strategy):\n"
            "    def on_bar(self, ctx, bar):\n"
            "        ctx.open(bar.symbol, 'LONG', lots=1)\n"
            "class B(Strategy):\n"
            "    def on_bar(self, ctx, bar):\n"
            "        ctx.close(bar.symbol)\n"
        )
        loaded = load_code_entrypoints(code, {"r1": "A", "r2": "B"})
        assert set(loaded) == {"r1", "r2"}
        assert type(loaded["r1"]).__name__ == "A"
        assert type(loaded["r2"]).__name__ == "B"


def test_intent_action_is_frozen() -> None:
    action = IntentAction(action="OPEN", symbol="rb", direction="LONG")
    with pytest.raises(FrozenInstanceError):
        action.action = "CLOSE"  # type: ignore[misc]


@pytest.mark.parametrize(
    ("minutes", "expected"),
    [
        (1, "1m"),
        (15, "15m"),
        (30, "30m"),
        (60, "60m"),
        (240, "4h"),
        (1440, "day"),
    ],
)
def test_context_interval_uses_plan_timeframe_labels(
    minutes: int, expected: str
) -> None:
    """SDK 周期名必须与 PLAN/Parquet 一致：60 分钟是 ``60m``，不是 ``1h``。

    策略常写 ``ctx.bars(symbol, ctx.interval)``；返回别名会与
    ``evaluation_timeframes=["60m"]`` 不匹配并导致 dry-run/运行失败。
    """
    ctx = CodeContext(
        runtime=_Runtime(),
        bar=replace(BAR, interval_minutes=minutes),
        params={},
        state={},
        recovering=False,
        now=datetime(2026, 11, 17, 9, 0),
    )
    assert ctx.interval == expected
    assert Context._interval_name(minutes) == expected
