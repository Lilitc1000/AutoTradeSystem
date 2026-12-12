"""trade_gateway 行情选源与执行行情门用例。

由 ``test_trade_gateway.py`` 按场景拆出；仅移动定义与 import，
测试函数体/断言/parametrize/fixture 语义不变。
"""

from __future__ import annotations

import json
from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select

from futures_trading.common.order_dto import OrderCommand
from futures_trading.common.risk_severity import RiskSeverity
from futures_trading.processes import trade_gateway as tg_module
from futures_trading.processes import trade_gateway_guards as tg_guards
from futures_trading.processes import trade_gateway_margin as tg_margin
from futures_trading.processes.trade_gateway import TradeGateway
from futures_trading.trading.application.execution.order_outbox_consumer import consume_orders
from futures_trading.trading.application.risk_protection import margin_risk as margin_risk_module
from futures_trading.trading.infrastructure.market_data import (
    QuoteQuality,
    QuoteSnapshot,
    QuoteSnapshotReader,
    QuoteUnavailableReason,
)
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database

from ._outbox_gateway_support import patch_gateway_db, payload_to_command
from ._trade_gateway_core_support import PAYLOAD, FakeBus, FakeExecutor
from ._trade_gateway_core_support import _stub_outbox_store as _stub_outbox_store


# ---------------------------------------------------------------- 行情选源
class _QuoteRedis:
    """trade_gateway 同步 Redis 替身：只实现 get，并记录读取 key。"""

    def __init__(self, values: dict[str, Any] | None = None) -> None:
        self.values = dict(values or {})
        self.reads: list[str] = []

    def get(self, key: str) -> str | None:
        self.reads.append(key)
        return self.values.get(key)


def _quote_gateway(values: dict[str, Any] | None, environments: dict[int, str]) -> TradeGateway:
    gateway = TradeGateway([], dry_run=True)
    gateway._account_environments = dict(environments)
    gateway._quote_reader = QuoteSnapshotReader(prefix="autotrade", sync_client=_QuoteRedis(values))
    return gateway


def _tq_quote(*, contract: str = "SHFE.rb2701", last: str = "3000", ts: str | None = None) -> dict[str, Any]:
    return {
        "symbol": "rb",
        "contract": contract,
        "source": "tq",
        "ts": ts or datetime.now().isoformat(),
        "last": last,
        "pre_settlement": "2900",
        "volume": "10",
        "open_interest": "20",
        "bids": [["2999", "1"]],
        "asks": [["3001", "1"]],
    }


def _ctp_quote(
    *,
    account_id: int = 331,
    contract: str = "rb2701",
    last: str = "4000",
    ts: str | None = None,
) -> dict[str, Any]:
    return {
        "symbol": "rb",
        "contract": contract,
        "account_id": account_id,
        "source": "ctp",
        "ts": ts or datetime.now().isoformat(),
        "last": last,
        "pre_settlement": "3900",
        "volume": "10",
        "open_interest": "20",
        "bids": [["3999", "1"]],
        "asks": [["4001", "1"]],
    }


def _tq_key() -> str:
    return "autotrade:md:last:rb"


def _ctp_key(account_id: int = 331) -> str:
    return f"autotrade:md:ctp:last:{account_id}:rb2701"


def test_live_tick_and_payload_never_fall_back_to_tq() -> None:
    """LIVE 无 CTP 时执行 Tick/payload 均为 None，即使 TQ 快照有效。"""
    gateway = _quote_gateway({_tq_key(): json.dumps(_tq_quote())}, {331: "LIVE"})

    assert gateway._tick_from_snapshot("rb2701", 331) is None
    assert gateway._quote_payload("rb", "rb2701", 331) is None


def test_live_tick_uses_only_own_account_ctp_quote() -> None:
    """LIVE 执行 Tick 来自本账号 CTP 快照。"""
    gateway = _quote_gateway({_ctp_key(): json.dumps(_ctp_quote())}, {331: "LIVE"})

    tick = gateway._tick_from_snapshot("rb2701", 331)
    assert tick is not None
    assert tick.last_price == Decimal("4000")
    assert tick.symbol == "rb2701"
    payload = gateway._quote_payload("rb", "rb2701", 331)
    assert payload is not None
    assert payload["source"] == "ctp"


