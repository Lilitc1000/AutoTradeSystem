"""strategy_core 新 live 路径分流与 fail-closed 门禁。

覆盖：IR/CODE 走新运行时；LEGACY 拒绝；LIVE 不启用；无绑定账号拒绝；
R-23.5 真实 bwrap 恶意 CODE 的 trade.order 总线零发布断言。除标注
``TestRealBwrapZeroTradeOrderBus`` 的真实沙箱用例外不启动 Redis/DB/沙箱。
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import cast

import pytest

from futures_trading.common.market_data_dto import Bar
from futures_trading.common.types import Price, Quantity
from futures_trading.platform.sandbox_protocol import bar_to_payload
from futures_trading.processes import strategy_core
from futures_trading.processes import strategy_core_bars as core_bars
from futures_trading.processes import strategy_core_lifecycle as core_lifecycle
from futures_trading.processes import strategy_core_orders as core_orders
from futures_trading.trading.application.strategy.live import strategy_live_code_sandbox as strategy_live_code_sandbox
from futures_trading.trading.application.strategy.live import strategy_live_flush as strategy_live_flush
from futures_trading.trading.application.strategy.live import strategy_live_runtime as strategy_live_runtime
from futures_trading.trading.application.strategy.live.strategy_live_gate import LiveGateResult
from futures_trading.trading.application.strategy.live.strategy_live_outbox_plan import (
    LiveOutboxPlan,
)
from futures_trading.trading.application.strategy.live.strategy_live_runtime import (
    create_live_runtime,
    load_live_spec,
)
from futures_trading.trading.application.strategy.live.strategy_live_service import LiveInstance
from futures_trading.trading.infrastructure.messaging.bus import MessageBus
from tests.support.strategy_plans import live_ir as _live_ir
from tests.support.strategy_plans import live_plan as _live_plan

from ._strategy_live_core_support import (
    _allow_ownership,
    _close_intent,
    _FakeBus,
    _FakeRuntime,
    _live,
    _open_intent,
    _OrderBus,
    _payload,
    _record_rejections,
)

pytestmark = pytest.mark.asyncio


async def test_legacy_is_rejected_without_old_runtime(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rejections = _record_rejections(monkeypatch)

    async def fake_payload(
        _instance_id: str,
        *,
        account_id: int | None = None,
    ) -> dict[str, object]:
        del account_id
        return _payload(runtime_kind="LEGACY")

    async def forbidden_live(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("LEGACY 不得进入新 live 运行时")

    monkeypatch.setattr(core_lifecycle, "load_runtime_payload", fake_payload)
    monkeypatch.setattr(strategy_core.StrategySupervisor, "_run_live_instance", forbidden_live)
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
            reason_code=core_lifecycle.LIVE_DISABLED_CODE,
            reason="LIVE 实盘运行未启用：tick 能力门禁未通过（D-B8-01）",
        )

    monkeypatch.setattr(core_lifecycle, "load_live_instance", fake_load)
    monkeypatch.setattr(core_lifecycle, "evaluate_live_gate", fake_gate)
    await strategy_core.StrategySupervisor()._run_live_instance(
        "si-live-core", _payload(runtime_kind="IR", environment="LIVE")
    )
    assert rejections
    assert rejections[-1][1] == core_lifecycle.LIVE_DISABLED_CODE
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
        self: strategy_core.StrategySupervisor,  # noqa: ARG001 - monkeypatch 替换方法需保留 self 以匹配绑定签名
        loaded: LiveInstance,
        *,
        owner_id: object = None,  # noqa: ARG001 - fake_loop 对齐真实签名，owner_id 参数未被使用
        external_positions: set[str] | None = None,  # noqa: ARG001 - fake_loop 对齐真实签名，external_positions 参数未被使用
        retained_only: bool = False,
    ) -> None:
        routed.append((loaded.environment, retained_only))

    monkeypatch.setattr(core_lifecycle, "load_live_instance", fake_load)
    monkeypatch.setattr(core_lifecycle, "evaluate_live_gate", fake_gate)
    monkeypatch.setattr(strategy_core.StrategySupervisor, "_run_live_loop", fake_loop)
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

    monkeypatch.setattr(core_lifecycle, "load_live_instance", fake_load)
    monkeypatch.setattr(core_lifecycle, "evaluate_live_gate", fake_gate)
    await strategy_core.StrategySupervisor()._run_live_instance(
        "si-live-core", _payload(runtime_kind="IR", environment="SIM")
    )
    assert rejections
    assert rejections[-1][1] == "EXECUTION_ENV_MISMATCH"


@pytest.mark.parametrize("runtime_kind", ["IR", "CODE"])
async def test_ir_and_code_route_to_live_runtime(monkeypatch: pytest.MonkeyPatch, runtime_kind: str) -> None:
    routed: list[str] = []

    async def fake_payload(
        _instance_id: str,
        *,
        account_id: int | None = None,
    ) -> dict[str, object]:
        del account_id
        return _payload(runtime_kind=runtime_kind)

    async def fake_live(
        self: strategy_core.StrategySupervisor,  # noqa: ARG001 - monkeypatch 替换方法需保留 self 以匹配绑定签名
        instance_id: str,
        payload: dict[str, object],
    ) -> None:
        routed.append(f"{instance_id}:{payload['runtime_kind']}")

    monkeypatch.setattr(core_lifecycle, "load_runtime_payload", fake_payload)
    monkeypatch.setattr(strategy_core.StrategySupervisor, "_run_live_instance", fake_live)
    await strategy_core.StrategySupervisor()._run_instance("si-live-core")
    assert routed == [f"si-live-core:{runtime_kind}"]


async def test_live_instance_without_binding_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rejections = _record_rejections(monkeypatch)

    async def fake_payload(
        _instance_id: str,
        *,
        account_id: int | None = None,
    ) -> dict[str, object]:
        del account_id
        return _payload(runtime_kind="IR", account_id=None)

    monkeypatch.setattr(core_lifecycle, "load_runtime_payload", fake_payload)
    await strategy_core.StrategySupervisor()._run_live_instance(
        "si-live-core", _payload(runtime_kind="IR", account_id=None)
    )
    assert rejections
    assert rejections[-1][1] == "NO_ACTIVE_ACCOUNT"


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
    outbox_plans: list[LiveOutboxPlan | None] = []

    async def fake_flush(
        _runtime: object,
        _live_instance: LiveInstance,
        *,
        outbox: LiveOutboxPlan | None = None,
    ) -> None:
        calls.append("flush")
        outbox_plans.append(outbox)

    async def fake_account(*_args: object, **_kwargs: object) -> None:
        return None

    async def fake_heartbeat(_instance_id: str) -> None:
        return None

    monkeypatch.setattr(supervisor, "_flush_live", fake_flush)
    # 新 live 路径在执行窗口前做账号 P0 校验；这里用替身跳过 DB 查询。
    monkeypatch.setattr(supervisor, "_ensure_account_unchanged", fake_account)
    monkeypatch.setattr(core_bars, "heartbeat", fake_heartbeat)
    _allow_ownership(monkeypatch)
    runtime = create_live_runtime(spec, bars={})
    runtime.enable_live()
    await supervisor._consume_live_bars(runtime, live, cast(MessageBus, bus))

    # 执行 bar 只交出 outbox 计划（由 dispatcher 投递），父进程不直发。
    assert outbox_plans and outbox_plans[-1] is not None
    plan = outbox_plans[-1]
    assert plan is not None and plan.legs, "执行 bar 应写入 outbox 计划"
    payload = plan.legs[0].payload
    assert payload["signal_id"]
    assert payload["offset"] == "OPEN"
    assert payload["limit_price"] == "3502"
    # 信号 bar 一次 flush，执行 bar 在交出 outbox 前再 flush。
    assert len(calls) >= 2


async def test_shfe_close_snapshot_missing_fails_closed_without_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """拿不到今昨明细必须取消 intent，绝不发固定 CLOSE。"""
    from futures_trading.trading.application.execution.broker_position_snapshot import (
        BrokerPositionSnapshot,
    )

    async def fake_snapshot(_account_id: int | None) -> BrokerPositionSnapshot:
        return BrokerPositionSnapshot([], "missing", detail="no snapshot")

    plans: list[LiveOutboxPlan | None] = []

    async def spy_flush(
        *_args: object,
        outbox: LiveOutboxPlan | None = None,
        **_kwargs: object,
    ) -> None:
        plans.append(outbox)

    monkeypatch.setattr(core_orders, "read_broker_positions", fake_snapshot)
    runtime = _FakeRuntime()
    supervisor = strategy_core.StrategySupervisor()
    monkeypatch.setattr(supervisor, "_flush_live", spy_flush)
    await supervisor._publish_live_intents(
        runtime,
        _live(),
        (_close_intent(),),
        Decimal("3500"),
    )
    assert runtime.cancelled == [("key-close-1", "CLOSE_POSITION_SNAPSHOT_MISSING")]
    # 快照缺失时没有任何腿交给 outbox（计划为空，不 direct publish）。
    assert plans and plans[-1] is not None
    assert plans[-1].legs == ()


async def test_skipped_intent_is_cancelled_without_order_or_attach(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """C2-P0：活动索引冲突导致 intent 未落库时，取消执行且绝不 attach/发单。"""
    from dataclasses import replace

    audited: list[tuple[str, str, dict[str, object]]] = []
    plans: list[LiveOutboxPlan | None] = []

    async def fake_flush(
        *_args: object,
        outbox: LiveOutboxPlan | None = None,
        **_kwargs: object,
    ) -> None:
        plans.append(outbox)

    async def fake_audit(action: str, actor: str, detail: dict[str, object]) -> None:
        audited.append((action, actor, detail))

    monkeypatch.setattr(strategy_live_flush, "record_audit", fake_audit)
    runtime = _FakeRuntime()
    supervisor = strategy_core.StrategySupervisor()
    monkeypatch.setattr(supervisor, "_flush_live", fake_flush)
    # 非 SHFE 平仓走单条 payload，避免依赖柜台持仓快照。
    close = replace(_close_intent(), symbol="m", contract="m2510")
    await supervisor._publish_live_intents(
        runtime,
        _live(),
        (close,),
        Decimal("3500"),
        skipped={"key-close-1"},
    )

    # 被跳过的 intent 不产生任何 outbox 腿。
    assert plans and plans[-1] is not None
    assert plans[-1].legs == ()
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
    """trade.fill 按 order_id 累计回填，FILLED 走终态。"""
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
    await supervisor._consume_live_order_status(runtime, _live(), bus)
    assert runtime.order_fills == [("key-open-1", "si-live-loop-order-1", "0.4")]
    assert runtime.terminals == [("key-open-1", "FILLED", "si-live-loop-order-1")]


async def test_resting_limit_publish_uses_user_limit_price(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B-02 P2b：resting LIMIT 报单 payload 用 intent.limit_price，而非执行 bar 价/CTP 追价。"""
    plans: list[LiveOutboxPlan | None] = []

    async def spy_flush(
        *_args: object,
        outbox: LiveOutboxPlan | None = None,
        **_kwargs: object,
    ) -> None:
        plans.append(outbox)

    monkeypatch.setattr(
        strategy_core.StrategySupervisor,
        "_flush_live",
        spy_flush,
    )
    resting = replace(
        _open_intent(),
        order_kind="RESTING_LIMIT",
        limit_price=Decimal("3490"),
        ttl_bars=2,
        ttl_remaining=2,
        client_order_id="L-1",
    )
    runtime = _FakeRuntime()
    await strategy_core.StrategySupervisor()._publish_live_intents(
        runtime,
        _live(),
        (resting,),
        Decimal("3500"),
    )
    assert plans and plans[-1] is not None
    assert len(plans[-1].legs) == 1
    payload = plans[-1].legs[0].payload
    assert payload["price_type"] == "LIMIT"
    assert payload["limit_price"] == "3490"
    assert runtime.cancelled == []
