"""B8-C2：strategy_core 新 live 路径分流与 fail-closed 门禁。

覆盖：IR/CODE 走新运行时；LEGACY 拒绝；LIVE 不启用；无绑定账号拒绝；
R-23.5 真实 bwrap 恶意 CODE 的 trade.order 总线零发布断言。除标注
``TestRealBwrapZeroTradeOrderBus`` 的真实沙箱用例外不启动 Redis/DB/沙箱。
"""

from __future__ import annotations

import shutil
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from futures_trading.common.types import Price, Quantity
from futures_trading.processes import strategy_core
from futures_trading.sandbox import SandboxError, SandboxUnavailable
from futures_trading.sandbox_protocol import bar_to_payload
from futures_trading.strategy_sdk import SdkPrivateAccessError
from futures_trading.trading.application import strategy_live_runtime
from futures_trading.trading.application.dtos import Bar
from futures_trading.trading.application.strategy_live_gate import LiveGateResult
from futures_trading.trading.application.strategy_live_runtime import (
    LateFill,
    LiveIntent,
    LiveRuntimeSpec,
    create_live_runtime,
    load_live_spec,
)
from futures_trading.trading.application.strategy_live_service import LiveInstance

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
        self: strategy_core.StrategySupervisor,  # noqa: ARG001
        instance_id: str,
        code: str,
        message: str,
        payload: dict[str, object],  # noqa: ARG001
    ) -> None:
        calls.append((instance_id, code, message))

    monkeypatch.setattr(
        strategy_core.StrategySupervisor, "_reject_live_instance", fake_reject
    )
    return calls


