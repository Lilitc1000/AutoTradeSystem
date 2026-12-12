"""W-MA-B：trade_gateway retained 会话与 Router 权限矩阵。

覆盖：
- A 有保护单、B 为 active：A 会话保留（不 stop，retained=True），B 正常 active；
- A 无任何 retained 敞口后进入 300s drain，超时才开始 stop；
- retained 会话拒绝 OPEN，平仓/平今/平昨等 reduce-only 放行；
- retained 会话不因非 active 跳过 resync/settlement（由会话字段与循环保证）。
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

from futures_trading.common.order_contract import Direction, Offset, PriceType
from futures_trading.common.order_dto import OrderCommand
from futures_trading.common.risk_severity import RiskSeverity
from futures_trading.common.types import Price, Quantity
from futures_trading.processes.trade_gateway import (
    INACTIVE_DRAIN_SECONDS,
    GatewaySession,
    TradeGateway,
    _AccountRouter,
)
from futures_trading.trading.infrastructure.ctp.ctp_session_profile import (
    trade_connection_allowed as _trade_connection_allowed,
)

pytestmark = pytest.mark.asyncio


class _StopGateway:
    def __init__(self) -> None:
        self.stopped = False

    async def stop(self) -> None:
        self.stopped = True


class _RecordingExecutor:
    def __init__(self, owner: object) -> None:
        self.owner = owner
        self.executed: list[OrderCommand] = []

    async def execute(self, command: OrderCommand) -> Any:
        self.executed.append(command)
        return {"accepted": True}


class _RetainedSession:
    """duck-typed 会话（仅覆盖 Router 需要的字段）。"""

    def __init__(self, account_id: int, *, retained: bool) -> None:
        self.account_id = account_id
        self.active = not retained
        self.retained = retained
        self.reconciled = True
        self.resync_complete = True
        self.epoch = 0
        self.gateway = None
        self.executor = _RecordingExecutor(self)


def _command(offset: Offset, *, account_id: int = 202) -> OrderCommand:
    return OrderCommand(
        instance_id="retained-i1",
        contract="rb2510",
        symbol="rb",
        direction=Direction.LONG,
        offset=offset,
        quantity=Quantity(Decimal("1")),
        price_type=PriceType.LIMIT,
        limit_price=Price(Decimal("3500")),
        account_id=account_id,
    )


def _session(account_id: int, *, active: bool) -> GatewaySession:
    fake = _StopGateway()
    return GatewaySession(
        account_id=account_id,
        owner_id=1,
        user_id=f"u-{account_id}",
        gateway=fake,
        executor=None,
        active=active,
        retained=not active,
        resync_complete=True,
    )


async def _noop_audit(*_args: Any, **_kwargs: Any) -> None:
    return None


async def test_active_b_and_retained_a_keeps_a_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway = TradeGateway([], dry_run=True)
    monkeypatch.setattr(gateway, "_audit_account_runtime", _noop_audit)
    # 固定到工作日日盘窗口内（周五 10:00），避免测试运行时刻落在窗口外时
    # _sync_sessions 停止 worker；窗口规则本身不变。
    window_moment = datetime(2026, 11, 20, 10, 0)
    monkeypatch.setattr(
        "futures_trading.processes.trade_gateway.trade_connection_allowed",
        lambda profile, now=None: _trade_connection_allowed(profile, now or window_moment),
    )
    session_a = _session(202, active=True)
    session_a.resync_complete = True
    session_b = _session(201, active=True)
    session_b.resync_complete = True
    sessions = {201: session_b, 202: session_a}

    async def runtime_configs() -> list[dict[str, Any]]:
        return [
            {"account_id": 201, "is_active": True, "retained_reasons": ["ACTIVE"]},
            {
                "account_id": 202,
                "is_active": False,
                "retained_reasons": ["PROTECTIVE"],
            },
        ]

    monkeypatch.setattr(gateway, "_active_configs", runtime_configs)
    try:
        await gateway._sync_sessions(sessions, {}, lambda _c: None, object())  # type: ignore[arg-type]  # 测试用 object() 占位传给 gateway._sync_sessions，真实签名要求具体类型
        assert 202 in sessions
        assert session_a.active is False
        assert session_a.retained is True
        assert session_a.retained_reasons == ("PROTECTIVE",)
        assert session_a.deactivated_at is None
        assert session_a.gateway.stopped is False
        assert session_b.active is True
        assert session_b.retained is False
    finally:
        gateway._quote_redis.close()


async def test_retained_account_drains_after_exposure_clears(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway = TradeGateway([], dry_run=True)
    monkeypatch.setattr(gateway, "_audit_account_runtime", _noop_audit)
    session_a = _session(202, active=False)
    session_a.retained = True
    session_a.retained_reasons = ("PROTECTIVE",)
    session_b = _session(201, active=True)
    sessions = {201: session_b, 202: session_a}

    async def only_active_b() -> list[dict[str, Any]]:
        return [{"account_id": 201, "is_active": True, "retained_reasons": ["ACTIVE"]}]

    monkeypatch.setattr(gateway, "_active_configs", only_active_b)
    try:
        await gateway._sync_sessions(sessions, {}, lambda _c: None, object())  # type: ignore[arg-type]  # 测试用 object() 占位传给 gateway._sync_sessions，真实签名要求具体类型
        # 敞口清零：开始 300s 延迟回报窗口，但本轮不 stop。
        assert 202 in sessions
        assert session_a.retained is False
        assert session_a.active is False
        assert session_a.deactivated_at is not None
        assert session_a.gateway.stopped is False

        session_a.deactivated_at = asyncio.get_running_loop().time() - INACTIVE_DRAIN_SECONDS - 1
        await gateway._sync_sessions(sessions, {}, lambda _c: None, object())  # type: ignore[arg-type]  # 测试用 object() 占位传给 gateway._sync_sessions，真实签名要求具体类型
        assert 202 not in sessions
        assert session_a.gateway.stopped is True
    finally:
        gateway._quote_redis.close()


async def test_retained_session_rejects_open_and_allows_reduce_only() -> None:
    session = _RetainedSession(202, retained=True)
    prepared: list[str] = []

    async def prepare(symbol: str, _account_id: int | None = None) -> None:
        prepared.append(symbol)

    router = _AccountRouter({202: session}, prepare)

    with pytest.raises(RuntimeError, match="retained"):
        await router.execute(_command(Offset.OPEN))

    for offset in (Offset.CLOSE, Offset.CLOSE_TODAY, Offset.CLOSE_YESTERDAY):
        await router.execute(_command(offset))

    assert [str(item.offset) for item in session.executor.executed] == [
        "CLOSE",
        "CLOSE_TODAY",
        "CLOSE_YESTERDAY",
    ]
    assert prepared == ["rb", "rb", "rb"]
    # 撤单与减仓共用 reduce_only 门控：retained 会话必须放行。
    assert router._session_for(202, reduce_only=True) is session


async def test_non_retained_inactive_session_rejects_all_orders() -> None:
    session = _RetainedSession(202, retained=False)
    session.active = False
    router = _AccountRouter({202: session}, lambda _s, _a=None: asyncio.sleep(0))

    with pytest.raises(RuntimeError, match="已停用"):
        await router.execute(_command(Offset.CLOSE))
    assert session.executor.executed == []


async def test_gateway_session_defaults_are_active_not_retained() -> None:
    """新会话默认 active；retained 必须显式由运行态判定写入。"""
    session = GatewaySession(
        account_id=1,
        owner_id=None,
        user_id="u",
        gateway=None,
        executor=None,
    )
    assert session.active is True
    assert session.retained is False
    assert session.retained_reasons == ()
    assert session.retained_since is None


async def test_runtime_config_failure_keeps_existing_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """INV-MA-5：运行态判定失败时不得把现有会话当成“无账号”关闭。"""
    gateway = TradeGateway([], dry_run=True)
    session = _session(202, active=True)
    sessions = {202: session}

    async def broken() -> list[dict[str, Any]]:
        raise RuntimeError("account runtime unavailable")

    monkeypatch.setattr(gateway, "_active_configs", broken)
    try:
        await gateway._sync_sessions(sessions, {}, lambda _c: None, object())  # type: ignore[arg-type]  # 测试用 object() 占位传给 gateway._sync_sessions，真实签名要求具体类型
        assert 202 in sessions
        assert session.gateway.stopped is False
        assert session.active is True
    finally:
        gateway._quote_redis.close()


async def _run_hard_close(
    monkeypatch: pytest.MonkeyPatch, *, snapshot: Any
) -> tuple[list[tuple[str, dict[str, Any]]], list[tuple[str, dict[str, Any]]], list[int], bool]:
    gateway = TradeGateway([], dry_run=True)
    session = _session(202, active=False)
    session.retained = True
    sessions = {202: session}
    risks: list[tuple[str, dict[str, Any]]] = []
    audits: list[tuple[str, dict[str, Any]]] = []
    cancelled: list[int] = []

    async def runtime_configs() -> list[dict[str, Any]]:
        gateway._runtime_snapshot = snapshot
        return []

    async def fake_risk(rule: str, detail: dict[str, Any], *, severity: str = RiskSeverity.HIGH) -> None:
        risks.append((rule, {**detail, "severity": severity}))

    async def fake_audit(account_id: int, action: str, detail: dict[str, Any]) -> None:
        audits.append((action, {"account_id": account_id, **detail}))

    async def fake_cancel(account_id: int) -> None:
        cancelled.append(account_id)

    monkeypatch.setattr(gateway, "_active_configs", runtime_configs)
    monkeypatch.setattr(gateway, "_persist_risk_event", fake_risk)
    monkeypatch.setattr(gateway, "_audit_account_runtime", fake_audit)
    monkeypatch.setattr(gateway, "_cancel_account_pending", fake_cancel)
    try:
        await gateway._sync_sessions(sessions, {}, lambda _c: None, object())  # type: ignore[arg-type]  # 测试用 object() 占位传给 gateway._sync_sessions，真实签名要求具体类型
        return risks, audits, cancelled, session.gateway.stopped
    finally:
        gateway._quote_redis.close()


async def test_disabled_owner_session_is_hard_closed_without_drain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """disabled owner 立即关闭 retained 会话，不进入 300s drain。"""
    snapshot = SimpleNamespace(disabled_ids=(202,), known_ids=(201, 202))
    risks, audits, cancelled, stopped = await _run_hard_close(monkeypatch, snapshot=snapshot)
    assert stopped is True
    assert cancelled == [202]
    assert [rule for rule, _ in risks] == ["ACCOUNT_RETAINED_HARD_CLOSED"]
    assert risks[0][1]["reason"] == "OWNER_DISABLED"
    assert [action for action, _ in audits] == ["account.hard_closed"]


async def test_deleted_account_session_is_hard_closed_without_drain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """账号已从 trade_accounts 删除：立即关闭，不等待延迟回报窗口。"""
    snapshot = SimpleNamespace(disabled_ids=(), known_ids=(201,))
    risks, _audits, cancelled, stopped = await _run_hard_close(monkeypatch, snapshot=snapshot)
    assert stopped is True
    assert cancelled == [202]
    assert risks[0][1]["reason"] == "ACCOUNT_DELETED"