def test_sim_tick_reads_tq_snapshot() -> None:
    """SIM 执行 Tick 读 TQ 品种快照。"""
    gateway = _quote_gateway({_tq_key(): json.dumps(_tq_quote())}, {331: "SIM"})

    tick = gateway._tick_from_snapshot("rb2701", 331)
    assert tick is not None
    assert tick.last_price == Decimal("3000")


def test_ctp_quote_is_account_isolated() -> None:
    """INV-80-2：A 账号快照不能被 B 账号读取，payload 账号不符也拒绝。"""
    gateway = _quote_gateway(
        {
            _ctp_key(332): json.dumps(_ctp_quote(account_id=332)),
            _ctp_key(331): json.dumps(_ctp_quote(account_id=332)),
        },
        {331: "LIVE", 332: "LIVE"},
    )

    assert gateway._tick_from_snapshot("rb2701", 331) is None
    tick = gateway._tick_from_snapshot("rb2701", 332)
    assert tick is not None
    assert tick.last_price == Decimal("4000")


def test_protective_tick_never_falls_back_to_tq_in_live() -> None:
    """前置：LIVE 保护单无 CTP 时不读 TQ，返回 None 等待延后。"""
    gateway = _quote_gateway({_tq_key(): json.dumps(_tq_quote())}, {331: "LIVE"})
    row = SimpleNamespace(
        contract="rb2701",
        account_id=331,
        protective_id="po-f80b",
        instance_id=None,
    )

    assert gateway._protective_tick(row) is None