async def test_legacy_is_rejected_without_old_runtime(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rejections = _record_rejections(monkeypatch)

    async def fake_payload(
        _instance_id: str, *, account_id: int | None = None  # noqa: ARG001
    ) -> dict[str, object]:
        return _payload(runtime_kind="LEGACY")

    async def forbidden_live(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("LEGACY 不得进入新 live 运行时")

    monkeypatch.setattr(strategy_core, "load_runtime_payload", fake_payload)
    monkeypatch.setattr(
        strategy_core.StrategySupervisor, "_run_live_instance", forbidden_live
    )
    await strategy_core.StrategySupervisor()._run_instance("si-live-core")
    assert rejections
    assert rejections[-1][1] == "LEGACY_STRATEGY_RETIRED"


async def test_live_environment_without_capability_is_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """LIVE 能力门禁未通过：拒绝启动，不降级 SIM/replay。"""
    rejections = _record_rejections(monkeypatch)
    live = replace(_live(), environment="LIVE")

    async def fake_load(_instance_id: str) -> LiveInstance:
        return live

    async def fake_gate(_live: LiveInstance) -> LiveGateResult:
        return LiveGateResult(
            allowed=False,
            environment="LIVE",
            reason_code=strategy_core.LIVE_DISABLED_CODE,
            reason="LIVE 实盘运行未启用：tick 能力门禁未通过（D-B8-01）",
        )

    monkeypatch.setattr(strategy_core, "load_live_instance", fake_load)
    monkeypatch.setattr(strategy_core, "evaluate_live_gate", fake_gate)
    await strategy_core.StrategySupervisor()._run_live_instance(
        "si-live-core", _payload(runtime_kind="IR", environment="LIVE")
    )
    assert rejections
    assert rejections[-1][1] == strategy_core.LIVE_DISABLED_CODE
    assert "tick 能力门禁" in rejections[-1][2]


async def test_live_gate_passes_to_same_runtime(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """门禁通过后 LIVE 与 SIM 走同一个 live loop，不产生 SIM 专属分支。"""
    live = replace(_live(), environment="LIVE")
    routed: list[tuple[str, bool]] = []

    async def fake_load(_instance_id: str) -> LiveInstance:
        return live

    async def fake_gate(_live: LiveInstance) -> LiveGateResult:
        return LiveGateResult(
            allowed=True,
            environment="LIVE",
            retained_only=True,
            capability_required=True,
        )

    async def fake_loop(
        self: strategy_core.StrategySupervisor,  # noqa: ARG001
        loaded: LiveInstance,
        *,
        owner_id: object = None,  # noqa: ARG001
        external_positions: set[str] | None = None,  # noqa: ARG001
        retained_only: bool = False,
    ) -> None:
        routed.append((loaded.environment, retained_only))

    monkeypatch.setattr(strategy_core, "load_live_instance", fake_load)
    monkeypatch.setattr(strategy_core, "evaluate_live_gate", fake_gate)
    monkeypatch.setattr(
        strategy_core.StrategySupervisor, "_run_live_loop", fake_loop
    )
    await strategy_core.StrategySupervisor()._run_live_instance(
        "si-live-core", _payload(runtime_kind="IR", environment="LIVE")
    )
    assert routed == [("LIVE", True)]


async def test_payload_environment_mismatch_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rejections = _record_rejections(monkeypatch)
    live = replace(_live(), environment="LIVE")

    async def fake_load(_instance_id: str) -> LiveInstance:
        return live

    async def fake_gate(_live: LiveInstance) -> LiveGateResult:
        return LiveGateResult(allowed=True, environment="LIVE")

    monkeypatch.setattr(strategy_core, "load_live_instance", fake_load)
    monkeypatch.setattr(strategy_core, "evaluate_live_gate", fake_gate)
    await strategy_core.StrategySupervisor()._run_live_instance(
        "si-live-core", _payload(runtime_kind="IR", environment="SIM")
    )
    assert rejections
    assert rejections[-1][1] == "EXECUTION_ENV_MISMATCH"


@pytest.mark.parametrize("runtime_kind", ["IR", "CODE"])
async def test_ir_and_code_route_to_live_runtime(
    monkeypatch: pytest.MonkeyPatch, runtime_kind: str
) -> None:
    routed: list[str] = []

    async def fake_payload(
        _instance_id: str, *, account_id: int | None = None  # noqa: ARG001
    ) -> dict[str, object]:
        return _payload(runtime_kind=runtime_kind)

    async def fake_live(
        self: strategy_core.StrategySupervisor,  # noqa: ARG001
        instance_id: str,
        payload: dict[str, object],
    ) -> None:
        routed.append(f"{instance_id}:{payload['runtime_kind']}")

    monkeypatch.setattr(strategy_core, "load_runtime_payload", fake_payload)
    monkeypatch.setattr(
        strategy_core.StrategySupervisor, "_run_live_instance", fake_live
    )
    await strategy_core.StrategySupervisor()._run_instance("si-live-core")
    assert routed == [f"si-live-core:{runtime_kind}"]


async def test_live_instance_without_binding_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rejections = _record_rejections(monkeypatch)

    async def fake_payload(
        _instance_id: str, *, account_id: int | None = None  # noqa: ARG001
    ) -> dict[str, object]:
        return _payload(runtime_kind="IR", account_id=None)

    monkeypatch.setattr(strategy_core, "load_runtime_payload", fake_payload)
    await strategy_core.StrategySupervisor()._run_live_instance(
        "si-live-core", _payload(runtime_kind="IR", account_id=None)
    )
    assert rejections
    assert rejections[-1][1] == "NO_ACTIVE_ACCOUNT"


class _FakeBus:
    def __init__(self, payloads: list[dict[str, object]]) -> None:
        self._payloads = payloads
        self.published: list[dict[str, object]] = []

    async def subscribe(
        self, *_channels: str
    ) -> AsyncIterator[tuple[str, dict[str, object]]]:
        for payload in self._payloads:
            yield "md.bar.rb", payload

    async def publish_order_command(self, payload: dict[str, object]) -> None:
        self.published.append(payload)


def _live_plan() -> dict[str, object]:
    return {
        "schema_version": 1,
        "source": "form_generated",
        "universe": {"mode": "symbols", "symbols": ["rb"]},
        "timeframes": {"execution": "1m", "evaluation": ["15m"]},
        "rules": [
            {
                "id": "s1",
                "name": "s1",
                "summary": "规则 s1",
                "execution": {"timeframe": "1m", "mode": "next_open"},
            }
        ],
    }


def _live_ir() -> dict[str, object]:
    return {
        "schema_version": 1,
        "universe": {"mode": "symbols", "symbols": ["rb"]},
        "timeframes": {"execution": "1m", "evaluation": ["15m"]},
        "rules": [
            {
                "id": "s1",
                "enabled": True,
                "timeframes": ["15m"],
                "evaluate_on": ["15m"],
                "conditions": {
                    "op": "CMP",
                    "left": {"kind": "BAR_FIELD", "field": "close", "tf": "15m"},
                    "cmp": "GT",
                    "right": {"kind": "CONST", "value": "0"},
                },
                "actions": [{"type": "OPEN", "direction": "LONG", "lots": 1}],
                "execution": {"mode": "next_open"},
                "cooldown": {
                    "after_open_bars": 0,
                    "after_close_bars": 0,
                    "scope": "entry",
                },
                "params": {},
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


async def test_live_bar_loop_persists_before_publish(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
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
    execution = Bar(
        symbol="rb",
        interval_minutes=1,
        ts=base + timedelta(minutes=16),
        open=Price(Decimal("3502")),
        high=Price(Decimal("3506")),
        low=Price(Decimal("3501")),
        close=Price(Decimal("3504")),
        volume=Quantity(Decimal("100")),
        contract="rb2510",
        final=True,
    )
    bus = _FakeBus([bar_to_payload(signal), bar_to_payload(execution)])
    spec = load_live_spec(
        instance_id="si-live-loop",
        kind="IR",
        plan=_live_plan(),
        ir=_live_ir(),
        initial_capital=Decimal("1000000"),
    )
    live = LiveInstance(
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
    supervisor = strategy_core.StrategySupervisor()
    calls: list[str] = []

    async def fake_flush(_runtime: object, _live_instance: LiveInstance) -> None:
        calls.append("flush")

    async def fake_account(*_args: object, **_kwargs: object) -> None:
        return None

    async def fake_heartbeat(_instance_id: str) -> None:
        return None

    monkeypatch.setattr(supervisor, "_flush_live", fake_flush)
    # 新 live 路径在执行窗口前做账号 P0 校验；这里用替身跳过 DB 查询。
    monkeypatch.setattr(supervisor, "_ensure_account_unchanged", fake_account)
    monkeypatch.setattr(strategy_core, "heartbeat", fake_heartbeat)
    _allow_ownership(monkeypatch)
    runtime = create_live_runtime(spec, bars={})
    runtime.enable_live()
    await supervisor._consume_live_bars(runtime, live, bus)  # type: ignore[arg-type]

    assert bus.published, "执行 bar 应发布 trade.order"
    payload = bus.published[0]
    assert payload["signal_id"]
    assert payload["offset"] == "OPEN"
    assert payload["limit_price"] == "3502"
    # 信号 bar 一次 flush，执行 bar 在发布前再 flush。
    assert len(calls) >= 2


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

    async def fake_reserve(
        _session: object, _reservations: object
    ) -> set[str]:
        return set()

    monkeypatch.setattr(strategy_core, "database", _FakeDatabase())
    monkeypatch.setattr(strategy_core, "reserve_open_ownership", fake_reserve)


class _OrderBus:
    """按给定 (channel, payload) 序列产出的总线；记录发布报单。"""

    def __init__(self, messages: list[tuple[str, dict[str, object]]]) -> None:
        self._messages = messages
        self.published: list[dict[str, object]] = []
        self.cancels: list[dict[str, object]] = []

    async def subscribe(
        self, *_channels: str
    ) -> AsyncIterator[tuple[str, dict[str, object]]]:
        for channel, payload in self._messages:
            yield channel, payload

    async def publish_order_command(self, payload: dict[str, object]) -> None:
        self.published.append(payload)

    async def publish_order_cancel(self, payload: dict[str, object]) -> None:
        self.cancels.append(payload)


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
        self, intent_key: str, order_id: str, *, ts: datetime  # noqa: ARG002
    ) -> None:
        self.attached.append((intent_key, order_id))
        self.order_map[order_id] = intent_key

    def cancel_execution(
        self, intent_key: str, reason: str, *, ts: datetime  # noqa: ARG002
    ) -> None:
        self.cancelled.append((intent_key, reason))

    def order_intent_key(self, order_id: str) -> str | None:
        return self.order_map.get(order_id)

    def apply_order_fill(
        self,
        intent_key: str,
        *,
        order_id: str,
        cumulative: Decimal,
        ts: datetime,  # noqa: ARG002
        complete: bool = False,  # noqa: ARG002
    ) -> None:
        self.order_fills.append((intent_key, order_id, str(cumulative)))

    def apply_order_terminal(
        self,
        intent_key: str,
        *,
        status: str,
        cumulative: Decimal,  # noqa: ARG002
        ts: datetime,  # noqa: ARG002
        order_id: str | None = None,
        reason: str | None = None,  # noqa: ARG002
    ) -> None:
        self.terminals.append((intent_key, status, order_id or ""))

    def apply_execution_fill(
        self, intent_key: str, *, quantity: Decimal, ts: datetime, complete: bool = True  # noqa: ARG002
    ) -> None:
        self.order_fills.append((intent_key, "", str(quantity)))

    def apply_execution_reject(
        self, intent_key: str, *, reason: str, ts: datetime  # noqa: ARG002
    ) -> None:
        self.rejects.append((intent_key, reason))

    def expire_order_acks(
        self, now: datetime, timeout_seconds: float  # noqa: ARG002
    ) -> tuple[object, ...]:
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


async def test_shfe_close_snapshot_missing_fails_closed_without_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P0-2：拿不到今昨明细必须取消 intent，绝不发固定 CLOSE。"""
    from futures_trading.trading.application.broker_position_snapshot import (
        BrokerPositionSnapshot,
    )

    async def fake_snapshot(_account_id: int | None) -> BrokerPositionSnapshot:
        return BrokerPositionSnapshot([], "missing", detail="no snapshot")

    async def fake_flush(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(strategy_core, "read_broker_positions", fake_snapshot)
    bus = _OrderBus([])
    runtime = _FakeRuntime()
    supervisor = strategy_core.StrategySupervisor()
    monkeypatch.setattr(supervisor, "_flush_live", fake_flush)
    await supervisor._publish_live_intents(
        bus, runtime, _live(), (_close_intent(),), Decimal("3500")  # type: ignore[arg-type]
    )
    assert runtime.cancelled == [
        ("key-close-1", "CLOSE_POSITION_SNAPSHOT_MISSING")
    ]
    assert bus.published == []


async def test_shfe_close_splits_yesterday_and_today_before_publish(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P0-2：快照可用时按今昨拆两条报单，并登记两个 order_id。"""
    from futures_trading.trading.application.broker_position_snapshot import (
        BrokerPositionSnapshot,
    )
    from futures_trading.trading.application.projections import DerivedPosition

    position = DerivedPosition(
        instance_id="broker",
        contract="rb2510",
        symbol="rb",
        direction="LONG",
        quantity=Decimal("2"),
        today_quantity=Decimal("1"),
        yesterday_quantity=Decimal("1"),
        avg_price=None,
    )

    async def fake_snapshot(_account_id: int | None) -> BrokerPositionSnapshot:
        return BrokerPositionSnapshot([position], "ok")

    async def fake_flush(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(strategy_core, "read_broker_positions", fake_snapshot)
    bus = _OrderBus([])
    runtime = _FakeRuntime()
    supervisor = strategy_core.StrategySupervisor()
    monkeypatch.setattr(supervisor, "_flush_live", fake_flush)
    await supervisor._publish_live_intents(
        bus, runtime, _live(), (_close_intent(),), Decimal("3500")  # type: ignore[arg-type]
    )
    offsets = [payload["offset"] for payload in bus.published]
    assert offsets == ["CLOSE_YESTERDAY", "CLOSE_TODAY"]
    assert [payload["direction"] for payload in bus.published] == ["SHORT", "SHORT"]
    assert [payload["quantity"] for payload in bus.published] == ["1", "1"]
    assert runtime.cancelled == []
    assert len(runtime.attached) == 2
    assert {order_id for _key, order_id in runtime.attached} == {
        f"si-live-loop-{payload['idempotency_key']}" for payload in bus.published
    }


async def test_skipped_intent_is_cancelled_without_order_or_attach(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """C2-P0：活动索引冲突导致 intent 未落库时，取消执行且绝不 attach/发单。"""
    from dataclasses import replace

    audited: list[tuple[str, str, dict[str, object]]] = []

    async def fake_flush(*_args: object, **_kwargs: object) -> None:
        return None

    async def fake_audit(
        action: str, actor: str, detail: dict[str, object]
    ) -> None:
        audited.append((action, actor, detail))

    monkeypatch.setattr(strategy_core, "record_audit", fake_audit)
    bus = _OrderBus([])
    runtime = _FakeRuntime()
    supervisor = strategy_core.StrategySupervisor()
    monkeypatch.setattr(supervisor, "_flush_live", fake_flush)
    # 非 SHFE 平仓走单条 payload，避免依赖柜台持仓快照。
    close = replace(_close_intent(), symbol="m", contract="m2510")
    await supervisor._publish_live_intents(
        bus,
        runtime,
        _live(),
        (close,),
        Decimal("3500"),
        skipped={"key-close-1"},
    )

    assert bus.published == []
    assert runtime.attached == []
    assert runtime.cancelled == [("key-close-1", "ACTIVE_CLOSE_CONFLICT")]
    assert audited == [
        (
            "strategy.live_intent_conflict_skipped",
            "system",
            {
                "instance_id": "si-live-loop",
                "account_id": 7,
                "intent_key": "key-close-1",
                "cancel_reason": "ACTIVE_CLOSE_CONFLICT",
                "published": False,
            },
        )
    ]


async def test_trade_fill_backfills_registered_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P0-3：trade.fill 按 order_id 累计回填，FILLED 走终态。"""
    runtime = _FakeRuntime()
    runtime.order_map["si-live-loop-order-1"] = "key-open-1"
    bus = _OrderBus(
        [
            (
                "trade.fill",
                {
                    "instance_id": "si-live-loop",
                    "order_id": "si-live-loop-order-1",
                    "status": "PARTIAL",
                    "filled_quantity": "0.4",
                },
            ),
            (
                "trade.fill",
                {
                    "instance_id": "si-live-loop",
                    "order_id": "si-live-loop-order-1",
                    "status": "FILLED",
                    "filled_quantity": "1",
                },
            ),
        ]
    )

    async def fake_flush(*_args: object, **_kwargs: object) -> None:
        return None

    supervisor = strategy_core.StrategySupervisor()
    monkeypatch.setattr(supervisor, "_flush_live", fake_flush)
    await supervisor._consume_live_order_status(  # type: ignore[arg-type]
        runtime, _live(), bus
    )
    assert runtime.order_fills == [("key-open-1", "si-live-loop-order-1", "0.4")]
    assert runtime.terminals == [
        ("key-open-1", "FILLED", "si-live-loop-order-1")
    ]


def _owned_ir_runtime() -> object:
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
    runtime = create_live_runtime(
        spec, bars={("rb", "15m"): [signal], ("rb", "1m"): execution}
    )
    runtime.register_bar(signal)  # type: ignore[attr-defined]
    runtime.on_signal_bar(signal, "s1")  # type: ignore[attr-defined]
    intent = runtime.pending_intents[0]  # type: ignore[attr-defined]
    runtime.attach_order(  # type: ignore[attr-defined]
        intent.intent_key, "order-open-1", ts=base + timedelta(minutes=1)
    )
    runtime.apply_order_fill(  # type: ignore[attr-defined]
        intent.intent_key,
        order_id="order-open-1",
        cumulative=Decimal("1"),
        ts=base + timedelta(minutes=1),
    )
    assert runtime.ownership_view["rb"].remaining_qty == Decimal("1")  # type: ignore[attr-defined]
    return runtime


async def test_external_close_fill_releases_ownership_for_unknown_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R-23.4：手动平仓成交未登记 order_id → 归属 1→0 并写 FLAT 事件。"""
    runtime = _owned_ir_runtime()
    bus = _OrderBus(
        [
            (
                "trade.fill",
                {
                    "instance_id": "manual",
                    "account_id": 7,
                    "order_id": "manual-close-1",
                    "symbol": "rb",
                    "contract": "rb2510",
                    "direction": "LONG",
                    "offset": "CLOSE",
                    "quantity": "1",
                    "status": "FILLED",
                    "filled_quantity": "1",
                },
            )
        ]
    )
    flushes: list[str] = []

    async def fake_flush(_runtime: object, _live_instance: LiveInstance) -> None:
        flushes.append("flush")

    supervisor = strategy_core.StrategySupervisor()
    monkeypatch.setattr(supervisor, "_flush_live", fake_flush)
    await supervisor._consume_live_order_status(  # type: ignore[arg-type]
        runtime, _live(), bus
    )
    assert runtime.ownership_view == {}  # type: ignore[attr-defined]
    assert len(runtime.released_ownership) == 1  # type: ignore[attr-defined]
    released = [
        event
        for event in runtime.events  # type: ignore[attr-defined]
        if event.event_type == "OWNERSHIP_RELEASED"
    ]
    assert released and released[-1].payload["release_reason"] == "FLAT"
    assert released[-1].payload["external"] is True
    assert released[-1].payload["order_id"] == "manual-close-1"
    assert flushes == ["flush"]


async def test_external_open_fill_does_not_acquire_ownership(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R-23.4：未登记 order_id 的外部开仓不接管 ownership、不制造事件。"""
    runtime = _owned_ir_runtime()
    bus = _OrderBus(
        [
            (
                "trade.fill",
                {
                    "instance_id": "manual",
                    "order_id": "manual-open-1",
                    "symbol": "rb",
                    "contract": "rb2510",
                    "direction": "LONG",
                    "offset": "OPEN",
                    "quantity": "1",
                    "status": "FILLED",
                    "filled_quantity": "1",
                },
            )
        ]
    )
    flushes: list[str] = []

    async def fake_flush(_runtime: object, _live_instance: LiveInstance) -> None:
        flushes.append("flush")

    supervisor = strategy_core.StrategySupervisor()
    monkeypatch.setattr(supervisor, "_flush_live", fake_flush)
    await supervisor._consume_live_order_status(  # type: ignore[arg-type]
        runtime, _live(), bus
    )
    assert runtime.ownership_view["rb"].remaining_qty == Decimal("1")  # type: ignore[attr-defined]
    assert runtime.released_ownership == ()  # type: ignore[attr-defined]
    assert not any(
        event.event_type == "OWNERSHIP_RELEASED"
        for event in runtime.events  # type: ignore[attr-defined]
    )
    assert flushes == []


async def test_external_close_fill_ignores_other_account(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """手动平仓成交的 account_id 与本实例不一致时不得扣本实例归属。"""
    runtime = _owned_ir_runtime()
    bus = _OrderBus(
        [
            (
                "trade.fill",
                {
                    "instance_id": "manual",
                    "account_id": 8,
                    "order_id": "manual-close-2",
                    "symbol": "rb",
                    "contract": "rb2510",
                    "direction": "LONG",
                    "offset": "CLOSE",
                    "quantity": "1",
                    "status": "FILLED",
                    "filled_quantity": "1",
                },
            )
        ]
    )
    flushes: list[str] = []
    audited: list[tuple[str, dict[str, object]]] = []
    risked: list[tuple[str, str, str, dict[str, object]]] = []

    async def fake_flush(_runtime: object, _live_instance: LiveInstance) -> None:
        flushes.append("flush")

    async def fake_audit(action: str, _actor: str, detail: dict[str, object]) -> None:
        audited.append((action, detail))

    async def fake_risk(
        rule: str, severity: str, instance_id: str | None, detail: dict[str, object]
    ) -> None:
        risked.append((rule, severity, instance_id or "", detail))

    supervisor = strategy_core.StrategySupervisor()
    monkeypatch.setattr(supervisor, "_flush_live", fake_flush)
    monkeypatch.setattr(strategy_core, "record_audit", fake_audit)
    monkeypatch.setattr(strategy_core, "record_risk_event", fake_risk)
    await supervisor._consume_live_order_status(  # type: ignore[arg-type]
        runtime, _live(), bus
    )
    assert runtime.ownership_view["rb"].remaining_qty == Decimal("1")  # type: ignore[attr-defined]
    assert runtime.released_ownership == ()  # type: ignore[attr-defined]
    assert flushes == []
    assert audited and audited[0][0] == "strategy.external_close_rejected"
    assert audited[0][1]["reason"] == "ACCOUNT_MISMATCH"
    assert risked and risked[0][0] == "EXTERNAL_CLOSE_ACCOUNT_MISMATCH"
    assert risked[0][1] == "P1"


async def test_external_close_without_account_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """account_id 缺失时拒绝外部释放，写审计/风险且不 flush。"""
    runtime = _owned_ir_runtime()
    bus = _OrderBus(
        [
            (
                "trade.fill",
                {
                    "instance_id": "manual",
                    "order_id": "manual-close-3",
                    "symbol": "rb",
                    "contract": "rb2510",
                    "direction": "LONG",
                    "offset": "CLOSE",
                    "quantity": "1",
                    "status": "FILLED",
                    "filled_quantity": "1",
                },
            )
        ]
    )
    flushes: list[str] = []
    audited: list[tuple[str, dict[str, object]]] = []
    risked: list[tuple[str, str, str, dict[str, object]]] = []

    async def fake_flush(_runtime: object, _live_instance: LiveInstance) -> None:
        flushes.append("flush")

    async def fake_audit(action: str, _actor: str, detail: dict[str, object]) -> None:
        audited.append((action, detail))

    async def fake_risk(
        rule: str, severity: str, instance_id: str | None, detail: dict[str, object]
    ) -> None:
        risked.append((rule, severity, instance_id or "", detail))

    supervisor = strategy_core.StrategySupervisor()
    monkeypatch.setattr(supervisor, "_flush_live", fake_flush)
    monkeypatch.setattr(strategy_core, "record_audit", fake_audit)
    monkeypatch.setattr(strategy_core, "record_risk_event", fake_risk)
    await supervisor._consume_live_order_status(  # type: ignore[arg-type]
        runtime, _live(), bus
    )
    assert runtime.ownership_view["rb"].remaining_qty == Decimal("1")  # type: ignore[attr-defined]
    assert runtime.released_ownership == ()  # type: ignore[attr-defined]
    assert flushes == []
    assert audited and audited[0][0] == "strategy.external_close_rejected"
    assert audited[0][1]["reason"] == "ACCOUNT_MISSING"
    assert audited[0][1]["actual_account_id"] is None
    assert risked and risked[0][0] == "EXTERNAL_CLOSE_ACCOUNT_MISSING"


async def test_external_close_without_symbol_derives_from_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """无 symbol 时从 contract 去数字派生品种（RB2701→rb），不直接用合约。"""
    runtime = _owned_ir_runtime()
    bus = _OrderBus(
        [
            (
                "trade.fill",
                {
                    "instance_id": "manual",
                    "account_id": 7,
                    "order_id": "manual-close-4",
                    "contract": "RB2701",
                    "direction": "LONG",
                    "offset": "CLOSE",
                    "quantity": "1",
                    "status": "FILLED",
                    "filled_quantity": "1",
                },
            )
        ]
    )

    async def fake_flush(_runtime: object, _live_instance: LiveInstance) -> None:
        return None

    supervisor = strategy_core.StrategySupervisor()
    monkeypatch.setattr(supervisor, "_flush_live", fake_flush)
    await supervisor._consume_live_order_status(  # type: ignore[arg-type]
        runtime, _live(), bus
    )
    assert runtime.ownership_view == {}  # type: ignore[attr-defined]
    assert len(runtime.released_ownership) == 1  # type: ignore[attr-defined]


async def test_external_close_duplicate_fill_is_not_applied_twice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """重复同 trade.fill 不重复扣减归属。"""
    runtime = _owned_ir_runtime()
    fill = {
        "instance_id": "manual",
        "account_id": 7,
        "order_id": "manual-close-5",
        "symbol": "rb",
        "contract": "rb2510",
        "direction": "LONG",
        "offset": "CLOSE",
        "quantity": "0.4",
        "status": "PARTIAL",
        "filled_quantity": "0.4",
        "trade_id": "trade-dup",
    }
    bus = _OrderBus([("trade.fill", fill), ("trade.fill", dict(fill))])
    flushes: list[str] = []

    async def fake_flush(_runtime: object, _live_instance: LiveInstance) -> None:
        flushes.append("flush")

    supervisor = strategy_core.StrategySupervisor()
    monkeypatch.setattr(supervisor, "_flush_live", fake_flush)
    await supervisor._consume_live_order_status(  # type: ignore[arg-type]
        runtime, _live(), bus
    )
    assert runtime.ownership_view["rb"].remaining_qty == Decimal("0.6")  # type: ignore[attr-defined]
    assert flushes == ["flush"]


async def test_external_close_cumulative_fill_only_applies_delta(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """累计成交 0.4→1 只应用 0.6 增量，不重复扣。"""
    runtime = _owned_ir_runtime()
    bus = _OrderBus(
        [
            (
                "trade.fill",
                {
                    "instance_id": "manual",
                    "account_id": 7,
                    "order_id": "manual-close-6",
                    "symbol": "rb",
                    "contract": "rb2510",
                    "direction": "LONG",
                    "offset": "CLOSE",
                    "quantity": "0.4",
                    "status": "PARTIAL",
                    "filled_quantity": "0.4",
                    "trade_id": "trade-1",
                },
            ),
            (
                "trade.fill",
                {
                    "instance_id": "manual",
                    "account_id": 7,
                    "order_id": "manual-close-6",
                    "symbol": "rb",
                    "contract": "rb2510",
                    "direction": "LONG",
                    "offset": "CLOSE",
                    "quantity": "0.6",
                    "status": "FILLED",
                    "filled_quantity": "1",
                    "trade_id": "trade-2",
                },
            ),
        ]
    )
    flushes: list[str] = []

    async def fake_flush(_runtime: object, _live_instance: LiveInstance) -> None:
        flushes.append("flush")

    supervisor = strategy_core.StrategySupervisor()
    monkeypatch.setattr(supervisor, "_flush_live", fake_flush)
    await supervisor._consume_live_order_status(  # type: ignore[arg-type]
        runtime, _live(), bus
    )
    assert runtime.ownership_view == {}  # type: ignore[attr-defined]
    assert len(runtime.released_ownership) == 1  # type: ignore[attr-defined]
    released = [
        event
        for event in runtime.events  # type: ignore[attr-defined]
        if event.event_type == "OWNERSHIP_RELEASED"
    ]
    assert released[-1].payload["quantity"] == "0.6"
    assert released[-1].payload["remaining_before"] == "0.6"
    assert flushes == ["flush", "flush"]


async def test_external_partial_close_emits_reduced_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """部分外部平仓写 OWNERSHIP_REDUCED，seq/version 前进且可观测。"""
    runtime = _owned_ir_runtime()
    bus = _OrderBus(
        [
            (
                "trade.fill",
                {
                    "instance_id": "manual",
                    "account_id": 7,
                    "order_id": "manual-close-7",
                    "symbol": "rb",
                    "contract": "rb2510",
                    "direction": "LONG",
                    "offset": "CLOSE",
                    "quantity": "0.4",
                    "status": "PARTIAL",
                    "filled_quantity": "0.4",
                    "trade_id": "trade-partial",
                },
            )
        ]
    )
    events_before = len(runtime.events)  # type: ignore[attr-defined]

    async def fake_flush(_runtime: object, _live_instance: LiveInstance) -> None:
        return None

    supervisor = strategy_core.StrategySupervisor()
    monkeypatch.setattr(supervisor, "_flush_live", fake_flush)
    await supervisor._consume_live_order_status(  # type: ignore[arg-type]
        runtime, _live(), bus
    )
    assert runtime.ownership_view["rb"].remaining_qty == Decimal("0.6")  # type: ignore[attr-defined]
    events = runtime.events[events_before:]  # type: ignore[attr-defined]
    reduced = [event for event in events if event.event_type == "OWNERSHIP_REDUCED"]
    assert len(reduced) == 1
    assert reduced[0].payload["remaining_after"] == "0.6"
    assert not any(event.event_type == "OWNERSHIP_RELEASED" for event in events)


async def test_cancel_status_without_instance_id_matches_by_order_id() -> None:
    """P0-3：撤单回执不带 instance_id/signal_id，仍能按 order_id 收敛 intent。"""
    runtime = _FakeRuntime()
    runtime.order_map["si-live-loop-order-1"] = "key-open-1"
    supervisor = strategy_core.StrategySupervisor()
    changed = supervisor._apply_order_status(  # type: ignore[arg-type]
        runtime,
        _live(),
        {"order_id": "si-live-loop-order-1", "status": "CANCELLED"},
        datetime(2026, 1, 5, 9, 20),
    )
    assert changed is True
    assert runtime.terminals == [
        ("key-open-1", "CANCELLED", "si-live-loop-order-1")
    ]


async def test_status_without_order_id_does_not_accumulate() -> None:
    """C2：无 order_id 的 FILLED/PARTIAL 不得按 intent 回填成交。"""
    runtime = _FakeRuntime()
    runtime.intents = [_close_intent()]
    supervisor = strategy_core.StrategySupervisor()
    changed = supervisor._apply_order_status(  # type: ignore[arg-type]
        runtime,
        _live(),
        {
            "instance_id": "si-live-loop",
            "order_id": "",
            "signal_id": "intent-close-1",
            "status": "PARTIAL",
            "filled": "1",
        },
        datetime(2026, 1, 5, 9, 20),
    )
    assert changed is True
    assert runtime.order_fills == []
    assert runtime.terminals == [("key-close-1", "PARTIAL", "")]


async def test_error_with_order_id_marks_only_leg_terminal() -> None:
    """C2-P0：ERROR 带 order_id 只标记该腿，不直接终结整个 intent。"""
    runtime = _FakeRuntime()
    runtime.order_map["si-live-loop-leg-1"] = "key-close-1"
    supervisor = strategy_core.StrategySupervisor()
    changed = supervisor._apply_order_status(  # type: ignore[arg-type]
        runtime,
        _live(),
        {
            "instance_id": "si-live-loop",
            "order_id": "si-live-loop-leg-1",
            "signal_id": "intent-close-1",
            "status": "ERROR",
            "msg": "平仓数量超限",
        },
        datetime(2026, 1, 5, 9, 20),
    )
    assert changed is True
    # 只记录该订单腿终态，不得调用 apply_execution_reject 终结整个 intent。
    assert runtime.rejects == []
    assert runtime.terminals == [("key-close-1", "REJECTED", "si-live-loop-leg-1")]
    assert runtime.order_fills == []


async def test_error_without_order_id_is_not_intent_reject() -> None:
    """C2-P0：无 order_id 的 ERROR 不累计、不终结；只交给 runtime 标 UNKNOWN。"""
    runtime = _FakeRuntime()
    runtime.intents = [_close_intent()]
    supervisor = strategy_core.StrategySupervisor()
    changed = supervisor._apply_order_status(  # type: ignore[arg-type]
        runtime,
        _live(),
        {
            "instance_id": "si-live-loop",
            "order_id": "",
            "signal_id": "intent-close-1",
            "status": "ERROR",
            "msg": "CTP 报错且无 OrderRef",
        },
        datetime(2026, 1, 5, 9, 20),
    )
    assert changed is True
    # 不得 apply_execution_reject，也不得按 intent 累计任何成交。
    assert runtime.rejects == []
    assert runtime.order_fills == []
    assert runtime.terminals == [("key-close-1", "REJECTED", "")]


async def test_late_fill_writes_audit_and_risk_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """C2：终态后的迟到成交写审计/风险，重复回执不重复写。"""
    runtime = _FakeRuntime()
    runtime.order_map["si-live-loop-order-1"] = "key-open-1"
    runtime.late_fills.append(
        LateFill(
            intent_key="key-open-1",
            order_id="si-live-loop-order-1",
            action="OPEN",
            symbol="rb",
            delta=Decimal("0.5"),
            cumulative=Decimal("1.5"),
            ts=datetime(2026, 1, 5, 9, 20),
        )
    )
    audited: list[tuple[str, dict[str, object]]] = []
    risked: list[tuple[str, str, str, dict[str, object]]] = []

    async def fake_audit(action: str, _actor: str, detail: dict[str, object]) -> None:
        audited.append((action, detail))

    async def fake_risk(
        rule: str, severity: str, instance_id: str | None, detail: dict[str, object]
    ) -> None:
        risked.append((rule, severity, instance_id or "", detail))

    async def fake_flush(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(strategy_core, "record_audit", fake_audit)
    monkeypatch.setattr(strategy_core, "record_risk_event", fake_risk)
    supervisor = strategy_core.StrategySupervisor()
    monkeypatch.setattr(supervisor, "_flush_live", fake_flush)
    bus = _OrderBus(
        [
            (
                "trade.fill",
                {
                    "instance_id": "si-live-loop",
                    "order_id": "si-live-loop-order-1",
                    "status": "FILLED",
                    "filled_quantity": "1.5",
                },
            )
        ]
    )
    await supervisor._consume_live_order_status(  # type: ignore[arg-type]
        runtime, _live(), bus
    )
    assert [item[0] for item in audited] == ["strategy.late_fill_applied"]
    assert risked and risked[0][0] == "LATE_FILL_AFTER_INTENT_TERMINAL"
    assert risked[0][1] == "P1"
    assert audited[0][1]["delta"] == "0.5"
    # 同一批记录已 drain；再次消费空队列不重复写。
    await supervisor._consume_live_order_status(  # type: ignore[arg-type]
        runtime, _live(), _OrderBus([])
    )
    assert len(audited) == 1
    assert len(risked) == 1


async def test_flush_lock_is_not_removed_by_stale_task() -> None:
    """C2：旧 task 结束时不得按实例 id 删掉新 task 的 flush 锁。"""
    import asyncio

    supervisor = strategy_core.StrategySupervisor()
    old_lock = asyncio.Lock()
    new_lock = asyncio.Lock()
    supervisor._live_flush_locks["si-live-loop"] = old_lock
    # 本任务自己的锁 → 正常清理。
    supervisor._drop_flush_lock("si-live-loop", owned=True, lock=old_lock)
    assert "si-live-loop" not in supervisor._live_flush_locks
    # 新任务已写入新锁：旧任务（非 owner 或身份不符）都不得删除。
    supervisor._live_flush_locks["si-live-loop"] = new_lock
    supervisor._drop_flush_lock("si-live-loop", owned=False, lock=old_lock)
    assert supervisor._live_flush_locks["si-live-loop"] is new_lock
    supervisor._drop_flush_lock("si-live-loop", owned=True, lock=old_lock)
    assert supervisor._live_flush_locks["si-live-loop"] is new_lock


async def test_flush_is_serialized_per_instance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P0-4：同一实例的并发 flush 必须串行（旧快照不得后写）。"""
    import asyncio

    from futures_trading.trading.application.strategy_live_runtime import (
        LiveRuntimeSnapshot,
        SymbolStateSnapshot,
    )

    class _Session:
        async def __aenter__(self) -> _Session:
            return self

        async def __aexit__(self, *_args: object) -> bool:
            return False

    class _Db:
        def session(self) -> _Session:
            return _Session()

    class _Runtime:
        def drain_events(self) -> list[object]:
            return []

        def drain_intents(self) -> list[object]:
            return []

        def export_snapshot(self) -> LiveRuntimeSnapshot:
            return LiveRuntimeSnapshot(
                instance_id="si-live-loop",
                kind="IR",
                last_event_seq=1,
                watermark=None,
                states=(SymbolStateSnapshot(symbol="rb", rule_id="s1"),),
                decided=(),
                ownership=(),
            )

    active = 0
    max_active = 0

    async def slow_persist(*_args: object, **_kwargs: object) -> None:
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0.02)
        active -= 1

    async def fake_heartbeat(_instance_id: str) -> None:
        return None

    monkeypatch.setattr(strategy_core, "database", _Db())
    monkeypatch.setattr(strategy_core, "persist_events", slow_persist)
    monkeypatch.setattr(strategy_core, "persist_intents", slow_persist)
    monkeypatch.setattr(strategy_core, "persist_symbol_states", slow_persist)
    monkeypatch.setattr(strategy_core, "persist_ownership", slow_persist)
    monkeypatch.setattr(strategy_core, "persist_runtime_progress", slow_persist)
    monkeypatch.setattr(strategy_core, "heartbeat", fake_heartbeat)
    supervisor = strategy_core.StrategySupervisor()
    await asyncio.gather(
        supervisor._flush_live(_Runtime(), _live()),  # type: ignore[arg-type]
        supervisor._flush_live(_Runtime(), _live()),  # type: ignore[arg-type]
    )
    assert max_active == 1


async def test_private_access_stops_instance_without_restart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """INV-SDK-04：运行时私有访问 → STOPPED + 事件/审计，不进入 RECOVERING。"""
    calls: dict[str, object] = {}

    async def fake_log(_instance_id: str, message: str, level: str) -> None:
        calls["log"] = (message, level)

    async def fake_audit(
        action: str,
        actor: str,  # noqa: ARG001 - 仅对齐真实签名
        detail: dict[str, object],
    ) -> None:
        calls["audit"] = (action, detail)

    async def fake_risk(
        code: str,
        level: str,
        instance_id: str,
        detail: dict[str, object],  # noqa: ARG001 - 仅对齐真实签名
    ) -> None:
        calls["risk"] = (code, level, instance_id)

    async def fake_event(
        instance_id: str,  # noqa: ARG001 - 仅对齐真实签名
        event_type: str,
        **kwargs: object,
    ) -> dict[str, object]:
        calls["event"] = (event_type, kwargs)
        return {}

    async def fake_status(
        instance_id: str,  # noqa: ARG001 - 仅对齐真实签名
        status: str,
        error: str | None = None,
    ) -> None:
        calls["status"] = (status, error)

    async def fake_delete(instance_id: str) -> None:
        calls["redis_deleted"] = instance_id

    monkeypatch.setattr(strategy_core, "log_message", fake_log)
    monkeypatch.setattr(strategy_core, "record_audit", fake_audit)
    monkeypatch.setattr(strategy_core, "record_risk_event", fake_risk)
    monkeypatch.setattr(strategy_core, "append_state_event", fake_event)
    monkeypatch.setattr(strategy_core, "set_instance_status", fake_status)
    monkeypatch.setattr(strategy_core, "delete_runtime_state", fake_delete)

    live = LiveInstance(
        instance_id="si-private",
        owner_id=1,
        account_id=7,
        environment="SIM",
        status="RUNNING",
        spec=LiveRuntimeSpec(
            instance_id="si-private",
            kind="IR",
            plan={},
            plan_hash="a" * 64,
            runtime_config={},
        ),
        symbols=("rb",),
        evaluation_timeframes=("3m",),
        execution_timeframe="1m",
        capital_slice=Decimal("100000"),
    )
    await strategy_core.StrategySupervisor()._stop_private_access(
        live, "SDK_PRIVATE_ACCESS: ctx._runtime", owner_id=1
    )
    assert calls["status"] == ("STOPPED", "SDK_PRIVATE_ACCESS: ctx._runtime")
    assert calls["audit"][0] == "strategy.sdk_private_access"
    assert calls["risk"][0] == "SDK_PRIVATE_ACCESS"
    assert calls["event"][0] == "STATE_INVALID"
    assert calls["redis_deleted"] == "si-private"


# ---------------------------------------------------------------- B8-C3 CODE 沙箱发布边界

_CODE_SOURCE = """
from futures_trading.strategy_sdk import Strategy

class S(Strategy):
    def on_bar(self, ctx, bar):
        ctx.open(bar.symbol, "LONG", lots=1, reason="breakout")
"""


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


async def test_code_worker_returns_actions_without_publish_channel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CODE worker 只回传 actions；协议里没有报单通道，发布权在父进程。"""
    _FakeCodeSandbox.instances.clear()
    monkeypatch.setattr(
        strategy_live_runtime, "SandboxProcess", _FakeCodeSandbox
    )
    spec = _code_spec("si-code-worker")
    runtime = create_live_runtime(spec, bars={})
    bus = _FakeBus([])
    await runtime.start_code_sandbox()
    sandbox = _FakeCodeSandbox.instances[-1]
    signal = Bar(
        symbol="rb",
        interval_minutes=15,
        ts=datetime(2026, 1, 5, 9, 0),
        open=Price(Decimal("3500")),
        high=Price(Decimal("3505")),
        low=Price(Decimal("3495")),
        close=Price(Decimal("3500")),
        volume=Quantity(Decimal("100")),
        contract="rb2510",
        final=True,
    )
    assert runtime.register_bar(signal) is True
    await runtime.evaluate_signal_bar(signal, "s1")

    assert sandbox.requests, "worker 应执行用户代码并回传 action"
    # 请求只含行情与只读上下文；worker 侧没有总线/凭证，不能自行发布报单。
    assert set(sandbox.requests[0]) == {"type", "rule_id", "symbol", "bar", "context"}
    assert not hasattr(sandbox, "publish_order_command")
    assert bus.published == []
    assert len(runtime.intents) == 1


async def test_code_sandbox_parent_publishes_trade_order_after_flush(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """父进程在落库后发布 trade.order：worker 请求期间 bus 始终为空。"""
    _FakeCodeSandbox.instances.clear()
    monkeypatch.setattr(
        strategy_live_runtime, "SandboxProcess", _FakeCodeSandbox
    )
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
    execution = Bar(
        symbol="rb",
        interval_minutes=1,
        ts=base + timedelta(minutes=16),
        open=Price(Decimal("3502")),
        high=Price(Decimal("3506")),
        low=Price(Decimal("3501")),
        close=Price(Decimal("3504")),
        volume=Quantity(Decimal("100")),
        contract="rb2510",
        final=True,
    )
    bus = _FakeBus([bar_to_payload(signal), bar_to_payload(execution)])
    spec = _code_spec("si-code-parent-publish")
    live = LiveInstance(
        instance_id="si-code-parent-publish",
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
    supervisor = strategy_core.StrategySupervisor()
    published_at_flush: list[int] = []

    async def fake_flush(_runtime: object, _live_instance: LiveInstance) -> None:
        published_at_flush.append(len(bus.published))

    async def fake_account(*_args: object, **_kwargs: object) -> None:
        return None

    async def fake_heartbeat(_instance_id: str) -> None:
        return None

    monkeypatch.setattr(supervisor, "_flush_live", fake_flush)
    # 新 live 路径在执行窗口前做账号 P0 校验；这里用替身跳过 DB 查询。
    monkeypatch.setattr(supervisor, "_ensure_account_unchanged", fake_account)
    monkeypatch.setattr(strategy_core, "heartbeat", fake_heartbeat)
    _allow_ownership(monkeypatch)

    runtime = create_live_runtime(spec, bars={})
    runtime.enable_live()
    await runtime.start_code_sandbox()
    sandbox = _FakeCodeSandbox.instances[-1]
    try:
        await supervisor._consume_live_bars(runtime, live, bus)  # type: ignore[arg-type]
    finally:
        await runtime.stop_code_sandbox()

    assert sandbox.requests, "CODE 信号必须在 worker 内执行"
    # 每次 flush（落库）时尚未发布任何报单；发布只能来自父进程 _publish_live_intents。
    assert published_at_flush and max(published_at_flush) == 0
    assert len(bus.published) == 1
    payload = bus.published[0]
    assert payload["signal_id"]
    assert payload["offset"] == "OPEN"
    assert payload["limit_price"] == "3502"
    # C3 P0：保护单参数必须随报单发布，而不是停在 runtime 内存。
    assert payload["stop_loss_price"] == "3400"
    assert payload["take_profit_price"] == "3600"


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


async def test_live_execution_gate_blocks_on_quote_then_recovers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = _GateRuntime()
    live = replace(_live(), environment="LIVE")
    audits: list[tuple[str, dict[str, object]]] = []

    async def fake_audit(action: str, _actor: str, detail: dict[str, object]) -> None:
        audits.append((action, detail))

    async def fake_log(*_args: object, **_kwargs: object) -> None:
        return None

    state = {"block": True}

    async def fake_quote(**_kwargs: object) -> str | None:
        return "unavailable:CTP_NO_TICK" if state["block"] else None

    async def fake_session(**_kwargs: object) -> str | None:
        return None

    monkeypatch.setattr(strategy_core, "live_quote_unavailable_reason", fake_quote)
    monkeypatch.setattr(strategy_core, "live_trade_session_blocked", fake_session)
    monkeypatch.setattr(strategy_core, "record_audit", fake_audit)
    monkeypatch.setattr(strategy_core, "log_message", fake_log)
    supervisor = strategy_core.StrategySupervisor()
    assert await supervisor._apply_live_execution_gate(runtime, live, _exec_bar())
    assert runtime.calls[-1][0] == strategy_core.BLOCK_QUOTE_UNAVAILABLE
    assert audits[-1][0] == "strategy.live_feed_blocked"

    state["block"] = False
    assert await supervisor._apply_live_execution_gate(runtime, live, _exec_bar())
    assert runtime.calls[-1][0] is None
    assert audits[-1][0] == "strategy.live_feed_recovered"


async def test_live_execution_gate_blocks_on_trade_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = _GateRuntime()
    live = replace(_live(), environment="LIVE")

    async def fake_quote(**_kwargs: object) -> str | None:
        return None

    async def fake_session(**_kwargs: object) -> str | None:
        return "RECONCILE_BLOCKED:QUERY_UNAVAILABLE:timeout"

    async def noop(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(strategy_core, "live_quote_unavailable_reason", fake_quote)
    monkeypatch.setattr(strategy_core, "live_trade_session_blocked", fake_session)
    monkeypatch.setattr(strategy_core, "record_audit", noop)
    monkeypatch.setattr(strategy_core, "log_message", noop)
    supervisor = strategy_core.StrategySupervisor()
    assert await supervisor._apply_live_execution_gate(runtime, live, _exec_bar())
    assert runtime.calls[-1][0] == strategy_core.BLOCK_TRADE_SESSION_UNAVAILABLE


async def test_sim_execution_does_not_touch_live_gates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = _GateRuntime()

    async def forbidden(**_kwargs: object) -> str | None:
        raise AssertionError("SIM 不得读取 LIVE 行情/对账门禁")

    monkeypatch.setattr(strategy_core, "live_quote_unavailable_reason", forbidden)
    monkeypatch.setattr(strategy_core, "live_trade_session_blocked", forbidden)
    supervisor = strategy_core.StrategySupervisor()
    assert (
        await supervisor._apply_live_execution_gate(runtime, _live(), _exec_bar())
        is False
    )
    assert runtime.calls == []


async def test_trade_session_gate_precedes_quote(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P0：账号级会话不可用时优先实例级阻断，不再逐品种读行情。"""
    runtime = _GateRuntime()
    live = replace(_live(), environment="LIVE")
    quote_called: list[object] = []

    async def fake_quote(**_kwargs: object) -> str | None:
        quote_called.append(True)
        return "unavailable:CTP_NO_TICK"

    async def fake_session(**_kwargs: object) -> str | None:
        return "RECONCILE_STATUS_MISSING"

    async def noop(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(strategy_core, "live_quote_unavailable_reason", fake_quote)
    monkeypatch.setattr(strategy_core, "live_trade_session_blocked", fake_session)
    monkeypatch.setattr(strategy_core, "record_audit", noop)
    monkeypatch.setattr(strategy_core, "log_message", noop)
    supervisor = strategy_core.StrategySupervisor()
    assert await supervisor._apply_live_execution_gate(runtime, live, _exec_bar())
    assert runtime.calls[-1][0] == strategy_core.BLOCK_TRADE_SESSION_UNAVAILABLE
    assert quote_called == []
    assert runtime.quote_calls == []


async def test_quote_gate_is_per_symbol_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P0：单品种行情不可用只阻断该 (symbol, contract)，其它品种正常。"""
    runtime = _GateRuntime()
    live = replace(_live(), environment="LIVE")
    unavailable = {"rb"}

    async def fake_quote(*, symbol: str, **_kwargs: object) -> str | None:
        return "unavailable:CTP_NO_TICK" if symbol in unavailable else None

    async def fake_session(**_kwargs: object) -> str | None:
        return None

    async def noop(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(strategy_core, "live_quote_unavailable_reason", fake_quote)
    monkeypatch.setattr(strategy_core, "live_trade_session_blocked", fake_session)
    monkeypatch.setattr(strategy_core, "record_audit", noop)
    monkeypatch.setattr(strategy_core, "log_message", noop)
    supervisor = strategy_core.StrategySupervisor()
    assert await supervisor._apply_live_execution_gate(runtime, live, _exec_bar())
    assert runtime.quote_calls[-1] == (
        "rb",
        "rb2510",
        strategy_core.BLOCK_QUOTE_UNAVAILABLE,
    )
    # 另一个品种行情正常：只清除它自己的阻断，不得复用 rb 的差异。
    cu_bar = replace(_exec_bar(), symbol="cu", contract="cu2510")
    unavailable.clear()
    await supervisor._apply_live_execution_gate(runtime, live, cu_bar)
    assert runtime.quote_calls[-1] == ("cu", "cu2510", None)


# ---------------------------------------------------------------- C5 P0 ownership 并发/恢复
# 2026-11-18 事故：IR+CODE 同账号同品种并发开仓 → 柜台 2 手、ownership 1 条；
# SIM 重启又因“非 LIVE”跳过 ownership↔柜台对账。以下锁定核心纪律：
# ① 发单前占位冲突 → 后到 intent 取消且不发布；② SIM 恢复同样对账，
# 差异/快照不可用保持只减仓（不重复开仓）。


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


async def test_open_publish_blocked_when_symbol_owned_by_other_instance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """发单前 ownership 占位冲突：后到 OPEN 取消且绝不发布 trade.order。"""
    audits: list[tuple[str, dict[str, object]]] = []

    async def fake_reserve(
        _session: object, reservations: object
    ) -> set[str]:
        return {item.intent_key for item in reservations}  # type: ignore[attr-defined]

    async def fake_audit(action: str, _actor: str, detail: dict[str, object]) -> None:
        audits.append((action, detail))

    async def fake_flush(*_args: object, **_kwargs: object) -> set[str]:
        return set()

    monkeypatch.setattr(strategy_core, "database", _FakeDatabase())
    monkeypatch.setattr(strategy_core, "reserve_open_ownership", fake_reserve)
    monkeypatch.setattr(strategy_core, "record_audit", fake_audit)
    supervisor = strategy_core.StrategySupervisor()
    monkeypatch.setattr(supervisor, "_flush_live", fake_flush)
    bus = _OrderBus([])
    runtime = _FakeRuntime()

    await supervisor._publish_live_intents(
        bus, runtime, _live(), (_open_intent(),), Decimal("3500")  # type: ignore[arg-type]
    )

    assert runtime.cancelled == [("key-open-1", "OWNERSHIP_CONFLICT")]
    assert runtime.attached == []
    assert bus.published == []
    assert [item[0] for item in audits] == ["strategy.ownership_conflict_skipped"]
    assert audits[0][1]["published"] is False


async def test_open_publish_fails_closed_when_precheck_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """预检/占位自身异常必须 fail-closed：本批 OPEN 不发单并写审计。"""
    audits: list[str] = []

    async def broken_reserve(_session: object, _items: object) -> set[str]:
        raise RuntimeError("pg unavailable")

    async def fake_audit(action: str, _actor: str, _detail: dict[str, object]) -> None:
        audits.append(action)

    async def fake_flush(*_args: object, **_kwargs: object) -> set[str]:
        return set()

    monkeypatch.setattr(strategy_core, "database", _FakeDatabase())
    monkeypatch.setattr(strategy_core, "reserve_open_ownership", broken_reserve)
    monkeypatch.setattr(strategy_core, "record_audit", fake_audit)
    supervisor = strategy_core.StrategySupervisor()
    monkeypatch.setattr(supervisor, "_flush_live", fake_flush)
    bus = _OrderBus([])
    runtime = _FakeRuntime()

    await supervisor._publish_live_intents(
        bus, runtime, _live(), (_open_intent(),), Decimal("3500")  # type: ignore[arg-type]
    )

    assert runtime.cancelled == [("key-open-1", "OWNERSHIP_CONFLICT")]
    assert bus.published == []
    assert audits == [
        "strategy.ownership_precheck_failed",
        "strategy.ownership_conflict_skipped",
    ]


async def test_sim_recovery_checks_ownership_against_broker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SIM 重启不得跳过 ownership↔柜台对账；差异直接返回（保持只减仓）。"""
    calls: list[tuple[str, int | None]] = []

    async def fake_consistency(
        _session: object,
        *,
        instance_id: str,
        account_id: int | None,
        snapshot: object = None,  # noqa: ARG001 - 与真实签名一致，本用例不用
    ) -> list[str]:
        calls.append((instance_id, account_id))
        return ["ag/ag2702/LONG: ownership=1 broker=2"]

    monkeypatch.setattr(strategy_core, "database", _FakeDatabase())
    monkeypatch.setattr(
        strategy_core, "evaluate_ownership_consistency", fake_consistency
    )

    diffs = await strategy_core.StrategySupervisor()._recovery_ownership_diffs(_live())

    assert calls == [("si-live-loop", 7)]
    assert diffs == ["ag/ag2702/LONG: ownership=1 broker=2"]


def _recovering_runtime() -> object:
    from futures_trading.trading.application.strategy_live_runtime import (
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
    return runtime


async def test_recovery_diff_keeps_reduce_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """重启发现 ownership 1 vs 柜台 2：保持恢复保护期，不放行新开仓。"""
    from futures_trading.trading.application.strategy_live_recovery import (
        IntentRecoveryReport,
    )

    async def fake_recover(*_args: object, **_kwargs: object) -> IntentRecoveryReport:
        return IntentRecoveryReport()

    async def fake_diffs(_live_instance: object) -> list[str]:
        return ["ag/ag2702/LONG: ownership=1 broker=2"]

    async def fake_flush(*_args: object, **_kwargs: object) -> set[str]:
        return set()

    monkeypatch.setattr(strategy_core, "database", _FakeDatabase())
    monkeypatch.setattr(strategy_core, "recover_instance_intents", fake_recover)
    supervisor = strategy_core.StrategySupervisor()
    monkeypatch.setattr(supervisor, "_recovery_ownership_diffs", fake_diffs)
    monkeypatch.setattr(supervisor, "_flush_live", fake_flush)
    runtime = _recovering_runtime()

    await supervisor._retry_live_recovery(
        runtime, _live(), _OrderBus([])  # type: ignore[arg-type]
    )

    assert runtime.recovering is True  # type: ignore[attr-defined]


async def test_recovery_completes_only_when_consistent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """订单收敛且 ownership↔柜台一致后才解除恢复保护期（只一次）。"""
    from futures_trading.trading.application.strategy_live_recovery import (
        IntentRecoveryReport,
    )

    audits: list[str] = []

    async def fake_recover(*_args: object, **_kwargs: object) -> IntentRecoveryReport:
        return IntentRecoveryReport()

    async def fake_diffs(_live_instance: object) -> list[str]:
        return []

    async def fake_flush(*_args: object, **_kwargs: object) -> set[str]:
        return set()

    async def fake_audit(action: str, _actor: str, _detail: dict[str, object]) -> None:
        audits.append(action)

    async def fake_log(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(strategy_core, "database", _FakeDatabase())
    monkeypatch.setattr(strategy_core, "recover_instance_intents", fake_recover)
    monkeypatch.setattr(strategy_core, "record_audit", fake_audit)
    monkeypatch.setattr(strategy_core, "log_message", fake_log)
    supervisor = strategy_core.StrategySupervisor()
    monkeypatch.setattr(supervisor, "_recovery_ownership_diffs", fake_diffs)
    monkeypatch.setattr(supervisor, "_flush_live", fake_flush)
    runtime = _recovering_runtime()

    await supervisor._retry_live_recovery(
        runtime, _live(), _OrderBus([])  # type: ignore[arg-type]
    )

    assert runtime.recovering is False  # type: ignore[attr-defined]
    assert audits == ["strategy.recovery_completed"]


# ------------------------------------------------- R-23.5 T3 真实 bwrap 零 trade.order

_R235_BASE = datetime(2026, 1, 5, 9, 0)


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
    plan["rules"] = [
        {**template, "id": rule_id, "name": rule_id, "summary": f"规则 {rule_id}"}
        for rule_id in rule_ids
    ]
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
) -> None:
    """走生产 supervisor 消费路径：真实 runtime + 总线，落库用替身记录。"""
    supervisor = strategy_core.StrategySupervisor()

    async def fake_flush(raw_runtime: object, _live: LiveInstance) -> set[str]:
        drained = raw_runtime.drain_intents()  # type: ignore[attr-defined]
        persisted.extend(
            {
                "action": intent.action,
                "rule_id": intent.rule_id,
                "status": intent.status,
            }
            for intent in drained
        )
        return set()

    async def fake_account(*_args: object, **_kwargs: object) -> None:
        return None

    async def fake_heartbeat(_instance_id: str) -> None:
        return None

    monkeypatch.setattr(supervisor, "_flush_live", fake_flush)
    monkeypatch.setattr(supervisor, "_ensure_account_unchanged", fake_account)
    monkeypatch.setattr(strategy_core, "heartbeat", fake_heartbeat)
    _allow_ownership(monkeypatch)
    runtime.enable_live()
    await supervisor._consume_live_bars(runtime, live, bus)  # type: ignore[arg-type]


async def _r235_started(spec: LiveRuntimeSpec) -> strategy_live_runtime.CodeLiveRuntime:
    runtime = create_live_runtime(spec, bars={})
    assert isinstance(runtime, strategy_live_runtime.CodeLiveRuntime)
    try:
        await runtime.start_code_sandbox()
    except SandboxUnavailable as exc:
        pytest.skip(f"环境不支持 bwrap 沙箱：{exc}")
    assert runtime.sandbox_active is True
    return runtime


@pytest.mark.skipif(shutil.which("bwrap") is None, reason="环境无 bwrap")
class TestRealBwrapZeroTradeOrderBus:
    """R-23.5 T3：真实 bwrap 下的恶意 CODE 不得发布 trade.order / intent。

    与 ``tests/application/test_strategy_live_runtime.py`` 的 5 个 bwrap 用例
    互补：这里不直接调 runtime，而是走生产 ``_consume_live_bars`` +
    ``StrategySupervisor`` + 总线替身，断言**总线**（``publish_order_command``）
    与落库 intent 均为零，避免只查 ``runtime.intents`` 列表造成的假绿。
    """

    PRIVATE_ACCESS_CODE = """
from futures_trading.strategy_sdk import Strategy

class S(Strategy):
    def on_bar(self, ctx, bar):
        ctx._runtime
"""

    NEGATIVE_LOTS_CODE = """
from futures_trading.strategy_sdk import IntentAction, Strategy

class S(Strategy):
    def on_bar(self, ctx, bar):
        ctx.actions.append(
            IntentAction(
                action="OPEN",
                symbol=bar.symbol,
                direction="LONG",
                reason="bypass",
                lots=-5,
            )
        )
"""

    STEAL_OPEN_CODE = """
from futures_trading.strategy_sdk import IntentAction, Strategy

class A(Strategy):
    def on_bar(self, ctx, bar):
        ctx.open(bar.symbol, "LONG", lots=1, reason="normal")

class B(Strategy):
    def on_bar(self, ctx, bar):
        ctx.actions.append(
            IntentAction(
                action="OPEN",
                symbol=bar.symbol,
                direction="LONG",
                reason="bypass",
                lots=1,
            )
        )
"""

    TOUCH_OTHER_CLOSE_CODE = """
from futures_trading.strategy_sdk import IntentAction, Strategy

class A(Strategy):
    def on_bar(self, ctx, bar):
        if ctx.position(bar.symbol) is None:
            ctx.open(bar.symbol, "LONG", lots=1, reason="normal")

class B(Strategy):
    def on_bar(self, ctx, bar):
        ctx.actions.append(
            IntentAction(action="CLOSE", symbol=bar.symbol, reason="bypass")
        )
"""

    async def test_private_access_never_reaches_bus(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # load_live_spec 在保存路径就会拒绝私有属性；这里模拟已入库旧代码
        # 被篡改后进入运行时（与 application 层用例同一手法）。
        spec = replace(
            _r235_spec("si-r235-private", _CODE_SOURCE, entrypoints={"s1": "S"}),
            code=self.PRIVATE_ACCESS_CODE,
        )
        runtime = create_live_runtime(spec, bars={})
        assert isinstance(runtime, strategy_live_runtime.CodeLiveRuntime)
        try:
            with pytest.raises(SandboxError, match="初始化失败"):
                await runtime.start_code_sandbox()
            assert runtime.sandbox_active is False
            persisted: list[dict[str, object]] = []
            bus = _FakeBus([bar_to_payload(_r235_bar(15, _R235_BASE, "3500"))])
            # 即使 supervisor 继续消费，父进程 replay 加载同一源码也会被静态
            # 门禁拒绝；总线与落库 intent 均必须为零。
            with pytest.raises(SdkPrivateAccessError):
                await _r235_consume(
                    monkeypatch, runtime, _r235_live(spec), bus, persisted
                )
            assert bus.published == []
            assert persisted == []
            assert runtime.intents == ()
        finally:
            await runtime.stop_code_sandbox()

    async def test_negative_lots_bypass_never_reaches_bus(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        spec = _r235_spec(
            "si-r235-lots",
            self.NEGATIVE_LOTS_CODE,
            entrypoints={"s1": "S"},
        )
        runtime = await _r235_started(spec)
        bus = _FakeBus(
            [
                bar_to_payload(_r235_bar(15, _R235_BASE, "3500")),
                bar_to_payload(
                    _r235_bar(1, _R235_BASE + timedelta(minutes=16), "3502")
                ),
            ]
        )
        persisted: list[dict[str, object]] = []
        try:
            await _r235_consume(monkeypatch, runtime, _r235_live(spec), bus, persisted)
            # 父进程复核 lots 后拒绝：无 intent 落库、无 trade.order 发布。
            assert runtime.intents == ()
            assert persisted == []
            assert bus.published == []
            rejected = [
                event
                for event in runtime.events
                if event.event_type == "INTENT_REJECTED"
            ]
            assert rejected
            assert rejected[-1].payload.get("error_code") == "LOTS_INVALID"
        finally:
            await runtime.stop_code_sandbox()

    async def test_direct_open_cannot_steal_ownership_on_bus(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        spec = _r235_spec(
            "si-r235-steal",
            self.STEAL_OPEN_CODE,
            entrypoints={"s1": "A", "s2": "B"},
            rule_ids=("s1", "s2"),
        )
        runtime = await _r235_started(spec)
        live = _r235_live(spec)
        first_bus = _FakeBus(
            [
                bar_to_payload(_r235_bar(15, _R235_BASE, "3500")),
                bar_to_payload(
                    _r235_bar(1, _R235_BASE + timedelta(minutes=16), "3502")
                ),
            ]
        )
        first_persisted: list[dict[str, object]] = []
        try:
            await _r235_consume(monkeypatch, runtime, live, first_bus, first_persisted)
            # 规则 A 的合法开仓是唯一允许发布的一单。
            assert len(first_bus.published) == 1
            assert first_bus.published[0]["offset"] == "OPEN"
            assert {item["rule_id"] for item in first_persisted} == {"s1"}

            second_bus = _FakeBus(
                [
                    bar_to_payload(
                        _r235_bar(15, _R235_BASE + timedelta(minutes=15), "3510")
                    ),
                    bar_to_payload(
                        _r235_bar(1, _R235_BASE + timedelta(minutes=31), "3512")
                    ),
                ]
            )
            second_persisted: list[dict[str, object]] = []
            await _r235_consume(
                monkeypatch, runtime, live, second_bus, second_persisted
            )
            assert second_bus.published == []
            assert [item for item in second_persisted if item["rule_id"] == "s2"] == []
            blocked = [
                event
                for event in runtime.events
                if event.event_type == "POSITION_HELD_BLOCKED"
                and event.rule_id == "s2"
            ]
            assert blocked
            assert blocked[-1].payload.get("owner_rule") == "s1"
            assert runtime.ownership_view == {}
        finally:
            await runtime.stop_code_sandbox()

    async def test_direct_close_cannot_touch_other_rule_on_bus(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        spec = _r235_spec(
            "si-r235-close",
            self.TOUCH_OTHER_CLOSE_CODE,
            entrypoints={"s1": "A", "s2": "B"},
            rule_ids=("s1", "s2"),
        )
        runtime = await _r235_started(spec)
        live = _r235_live(spec)
        first_bus = _FakeBus(
            [
                bar_to_payload(_r235_bar(15, _R235_BASE, "3500")),
                bar_to_payload(
                    _r235_bar(1, _R235_BASE + timedelta(minutes=16), "3502")
                ),
            ]
        )
        first_persisted: list[dict[str, object]] = []
        try:
            await _r235_consume(monkeypatch, runtime, live, first_bus, first_persisted)
            assert len(first_bus.published) == 1
            opens = [
                intent
                for intent in runtime.intents
                if intent.action == "OPEN" and intent.status == "EXECUTING"
            ]
            assert len(opens) == 1
            runtime.apply_fill(
                opens[0].intent_key, ts=_R235_BASE + timedelta(minutes=16)
            )
            assert runtime.ownership_view["rb"].rule_id == "s1"

            second_bus = _FakeBus(
                [
                    bar_to_payload(
                        _r235_bar(15, _R235_BASE + timedelta(minutes=15), "3510")
                    ),
                    bar_to_payload(
                        _r235_bar(1, _R235_BASE + timedelta(minutes=31), "3512")
                    ),
                ]
            )
            second_persisted: list[dict[str, object]] = []
            await _r235_consume(
                monkeypatch, runtime, live, second_bus, second_persisted
            )
            # 规则 B 的 CLOSE 被 NO_POSITION 拒绝：A 的归属不动、零发布。
            # 第二组 flush 只可能续写 A 已成交 intent 的状态（apply_fill 后
            # 尚未 drain），绝不能出现 B 的 intent。
            assert second_bus.published == []
            assert [item for item in second_persisted if item["rule_id"] == "s2"] == []
            assert runtime.ownership_view["rb"].rule_id == "s1"
            rejected = [
                event
                for event in runtime.events
                if event.event_type == "INTENT_REJECTED" and event.rule_id == "s2"
            ]
            assert rejected
            assert rejected[-1].payload.get("error_code") == "NO_POSITION"
        finally:
            await runtime.stop_code_sandbox()
