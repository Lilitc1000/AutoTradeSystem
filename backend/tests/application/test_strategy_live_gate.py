"""LIVE 门禁（环境/权限/能力/行情/交易会话）。

覆盖：

- 能力门禁默认 PASS；显式空/FAIL 才 fail-closed；
- 账号归属/权限/环境声明/能力任一不满足都拒绝启动；
- SIM 不受能力/CTP 行情门禁影响；
- 对账键/同源快照 → 不可执行原因（不把缺失当健康）。
"""

from __future__ import annotations

import json
from datetime import datetime
from decimal import Decimal

import pytest

from futures_trading.common.settings import Settings, settings
from futures_trading.trading.application.strategy.live import strategy_live_gate as strategy_live_gate
from futures_trading.trading.application.strategy.live.strategy_live_gate import (
    CODE_ACCOUNT_ENV_UNKNOWN,
    CODE_ACCOUNT_OWNER_MISMATCH,
    CODE_CAPABILITY_UNAVAILABLE,
    CODE_ENV_MISMATCH,
    CODE_PERMISSION_LIVE_DISABLED,
    CODE_PERMISSION_USER_DISABLED,
    evaluate_live_gate,
    live_capability_passed,
    reconcile_payload_blocked,
)
from futures_trading.trading.application.strategy.live.strategy_live_runtime import (
    LiveRuntimeSpec,
)
from futures_trading.trading.application.strategy.live.strategy_live_service import LiveInstance
from futures_trading.trading.infrastructure.market_data.quote_reader import (
    QuoteQuality,
    QuoteSnapshot,
    QuoteUnavailableReason,
)
from futures_trading.trading.infrastructure.persistence.models import (
    TradeAccount,
    WebUser,
)

pytestmark = pytest.mark.asyncio


def _spec(instance_id: str = "si-gate") -> LiveRuntimeSpec:
    return LiveRuntimeSpec(
        instance_id=instance_id,
        kind="IR",
        plan={"schema_version": 1, "source": "form_generated"},
        plan_hash="plan",
        runtime_config={"universe": {"symbols": ["rb"]}},
        ir={"schema_version": 1},
        account_id=7,
    )


def _live(environment: str = "LIVE", owner_id: int = 1) -> LiveInstance:
    return LiveInstance(
        instance_id="si-gate",
        owner_id=owner_id,
        account_id=7,
        environment=environment,
        status="RUNNING",
        spec=_spec(),
        symbols=("rb",),
        evaluation_timeframes=("15m",),
        execution_timeframe="1m",
        capital_slice=Decimal("1000000"),
    )


@pytest.fixture
async def gate_db(db, monkeypatch: pytest.MonkeyPatch):
    """真实 PG：写入 owner/账号，注入 gate.database。"""
    monkeypatch.setattr(strategy_live_gate, "database", db)
    async with db.session() as session:
        owner = WebUser(
            id=1,
            username="gate-owner",
            password_hash="x",
            role="user",
            status="active",
            live_enabled=True,
        )
        account = TradeAccount(
            id=7,
            owner_id=1,
            name="gate-account",
            broker_id="9999",
            environment="LIVE",
            ctp_session_profile="STANDARD",
            user_id="gate-user",
            encrypted_password="enc",
            encrypted_auth_code="enc",
            md_front="tcp://127.0.0.1:1",
            trade_front="tcp://127.0.0.1:2",
            is_active=True,
        )
        session.add(owner)
    async with db.session() as session:
        session.add(account)
    return db


async def test_capability_default_is_pass() -> None:
    """2026-11-24 用户决定：LIVE 能力门禁默认开启，不靠部署时记得加 env。"""
    assert Settings.model_fields["live_execution_capability"].default == "PASS"


async def test_capability_rejects_explicit_disable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "live_execution_capability", "")
    assert live_capability_passed() is False
    monkeypatch.setattr(settings, "live_execution_capability", "FAIL")
    assert live_capability_passed() is False
    monkeypatch.setattr(settings, "live_execution_capability", " pass ")
    assert live_capability_passed() is True


async def test_reconcile_payload_blocked_is_fail_closed() -> None:
    assert reconcile_payload_blocked(None) == "RECONCILE_STATUS_INVALID"
    assert reconcile_payload_blocked({}) == "RECONCILE_STATUS_INVALID"
    assert reconcile_payload_blocked({"ok": True, "block": False}) is None
    blocked = reconcile_payload_blocked(
        {"ok": False, "block": True, "error_class": "QUERY_UNAVAILABLE", "error": "timeout"}
    )
    assert blocked is not None
    assert blocked.startswith("RECONCILE_BLOCKED:QUERY_UNAVAILABLE")


