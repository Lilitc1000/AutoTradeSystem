"""strategy_core：重启恢复期 ownership 收敛与只减仓。"""

from __future__ import annotations

import pytest

from futures_trading.processes import strategy_core
from futures_trading.processes import strategy_core_state as core_state
from futures_trading.trading.application.strategy.live import strategy_live_code_sandbox as strategy_live_code_sandbox
from futures_trading.trading.application.strategy.live import strategy_live_flush as strategy_live_flush
from futures_trading.trading.application.strategy.live import strategy_live_runtime as strategy_live_runtime

from ._strategy_live_core_support import (
    _FakeDatabase,
    _live,
    _recovering_runtime,
)

pytestmark = pytest.mark.asyncio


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

    monkeypatch.setattr(core_state, "database", _FakeDatabase())
    monkeypatch.setattr(core_state, "evaluate_ownership_consistency", fake_consistency)

    diffs = await strategy_core.StrategySupervisor()._recovery_ownership_diffs(_live())

    assert calls == [("si-live-loop", 7)]
    assert diffs == ["ag/ag2702/LONG: ownership=1 broker=2"]


async def test_recovery_diff_keeps_reduce_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """重启发现 ownership 1 vs 柜台 2：保持恢复保护期，不放行新开仓。"""
    from futures_trading.trading.application.strategy.live.strategy_live_recovery import (
        IntentRecoveryReport,
    )

    async def fake_recover(*_args: object, **_kwargs: object) -> IntentRecoveryReport:
        return IntentRecoveryReport()

    async def fake_diffs(_live_instance: object) -> list[str]:
        return ["ag/ag2702/LONG: ownership=1 broker=2"]

    async def fake_flush(*_args: object, **_kwargs: object) -> set[str]:
        return set()

    monkeypatch.setattr(core_state, "database", _FakeDatabase())
    monkeypatch.setattr(core_state, "recover_instance_intents", fake_recover)
    supervisor = strategy_core.StrategySupervisor()
    monkeypatch.setattr(supervisor, "_recovery_ownership_diffs", fake_diffs)
    monkeypatch.setattr(supervisor, "_flush_live", fake_flush)
    runtime = _recovering_runtime()

    await supervisor._retry_live_recovery(runtime, _live())

    assert runtime.recovering is True


async def test_recovery_completes_only_when_consistent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """订单收敛且 ownership↔柜台一致后才解除恢复保护期（只一次）。"""
    from futures_trading.trading.application.strategy.live.strategy_live_recovery import (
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

    monkeypatch.setattr(core_state, "database", _FakeDatabase())
    monkeypatch.setattr(core_state, "recover_instance_intents", fake_recover)
    monkeypatch.setattr(core_state, "record_audit", fake_audit)
    monkeypatch.setattr(core_state, "log_message", fake_log)
    supervisor = strategy_core.StrategySupervisor()
    monkeypatch.setattr(supervisor, "_recovery_ownership_diffs", fake_diffs)
    monkeypatch.setattr(supervisor, "_flush_live", fake_flush)
    runtime = _recovering_runtime()

    await supervisor._retry_live_recovery(runtime, _live())

    assert runtime.recovering is False
    assert audits == ["strategy.recovery_completed"]
