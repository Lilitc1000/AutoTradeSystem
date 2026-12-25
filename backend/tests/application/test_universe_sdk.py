"""Batch A：SDK 只读 membership/instrument 接口 + static 默认 + auto dry-run 合成样本。

覆盖设计 §5/§6：
- ``MembershipView``/``InstrumentView`` 不可变、Decimal 语义；
- 静态 live/worker/回测默认：``active``=订阅品种、``exit_only/staged=∅``、
  ``entry_blocked=False``；``instrument`` 未知返回 None；不破坏旧 CODE；
- worker 可在 init/context 读父进程注入的 universe/instruments（B/C 接线缝）；
- auto IR dry-run 使用固定合成 rb/i/TA 且不写回冻结 PLAN/IR；
- auto CODE dry-run 样例构造器固定 rb/i/TA、标记 active。
"""

from __future__ import annotations

import copy
import json
from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

from futures_trading.common.errors import ValidationError
from futures_trading.common.instrument_registry import get_instrument
from futures_trading.common.market_data_dto import Bar
from futures_trading.common.types import Price, Quantity
from futures_trading.platform.sandbox_protocol import bar_to_payload
from futures_trading.processes.live_sandbox_worker import LiveCodeWorker
from futures_trading.strategy_sdk import (
    InstrumentView,
    MembershipView,
    SdkPrivateAccessError,
)
from futures_trading.trading.application.strategy.dry_run import strategy_dry_run
from futures_trading.trading.application.strategy.dry_run.dry_run_samples import (
    AUTO_SYNTHETIC_SYMBOLS,
    build_dry_run_sample,
)
from futures_trading.trading.application.strategy.live.strategy_live_code_context import _CodeContextAccess
from futures_trading.trading.application.strategy.live.strategy_live_runtime import load_live_spec
from futures_trading.trading.application.strategy.live.strategy_runtime_view import _BacktestCodeRuntimeView
from futures_trading.trading.domain.strategy_ir.validator import validate_ir
from futures_trading.trading.domain.strategy_plan.validator import validate_plan

AUTO_POLICY: dict[str, Any] = {
    "mode": "auto_turnover",
    "eligibility_groups": ["RETAIL"],
    "window_trading_days": 20,
    "min_avg_turnover_yuan": 2_000_000_000,
}


def _ru_sdk_auto_plan(*, source: str = "form_generated") -> dict[str, Any]:
    return {
        "schema_version": 1,
        "source": source,
        "universe": copy.deepcopy(AUTO_POLICY),
        "timeframes": {"execution": "1m", "evaluation": ["15m"]},
        "rules": [
            {
                "id": "s1",
                "name": "示例",
                "summary": "15m 收盘价大于 0",
                "execution": {"timeframe": "1m", "mode": "next_open"},
            }
        ],
    }


def _ru_sdk_auto_ir() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "universe": copy.deepcopy(AUTO_POLICY),
        "timeframes": {"execution": "1m", "evaluation": ["15m"]},
        "rules": [
            {
                "id": "s1",
                "timeframes": ["15m"],
                "evaluate_on": ["15m"],
                "symbols": None,
                "conditions": {
                    "op": "CMP",
                    "left": {"kind": "BAR_FIELD", "field": "close", "tf": "15m"},
                    "cmp": "GT",
                    "right": {"kind": "CONST", "value": "0"},
                },
                "actions": [{"type": "OPEN", "direction": "LONG", "lots": 1}],
                "execution": {"mode": "next_open"},
            }
        ],
        "position_policy": {
            "ownership": "open_rule",
            "reverse": False,
            "stack": False,
            "adopt_external": False,
            "max_open_per_symbol": 1,
        },
    }


CODE_MEMBERSHIP = (
    "from futures_trading.strategy_sdk import Strategy, CodeContext, Bar\n"
    "\n"
    "class Demo(Strategy):\n"
    "    def on_start(self, ctx: CodeContext) -> None:\n"
    "        m = ctx.membership()\n"
    "        ctx.log('start:' + ','.join(sorted(m.active)) + ':' + str(m.entry_blocked))\n"
    "    def on_bar(self, ctx: CodeContext, bar: Bar) -> None:\n"
    "        m = ctx.membership()\n"
    "        inst = ctx.instrument(bar.symbol)\n"
    "        insts = ctx.instruments()\n"
    "        ctx.log(\n"
    "            'bar:' + ','.join(sorted(m.active))\n"
    "            + ':exit=' + ','.join(sorted(m.exit_only))\n"
    "            + ':staged=' + ','.join(sorted(m.staged))\n"
    "            + ':blocked=' + str(m.entry_blocked)\n"
    "            + ':name=' + (inst.name if inst is not None else 'none')\n"
    "            + ':mult=' + (str(inst.multiplier) if inst is not None else 'none')\n"
    "            + ':all=' + ','.join(sorted(insts))\n"
    "            + ':missing=' + str(ctx.instrument('NOPE'))\n"
    "        )\n"
)
CODE_STATIC = (
    "from futures_trading.strategy_sdk import Strategy\n"
    "class Demo(Strategy):\n"
    "    def on_bar(self, ctx, bar):\n"
    "        pass\n"
)