def _snapshot(quality: QuoteQuality, reason: QuoteUnavailableReason | None) -> QuoteSnapshot:
    return QuoteSnapshot(
        account_id=7,
        environment="LIVE",
        symbol="rb",
        contract="rb2701",
        ts=datetime(2026, 1, 5, 9, 0),
        last=Decimal("3500"),
        quality=quality,
        reason=reason,
    )


async def test_quote_gate_is_skipped_for_sim() -> None:
    assert (
        await strategy_live_gate.live_quote_unavailable_reason(
            environment="SIM",
            account_id=7,
            symbol="rb",
            contract="rb2701",
        )
        is None
    )


async def test_quote_gate_requires_executable_live_quote() -> None:
    class _Reader:
        def __init__(self, snapshot: QuoteSnapshot) -> None:
            self.snapshot = snapshot

        async def read_async(self, **_kwargs: object) -> QuoteSnapshot:
            return self.snapshot

    unavailable = _snapshot(QuoteQuality.UNAVAILABLE, QuoteUnavailableReason.CTP_SESSION_NOT_READY)
    assert (
        await strategy_live_gate.live_quote_unavailable_reason(
            environment="LIVE",
            account_id=7,
            symbol="rb",
            contract="rb2701",
            reader=_Reader(unavailable),  # type: ignore[arg-type]  # 测试 _Reader fake 与行情读取协议签名不符
        )
        == "unavailable:CTP_SESSION_NOT_READY"
    )
    executable = _snapshot(QuoteQuality.EXECUTABLE, None)
    assert (
        await strategy_live_gate.live_quote_unavailable_reason(
            environment="LIVE",
            account_id=7,
            symbol="rb",
            contract="rb2701",
            reader=_Reader(executable),  # type: ignore[arg-type]  # 测试 _Reader fake 与行情读取协议签名不符
        )
        is None
    )
    assert (
        await strategy_live_gate.live_quote_unavailable_reason(
            environment="LIVE",
            account_id=7,
            symbol="rb",
            contract="",
        )
        == "unavailable:contract_missing"
    )


async def test_live_gate_denies_when_capability_not_passed(
    gate_db,  # noqa: ARG001 - 真实 PG fixture 依赖
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "live_execution_capability", "")
    result = await evaluate_live_gate(_live())
    assert result.allowed is False
    assert result.reason_code == CODE_CAPABILITY_UNAVAILABLE


async def test_live_gate_allows_capability_and_marks_retained_only(gate_db, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "live_execution_capability", "PASS")
    result = await evaluate_live_gate(_live())
    assert result.allowed is True
    assert result.environment == "LIVE"
    assert result.retained_only is False

    async with gate_db.session() as session:
        account = await session.get(TradeAccount, 7)
        assert account is not None
        account.is_active = False
    retained = await evaluate_live_gate(_live())
    assert retained.allowed is True
    assert retained.retained_only is True


async def test_sim_account_is_not_blocked_by_live_capability(gate_db, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "live_execution_capability", "")
    async with gate_db.session() as session:
        account = await session.get(TradeAccount, 7)
        assert account is not None
        account.environment = "SIM"
    result = await evaluate_live_gate(_live("SIM"))
    assert result.allowed is True
    assert result.environment == "SIM"


async def test_live_gate_rejects_live_disabled_owner(gate_db, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "live_execution_capability", "PASS")
    async with gate_db.session() as session:
        owner = await session.get(WebUser, 1)
        assert owner is not None
        owner.live_enabled = False
    result = await evaluate_live_gate(_live())
    assert result.allowed is False
    assert result.reason_code == CODE_PERMISSION_LIVE_DISABLED


async def test_live_gate_rejects_unknown_environment(gate_db, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "live_execution_capability", "PASS")
    async with gate_db.session() as session:
        account = await session.get(TradeAccount, 7)
        assert account is not None
        account.environment = "UNKNOWN"
    result = await evaluate_live_gate(_live())
    assert result.allowed is False
    assert result.reason_code == CODE_ACCOUNT_ENV_UNKNOWN


async def test_live_gate_rejects_sim_snapshot_when_account_is_live(
    gate_db,  # noqa: ARG001 - 真实 PG fixture 依赖
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "live_execution_capability", "PASS")
    result = await evaluate_live_gate(_live("SIM"))
    assert result.allowed is False
    assert result.reason_code == CODE_ENV_MISMATCH


