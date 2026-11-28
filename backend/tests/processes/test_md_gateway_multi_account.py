"""W-MA-C：md_gateway 多账号 CTP 行情会话。

覆盖：
- active ∪ retained 两账号各自 worker/flow_dir/订阅；
- A retained、B active 切换不重建旧会话（保护单行情连续）；
- 空仓后关闭会话；运行态判定失败保留现有会话；
- 容量超限不建新会话、不关旧会话并写风险事件；
- 未知账号控制消息不误订阅现有会话（无权限 fail-closed）。
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from futures_trading.processes import md_gateway as G
from futures_trading.trading.infrastructure.ctp.adapters import CtpConfig
from futures_trading.trading.infrastructure.ctp.ctp_session_profile import (
    CtpSessionProfile,
)
from futures_trading.trading.infrastructure.ctp.subscription_manager import (
    SUBSCRIBE_CHANNEL,
)


class _LogRecorder:
    def __init__(self) -> None:
        self.errors: list[str] = []

    def error(self, msg: str, *args: Any, **_kwargs: Any) -> None:
        self.errors.append(msg % args if args else msg)

    def info(self, *args: Any, **_kwargs: Any) -> None:
        pass

    def warning(self, *args: Any, **_kwargs: Any) -> None:
        pass


class _SupervisorMd:
    """多会话测试替身：只记录 subscribe/lifecycle，不启动真 worker。"""

    def __init__(self, config: CtpConfig, bus: Any, *, ready: bool = True) -> None:
        self.config = config
        self.bus = bus
        self.ready = ready
        self.subscribed: list[str] = []
        self.calls: list[str] = []

    @property
    def snapshot_account_id(self) -> int | None:
        return self.config.account_id

    @property
    def subscribed_contracts(self) -> tuple[str, ...]:
        return tuple(self.subscribed)

    def subscribe(self, contracts: list[str]) -> None:
        self.subscribed = list(contracts)

    def unsubscribe_contracts(self, contracts: list[str]) -> list[str]:
        return list(contracts)

    async def resume(self) -> bool:
        self.calls.append("resume")
        return True

    async def pause(self) -> bool:
        self.calls.append("pause")
        return True

    async def stop(self) -> None:
        self.calls.append("stop")


class _CapabilityClient:
    def __init__(self) -> None:
        self.strings: dict[str, str] = {}

    async def set(self, key: str, value: str, ex: int | None = None) -> None:
        assert ex is not None
        self.strings[key] = value


def _supervisor(
    *,
    runtime_provider: Any = None,
    config_factory: Any = None,
    max_accounts: int = 4,
    control_bus: Any = None,
) -> G._MdSessionSupervisor:  # noqa: SLF001 - 被测类
    created: list[_SupervisorMd] = []

    def market_factory(config: CtpConfig, bus: Any, *_a: Any, **_k: Any) -> _SupervisorMd:
        md = _SupervisorMd(config, bus)
        created.append(md)
        return md

    async def no_coordinator(*_a: Any, **_k: Any) -> None:
        return None

    supervisor = G._MdSessionSupervisor(  # noqa: SLF001
        bootstrap_contracts=["rb2701"],
        max_accounts=max_accounts,
        runtime_provider=runtime_provider,
        market_factory=market_factory,
        coordinator_factory=no_coordinator,
        control_bus=control_bus,
        config_factory=config_factory
        or (
            lambda item: CtpConfig(
                account_id=int(item["account_id"]),
                user_id=f"u-{item['account_id']}",
                md_front="tcp://md",
                flow_dir=f"/tmp/futures_ctp_md/{item['account_id']}",
                ctp_session_profile=str(item.get("ctp_session_profile") or "STANDARD"),
            )
        ),
    )
    supervisor._test_created = created  # type: ignore[attr-defined]
    return supervisor


async def test_ctp_multi_without_accounts_does_not_start_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorder = _LogRecorder()
    monkeypatch.setattr(G, "logger", recorder)
    created: list[Any] = []

    def _create(*args: Any, **_kwargs: Any) -> _SupervisorMd:
        created.append(args)
        return _SupervisorMd(args[0], args[1])

    monkeypatch.setattr(G.CtpMarketData, "create", staticmethod(_create))

    async def no_accounts() -> list[dict[str, Any]]:
        return []

    await G._run_ctp_multi(["rb2701"], runtime_provider=no_accounts)

    assert created == []
    assert any("fail-closed" in message for message in recorder.errors)


async def test_multi_session_creates_isolated_worker_and_flow_dir() -> None:
    async def runtime() -> list[dict[str, Any]]:
        return [
            {"account_id": 331, "is_active": True, "retained_reasons": ["ACTIVE"]},
            {"account_id": 318, "is_active": False, "retained_reasons": ["PROTECTIVE"]},
        ]

    supervisor = _supervisor(runtime_provider=runtime)
    try:
        await supervisor.sync_once()

        assert set(supervisor.sessions) == {331, 318}
        first = supervisor.sessions[331]
        second = supervisor.sessions[318]
        assert first.market_data.config.account_id == 331
        assert second.market_data.config.account_id == 318
        assert first.market_data.config.flow_dir != second.market_data.config.flow_dir
        assert first.market_data.config.flow_dir.endswith("/331")
        assert second.market_data.config.flow_dir.endswith("/318")
        # 生产默认工厂同样按账号隔离 flow_dir（INV-MA-8）。
        assert (
            G._MdSessionSupervisor._build_config(  # noqa: SLF001
                {
                    "account_id": 331,
                    "broker_id": "9999",
                    "user_id": "u",
                    "password": "p",
                    "app_id": "a",
                    "auth_code": "0000000000000000",
                    "md_front": "tcp://md",
                    "trade_front": "tcp://td",
                }
            ).flow_dir
            == "/tmp/futures_ctp_md/331"
        )
        assert second.retained is True
        assert second.retained_reasons == ("PROTECTIVE",)
        assert first.market_data.subscribed == ["rb2701"]
        assert second.market_data.subscribed == ["rb2701"]
    finally:
        await supervisor.close_all()


async def test_retained_account_session_survives_switch_and_closes_when_empty() -> None:
    accounts = [
        {"account_id": 331, "is_active": True, "retained_reasons": ["ACTIVE"]},
        {"account_id": 318, "is_active": False, "retained_reasons": ["PROTECTIVE"]},
    ]

    async def runtime() -> list[dict[str, Any]]:
        return list(accounts)

    supervisor = _supervisor(runtime_provider=runtime)
    try:
        await supervisor.sync_once()
        original_331 = supervisor.sessions[331].market_data
        original_318 = supervisor.sessions[318].market_data

        # 切换：331 变 retained、318 变 active；两者都不得重建 worker。
        accounts.clear()
        accounts.extend(
            [
                {"account_id": 331, "is_active": False, "retained_reasons": ["POSITION"]},
                {"account_id": 318, "is_active": True, "retained_reasons": ["ACTIVE"]},
            ]
        )
        await supervisor.sync_once()
        assert supervisor.sessions[331].market_data is original_331
        assert supervisor.sessions[318].market_data is original_318
        assert supervisor.sessions[331].retained is True
        assert supervisor.sessions[318].retained is False

        # 331 空仓：运行态不再包含它 → 关闭其会话；318 保留。
        accounts.pop(0)
        await supervisor.sync_once()
        assert set(supervisor.sessions) == {318}
        assert "stop" in original_331.calls
        assert "stop" not in original_318.calls
    finally:
        await supervisor.close_all()


async def test_runtime_failure_keeps_existing_sessions() -> None:
    async def runtime() -> list[dict[str, Any]]:
        return [{"account_id": 331, "is_active": True, "retained_reasons": ["ACTIVE"]}]

    supervisor = _supervisor(runtime_provider=runtime)
    try:
        await supervisor.sync_once()
        original = supervisor.sessions[331].market_data

        async def broken() -> list[dict[str, Any]]:
            raise RuntimeError("account runtime unavailable")

        supervisor._runtime_provider = broken  # noqa: SLF001
        await supervisor.sync_once()

        assert set(supervisor.sessions) == {331}
        assert supervisor.sessions[331].market_data is original
        assert original.calls == []
    finally:
        await supervisor.close_all()


async def test_capacity_limit_blocks_new_session_without_closing_old() -> None:
    events: list[tuple[str, dict[str, Any]]] = []

    async def runtime() -> list[dict[str, Any]]:
        return [
            {"account_id": 331, "is_active": True, "retained_reasons": ["ACTIVE"]},
            {"account_id": 318, "is_active": False, "retained_reasons": ["PROTECTIVE"]},
        ]

    async def risk_sink(rule: str, detail: dict[str, Any]) -> None:
        events.append((rule, detail))

    created: list[_SupervisorMd] = []

    def market_factory(config: CtpConfig, bus: Any, *_a: Any, **_k: Any) -> _SupervisorMd:
        md = _SupervisorMd(config, bus)
        created.append(md)
        return md

    async def no_coordinator(*_a: Any, **_k: Any) -> None:
        return None

    supervisor = G._MdSessionSupervisor(  # noqa: SLF001
        bootstrap_contracts=["rb2701"],
        max_accounts=1,
        runtime_provider=runtime,
        market_factory=market_factory,
        coordinator_factory=no_coordinator,
        risk_sink=risk_sink,
    )
    try:
        await supervisor.sync_once()
        assert set(supervisor.sessions) == {331}
        assert len(created) == 1
        assert [rule for rule, _ in events] == ["MD_SESSION_CAPACITY"]
        assert created[0].calls == []
    finally:
        await supervisor.close_all()


async def test_unserved_account_control_message_is_rejected() -> None:
    async def runtime() -> list[dict[str, Any]]:
        return [{"account_id": 331, "is_active": True, "retained_reasons": ["ACTIVE"]}]

    client = _CapabilityClient()
    supervisor = _supervisor(
        runtime_provider=runtime, control_bus=SimpleNamespace(client=client)
    )
    try:
        await supervisor.sync_once()
        await supervisor.handle_control(
            SUBSCRIBE_CHANNEL,
            {"account_id": 999, "contracts": ["rb2701"], "reason": "MANUAL_VIEW"},
        )
        # 未知账号没有会话：写 session_down，不误订阅现有会话（fail-closed）。
        payload = json.loads(
            client.strings["autotrade:md:ctp:capability:999:rb2701"]
        )
        assert payload["capability"] == "session_down"
        assert supervisor.sessions[331].market_data.subscribed == ["rb2701"]
    finally:
        await supervisor.close_all()


@pytest.mark.parametrize(
    ("account_id", "raw_profile", "expected"),
    [
        (318, "SIMNOW_7X24", CtpSessionProfile.SIMNOW_7X24),
        (331, "STANDARD", CtpSessionProfile.STANDARD),
        (331, "", CtpSessionProfile.STANDARD),
    ],
)
async def test_session_profile_comes_from_account_config(
    account_id: int,
    raw_profile: str,
    expected: CtpSessionProfile,
) -> None:
    """318 读取账号配置 SIMNOW_7X24；331/空值默认 STANDARD，不按账号名猜测。"""
    async def runtime() -> list[dict[str, Any]]:
        return [
            {
                "account_id": account_id,
                "is_active": True,
                "ctp_session_profile": raw_profile,
                "retained_reasons": ["ACTIVE"],
            }
        ]

    supervisor = _supervisor(runtime_provider=runtime)
    try:
        await supervisor.sync_once()
        assert supervisor.sessions[account_id].profile == expected
    finally:
        await supervisor.close_all()


