"""strategy_core live 测试共享替身、种子与采集助手。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from decimal import Decimal
from typing import cast

import pytest

from futures_trading.common.market_data_dto import Bar
from futures_trading.common.types import Price, Quantity
from futures_trading.platform.sandbox import SandboxUnavailable
from futures_trading.processes import strategy_core
from futures_trading.processes import strategy_core_bars as core_bars
from futures_trading.processes import strategy_core_gate as core_gate
from futures_trading.processes import strategy_core_lifecycle as core_lifecycle
from futures_trading.processes import strategy_core_state as core_state
from futures_trading.processes.strategy_core_types import LiveRuntime
from futures_trading.trading.application.strategy.live import strategy_live_code_sandbox as strategy_live_code_sandbox
from futures_trading.trading.application.strategy.live import strategy_live_flush as strategy_live_flush
from futures_trading.trading.application.strategy.live import strategy_live_runtime as strategy_live_runtime
from futures_trading.trading.application.strategy.live.strategy_live_outbox_plan import (
    LiveOutboxPlan,
)
from futures_trading.trading.application.strategy.live.strategy_live_runtime import (
    LateFill,
    LiveIntent,
    LiveRuntimeSpec,
    create_live_runtime,
    load_live_spec,
)
from futures_trading.trading.application.strategy.live.strategy_live_service import LiveInstance
from futures_trading.trading.infrastructure.messaging.bus import MessageBus
from tests.support.strategy_plans import live_ir as _live_ir
from tests.support.strategy_plans import live_plan as _live_plan

pytestmark = pytest.mark.asyncio


def _payload(
    *,
    runtime_kind: str | None,
    environment: str = "SIM",
    account_id: int | None = 7,
    status: str = "RUNNING",
) -> dict[str, object]:
    return {
        "instance_id": "si-live-core",
        "owner_id": 1,
        "account_id": account_id,
        "execution_environment": environment,
        "runtime_kind": runtime_kind,
        "status": status,
        "subscriptions": [{"symbol": "rb", "interval": "1m"}],
    }


def _record_rejections(
    monkeypatch: pytest.MonkeyPatch,
) -> list[tuple[str, str, str]]:
    calls: list[tuple[str, str, str]] = []

    async def fake_reject(
        self: strategy_core.StrategySupervisor,  # noqa: ARG001 - monkeypatch 替换方法需保留 self 以匹配绑定签名
        instance_id: str,
        code: str,
        message: str,
        payload: dict[str, object],  # noqa: ARG001 - fake_reject 对齐真实回调签名，payload 参数未被使用
    ) -> None:
        calls.append((instance_id, code, message))

    monkeypatch.setattr(strategy_core.StrategySupervisor, "_reject_live_instance", fake_reject)
    return calls


class _FakeBus:
    """只提供 bar/trade 订阅；硬切后父进程不再持有报单发布通道。"""

    def __init__(self, payloads: list[dict[str, object]]) -> None:
        self._payloads = payloads

    async def subscribe(self, *_channels: str) -> AsyncIterator[tuple[str, dict[str, object]]]:
        for payload in self._payloads:
            yield "md.bar.rb", payload


class _FakeSessionContext:
    """replace ``database.session()``：本文件不连 DB。"""

    async def __aenter__(self) -> object:
        return object()

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _FakeDatabase:
    def session(self) -> _FakeSessionContext:
        return _FakeSessionContext()


def _allow_ownership(monkeypatch: pytest.MonkeyPatch) -> None:
    """放行发单前 ownership 预检（本文件不连 DB）。"""

    async def fake_reserve(_session: object, _reservations: object) -> set[str]:
        return set()

    monkeypatch.setattr(core_state, "database", _FakeDatabase())
    monkeypatch.setattr(core_lifecycle, "database", _FakeDatabase())
    monkeypatch.setattr(core_gate, "database", _FakeDatabase())
    monkeypatch.setattr(strategy_live_flush, "database", _FakeDatabase())
    monkeypatch.setattr(strategy_live_flush, "reserve_open_ownership", fake_reserve)


class _OrderBus:
    """按给定 (channel, payload) 序列产出的总线（只订阅，无报单发布通道）。"""

    def __init__(self, messages: list[tuple[str, dict[str, object]]]) -> None:
        self._messages = messages

    async def subscribe(self, *_channels: str) -> AsyncIterator[tuple[str, dict[str, object]]]:
        for channel, payload in self._messages:
            yield channel, payload


class _FakeRuntime:
    """记录 attach/cancel/回填调用，避免依赖真实策略信号。"""

    def __init__(self) -> None:
        self.attached: list[tuple[str, str]] = []
        self.cancelled: list[tuple[str, str]] = []
        self.order_fills: list[tuple[str, str, str]] = []
        self.terminals: list[tuple[str, str, str]] = []
        self.rejects: list[tuple[str, str]] = []
        self.intents: list[object] = []
        self.order_map: dict[str, str] = {}
        self.late_fills: list[LateFill] = []

    def attach_order(
        self,
        intent_key: str,
        order_id: str,
        *,
        ts: datetime,
    ) -> None:
        del ts
        self.attached.append((intent_key, order_id))
        self.order_map[order_id] = intent_key

    def cancel_execution(
        self,
        intent_key: str,
        reason: str,
        *,
        ts: datetime,
    ) -> None:
        del ts
        self.cancelled.append((intent_key, reason))

    def order_intent_key(self, order_id: str) -> str | None:
        return self.order_map.get(order_id)

    def apply_order_fill(
        self,
        intent_key: str,
        *,
        order_id: str,
        cumulative: Decimal,
        ts: datetime,  # noqa: ARG002 - Fake on_fill 对齐真实回调签名，ts 参数未被使用
        complete: bool = False,  # noqa: ARG002 - Fake on_fill 对齐真实回调签名，complete 参数未被使用
    ) -> None:
        self.order_fills.append((intent_key, order_id, str(cumulative)))

    def apply_order_terminal(
        self,
        intent_key: str,
        *,
        status: str,
        cumulative: Decimal,  # noqa: ARG002 - Fake on_intent 对齐真实回调签名，cumulative 参数未被使用
        ts: datetime,  # noqa: ARG002 - Fake on_intent 对齐真实回调签名，ts 参数未被使用
        order_id: str | None = None,
        reason: str | None = None,  # noqa: ARG002 - Fake on_intent 对齐真实回调签名，reason 参数未被使用
    ) -> None:
        self.terminals.append((intent_key, status, order_id or ""))

    def apply_execution_fill(
        self,
        intent_key: str,
        *,
        quantity: Decimal,
        ts: datetime,
        complete: bool = True,
    ) -> None:
        del ts, complete
        self.order_fills.append((intent_key, "", str(quantity)))

    def apply_execution_reject(
        self,
        intent_key: str,
        *,
        reason: str,
        ts: datetime,
    ) -> None:
        del ts
        self.rejects.append((intent_key, reason))

    def expire_order_acks(
        self,
        now: datetime,
        timeout_seconds: float,
    ) -> tuple[object, ...]:
        del now, timeout_seconds
        return ()

    def drain_late_fills(self) -> list[LateFill]:
        items = list(self.late_fills)
        self.late_fills.clear()
        return items


def _close_intent() -> LiveIntent:
    return LiveIntent(
        intent_id="intent-close-1",
        intent_key="key-close-1",
        instance_id="si-live-loop",
        account_id=7,
        rule_id="s1",
        symbol="rb",
        contract="rb2510",
        action="CLOSE",
        direction="LONG",
        quantity=Decimal("2"),
        quantity_mode="ALL",
        requested_lots=None,
        signal_bar_close_ts=datetime(2026, 1, 5, 9, 0),
        signal_bar_close=Decimal("3500"),
        signal_timeframe="15m",
        execution_timeframe="1m",
        execution_open_ts=datetime(2026, 1, 5, 9, 16),
        status="EXECUTING",
    )


def _live() -> LiveInstance:
    spec = load_live_spec(
        instance_id="si-live-loop",
        kind="IR",
        plan=_live_plan(),
        ir=_live_ir(),
        initial_capital=Decimal("1000000"),
    )
    return LiveInstance(
        instance_id="si-live-loop",
        owner_id=1,
        account_id=7,
        environment="SIM",
        status="RUNNING",
        spec=spec,
        symbols=("rb",),
        evaluation_timeframes=("15m",),
        execution_timeframe="1m",
        capital_slice=Decimal("1000000"),
    )


def _owned_ir_runtime() -> strategy_live_runtime.IrLiveRuntime:
    """IR live runtime：登记并成交一笔 OPEN，建立 1 手 ownership。"""
    base = datetime(2026, 1, 5, 9, 0)
    signal = Bar(
        symbol="rb",
        interval_minutes=15,
        ts=base,
        open=Price(Decimal("3500")),
        high=Price(Decimal("3505")),
        low=Price(Decimal("3495")),
        close=Price(Decimal("3500")),
        volume=Quantity(Decimal("100")),
        contract="rb2510",
        final=True,
    )
    spec = load_live_spec(
        instance_id="si-live-loop",
        kind="IR",
        plan=_live_plan(),
        ir=_live_ir(),
        initial_capital=Decimal("1000000"),
    )
    execution = [
        Bar(
            symbol="rb",
            interval_minutes=1,
            ts=base + timedelta(minutes=index + 1),
            open=Price(Decimal("3502")),
            high=Price(Decimal("3506")),
            low=Price(Decimal("3501")),
            close=Price(Decimal("3504")),
            volume=Quantity(Decimal("100")),
            contract="rb2510",
            final=True,
        )
        for index in range(30)
    ]
    runtime = create_live_runtime(spec, bars={("rb", "15m"): [signal], ("rb", "1m"): execution})
    runtime.register_bar(signal)
    runtime.on_signal_bar(signal, "s1")
    intent = runtime.pending_intents[0]
    runtime.attach_order(intent.intent_key, "order-open-1", ts=base + timedelta(minutes=1))
    runtime.apply_order_fill(
        intent.intent_key,
        order_id="order-open-1",
        cumulative=Decimal("1"),
        ts=base + timedelta(minutes=1),
    )
    assert runtime.ownership_view["rb"].remaining_qty == Decimal("1")
    return cast(strategy_live_runtime.IrLiveRuntime, runtime)


def _live_code_plan() -> dict[str, object]:
    plan = dict(_live_plan())
    plan["source"] = "custom_code"
    return plan


class _FakeCodeSandbox:
    """伪 bwrap worker：只回传 actions；不持有 bus/Redis，无法发布 trade.order。"""

    instances: list[_FakeCodeSandbox] = []

    def __init__(self, **kwargs: object) -> None:
        self.kwargs = kwargs
        self.init: dict[str, object] | None = None
        self.requests: list[dict[str, object]] = []
        self.stopped = False
        type(self).instances.append(self)

    async def start(self, payload: dict[str, object]) -> None:
        self.init = payload

    async def next_message(self, **_kwargs: object) -> dict[str, object]:
        return {"type": "ready", "entrypoints": ["s1"]}

    async def request(self, payload: dict[str, object]) -> dict[str, object]:
        self.requests.append(payload)
        return {
            "type": "result",
            "actions": [
                {
                    "action": "OPEN",
                    "symbol": "rb",
                    "direction": "LONG",
                    "reason": "breakout",
                    "lots": 1,
                    "stop_loss": "3400",
                    "take_profit": "3600",
                }
            ],
            "state": {},
            "phase": None,
            "reason": "breakout",
            "error": None,
            "private_access": False,
            "logs": [],
        }

    async def stop(self) -> None:
        self.stopped = True

    async def close(self) -> None:
        self.stopped = True


def _code_spec(instance_id: str) -> LiveRuntimeSpec:
    return load_live_spec(
        instance_id=instance_id,
        kind="CODE",
        plan=_live_code_plan(),
        source_code=_CODE_SOURCE,
        code_entrypoints={"s1": "S"},
        initial_capital=Decimal("1000000"),
    )


class _GateRuntime:
    def __init__(self) -> None:
        self.calls: list[tuple[str | None, str | None]] = []
        self.quote_calls: list[tuple[str, str, str | None]] = []

    def set_live_blocked(
        self,
        reason: str | None,
        *,
        detail: str | None = None,
        ts: object = None,  # noqa: ARG002 - 保持 runtime 调用签名
    ) -> bool:
        self.calls.append((reason, detail))
        return True

    def set_quote_blocked(
        self,
        symbol: str,
        contract: str,
        reason: str | None,
        *,
        detail: str | None = None,
        ts: object = None,  # noqa: ARG002 - 保持 runtime 调用签名
    ) -> bool:
        self.quote_calls.append((symbol, contract, reason))
        self.calls.append((reason, detail))
        return True


def _exec_bar() -> Bar:
    return Bar(
        symbol="rb",
        interval_minutes=1,
        ts=datetime(2026, 1, 5, 9, 0),
        open=Price(Decimal("3500")),
        high=Price(Decimal("3505")),
        low=Price(Decimal("3495")),
        close=Price(Decimal("3500")),
        volume=Quantity(Decimal("100")),
        contract="rb2510",
        final=True,
    )


def _open_intent() -> LiveIntent:
    return LiveIntent(
        intent_id="intent-open-1",
        intent_key="key-open-1",
        instance_id="si-live-loop",
        account_id=7,
        rule_id="s1",
        symbol="rb",
        contract="rb2510",
        action="OPEN",
        direction="LONG",
        quantity=Decimal("1"),
        quantity_mode="RISK",
        requested_lots=1,
        signal_bar_close_ts=datetime(2026, 1, 5, 9, 0),
        signal_bar_close=Decimal("3500"),
        signal_timeframe="15m",
        execution_timeframe="1m",
        execution_open_ts=datetime(2026, 1, 5, 9, 16),
        status="EXECUTING",
    )


def _recovering_runtime() -> strategy_live_runtime.IrLiveRuntime:
    from futures_trading.trading.application.strategy.live.strategy_live_runtime import (
        LiveRuntimeSnapshot,
    )

    runtime = create_live_runtime(_live().spec, bars={})
    runtime.enable_live()
    runtime.restore_snapshot(
        LiveRuntimeSnapshot(
            instance_id="si-live-loop",
            kind="IR",
            last_event_seq=0,
            watermark=None,
            states=(),
            decided=(),
            ownership=(),
        )
    )
    assert runtime.recovering is True
    return cast(strategy_live_runtime.IrLiveRuntime, runtime)


def _r235_plan(rule_ids: tuple[str, ...] = ("s1",)) -> dict[str, object]:
    """CODE 安全注入用例的 PLAN：规则 id 与 code entrypoints 一一对应。"""
    template = {
        "id": "s1",
        "name": "s1",
        "summary": "规则 s1",
        "execution": {"timeframe": "1m", "mode": "next_open"},
    }
    plan = dict(_live_plan())
    plan["source"] = "custom_code"
    plan["rules"] = [{**template, "id": rule_id, "name": rule_id, "summary": f"规则 {rule_id}"} for rule_id in rule_ids]
    return plan


def _r235_spec(
    instance_id: str,
    code: str,
    *,
    entrypoints: dict[str, str],
    rule_ids: tuple[str, ...] = ("s1",),
) -> LiveRuntimeSpec:
    return load_live_spec(
        instance_id=instance_id,
        kind="CODE",
        plan=_r235_plan(rule_ids),
        source_code=code,
        code_entrypoints=entrypoints,
        initial_capital=Decimal("1000000"),
    )


def _r235_live(spec: LiveRuntimeSpec) -> LiveInstance:
    return LiveInstance(
        instance_id=spec.instance_id,
        owner_id=1,
        account_id=7,
        environment="SIM",
        status="RUNNING",
        spec=spec,
        symbols=("rb",),
        evaluation_timeframes=("15m",),
        execution_timeframe="1m",
        capital_slice=Decimal("1000000"),
    )


def _r235_bar(minutes: int, ts: datetime, price: str) -> Bar:
    value = Decimal(price)
    return Bar(
        symbol="rb",
        interval_minutes=minutes,
        ts=ts,
        open=Price(value),
        high=Price(value + Decimal("5")),
        low=Price(value - Decimal("5")),
        close=Price(value),
        volume=Quantity(Decimal("100")),
        contract="rb2510",
        final=True,
    )


async def _r235_consume(
    monkeypatch: pytest.MonkeyPatch,
    runtime: strategy_live_runtime.CodeLiveRuntime,
    live: LiveInstance,
    bus: _FakeBus,
    persisted: list[dict[str, object]],
    orders: list[dict[str, object]] | None = None,
) -> None:
    """走生产 supervisor 消费路径：真实 runtime + 总线，落库用替身记录。

    ``orders`` 收集 flush 事务交给 outbox 的报单 payload（硬切后父进程不再
    direct publish，只能从这里观察“允许发出的报单”）。
    """
    supervisor = strategy_core.StrategySupervisor()

    async def fake_flush(
        raw_runtime: LiveRuntime,
        _live: LiveInstance,
        *,
        outbox: LiveOutboxPlan | None = None,
    ) -> set[str]:
        drained = raw_runtime.drain_intents()
        persisted.extend(
            {
                "action": intent.action,
                "rule_id": intent.rule_id,
                "status": intent.status,
            }
            for intent in drained
        )
        if orders is not None and outbox is not None:
            orders.extend(leg.payload for leg in outbox.legs)
        return set()

    async def fake_account(*_args: object, **_kwargs: object) -> None:
        return None

    async def fake_heartbeat(_instance_id: str) -> None:
        return None

    monkeypatch.setattr(supervisor, "_flush_live", fake_flush)
    monkeypatch.setattr(supervisor, "_ensure_account_unchanged", fake_account)
    monkeypatch.setattr(core_bars, "heartbeat", fake_heartbeat)
    _allow_ownership(monkeypatch)
    runtime.enable_live()
    await supervisor._consume_live_bars(runtime, live, cast(MessageBus, bus))


async def _r235_started(spec: LiveRuntimeSpec) -> strategy_live_runtime.CodeLiveRuntime:
    runtime = create_live_runtime(spec, bars={})
    assert isinstance(runtime, strategy_live_runtime.CodeLiveRuntime)
    try:
        await runtime.start_code_sandbox()
    except SandboxUnavailable as exc:
        pytest.skip(f"环境不支持 bwrap 沙箱：{exc}")
    assert runtime.sandbox_active is True
    return runtime


_CODE_SOURCE = """
from futures_trading.strategy_sdk import Strategy

class S(Strategy):
    def on_bar(self, ctx, bar):
        ctx.open(bar.symbol, "LONG", lots=1, reason="breakout")
"""

_R235_BASE = datetime(2026, 1, 5, 9, 0)