def _ru_sdk_bar(symbol: str = "rb") -> Bar:
    return Bar(
        symbol=symbol,
        interval_minutes=15,
        ts=datetime(2026, 1, 5, 9, 0),
        open=Price(Decimal("3000")),
        high=Price(Decimal("3010")),
        low=Price(Decimal("2990")),
        close=Price(Decimal("3005")),
        volume=Quantity(Decimal("10")),
        open_interest=Quantity(Decimal("1000")),
        contract=f"{symbol}2601",
        final=True,
    )


def _ru_sdk_worker_init(
    *, code: str = CODE_MEMBERSHIP, universe: dict[str, Any] | None = None, instruments: dict[str, Any] | None = None
) -> dict[str, Any]:
    init: dict[str, Any] = {
        "instance_id": "si-sdk",
        "code": code,
        "entrypoints": {"s1": "Demo"},
        "params": {},
        "symbols": ["rb", "i"],
        "evaluation_timeframes": ["15m"],
        "history": [],
    }
    if universe is not None:
        init["universe"] = universe
    if instruments is not None:
        init["instruments"] = instruments
    return init


# ---------------------------------------------------------------- views
def test_membership_and_instrument_views_are_immutable_decimal_views() -> None:
    membership = MembershipView(
        active=["rb", "i"],
        exit_only=["cu"],
        staged=["ap"],
        entry_blocked=True,
        effective_trading_day="2026-01-12",
    )
    assert membership.active == frozenset({"rb", "i"})
    assert membership.exit_only == frozenset({"cu"})
    assert membership.staged == frozenset({"ap"})
    assert membership.entry_blocked is True
    assert membership.effective_trading_day is not None
    mutable_membership: Any = membership
    with pytest.raises(AttributeError):
        mutable_membership.active = frozenset()
    assert MembershipView.from_payload(membership.to_payload()) == membership
    assert MembershipView.from_payload({}, fallback_active=["rb"]).active == frozenset({"rb"})

    instrument = InstrumentView(
        symbol="rb",
        name="螺纹钢",
        exchange="SHFE",
        multiplier="10",
        tick_size=Decimal("1"),
        margin_rate="0.12",
    )
    assert instrument.multiplier == Decimal("10") and isinstance(instrument.multiplier, Decimal)
    assert instrument.margin_rate == Decimal("0.12")
    mutable_instrument: Any = instrument
    with pytest.raises(AttributeError):
        mutable_instrument.multiplier = Decimal("1")
    assert InstrumentView.from_payload(instrument.to_payload()) == instrument
    with pytest.raises(ValidationError):
        InstrumentView(
            symbol="rb",
            name="",
            exchange="SHFE",
            multiplier=Decimal("NaN"),
            tick_size=1,
            margin_rate=1,
        )


# ---------------------------------------------------------------- static live/backtest/worker defaults
def test_live_parent_context_static_defaults() -> None:
    runtime = SimpleNamespace(evaluation_timeframes=("15m",), symbols=("rb", "i"))
    access = _CodeContextAccess(runtime, "rb", "s1")
    membership = access.membership()
    assert membership.active == frozenset({"rb", "i"})
    assert membership.exit_only == frozenset() and membership.staged == frozenset()
    assert membership.entry_blocked is False and membership.effective_trading_day is None
    # 静态默认只暴露订阅品种；未知/非订阅返回 None；元数据来自 registry。
    assert access.instrument("rb") is not None
    assert access.instrument("rb").symbol == "rb"
    assert access.instrument("cu") is None
    assert set(access.instruments()) == {"rb", "i"}


def test_backtest_context_static_defaults() -> None:
    runtime = SimpleNamespace(instruments={"rb": get_instrument("rb"), "i": get_instrument("i")})
    view = _BacktestCodeRuntimeView(runtime)
    membership = view.membership()
    assert membership.active == frozenset({"rb", "i"})
    assert membership.exit_only == frozenset() and membership.staged == frozenset()
    assert membership.entry_blocked is False
    assert view.instrument("rb").name == get_instrument("rb").name
    assert view.instrument("cu") is None
    assert set(view.instruments()) == {"rb", "i"}


