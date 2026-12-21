"""IR/CODE 回放测试共享 plan/spec 构造与运行时助手。"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from futures_trading.common.market_data_dto import Bar
from futures_trading.trading.application.strategy.live import strategy_live_code_sandbox as strategy_live_code_sandbox
from futures_trading.trading.application.strategy.live import strategy_live_runtime as strategy_live_runtime
from futures_trading.trading.application.strategy.live.strategy_live_runtime import (
    CodeLiveRuntime,
    IrLiveRuntime,
    create_live_runtime,
    load_live_spec,
)
from tests.support.cost import legacy_cost_model

# C5：live 运行时内部统一 naive 北京本地时间（容器 TZ=Asia/Shanghai）；测试
# 按同一口径构造，避免 aware 时间掩盖生产链路的口径不一致。
BASE = datetime(2026, 1, 5, 9, 0)


def _live_bar(
    symbol: str,
    minutes: int,
    ts: datetime,
    price: str,
    *,
    volume: str = "100",
    final: bool | None = True,
    provisional: bool = False,
    partial: bool = False,
    contract: str | None = None,
) -> Bar:
    value = Decimal(price)
    return Bar(
        symbol=symbol,
        interval_minutes=minutes,
        ts=ts,
        open=value,
        high=value + Decimal("5"),
        low=value - Decimal("5"),
        close=value,
        volume=Decimal(volume),
        contract=contract or f"{symbol}2510",
        final=final,
        provisional=provisional,
        partial=partial,
    )


def _plan(
    symbols: list[str] | None = None,
    *,
    execution: str = "1m",
    evaluation: list[str] | None = None,
    rule_ids: list[str] | None = None,
    source: str = "form_generated",
) -> dict[str, Any]:
    symbols = symbols or ["rb"]
    evaluation = evaluation or ["15m"]
    rule_ids = rule_ids or ["s1"]
    return {
        "schema_version": 1,
        "source": source,
        "universe": {"mode": "symbols", "symbols": symbols},
        "timeframes": {"execution": execution, "evaluation": evaluation},
        "rules": [
            {
                "id": rule_id,
                "name": rule_id,
                "summary": f"规则 {rule_id}",
                "execution": {"timeframe": execution, "mode": "next_open"},
            }
            for rule_id in rule_ids
        ],
    }


def _condition(
    *,
    tf: str = "15m",
    field: str = "close",
    cmp: str = "GT",
    value: str = "0",
) -> dict[str, Any]:
    return {
        "op": "CMP",
        "left": {"kind": "BAR_FIELD", "field": field, "tf": tf},
        "cmp": cmp,
        "right": {"kind": "CONST", "value": value},
    }


def _rule(
    rule_id: str = "s1",
    *,
    symbols: list[str] | None = None,
    timeframes: list[str] | None = None,
    evaluate_on: list[str] | None = None,
    conditions: dict[str, Any] | None = None,
    actions: list[dict[str, Any]] | None = None,
    state_machine: dict[str, Any] | None = None,
) -> dict[str, Any]:
    timeframes = timeframes or ["15m"]
    rule: dict[str, Any] = {
        "id": rule_id,
        "enabled": True,
        "symbols": symbols,
        "timeframes": timeframes,
        "evaluate_on": evaluate_on or timeframes,
        "conditions": conditions or _condition(tf=timeframes[0]),
        "actions": (actions if actions is not None else [{"type": "OPEN", "direction": "LONG", "lots": 1}]),
        "execution": {"mode": "next_open"},
        "cooldown": {"after_open_bars": 0, "after_close_bars": 0, "scope": "entry"},
        "params": {},
    }
    if state_machine is not None:
        rule["state_machine"] = state_machine
    return rule


def _ir(
    *,
    symbols: list[str] | None = None,
    execution: str = "1m",
    evaluation: list[str] | None = None,
    rules: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    symbols = symbols or ["rb"]
    evaluation = evaluation or ["15m"]
    return {
        "schema_version": 1,
        "universe": {"mode": "symbols", "symbols": symbols},
        "timeframes": {"execution": execution, "evaluation": evaluation},
        "rules": rules or [_rule()],
        "position_policy": {
            "ownership": "open_rule",
            "reverse": False,
            "stack": False,
            "adopt_external": False,
            "max_open_per_symbol": 1,
        },
    }


def _live_spec(
    *,
    plan: dict[str, Any] | None = None,
    ir: dict[str, Any] | None = None,
    source_code: str | None = None,
    entrypoints: dict[str, str] | None = None,
    kind: str = "IR",
    expected_compiled_hash: str | None = None,
) -> Any:
    return load_live_spec(
        instance_id="si-live-test",
        kind=kind,
        plan=plan or _plan(),
        ir=ir,
        source_code=source_code,
        code_entrypoints=entrypoints,
        expected_compiled_hash=expected_compiled_hash,
        initial_capital=Decimal("1000000"),
        risk_per_trade_pct=Decimal("0.01"),
    )


def _exec_bars(symbol: str = "rb", minutes: int = 1, count: int = 30) -> list[Bar]:
    return [
        _live_bar(symbol, minutes, BASE + timedelta(minutes=minutes * index), str(3500 + index))
        for index in range(count)
    ]


@pytest.fixture(autouse=True)
def _inject_ir_cost_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """A2：IR 运行时统一注入零成本测试夹具。

    生产 ``create_live_runtime`` 保持 fail-closed（未注入 CostModel 即拒绝成交），
    测试在构造后补测试口径模型（滑点/手续费 0、保证金 12%），避免逐用例补丁。
    """
    original_init = IrLiveRuntime.__init__

    def _init(self: IrLiveRuntime, *args: Any, **kwargs: Any) -> None:
        original_init(self, *args, **kwargs)
        self._cost_model = legacy_cost_model(
            symbols=tuple(self._symbols),
            commission_per_lot=Decimal("0"),
            ticks=Decimal("0"),
        )

    monkeypatch.setattr(IrLiveRuntime, "__init__", _init)


def _ir_owned_runtime() -> IrLiveRuntime:
    """IR runtime：开 1 手建立 ownership（不依赖回放撮合）。"""
    signal = _live_bar("rb", 15, BASE, "3500")
    spec = _live_spec(ir=_ir(rules=[_rule(actions=[{"type": "OPEN", "direction": "LONG", "lots": 1}])]))
    runtime = create_live_runtime(
        spec,
        bars={("rb", "15m"): [signal], ("rb", "1m"): _exec_bars(count=30)},
    )
    assert isinstance(runtime, IrLiveRuntime)
    runtime.register_bar(signal)
    runtime.on_signal_bar(signal, "s1")
    intent = runtime.pending_intents[0]
    runtime.attach_order(intent.intent_key, "order-open-1", ts=BASE + timedelta(minutes=1))
    runtime.apply_order_fill(
        intent.intent_key,
        order_id="order-open-1",
        cumulative=Decimal("1"),
        ts=BASE + timedelta(minutes=1),
    )
    assert runtime.ownership_view["rb"].remaining_qty == Decimal("1")
    return runtime


def _code_owned_runtime() -> CodeLiveRuntime:
    """CODE runtime：开 1 手建立 ownership（同 IR 口径）。"""
    runtime = _code_runtime_for_external_close()
    signal = _live_bar("rb", 15, BASE, "3500")
    runtime.register_bar(signal)
    runtime.on_signal_bar(signal, "s1")
    intent = runtime.pending_intents[0]
    runtime.attach_order(intent.intent_key, "order-open-1", ts=BASE + timedelta(minutes=1))
    runtime.apply_order_fill(
        intent.intent_key,
        order_id="order-open-1",
        cumulative=Decimal("1"),
        ts=BASE + timedelta(minutes=1),
    )
    assert runtime.ownership_view["rb"].remaining_qty == Decimal("1")
    return runtime


def _code_runtime_for_external_close() -> CodeLiveRuntime:
    spec = _live_spec(
        plan=_plan(source="custom_code"),
        kind="CODE",
        source_code=CODE_OPEN_SOURCE,
        entrypoints={"s1": "S"},
    )
    runtime = create_live_runtime(spec, bars={("rb", "1m"): _exec_bars(count=30)})
    assert isinstance(runtime, CodeLiveRuntime)
    return runtime


def _owned_runtime(kind: str) -> IrLiveRuntime | CodeLiveRuntime:
    return _ir_owned_runtime() if kind == "ir" else _code_owned_runtime()


class _FakeSandbox:
    """替身 worker：记录父进程请求，按预置响应回传（不启动 bwrap）。"""

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.worker_module = kwargs.get("worker_module")
        self.data_dir = kwargs.get("data_dir")
        self.init: dict[str, Any] | None = None
        self.responses: list[Any] = []
        self.requests: list[dict[str, Any]] = []
        self.stopped = False

    async def start(self, payload: dict[str, Any]) -> None:
        self.init = payload

    async def next_message(self, **_kwargs: Any) -> dict[str, Any]:
        return {"type": "ready", "entrypoints": ["s1"]}

    async def request(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.requests.append(payload)
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    async def stop(self) -> None:
        self.stopped = True

    async def close(self) -> None:
        self.stopped = True


def _code_runtime() -> CodeLiveRuntime:
    signal = _live_bar("rb", 15, BASE, "3500")
    spec = _live_spec(
        plan=_plan(source="custom_code"),
        kind="CODE",
        source_code=CODE_REPLAY_SOURCE,
        entrypoints={"s1": "S"},
    )
    runtime = create_live_runtime(spec, bars={("rb", "15m"): [signal], ("rb", "1m"): _exec_bars(count=30)})
    assert isinstance(runtime, CodeLiveRuntime)
    return runtime


CODE_OPEN_SOURCE = (
    "from futures_trading.strategy_sdk import Strategy\n"
    "\n"
    "class S(Strategy):\n"
    "    def on_bar(self, ctx, bar):\n"
    "        if ctx.position(bar.symbol) is None:\n"
    '            ctx.open(bar.symbol, "LONG", lots=1)\n'
)

CODE_REPLAY_SOURCE = (
    "from futures_trading.strategy_sdk import Strategy\n"
    "\n"
    "class S(Strategy):\n"
    "    def on_bar(self, ctx, bar):\n"
    "        if ctx.position(bar.symbol) is None:\n"
    '            ctx.open(bar.symbol, "LONG", lots=1)\n'
    "        else:\n"
    "            ctx.close(bar.symbol)\n"
)


# Tests import the short helper names from this shared support module.
_bar = _live_bar
_spec = _live_spec