async def test_live_gate_rejects_owner_mismatch(
    gate_db,  # noqa: ARG001 - 真实 PG fixture 依赖
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "live_execution_capability", "PASS")
    result = await evaluate_live_gate(_live(owner_id=99))
    assert result.allowed is False
    assert result.reason_code == CODE_ACCOUNT_OWNER_MISMATCH


async def test_live_gate_rejects_disabled_owner(gate_db) -> None:
    async with gate_db.session() as session:
        owner = await session.get(WebUser, 1)
        assert owner is not None
        owner.status = "disabled"
    result = await evaluate_live_gate(_live())
    assert result.allowed is False
    assert result.reason_code == CODE_PERMISSION_USER_DISABLED


async def test_quote_gate_injects_capability_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P0：默认路径必须把 capability_client 注入 reader（session_down 优先）。"""
    captured: dict[str, object] = {}
    unavailable = _snapshot(QuoteQuality.UNAVAILABLE, QuoteUnavailableReason.CTP_SESSION_UNAVAILABLE)

    class _Reader:
        async def read_async(self, **_kwargs: object) -> QuoteSnapshot:
            return unavailable

    def fake_reader(**kwargs: object) -> _Reader:
        captured.update(kwargs)
        return _Reader()

    capability_client = object()

    class _Bus:
        client = capability_client

    bus = _Bus()
    monkeypatch.setattr(strategy_live_gate, "QuoteSnapshotReader", fake_reader)
    reason = await strategy_live_gate.live_quote_unavailable_reason(
        environment="LIVE",
        account_id=7,
        symbol="rb",
        contract="rb2701",
        bus=bus,
    )
    assert reason == "unavailable:CTP_SESSION_UNAVAILABLE"
    assert captured.get("bus") is bus
    assert captured.get("capability_client") is capability_client


async def test_session_down_overrides_fresh_snapshot() -> None:
    """P0：断线后 TTL 内的旧快照仍可能 executable，session_down 必须否决。"""
    from futures_trading.trading.infrastructure.market_data.quote_reader import (
        QuoteSnapshotReader,
    )

    payload = {
        "source": "ctp",
        "account_id": 7,
        "contract": "rb2701",
        "ts": datetime.now().isoformat(),
        "last": "3500",
        "pre_settlement": "3400",
    }

    class _SnapshotClient:
        async def get(self, _key: str) -> str:
            return json.dumps(payload)

    class _CapabilityClient:
        async def get(self, _key: str) -> str:
            return json.dumps({"capability": "session_down", "state": "subscribed"})

    reader = QuoteSnapshotReader(
        async_client=_SnapshotClient(),
        capability_client=_CapabilityClient(),
        prefix="autotrade",
    )
    reason = await strategy_live_gate.live_quote_unavailable_reason(
        environment="LIVE",
        account_id=7,
        symbol="rb",
        contract="rb2701",
        reader=reader,
    )
    assert reason == "unavailable:CTP_SESSION_UNAVAILABLE"


async def test_live_execution_price_returns_ctp_last_only_when_executable() -> None:
    """CTP-C：TQ 回退执行价必须取本账号 CTP last；不可执行/无价返回 None。"""
    from futures_trading.trading.infrastructure.market_data.quote_reader import (
        QuoteQuality,
    )

    class _Reader:
        def __init__(self, snapshot: QuoteSnapshot) -> None:
            self.snapshot = snapshot

        async def read_async(self, **_kwargs: object) -> QuoteSnapshot:
            return self.snapshot

    executable = _snapshot(QuoteQuality.EXECUTABLE, None)
    price = await strategy_live_gate.live_execution_price(
        environment="LIVE",
        account_id=7,
        symbol="rb",
        contract="rb2701",
        reader=_Reader(executable),  # type: ignore[arg-type]  # 测试 _Reader fake 与行情读取协议签名不符
    )
    assert price == Decimal("3500")

    stale = _snapshot(QuoteQuality.STALE, None)
    assert (
        await strategy_live_gate.live_execution_price(
            environment="LIVE",
            account_id=7,
            symbol="rb",
            contract="rb2701",
            reader=_Reader(stale),  # type: ignore[arg-type]  # 测试 _Reader fake 与行情读取协议签名不符
        )
        is None
    )

    # SIM 不走 CTP 报价路径（返回 None，调用方不依赖）。
    assert (
        await strategy_live_gate.live_execution_price(
            environment="SIM",
            account_id=7,
            symbol="rb",
            contract="rb2701",
            reader=_Reader(executable),  # type: ignore[arg-type]  # 测试 _Reader fake 与行情读取协议签名不符
        )
        is None
    )