def test_worker_static_defaults_and_auto_context_override() -> None:
    worker = LiveCodeWorker(_ru_sdk_worker_init())
    bar = _ru_sdk_bar("rb")
    result = worker.handle_bar({"rule_id": "s1", "symbol": "rb", "bar": bar_to_payload(bar), "context": {}})
    assert result["error"] is None, result
    logs = [item["message"] for item in result["logs"]]
    assert "start:i,rb:False" in logs
    bar_log = next(message for message in logs if message.startswith("bar:"))
    assert "bar:i,rb:exit=:staged=:blocked=False" in bar_log
    assert f":name={get_instrument('rb').name}:mult=10:all=i,rb:missing=None" in bar_log

    # 父进程注入（B/C 接线）：universe/instruments 覆盖 static 默认；未知品种不出现在 instruments。
    injected = _ru_sdk_worker_init(
        universe={
            "active": ["rb"],
            "exit_only": ["cu"],
            "staged": ["ap"],
            "entry_blocked": True,
            "effective_trading_day": "2026-01-12",
        },
        instruments={
            "rb": {
                "symbol": "rb",
                "name": "注入螺纹",
                "exchange": "SHFE",
                "multiplier": "10",
                "tick_size": "1",
                "margin_rate": "0.12",
            }
        },
    )
    worker2 = LiveCodeWorker(injected)
    result2 = worker2.handle_bar({"rule_id": "s1", "symbol": "rb", "bar": bar_to_payload(bar), "context": {}})
    assert result2["error"] is None, result2
    logs2 = [item["message"] for item in result2["logs"]]
    assert any(
        "bar:rb:exit=cu:staged=ap:blocked=True:name=注入螺纹:mult=10:all=rb:missing=None" in line for line in logs2
    )


def test_worker_sdk_private_access_still_blocked(monkeypatch: pytest.MonkeyPatch) -> None:
    """新增公开 API 不放宽私有访问：静态拦截仍生效（运行时第二道防线由既有用例覆盖）。"""
    code = (
        "from futures_trading.strategy_sdk import Strategy\n"
        "class Demo(Strategy):\n"
        "    def on_bar(self, ctx, bar):\n"
        "        ctx._runtime\n"
    )
    with pytest.raises(SdkPrivateAccessError):
        LiveCodeWorker(_ru_sdk_worker_init(code=code))
    # 绕过静态校验验证运行时：ctx._runtime 仍不可达且标记 private_access。
    from futures_trading.processes import live_sandbox_worker as worker_module

    monkeypatch.setattr(worker_module, "validate_strategy_code", lambda *_a, **_k: None)
    monkeypatch.setattr("futures_trading.strategy_sdk.validate_strategy_code", lambda *_a, **_k: None)
    worker = LiveCodeWorker(_ru_sdk_worker_init(code=code))
    bar = _ru_sdk_bar("rb")
    result = worker.handle_bar({"rule_id": "s1", "symbol": "rb", "bar": bar_to_payload(bar), "context": {}})
    assert result["private_access"] is True
    assert result["error"] is not None


# ---------------------------------------------------------------- auto dry-run synthetic samples
async def test_auto_ir_dry_run_uses_synthetic_rb_i_ta_and_passes() -> None:
    plan = _ru_sdk_auto_plan()
    ir = _ru_sdk_auto_ir()
    result = await strategy_dry_run.run_dry_run(
        kind="IR",
        plan=plan,
        ir=ir,
        params_schema={},
        params={},
        sample_profile="default",
    )
    assert result.ok is True, result.to_dict()
    assert result.sample is not None
    assert result.sample["symbols"] == list(AUTO_SYNTHETIC_SYMBOLS)
    assert result.sample["simulated"] is True
    assert result.actions
    # 冻结的 PLAN/IR 输入未被改写（仍为 auto policy，不是合成 symbols）。
    assert plan["universe"]["mode"] == "auto_turnover"
    assert ir["universe"]["mode"] == "auto_turnover"


async def test_auto_code_dry_run_sample_is_synthetic_active_and_bounded() -> None:
    plan = _ru_sdk_auto_plan(source="custom_code")
    spec = load_live_spec(
        instance_id="si-auto-dry",
        kind="CODE",
        plan=validate_plan(plan, mode="custom_code", entrypoints={"s1": "Demo"}).normalized_plan,
        source_code=CODE_MEMBERSHIP,
        code_entrypoints={"s1": "Demo"},
        params_schema={},
        params={},
    )
    sample = build_dry_run_sample(spec, profile="default")
    assert sample.symbols == AUTO_SYNTHETIC_SYMBOLS == ("rb", "i", "TA")
    assert sample.bar_count <= strategy_dry_run.MAX_SAMPLE_BARS
    assert sample.contracts == ("rb2601", "i2601", "TA2601")
    minimal = build_dry_run_sample(spec, profile="minimal")
    assert minimal.symbols == ("rb",)
    assert minimal.bar_count == 1
    # auto runtime_config 无 symbols（只有 policy）；static 路径不变由既有测试覆盖。
    assert spec.runtime_config["universe"]["mode"] == "auto_turnover"
    assert "symbols" not in json.dumps(spec.runtime_config)


def test_auto_plan_does_not_require_leaf_ir_validation_changes_for_dynamic_required_data() -> None:
    """校验层：auto PLAN/IR 通过且 required_data=[] 同时 dynamic_required_data=True。"""
    plan_result = validate_plan(_ru_sdk_auto_plan())
    ir_result = validate_ir(_ru_sdk_auto_ir(), plan=plan_result.normalized_plan)
    assert plan_result.required_data == [] and plan_result.dynamic_required_data is True
    assert ir_result.required_data == [] and ir_result.dynamic_required_data is True
