"""strategy_core：CODE worker 动作回传与父进程报单边界。"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from typing import cast

import pytest

from futures_trading.common.market_data_dto import Bar
from futures_trading.common.types import Price, Quantity
from futures_trading.platform.sandbox_protocol import bar_to_payload
from futures_trading.processes import strategy_core
from futures_trading.processes import strategy_core_bars as core_bars
from futures_trading.trading.application.strategy.live import strategy_live_code_sandbox as strategy_live_code_sandbox
from futures_trading.trading.application.strategy.live import strategy_live_flush as strategy_live_flush
from futures_trading.trading.application.strategy.live import strategy_live_runtime as strategy_live_runtime
from futures_trading.trading.application.strategy.live.strategy_live_outbox_plan import (
    LiveOutboxPlan,
)
from futures_trading.trading.application.strategy.live.strategy_live_runtime import (
    create_live_runtime,
)
from futures_trading.trading.application.strategy.live.strategy_live_service import LiveInstance
from futures_trading.trading.infrastructure.messaging.bus import MessageBus

from ._strategy_live_core_support import (
    _allow_ownership,
    _code_spec,
    _FakeBus,
    _FakeCodeSandbox,
)

pytestmark = pytest.mark.asyncio


async def test_code_worker_returns_actions_without_publish_channel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CODE worker 只回传 actions；协议里没有报单通道，发布权在父进程。"""
    _FakeCodeSandbox.instances.clear()
    monkeypatch.setattr(strategy_live_code_sandbox, "SandboxProcess", _FakeCodeSandbox)
    spec = _code_spec("si-code-worker")
    runtime = create_live_runtime(spec, bars={})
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
    assert len(runtime.intents) == 1


async def test_code_sandbox_parent_enqueues_trade_order_after_flush(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """父进程在落库后交出 outbox 计划：worker 请求期间无发布通道。"""
    _FakeCodeSandbox.instances.clear()
    monkeypatch.setattr(strategy_live_code_sandbox, "SandboxProcess", _FakeCodeSandbox)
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
    flushed_plans: list[LiveOutboxPlan | None] = []

    async def fake_flush(
        _runtime: object,
        _live_instance: LiveInstance,
        *,
        outbox: LiveOutboxPlan | None = None,
    ) -> None:
        flushed_plans.append(outbox)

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
    await runtime.start_code_sandbox()
    sandbox = _FakeCodeSandbox.instances[-1]
    try:
        await supervisor._consume_live_bars(runtime, live, cast(MessageBus, bus))
    finally:
        await runtime.stop_code_sandbox()

    assert sandbox.requests, "CODE 信号必须在 worker 内执行"
    # 父亲只在落库事务里交出 outbox 计划，worker 侧始终无发布通道。
    assert not hasattr(sandbox, "publish_order_command")
    plans_with_legs = [plan for plan in flushed_plans if plan is not None and plan.legs]
    assert len(plans_with_legs) == 1
    payload = plans_with_legs[0].legs[0].payload
    assert payload["signal_id"]
    assert payload["offset"] == "OPEN"
    assert payload["limit_price"] == "3502"
    # C3 P0：保护单参数必须随报单进入 outbox，而不是停在 runtime 内存。
    assert payload["stop_loss_price"] == "3400"
    assert payload["take_profit_price"] == "3600"
