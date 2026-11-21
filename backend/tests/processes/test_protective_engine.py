"""M4-G 保护单触发引擎：价格触发、OCO、账户路由。"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select

from futures_trading.common.security import hash_password
from futures_trading.common.types import Price, Quantity
from futures_trading.processes import trade_gateway as tg_module
from futures_trading.processes.trade_gateway import GatewaySession, TradeGateway
from futures_trading.trading.application import main_contract_service
from futures_trading.trading.application import protective_order_service as po_service
from futures_trading.trading.application.dtos import OrderCommand, Tick
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import (
    Order,
    ProtectiveOrder,
    Trade,
    TradeAccount,
    WebUser,
)
from tests.support.replay import TickEvent, TickReplay

pytestmark = pytest.mark.asyncio


class _Gateway:
    ready = True

    def position_snapshot(self) -> list[dict[str, str]]:
        return [
            {
                "InstrumentID": "rb2701",
                "Position": "1",
                "TodayPosition": "1",
                "YdPosition": "0",
            }
        ]


class _Executor:
    def __init__(self, db: Database | None = None) -> None:
        self.commands: list[OrderCommand] = []
        self._db = db
        self._seq = 0

    async def execute(
        self, command: OrderCommand, tick: Tick | None = None  # noqa: ARG002 - 协议签名
    ) -> Any:
        from futures_trading.trading.application.execution import ExecutionResult

        self.commands.append(command)
        result = ExecutionResult(
            requested=command.quantity,
            filled=command.quantity,
            remaining=Quantity(Decimal("0")),
            attempts=1,
            avg_price=Price(Decimal("2990")),
            completed=True,
        )
        if self._db is not None and command.signal_id:
            self._seq += 1
            async with self._db.session() as db_session:
                order = Order(
                    order_id=f"sim-{command.signal_id}-{self._seq}",
                    idempotency_key=f"sim-{command.signal_id}-{self._seq}",
                    account_id=command.account_id,
                    instance_id=command.instance_id,
                    signal_id=command.signal_id,
                    contract=command.contract,
                    symbol=command.symbol,
                    direction=str(command.direction),
                    offset=str(command.offset),
                    quantity=Decimal(str(command.quantity)),
                    price_type=str(command.price_type),
                    limit_price=Decimal("2990"),
                    status="FILLED",
                    filled_quantity=Decimal(str(command.quantity)),
                    avg_fill_price=Decimal("2990"),
                )
                db_session.add(order)
                await db_session.flush()
                db_session.add(
                    Trade(
                        order_pk=order.id,
                        quantity=Decimal(str(command.quantity)),
                        price=Decimal("2990"),
                        trade_id=f"SIM-{command.signal_id}-{self._seq}",
                        ts=datetime.now(UTC),
                    )
                )
        return result


async def _seed(db: Database) -> tuple[int, int]:
    async with db.session() as session:
        user = WebUser(username="engine-owner", password_hash=hash_password("password8"), role="user")
        session.add(user)
        await session.flush()
        account = TradeAccount(
            owner_id=user.id,
            name="engine",
            broker_id="9999",
            user_id="engine",
            encrypted_password="x",
            app_id="",
            encrypted_auth_code="",
            md_front="tcp://a",
            trade_front="tcp://a",
        )
        session.add(account)
        await session.flush()
        stop = ProtectiveOrder(
            protective_id="po-engine-stop", owner_id=user.id, account_id=account.id,
            contract="rb2701", symbol="rb", position_direction="LONG", kind="STOP_LOSS",
            trigger_price=Decimal("3000"), trigger_when="LTE", quantity=Decimal("1"),
            oco_group="oco-engine", status="ARMED",
        )
        take = ProtectiveOrder(
            protective_id="po-engine-take", owner_id=user.id, account_id=account.id,
            contract="rb2701", symbol="rb", position_direction="LONG", kind="TAKE_PROFIT",
            trigger_price=Decimal("3200"), trigger_when="GTE", quantity=Decimal("1"),
            oco_group="oco-engine", status="ARMED",
        )
        session.add_all([stop, take])
        return user.id, account.id


async def test_stop_triggers_close_and_cancels_oco(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(po_service, "database", db)
    monkeypatch.setattr(tg_module, "database", db)
    owner_id, account_id = await _seed(db)
    executor = _Executor(db)
    session = GatewaySession(
        account_id=account_id,
        owner_id=owner_id,
        user_id="engine",
        gateway=_Gateway(),
        executor=executor,
        reconciled=True,
        active=True,
    )
    gateway = TradeGateway([], dry_run=True)
    gateway._account_environments[account_id] = "SIM"  # CTP-D 旧用例保持 SIM 行情原路径
    monkeypatch.setattr(
        gateway,
        "_protective_tick",
        lambda _contract: Tick(
            symbol="rb",
            ts=datetime.now(UTC),
            last_price=Price(Decimal("2990")),
            volume=Quantity(Decimal("1")),
        ),
    )
    try:
        await gateway._check_protectives({account_id: session})
    finally:
        gateway._quote_redis.close()
    assert len(executor.commands) == 1
    command = executor.commands[0]
    assert command.account_id == account_id
    assert command.direction.value == "SHORT"
    assert command.offset.value == "CLOSE_TODAY"
    async with db.session() as db_session:
        rows = (await db_session.execute(select(ProtectiveOrder))).scalars().all()
    statuses = {row.kind: row.status for row in rows}
    assert statuses == {"STOP_LOSS": "FILLED", "TAKE_PROFIT": "CANCELLED"}


# ---------------------------------------------------------------- W12-B 行情合约边界


def _session_for(owner_id: int, account_id: int) -> GatewaySession:
    return GatewaySession(
        account_id=account_id,
        owner_id=owner_id,
        user_id="engine",
        gateway=_Gateway(),
        executor=_Executor(),
        reconciled=True,
        active=True,
    )


async def _assert_no_trigger(db: Database) -> None:
    async with db.session() as db_session:
        rows = (await db_session.execute(select(ProtectiveOrder))).scalars().all()
    assert {row.status for row in rows} == {"ARMED"}


class _RecordingLogger:
    """记录 trade_gateway 限频日志，验证“不静默”语义。"""

    def __init__(self) -> None:
        self.records: list[tuple[int, str]] = []

    def log(self, level: int, message: str, *args: Any) -> None:
        self.records.append((level, message % args))

    def info(self, message: str, *args: Any) -> None:
        self.records.append((20, message % args))

    def warning(self, message: str, *args: Any) -> None:
        self.records.append((30, message % args))

    def error(self, message: str, *args: Any) -> None:
        self.records.append((40, message % args))


async def test_missing_quote_warns_and_is_throttled(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """行情缺失不能静默：WARNING 限频告警，且不触发、不改变状态。"""
    monkeypatch.setattr(po_service, "database", db)
    owner_id, account_id = await _seed(db)
    session = _session_for(owner_id, account_id)
    gateway = TradeGateway([], dry_run=True)
    gateway._account_environments[account_id] = "SIM"  # CTP-D 旧用例保持 SIM 行情原路径
    recorder = _RecordingLogger()
    gateway.logger = recorder  # type: ignore[assignment]
    executor = session.executor
    monkeypatch.setattr(
        gateway, "_quote_payload", lambda _symbol, _contract=None, _account_id=None: None
    )
    try:
        await gateway._check_protectives({account_id: session})  # noqa: SLF001
        await gateway._check_protectives({account_id: session})  # noqa: SLF001
    finally:
        gateway._quote_redis.close()
    assert executor.commands == []
    await _assert_no_trigger(db)
    warnings = [text for level, text in recorder.records if level >= 30]
    assert len(warnings) == 1, warnings
    assert "行情缺失" in warnings[0]


async def _wait_risk_event(db: Database, rule: str) -> None:
    import asyncio

    from futures_trading.trading.infrastructure.persistence.models import RiskEvent

    for _ in range(50):
        async with db.session() as db_session:
            count = (
                await db_session.execute(
                    select(RiskEvent.id).where(RiskEvent.rule == rule)
                )
            ).scalars().all()
        if count:
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"未写入风险事件 {rule}")


async def test_contract_mismatch_defers_and_writes_risk_event(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """payload contract 与保护单合约不一致：不触发、保持 ARMED、P1 告警。"""
    monkeypatch.setattr(po_service, "database", db)
    monkeypatch.setattr(tg_module, "database", db)
    owner_id, account_id = await _seed(db)
    session = _session_for(owner_id, account_id)
    gateway = TradeGateway([], dry_run=True)
    gateway._account_environments[account_id] = "SIM"  # CTP-D 旧用例保持 SIM 行情原路径
    executor = session.executor
    monkeypatch.setattr(
        gateway,
        "_quote_payload",
        lambda _symbol, _contract=None, _account_id=None: {
            "ts": datetime.now().isoformat(),
            "last": "2990",
            "contract": "SHFE.rb2705",
        },
    )
    try:
        await gateway._check_protectives({account_id: session})  # noqa: SLF001
        await _wait_risk_event(db, "PROTECTIVE_CONTRACT_MISMATCH")
    finally:
        gateway._quote_redis.close()
    assert executor.commands == []
    await _assert_no_trigger(db)


async def test_missing_contract_main_quote_triggers(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """payload 无 contract 且保护单即当前主力（resolve 结果）：允许触发。"""
    monkeypatch.setattr(po_service, "database", db)
    monkeypatch.setattr(tg_module, "database", db)
    monkeypatch.setattr(main_contract_service, "resolve", lambda _symbol: "rb2701")
    owner_id, account_id = await _seed(db)
    session = _session_for(owner_id, account_id)
    gateway = TradeGateway([], dry_run=True)
    gateway._account_environments[account_id] = "SIM"  # CTP-D 旧用例保持 SIM 行情原路径
    executor = session.executor
    monkeypatch.setattr(
        gateway,
        "_quote_payload",
        lambda _symbol, _contract=None, _account_id=None: {"ts": datetime.now().isoformat(), "last": "2990"},
    )
    try:
        await gateway._check_protectives({account_id: session})  # noqa: SLF001
    finally:
        gateway._quote_redis.close()
    assert len(executor.commands) == 1
    assert executor.commands[0].contract == "rb2701"


async def test_missing_contract_non_main_defers(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """payload 无 contract 且保护单不是当前主力：合约不可确认，延后。"""
    monkeypatch.setattr(po_service, "database", db)
    monkeypatch.setattr(tg_module, "database", db)
    monkeypatch.setattr(main_contract_service, "resolve", lambda _symbol: "rb2705")
    owner_id, account_id = await _seed(db)
    session = _session_for(owner_id, account_id)
    gateway = TradeGateway([], dry_run=True)
    gateway._account_environments[account_id] = "SIM"  # CTP-D 旧用例保持 SIM 行情原路径
    executor = session.executor
    monkeypatch.setattr(
        gateway,
        "_quote_payload",
        lambda _symbol, _contract=None, _account_id=None: {"ts": datetime.now().isoformat(), "last": "2990"},
    )
    try:
        await gateway._check_protectives({account_id: session})  # noqa: SLF001
        await _wait_risk_event(db, "PROTECTIVE_CONTRACT_MISMATCH")
    finally:
        gateway._quote_redis.close()
    assert executor.commands == []
    await _assert_no_trigger(db)


async def test_stale_quote_defers_without_trigger(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """行情超过 120s：延后保持 ARMED，不得用旧价触发。"""
    from datetime import timedelta

    monkeypatch.setattr(po_service, "database", db)
    owner_id, account_id = await _seed(db)
    session = _session_for(owner_id, account_id)
    gateway = TradeGateway([], dry_run=True)
    gateway._account_environments[account_id] = "SIM"  # CTP-D 旧用例保持 SIM 行情原路径
    recorder = _RecordingLogger()
    gateway.logger = recorder  # type: ignore[assignment]
    executor = session.executor
    stale_ts = (datetime.now() - timedelta(seconds=200)).isoformat()
    monkeypatch.setattr(
        gateway,
        "_quote_payload",
        lambda _symbol, _contract=None, _account_id=None: {
            "ts": stale_ts,
            "last": "2990",
            "contract": "SHFE.rb2701",
        },
    )
    try:
        await gateway._check_protectives({account_id: session})  # noqa: SLF001
    finally:
        gateway._quote_redis.close()
    assert executor.commands == []
    await _assert_no_trigger(db)
    warnings = [text for level, text in recorder.records if level >= 30]
    assert any("过期" in text for text in warnings), warnings


async def test_contract_matched_quote_triggers(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """payload contract 带交易所前缀时归一化匹配，正常触发。"""
    monkeypatch.setattr(po_service, "database", db)
    owner_id, account_id = await _seed(db)
    session = _session_for(owner_id, account_id)
    gateway = TradeGateway([], dry_run=True)
    gateway._account_environments[account_id] = "SIM"  # CTP-D 旧用例保持 SIM 行情原路径
    executor = session.executor
    monkeypatch.setattr(
        gateway,
        "_quote_payload",
        lambda _symbol, _contract=None, _account_id=None: {
            "ts": datetime.now().isoformat(),
            "last": "2990",
            "contract": "SHFE.rb2701",
        },
    )
    try:
        await gateway._check_protectives({account_id: session})  # noqa: SLF001
    finally:
        gateway._quote_redis.close()
    assert len(executor.commands) == 1


async def test_tick_replay_stale_frame_defers_then_fresh_frame_triggers(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """G-04B：回放 stale→fresh 两帧 tick，验证生产 stale 判定与触发链路。

    第一帧模拟断线期间残留的旧行情（>120s），第二轮推进到重连后的新帧。
    夹具只注入行情数据；过期判断、持仓确认、OCO 触发均由生产代码执行。
    """
    from datetime import timedelta

    monkeypatch.setattr(po_service, "database", db)
    owner_id, account_id = await _seed(db)
    session = _session_for(owner_id, account_id)
    gateway = TradeGateway([], dry_run=True)
    gateway._account_environments[account_id] = "SIM"  # CTP-D 旧用例保持 SIM 行情原路径
    recorder = _RecordingLogger()
    gateway.logger = recorder  # type: ignore[assignment]
    executor = session.executor
    replay = TickReplay(
        [
            TickEvent(
                symbol="rb",
                contract="rb2701",
                last="2990",
                ts=datetime.now() - timedelta(seconds=200),
            ),
            TickEvent(
                symbol="rb",
                contract="rb2701",
                last="2990",
                ts=datetime.now(),
            ),
        ]
    )
    monkeypatch.setattr(gateway, "_quote_payload", replay.quote_payload)
    try:
        await gateway._check_protectives({account_id: session})  # noqa: SLF001
        assert executor.commands == []
        await _assert_no_trigger(db)
        warnings = [text for level, text in recorder.records if level >= 30]
        assert any("过期" in text for text in warnings), warnings

        replay.advance()
        await gateway._check_protectives({account_id: session})  # noqa: SLF001
    finally:
        gateway._quote_redis.close()
    assert len(executor.commands) == 1
    assert executor.commands[0].direction.value == "SHORT"