async def test_order_margin_check_binds_quote_to_command_account(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """前置：R-10 的行情读取必须带委托账号，且沿用 reader 不回退 TQ。"""

    class _SessionCtx:
        async def __aenter__(self) -> object:
            return object()

        async def __aexit__(self, *_exc: object) -> bool:
            return False

    class _Database:
        def session(self) -> _SessionCtx:
            return _SessionCtx()

    calls: list[int | None] = []

    async def _fake_evaluate(
        _command: OrderCommand,
        _session: object,
        *,
        quote_payload: Any,
        main_contract: Any,
    ) -> None:
        del main_contract
        quote_payload("rb", "rb2701")
        return None

    patch_gateway_db(monkeypatch, _Database())
    monkeypatch.setattr(tg_margin, "evaluate_open_margin", _fake_evaluate)

    def _quote(_symbol: str, _contract: str, account_id: int | None = None) -> dict[str, Any]:
        calls.append(account_id)
        return _ctp_quote()

    command = payload_to_command({**PAYLOAD, "offset": "OPEN", "account_id": 331})
    denial = await tg_module._order_margin_check(
        command,
        quote_payload=_quote,
        main_contract=lambda _symbol: "rb2701",
    )

    assert denial is None
    assert calls == [331]


def test_quote_missing_raises_for_live_without_ctp() -> None:
    """LIVE 无 CTP 时 R-10 拿到 None 必须拒绝，而不是按 TQ 价放行。"""
    gateway = _quote_gateway({_tq_key(): json.dumps(_tq_quote())}, {331: "LIVE"})

    with pytest.raises(margin_risk_module.RiskDataUnavailable, match="行情快照缺失"):
        margin_risk_module._quote_last(
            gateway._quote_payload("rb", "rb2701", 331),
            symbol="rb",
            contract="rb2701",
            main_contract=lambda _symbol: "rb2701",
            now=datetime.now(),
        )


# ---------------------------------------------------------------- 执行行情门
def _quote_snapshot(
    *,
    quality: QuoteQuality,
    reason: QuoteUnavailableReason | None = None,
    environment: str = "LIVE",
) -> QuoteSnapshot:
    available = quality not in (QuoteQuality.UNAVAILABLE,)
    return QuoteSnapshot(
        account_id=331,
        environment=environment,
        symbol="rb",
        contract="rb2701",
        ts=datetime.now() if available else None,
        last=Decimal("4000") if available else None,
        pre_settlement=Decimal("3900") if available else None,
        source="ctp" if environment == "LIVE" else "tq",
        quality=quality,
        reason=reason,
    )


class TestExecutionQuoteGate:
    """§10.1：所有 OPEN（含手工单）必须先拿本账号执行源快照。"""

    async def test_live_open_with_executable_quote_passes(self) -> None:
        command = payload_to_command({**PAYLOAD, "offset": "OPEN", "account_id": 331})
        calls: list[tuple[str, str | None, int | None]] = []

        def _read(symbol: str, contract: str | None, account_id: int | None) -> QuoteSnapshot:
            calls.append((symbol, contract, account_id))
            return _quote_snapshot(quality=QuoteQuality.EXECUTABLE)

        denial = await tg_module._order_quote_check(
            command,
            read_quote=_read,
            environment_for=lambda _account_id: "LIVE",
        )

        assert denial is None
        assert calls == [("rb", "rb2701", 331)]

    async def test_live_open_without_ctp_quote_is_rejected(self) -> None:
        """LIVE 无 CTP → QUOTE_UNAVAILABLE，附 reason/account/capability。"""
        command = payload_to_command({**PAYLOAD, "offset": "OPEN", "account_id": 331})
        denial = await tg_module._order_quote_check(
            command,
            read_quote=lambda *_args: _quote_snapshot(
                quality=QuoteQuality.UNAVAILABLE,
                reason=QuoteUnavailableReason.CTP_NO_TICK,
            ),
            environment_for=lambda _account_id: "LIVE",
        )

        assert denial is not None
        assert denial.reason_code == "QUOTE_UNAVAILABLE"
        assert denial.detail["reason"] == "CTP_NO_TICK"
        assert denial.detail["environment"] == "LIVE"
        assert denial.detail["account_id"] == 331
        assert denial.detail["expected_quality"] == "executable"

    async def test_closed_quote_never_passes_execution_gate(self) -> None:
        """收盘快照 available 但非 executable：LIVE 开仓必须被拒。"""
        command = payload_to_command({**PAYLOAD, "offset": "OPEN", "account_id": 331})
        denial = await tg_module._order_quote_check(
            command,
            read_quote=lambda *_args: _quote_snapshot(quality=QuoteQuality.CLOSED),
            environment_for=lambda _account_id: "LIVE",
        )

        assert denial is not None
        assert denial.reason_code == "QUOTE_UNAVAILABLE"
        assert denial.detail["quality"] == "closed"
        assert denial.detail["expected_quality"] == "executable"

    async def test_manual_open_order_is_gated_too(self) -> None:
        """手工单不经过 R-10，但同样不得绕过 LIVE 执行行情门。"""
        command = payload_to_command(
            {
                **PAYLOAD,
                "instance_id": "manual",
                "offset": "OPEN",
                "account_id": 331,
            }
        )
        calls: list[str] = []

        def _read(symbol: str, *_args: object) -> QuoteSnapshot:
            calls.append(symbol)
            return _quote_snapshot(
                quality=QuoteQuality.UNAVAILABLE,
                reason=QuoteUnavailableReason.CTP_SESSION_UNAVAILABLE,
            )

        denial = await tg_module._order_quote_check(
            command,
            read_quote=_read,
            environment_for=lambda _account_id: "LIVE",
        )

        assert calls == ["rb"]
        assert denial is not None
        assert denial.detail["reason"] == "CTP_SESSION_UNAVAILABLE"

    async def test_close_order_does_not_require_quote(self) -> None:
        """平仓/撤单不依赖行情，行情门不得阻断降风险动作。"""
        command = payload_to_command({**PAYLOAD, "offset": "CLOSE_TODAY"})
        calls: list[str] = []

        def _read(symbol: str, *_args: object) -> QuoteSnapshot:
            calls.append(symbol)
            return _quote_snapshot(quality=QuoteQuality.UNAVAILABLE)

        denial = await tg_module._order_quote_check(
            command,
            read_quote=_read,
            environment_for=lambda _account_id: "LIVE",
        )

        assert denial is None
        assert calls == []

    async def test_sim_requires_sim_executable_and_ensures_symbol(self) -> None:
        """SIM 只认 sim_executable；执行前先按需订阅并等待 TQ。"""
        command = payload_to_command({**PAYLOAD, "offset": "OPEN", "account_id": 331})
        ensured: list[tuple[str, int | None]] = []

        async def _ensure(symbol: str, account_id: int | None) -> None:
            ensured.append((symbol, account_id))

        denial = await tg_module._order_quote_check(
            command,
            read_quote=lambda *_args: _quote_snapshot(quality=QuoteQuality.SIM_EXECUTABLE, environment="SIM"),
            environment_for=lambda _account_id: "SIM",
            ensure_symbol=_ensure,
        )

        assert denial is None
        assert ensured == [("rb", 331)]

        wrong = await tg_module._order_quote_check(
            command,
            read_quote=lambda *_args: _quote_snapshot(quality=QuoteQuality.EXECUTABLE, environment="SIM"),
            environment_for=lambda _account_id: "SIM",
        )
        assert wrong is not None
        assert wrong.detail["expected_quality"] == "sim_executable"

    async def test_quote_read_exception_is_fail_closed(self) -> None:
        command = payload_to_command({**PAYLOAD, "offset": "OPEN", "account_id": 331})

        def _read(*_args: object) -> QuoteSnapshot:
            raise RuntimeError("redis down")

        denial = await tg_module._order_quote_check(
            command,
            read_quote=_read,
            environment_for=lambda _account_id: "LIVE",
        )

        assert denial is not None
        assert denial.detail["reason"] == "REDIS_UNAVAILABLE"


class TestExecutionQuoteGateConsume:
    """出口消费链路：行情门拒绝不下柜台，写 risk_events/audit 并回 ERROR。"""

    async def test_live_open_quote_unavailable_writes_risk_event(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        patch_gateway_db(monkeypatch, db)
        payload = {
            **PAYLOAD,
            "instance_id": "manual",
            "offset": "OPEN",
            "account_id": 331,
        }

        async def _quote_check(_command: OrderCommand) -> Any:
            return tg_guards.ExecutionQuoteDenial(
                "QUOTE_UNAVAILABLE",
                "执行行情不可用（CTP_NO_TICK）",
                {
                    "reason": "CTP_NO_TICK",
                    "environment": "LIVE",
                    "account_id": 331,
                    "contract": "rb2701",
                    "symbol": "rb",
                    "capability": None,
                },
            )

        executor = FakeExecutor()
        bus = FakeBus([("trade.order", payload)])
        logger = __import__("logging").getLogger("test")

        await consume_orders(executor, bus, logger, quote_check=_quote_check)

        assert executor.calls == []
        channel, published = bus.published[0]
        assert channel == "trade.order.status"
        assert published["status"] == "ERROR"
        assert published["error_code"] == "QUOTE_UNAVAILABLE"
        assert published["risk_rule"] == "QUOTE_UNAVAILABLE"
        assert published["account_id"] == 331

        async with db.session() as session:
            risks = (
                (await session.execute(select(models.RiskEvent).where(models.RiskEvent.rule == "QUOTE_UNAVAILABLE")))
                .scalars()
                .all()
            )
            audits = (
                (
                    await session.execute(
                        select(models.AuditLog).where(models.AuditLog.action == "trade.order.quote_rejected")
                    )
                )
                .scalars()
                .all()
            )
        assert len(risks) == 1
        assert risks[0].severity == RiskSeverity.HIGH
        assert risks[0].detail["reason"] == "CTP_NO_TICK"
        assert risks[0].detail["account_id"] == 331
        assert len(audits) == 1
