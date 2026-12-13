"""strategy_core：迟到成交、flush 串行与私有访问终止。"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import cast

import pytest

from futures_trading.common.risk_severity import RiskSeverity
from futures_trading.processes import strategy_core
from futures_trading.processes import strategy_core_lifecycle as core_lifecycle
from futures_trading.processes import strategy_core_orders as core_orders
from futures_trading.processes.strategy_core_types import LiveRuntime
from futures_trading.trading.application.strategy.live import strategy_live_code_sandbox as strategy_live_code_sandbox
from futures_trading.trading.application.strategy.live import strategy_live_flush as strategy_live_flush
from futures_trading.trading.application.strategy.live import strategy_live_runtime as strategy_live_runtime
from futures_trading.trading.application.strategy.live.strategy_live_runtime import (
    LateFill,
    LiveRuntimeSpec,
)
from futures_trading.trading.application.strategy.live.strategy_live_service import LiveInstance

from ._strategy_live_core_support import (
    _FakeRuntime,
    _live,
    _OrderBus,
)

pytestmark = pytest.mark.asyncio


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

    async def fake_risk(rule: str, severity: str, instance_id: str | None, detail: dict[str, object]) -> None:
        risked.append((rule, severity, instance_id or "", detail))

    async def fake_flush(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(core_orders, "record_audit", fake_audit)
    monkeypatch.setattr(core_orders, "record_risk_event", fake_risk)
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
    await supervisor._consume_live_order_status(runtime, _live(), bus)
    assert [item[0] for item in audited] == ["strategy.late_fill_applied"]
    assert risked and risked[0][0] == "LATE_FILL_AFTER_INTENT_TERMINAL"
    assert risked[0][1] == RiskSeverity.HIGH
    assert audited[0][1]["delta"] == "0.5"
    # 同一批记录已 drain；再次消费空队列不重复写。
    await supervisor._consume_live_order_status(runtime, _live(), _OrderBus([]))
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
    """同一实例的并发 flush 必须串行（旧快照不得后写）。"""
    import asyncio

    from futures_trading.trading.application.strategy.live.strategy_live_runtime import (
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

    monkeypatch.setattr(strategy_live_flush, "database", _Db())
    monkeypatch.setattr(strategy_live_flush, "persist_events", slow_persist)
    monkeypatch.setattr(strategy_live_flush, "persist_intents", slow_persist)
    monkeypatch.setattr(strategy_live_flush, "persist_symbol_states", slow_persist)
    monkeypatch.setattr(strategy_live_flush, "persist_ownership", slow_persist)
    monkeypatch.setattr(strategy_live_flush, "persist_runtime_progress", slow_persist)

    async def no_cancel(*_args: object, **_kwargs: object) -> int:
        return 0

    # flush 内会收敛已终态 intent 的 outbox；本用例只需验证锁串行。
    monkeypatch.setattr(strategy_live_flush, "cancel_outbox_for_terminal_intents", no_cancel)
    monkeypatch.setattr(strategy_live_flush, "heartbeat", fake_heartbeat)
    supervisor = strategy_core.StrategySupervisor()
    await asyncio.gather(
        supervisor._flush_live(cast(LiveRuntime, _Runtime()), _live()),
        supervisor._flush_live(cast(LiveRuntime, _Runtime()), _live()),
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
        actor: str,  # noqa: ARG001 - Fake audit 回调对齐真实签名，actor 参数未被使用
        detail: dict[str, object],
    ) -> None:
        calls["audit"] = (action, detail)

    async def fake_risk(
        code: str,
        level: str,
        instance_id: str,
        detail: dict[str, object],  # noqa: ARG001 - Fake risk 回调对齐真实签名，detail 参数未被使用
    ) -> None:
        calls["risk"] = (code, level, instance_id)

    async def fake_event(
        instance_id: str,  # noqa: ARG001 - Fake event 回调对齐真实签名，instance_id 参数未被使用
        event_type: str,
        **kwargs: object,
    ) -> dict[str, object]:
        calls["event"] = (event_type, kwargs)
        return {}

    async def fake_status(
        instance_id: str,  # noqa: ARG001 - Fake status 回调对齐真实签名，instance_id 参数未被使用
        status: str,
        error: str | None = None,
    ) -> None:
        calls["status"] = (status, error)

    async def fake_delete(instance_id: str) -> None:
        calls["redis_deleted"] = instance_id

    monkeypatch.setattr(core_lifecycle, "log_message", fake_log)
    monkeypatch.setattr(core_lifecycle, "record_audit", fake_audit)
    monkeypatch.setattr(core_lifecycle, "record_risk_event", fake_risk)
    monkeypatch.setattr(core_lifecycle, "append_state_event", fake_event)
    monkeypatch.setattr(core_lifecycle, "set_instance_status", fake_status)
    monkeypatch.setattr(core_lifecycle, "delete_runtime_state", fake_delete)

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
    await strategy_core.StrategySupervisor()._stop_private_access(live, "SDK_PRIVATE_ACCESS: ctx._runtime", owner_id=1)
    assert calls["status"] == ("STOPPED", "SDK_PRIVATE_ACCESS: ctx._runtime")
    assert calls["audit"][0] == "strategy.sdk_private_access"
    assert calls["risk"][0] == "SDK_PRIVATE_ACCESS"
    assert calls["event"][0] == "STATE_INVALID"
    assert calls["redis_deleted"] == "si-private"
