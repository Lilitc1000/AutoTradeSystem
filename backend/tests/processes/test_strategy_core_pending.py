"""F-82 A1-6b：父进程 PENDING 先落库后发布 / DB 失败不 publish。"""

from __future__ import annotations

import pytest

from futures_trading.common.errors import ValidationError
from futures_trading.processes import strategy_core

pytestmark = pytest.mark.asyncio


class FakeSandbox:
    def __init__(self, messages: list[dict[str, object]]) -> None:
        self._messages = messages

    async def messages(self):
        for message in self._messages:
            yield message


class FakeBus:
    def __init__(self, events: list[str] | None = None) -> None:
        self.published: list[dict[str, object]] = []
        self.outcomes: list[dict[str, object]] = []
        self.scoped: list[tuple[str, dict[str, object]]] = []
        self.events = events if events is not None else []

    async def publish_order_command(self, payload: dict[str, object]) -> None:
        self.events.append("publish")
        self.published.append(payload)

    async def publish_outcome(self, payload: dict[str, object]) -> None:
        self.outcomes.append(payload)

    async def publish(self, channel: str, payload: dict[str, object]) -> None:
        self.scoped.append((channel, payload))


def _patch_account(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_ensure(*, instance_id, owner_id, runtime_account_id):  # noqa: ANN001, ARG001
        return runtime_account_id

    monkeypatch.setattr(strategy_core, "ensure_runtime_account", fake_ensure)


def _patch_side_effects(monkeypatch: pytest.MonkeyPatch) -> tuple[list, list, list, list]:
    status_calls: list[tuple] = []
    audit_calls: list[tuple] = []
    risk_calls: list[tuple] = []
    log_calls: list[tuple] = []

    async def fake_status(instance_id: str, status: str, error: str | None = None) -> None:
        status_calls.append((instance_id, status, error))

    async def fake_audit(action: str, actor: str, detail: dict) -> None:
        audit_calls.append((action, actor, detail))

    async def fake_risk(rule: str, severity: str, instance_id: str | None, detail: dict) -> None:
        risk_calls.append((rule, severity, instance_id, detail))

    async def fake_log(
        instance_id: str,
        message: str,
        level: str = "INFO",
        ts=None,  # noqa: ANN001, ARG001
    ) -> None:
        log_calls.append((instance_id, message, level))

    monkeypatch.setattr(strategy_core, "set_instance_status", fake_status)
    monkeypatch.setattr(strategy_core, "record_audit", fake_audit)
    monkeypatch.setattr(strategy_core, "record_risk_event", fake_risk)
    monkeypatch.setattr(strategy_core, "log_message", fake_log)
    return status_calls, audit_calls, risk_calls, log_calls


def _patch_db(
    monkeypatch: pytest.MonkeyPatch,
    events: list[str],
    *,
    transitions: list[dict] | None = None,
    failure: Exception | None = None,
    save_failure: Exception | None = None,
) -> None:
    async def fake_apply(instance_id, ops, **kwargs):  # noqa: ANN001, ARG001
        events.append("pending_db")
        if failure is not None:
            raise failure
        return list(transitions or [])

    async def fake_save(*args, **kwargs):  # noqa: ANN002, ANN003, ARG001
        events.append("state_db")
        if save_failure is not None:
            raise save_failure

    async def fake_executed(items):  # noqa: ANN001, ARG001
        events.append("executed")

    monkeypatch.setattr(strategy_core, "apply_pending_ops", fake_apply)
    monkeypatch.setattr(strategy_core, "save_state", fake_save)
    monkeypatch.setattr(strategy_core, "mark_pending_executed", fake_executed)
    # B-015：用户实例一律绑定账号；账号校验单独由 account_binding 测试覆盖。
    async def fake_account_check(*args, **kwargs):  # noqa: ANN002, ANN003, ARG001
        return None

    monkeypatch.setattr(
        strategy_core.StrategySupervisor, "_ensure_account_unchanged", fake_account_check
    )


async def test_pending_state_is_committed_before_orders_are_published(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    _patch_side_effects(monkeypatch)
    _patch_db(
        monkeypatch,
        events,
        transitions=[
            {
                "pending_id": "pnd-1",
                "status": "EXECUTING",
                "applied": True,
                "order_ids": ["BUS-000001"],
                "account_id": 101,
            }
        ],
    )
    bus = FakeBus(events)
    sandbox = FakeSandbox(
        [
            {
                "type": "event",
                "orders": [{"order_id": "BUS-000001", "contract": "rb2510"}],
                "pending_ops": [
                    {
                        "op": "transition",
                        "pending_id": "pnd-1",
                        "status": "EXECUTING",
                        "order_ids": ["BUS-000001"],
                    }
                ],
                "state": {"entered": True},
            }
        ]
    )
    await strategy_core.StrategySupervisor()._consume_worker(
        sandbox,
        "si-pending",
        bus,
        False,
        owner_id=1,
        runtime_account_id=101,
    )
    assert events == ["pending_db", "state_db", "publish", "executed"]
    assert [item["order_id"] for item in bus.published] == ["BUS-000001"]
    assert bus.published[0]["account_id"] == 101


async def test_pending_db_failure_skips_publish_and_marks_recovering(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    status_calls, audit_calls, risk_calls, _log_calls = _patch_side_effects(monkeypatch)
    _patch_db(monkeypatch, events, failure=RuntimeError("db down"))
    bus = FakeBus(events)
    sandbox = FakeSandbox(
        [
            {
                "type": "event",
                "orders": [{"order_id": "BUS-000001", "contract": "rb2510"}],
                "pending_ops": [
                    {
                        "op": "transition",
                        "pending_id": "pnd-1",
                        "status": "EXECUTING",
                        "order_ids": ["BUS-000001"],
                    }
                ],
            }
        ]
    )
    with pytest.raises(RuntimeError, match="db down"):
        await strategy_core.StrategySupervisor()._consume_worker(
            sandbox,
            "si-pending",
            bus,
            False,
            owner_id=1,
            runtime_account_id=101,
        )
    assert bus.published == []
    assert status_calls[-1][1] == "RECOVERING"
    assert risk_calls[0][0] == strategy_core.RISK_PENDING_STORE_UNAVAILABLE
    assert risk_calls[0][1] == "P1"
    assert risk_calls[0][2] == "si-pending"
    assert any(action == "strategy.pending_store_unavailable" for action, *_ in audit_calls)


async def test_stale_transition_drops_its_orders_but_publishes_others(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    _patch_side_effects(monkeypatch)
    _patch_db(
        monkeypatch,
        events,
        transitions=[
            {
                "pending_id": "pnd-1",
                "status": "EXECUTING",
                "applied": False,
                "order_ids": ["BUS-000001"],
            }
        ],
    )
    bus = FakeBus(events)
    sandbox = FakeSandbox(
        [
            {
                "type": "event",
                "orders": [
                    {"order_id": "BUS-000001", "contract": "rb2510"},
                    {"order_id": "BUS-000002", "contract": "rb2510"},
                ],
                "pending_ops": [
                    {
                        "op": "transition",
                        "pending_id": "pnd-1",
                        "status": "EXECUTING",
                        "order_ids": ["BUS-000001"],
                    }
                ],
            }
        ]
    )
    await strategy_core.StrategySupervisor()._consume_worker(
        sandbox,
        "si-pending",
        bus,
        False,
        owner_id=1,
        runtime_account_id=101,
    )
    assert [item["order_id"] for item in bus.published] == ["BUS-000002"]


async def test_create_pending_is_persisted_without_publishing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    _patch_side_effects(monkeypatch)
    _patch_db(monkeypatch, events, transitions=[])
    bus = FakeBus(events)
    sandbox = FakeSandbox(
        [
            {
                "type": "event",
                "pending_ops": [
                    {
                        "op": "create",
                        "pending": {
                            "pending_id": "pnd-1",
                            "signal_id": "sig-1",
                            "symbol": "rb",
                            "contract": "rb2510",
                            "interval_minutes": 15,
                            "direction": "LONG",
                            "signal_ts": "2026-01-05T14:45:00",
                            "signal_bar_close": "3500",
                            "gap_atr_mult": "1",
                            "gap_pct": "0.005",
                        },
                    }
                ],
                "state": {},
            }
        ]
    )
    await strategy_core.StrategySupervisor()._consume_worker(
        sandbox,
        "si-pending",
        bus,
        False,
        owner_id=1,
        runtime_account_id=101,
    )
    assert events == ["pending_db", "state_db"]
    assert bus.published == []


class _CapturingSandbox:
    """只捕获 init payload，messages 立即结束（装配测试用）。"""

    instances: list[_CapturingSandbox] = []

    def __init__(self, **_kwargs: object) -> None:
        self.init_payload: dict[str, object] | None = None
        _CapturingSandbox.instances.append(self)

    async def start(self, payload: dict[str, object]) -> None:
        self.init_payload = dict(payload)

    async def messages(self):
        if False:  # pragma: no cover - 保持 async generator 形态
            yield {}
        return

    async def stop(self) -> None:
        return

    async def close(self) -> None:
        return


async def test_run_instance_injects_pending_and_gap_limits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """启动装配：DB 中 PENDING 与品种 gap 阈值必须注入沙箱 init。"""
    _CapturingSandbox.instances = []
    _patch_side_effects(monkeypatch)

    async def fake_resolve(**kwargs):  # noqa: ANN003, ARG001
        return 101

    async def fake_payload(instance_id: str, *, account_id: int | None = None):  # noqa: ARG001
        return {
            "instance_id": instance_id,
            "owner_id": 1,
            "account_id": 101,
            "execution_environment": "SIM",
            "status": "STARTING",
            "subscriptions": [{"symbol": "rb", "interval": "15m"}],
            "strategy_version_pk": 7,
            "code": "",
            "params": {},
            "capital_slice": "1000000",
            "slice_peak": "1000000",
            "daily_pnl": "0",
            "state": {},
            "positions": [],
        }

    async def fake_pending(instance_id: str, *, account_id: int | None = None) -> list[dict]:  # noqa: ARG001
        assert account_id == 101
        return [
            {
                "pending_id": "pnd-1",
                "signal_id": "sig-1",
                "symbol": "rb",
                "contract": "rb2510",
                "interval_minutes": 15,
                "direction": "LONG",
                "signal_ts": "2026-01-05T14:45:00",
                "signal_bar_close": "3500",
                "gap_atr_mult": "1",
                "gap_pct": "0.005",
            }
        ]

    async def fake_gap_limits(symbols: list[str]) -> dict[str, dict]:  # noqa: ARG001
        return {"rb": {"atr_mult": "1.5", "pct": "0.008"}}

    async def noop(*args, **kwargs):  # noqa: ANN002, ANN003, ARG001
        return None

    cleanup_calls: list[tuple[str, str | None]] = []

    async def fake_expire(*, instance_id: str | None = None) -> list[dict]:
        cleanup_calls.append(("expire", instance_id))
        return []

    async def fake_cancel(*, instance_id: str | None = None) -> list[dict]:
        cleanup_calls.append(("cancel", instance_id))
        return []

    monkeypatch.setattr(strategy_core, "resolve_runtime_account", fake_resolve)
    monkeypatch.setattr(strategy_core, "load_runtime_payload", fake_payload)
    monkeypatch.setattr(strategy_core, "load_pending_for_instance", fake_pending)
    monkeypatch.setattr(strategy_core, "load_instrument_gap_limits", fake_gap_limits)
    monkeypatch.setattr(strategy_core, "expire_pending", fake_expire)
    monkeypatch.setattr(strategy_core, "cancel_inactive_pending", fake_cancel)
    def fake_load_bars(*args, **kwargs):  # noqa: ANN002, ANN003, ARG001
        return []

    monkeypatch.setattr(strategy_core, "load_bars", fake_load_bars)
    monkeypatch.setattr(strategy_core, "SandboxProcess", _CapturingSandbox)
    monkeypatch.setattr(strategy_core.StrategySupervisor, "_consume_bars", noop)
    monkeypatch.setattr(strategy_core.StrategySupervisor, "_monitor", noop)
    monkeypatch.setattr(strategy_core.StrategySupervisor, "_watchdog", noop)

    await strategy_core.StrategySupervisor()._run_instance("si-pending")

    assert _CapturingSandbox.instances
    init = _CapturingSandbox.instances[0].init_payload
    assert init is not None
    assert init["pending"][0]["pending_id"] == "pnd-1"
    assert init["gap_limits"] == {"rb": {"atr_mult": "1.5", "pct": "0.008"}}
    assert init["account_id"] == 101
    # A1-6c：启动前必须先清理过期/失权 PENDING，再加载注入。
    assert cleanup_calls == [("expire", "si-pending"), ("cancel", "si-pending")]


async def test_state_save_failure_does_not_block_pending_publish(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """EXECUTING 已落库后 save_state 失败不得阻断订单发布（否则意图卡死）。"""
    events: list[str] = []
    _status_calls, _audit_calls, risk_calls, _log_calls = _patch_side_effects(monkeypatch)
    _patch_db(
        monkeypatch,
        events,
        transitions=[
            {
                "pending_id": "pnd-1",
                "status": "EXECUTING",
                "applied": True,
                "order_ids": ["BUS-000001"],
                "account_id": 101,
            }
        ],
        save_failure=RuntimeError("state db down"),
    )
    bus = FakeBus(events)
    sandbox = FakeSandbox(
        [
            {
                "type": "event",
                "orders": [{"order_id": "BUS-000001", "contract": "rb2510"}],
                "pending_ops": [
                    {
                        "op": "transition",
                        "pending_id": "pnd-1",
                        "status": "EXECUTING",
                        "order_ids": ["BUS-000001"],
                    }
                ],
                "state": {"entered": True},
            }
        ]
    )
    await strategy_core.StrategySupervisor()._consume_worker(
        sandbox,
        "si-pending",
        bus,
        False,
        owner_id=1,
        runtime_account_id=101,
    )
    assert events == ["pending_db", "state_db", "publish", "executed"]
    assert [item["order_id"] for item in bus.published] == ["BUS-000001"]
    assert risk_calls[0][0] == strategy_core.PENDING_STATE_SAVE_FAILED
    assert risk_calls[0][1] == "P1"


async def test_pending_order_account_mismatch_blocks_publish(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """停机换账号后重启：PENDING 快照账号 A 与运行期 B 不一致 → 不 publish。"""
    events: list[str] = []
    _status_calls, audit_calls, risk_calls, _log_calls = _patch_side_effects(monkeypatch)
    _patch_db(
        monkeypatch,
        events,
        transitions=[
            {
                "pending_id": "pnd-1",
                "status": "EXECUTING",
                "applied": True,
                "order_ids": ["BUS-000001"],
                "account_id": 101,
            }
        ],
    )
    bus = FakeBus(events)

    async def no_account_check(*args, **kwargs):  # noqa: ANN002, ANN003, ARG001
        return None

    monkeypatch.setattr(
        strategy_core.StrategySupervisor, "_ensure_account_unchanged", no_account_check
    )
    sandbox = FakeSandbox(
        [
            {
                "type": "event",
                "orders": [{"order_id": "BUS-000001", "contract": "rb2510"}],
                "pending_ops": [
                    {
                        "op": "transition",
                        "pending_id": "pnd-1",
                        "status": "EXECUTING",
                        "order_ids": ["BUS-000001"],
                    }
                ],
            }
        ]
    )
    await strategy_core.StrategySupervisor()._consume_worker(
        sandbox,
        "si-pending",
        bus,
        False,
        owner_id=1,
        runtime_account_id=202,
    )
    assert bus.published == []
    mismatch = [item for item in risk_calls if item[0] == strategy_core.RISK_PENDING_ACCOUNT_MISMATCH]
    assert mismatch
    assert mismatch[0][1] == "P1"
    assert mismatch[0][3]["pending_account_id"] == 101
    assert mismatch[0][3]["runtime_account_id"] == 202
    assert any(action == "strategy.pending_account_mismatch" for action, *_ in audit_calls)


async def test_state_save_validation_error_stops_before_publish(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """实例已删除（ValidationError）：不再 publish / 继续消费（fail-closed）。"""
    events: list[str] = []
    _patch_side_effects(monkeypatch)
    _patch_db(
        monkeypatch,
        events,
        transitions=[
            {
                "pending_id": "pnd-1",
                "status": "EXECUTING",
                "applied": True,
                "order_ids": ["BUS-000001"],
                "account_id": 101,
            }
        ],
        save_failure=ValidationError("策略实例不存在"),
    )
    bus = FakeBus(events)
    sandbox = FakeSandbox(
        [
            {
                "type": "event",
                "orders": [{"order_id": "BUS-000001", "contract": "rb2510"}],
                "pending_ops": [
                    {
                        "op": "transition",
                        "pending_id": "pnd-1",
                        "status": "EXECUTING",
                        "order_ids": ["BUS-000001"],
                    }
                ],
                "state": {"entered": True},
            }
        ]
    )
    await strategy_core.StrategySupervisor()._consume_worker(
        sandbox,
        "si-pending",
        bus,
        False,
        owner_id=1,
        runtime_account_id=101,
    )
    assert events == ["pending_db", "state_db"]
    assert bus.published == []


async def test_maintain_pending_expires_then_cancels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A1-6c 巡检：每轮先过期清理，再取消失权/停机实例的 PENDING。"""
    calls: list[str] = []

    async def fake_expire(*args, **kwargs):  # noqa: ANN002, ANN003, ARG001
        calls.append("expire")
        return [{"pending_id": "pnd-old"}]

    async def fake_cancel(*args, **kwargs):  # noqa: ANN002, ANN003, ARG001
        calls.append("cancel")
        return []

    monkeypatch.setattr(strategy_core, "expire_pending", fake_expire)
    monkeypatch.setattr(strategy_core, "cancel_inactive_pending", fake_cancel)
    _patch_side_effects(monkeypatch)

    await strategy_core.StrategySupervisor()._maintain_pending()
    assert calls == ["expire", "cancel"]


async def test_pending_maintenance_loop_survives_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """单次维护失败不得杀死 supervisor；下一轮继续执行。"""
    supervisor = strategy_core.StrategySupervisor()
    calls: list[str] = []

    async def fake_maintain() -> None:
        calls.append("run")
        if len(calls) == 1:
            raise RuntimeError("db down")
        supervisor._stop.set()  # noqa: SLF001 - 测试终止循环

    async def fake_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(supervisor, "_maintain_pending", fake_maintain)
    monkeypatch.setattr(strategy_core.asyncio, "sleep", fake_sleep)
    _patch_side_effects(monkeypatch)

    await supervisor._pending_maintenance_loop()
    assert calls == ["run", "run"]


async def test_signal_outcome_carries_owner_and_dual_writes_scoped_channel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F-11：signal.outcome 补实例 owner_id，并双写 owner 作用域频道。"""
    _patch_side_effects(monkeypatch)
    _patch_account(monkeypatch)
    bus = FakeBus()
    sandbox = FakeSandbox(
        [{"type": "event", "outcomes": [{"instance_id": "si-out", "status": "EXECUTED"}]}]
    )
    await strategy_core.StrategySupervisor()._consume_worker(
        sandbox,
        "si-out",
        bus,
        False,
        owner_id=42,
        runtime_account_id=101,
    )
    expected = {"instance_id": "si-out", "status": "EXECUTED", "owner_id": 42}
    assert bus.outcomes == [expected]  # 全局频道保留给内部消费者
    assert bus.scoped == [("signal.outcome.owner.42", expected)]


async def test_signal_outcome_without_owner_only_publishes_global(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """历史实例 owner 为空：只发全局，不猜测归属、不发作域频道。"""
    _patch_side_effects(monkeypatch)
    _patch_account(monkeypatch)
    bus = FakeBus()
    sandbox = FakeSandbox(
        [{"type": "event", "outcomes": [{"instance_id": "si-legacy", "status": "REJECTED"}]}]
    )
    await strategy_core.StrategySupervisor()._consume_worker(
        sandbox,
        "si-legacy",
        bus,
        False,
        owner_id=None,
        runtime_account_id=101,
    )
    assert bus.outcomes == [{"instance_id": "si-legacy", "status": "REJECTED"}]
    assert bus.scoped == []
