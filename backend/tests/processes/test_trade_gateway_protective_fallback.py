"""CTP-D：保护单 TD/MD 独立健康、CTP 优先、TQ≤5s reduce-only 回退状态机。

覆盖设计 §8 全分支：
- TD 不健康 → 保持 ARMED + P0 ``PROTECTIVE_TD_UNAVAILABLE``，不报单；
- TD 健康 + CTP MD 健康 → CTP tick 触发（``quote_source=ctp``）；
- TD 健康 + MD 不健康 + TQ 新鲜 → ``tq_fallback`` **reduce-only**；
- TQ 过期/缺失/合约不符/closed → 保持 ARMED + P0 ``PROTECTIVE_QUOTE_UNAVAILABLE``；
- 限频告警但每个周期继续尝试（下一轮恢复即触发）；
- 多账号健康与触发完全隔离。

本文件是 AC-CTP-09/10/11 的实现者证据；SIM 保护单旧行为仍由
``tests/processes/test_protective_engine.py`` 与 ``test_trade_gateway.py`` 覆盖。
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select

from futures_trading.common.market_data_dto import Tick
from futures_trading.common.order_dto import OrderCommand
from futures_trading.common.risk_severity import RiskSeverity
from futures_trading.common.security import hash_password
from futures_trading.common.types import Price, Quantity
from futures_trading.processes import trade_gateway as tg_module
from futures_trading.processes.trade_gateway import (
    PROTECTIVE_TQ_FALLBACK_MAX_AGE_SECONDS,
    GatewaySession,
    TradeGateway,
)
from futures_trading.trading.infrastructure.market_data.quote_reader import (
    QuotePurpose,
    QuoteQuality,
    QuoteSnapshot,
    QuoteSnapshotReader,
    QuoteUnavailableReason,
)
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import (
    AuditLog,
    Order,
    ProtectiveOrder,
    RiskEvent,
    Trade,
    TradeAccount,
    WebUser,
)
from tests.support.protective import patch_protective_database

# 本文件含同步 reader 用例；asyncio_mode=auto 自动接管 async 用例，
# 不再整文件打 asyncio mark（否则同步用例会收到 PytestWarning）。

CONTRACT = "rb2701"
SYMBOL = "rb"
TRIGGER_PRICE = Decimal("3000")


# ---------------------------------------------------------------- fakes


class _Gateway:
    """柜台持仓快照；``ready`` 模拟 TD worker READY 状态。"""

    def __init__(self, *, ready: bool = True) -> None:
        self.ready = ready

    def position_snapshot(self) -> list[dict[str, str]]:
        return [
            {
                "InstrumentID": CONTRACT,
                "Position": "1",
                "TodayPosition": "1",
                "YdPosition": "0",
            }
        ]


class _Executor:
    """执行器：记录命令并把成交投影写入 DB（复用真实成交核对链路）。"""

    def __init__(self, db: Database) -> None:
        self.db = db
        self.commands: list[OrderCommand] = []
        self._seq = 0

    async def execute(
        self, command: OrderCommand, tick: Tick | None = None  # noqa: ARG002 - 协议签名
    ) -> Any:
        from futures_trading.trading.application.execution import ExecutionResult

        self.commands.append(command)
        self._seq += 1
        async with self.db.session() as session:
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
                price_type="LIMIT",
                limit_price=Decimal("2990"),
                status="FILLED",
                filled_quantity=Decimal(str(command.quantity)),
                avg_fill_price=Decimal("2990"),
            )
            session.add(order)
            await session.flush()
            session.add(
                Trade(
                    order_pk=order.id,
                    quantity=Decimal(str(command.quantity)),
                    price=Decimal("2990"),
                    trade_id=f"SIM-{command.signal_id}-{self._seq}",
                    ts=datetime.now(UTC),
                )
            )
        return ExecutionResult(
            requested=command.quantity,
            filled=command.quantity,
            remaining=Quantity(Decimal("0")),
            attempts=1,
            avg_price=Price(Decimal("2990")),
            completed=True,
        )


class _Reader:
    """可编排的行情读取器：按账号/入参返回 CTP、TQ 与 MD 健康事实。"""

    def __init__(
        self,
        *,
        health: Any = None,
        ctp: Any = None,
        tq: Any = None,
    ) -> None:
        self.health = health
        self.ctp = ctp
        self.tq = tq
        self.health_calls: list[int] = []
        self.ctp_calls: list[dict[str, Any]] = []
        self.tq_calls: list[dict[str, Any]] = []

    def read_md_health_sync(self, account_id: int) -> Any:
        self.health_calls.append(account_id)
        if callable(self.health):
            return self.health(account_id)
        return self.health

    def read_ctp_sync(self, **kwargs: Any) -> QuoteSnapshot:
        self.ctp_calls.append(kwargs)
        if callable(self.ctp):
            return self.ctp(**kwargs)
        return _unavailable("ctp", QuoteUnavailableReason.CTP_NO_TICK)

    def read_tq_fallback_sync(self, **kwargs: Any) -> QuoteSnapshot:
        self.tq_calls.append(kwargs)
        if callable(self.tq):
            return self.tq(**kwargs)
        return _unavailable("tq", QuoteUnavailableReason.TQ_NO_SNAPSHOT)


def _available(
    source: str,
    *,
    ts: datetime,
    last: str = "2990",
    account_id: int | None = None,
    quality: QuoteQuality = QuoteQuality.EXECUTABLE,
) -> QuoteSnapshot:
    payload = {
        "source": source,
        "ts": ts.isoformat(),
        "last": last,
        "contract": f"SHFE.{CONTRACT}",
        "volume": "10",
    }
    if account_id is not None:
        payload["account_id"] = account_id
    return QuoteSnapshot(
        account_id=account_id,
        environment="LIVE",
        symbol=SYMBOL,
        contract=CONTRACT,
        ts=ts,
        last=Decimal(last),
        source=source,
        quality=quality,
        raw_payload=payload,
    )


def _unavailable(source: str, reason: QuoteUnavailableReason) -> QuoteSnapshot:
    return QuoteSnapshot(
        account_id=None,
        environment="LIVE",
        symbol=SYMBOL,
        contract=CONTRACT,
        ts=None,
        last=None,
        source=source,
        quality=QuoteQuality.UNAVAILABLE,
        reason=reason,
    )


def _health(session_up: bool) -> dict[str, Any]:
    return {"account_id": 1, "session_up": session_up, "updated_at": datetime.now().isoformat()}


# ---------------------------------------------------------------- DB fixtures


async def _seed(db: Database, *, instances: int = 1) -> list[tuple[int, int, ProtectiveOrder]]:
    """建 owner + account + ARMED 止损单；返回 (owner_id, account_id, row) 列表。"""
    seeded: list[tuple[int, int, ProtectiveOrder]] = []
    async with db.session() as session:
        for index in range(instances):
            user = WebUser(
                username=f"ctp-d-owner-{index}",
                password_hash=hash_password("password8"),
                role="user",
            )
            session.add(user)
            await session.flush()
            account = TradeAccount(
                owner_id=user.id,
                name=f"ctp-d-account-{index}",
                broker_id="9999",
                user_id=f"ctp-d-{index}",
                encrypted_password="x",
                app_id="",
                encrypted_auth_code="",
                md_front="tcp://a",
                trade_front="tcp://a",
            )
            session.add(account)
            await session.flush()
            row = ProtectiveOrder(
                protective_id=f"po-ctp-d-{index}",
                owner_id=user.id,
                account_id=account.id,
                contract=CONTRACT,
                symbol=SYMBOL,
                position_direction="LONG",
                kind="STOP_LOSS",
                trigger_price=TRIGGER_PRICE,
                trigger_when="LTE",
                quantity=Decimal("1"),
                status="ARMED",
            )
            session.add(row)
            seeded.append((user.id, account.id, row))
        await session.flush()
    return seeded


def _session(
    owner_id: int,
    account_id: int,
    executor: _Executor,
    *,
    ready: bool = True,
    active: bool = True,
    retained: bool = False,
) -> GatewaySession:
    return GatewaySession(
        account_id=account_id,
        owner_id=owner_id,
        user_id="ctp-d",
        gateway=_Gateway(ready=ready),
        executor=executor,
        reconciled=True,
        active=active,
        retained=retained,
    )


def _gateway(reader: _Reader, account_id: int) -> TradeGateway:
    gateway = TradeGateway([], dry_run=True)
    gateway._account_environments[account_id] = "LIVE"  # noqa: SLF001 - 测试注入账号环境
    gateway._quote_reader = reader  # type: ignore[assignment]  # noqa: SLF001 - 编排行情
    return gateway


async def _wait_risk_event(db: Database, rule: str) -> list[RiskEvent]:
    for _ in range(50):
        async with db.session() as session:
            rows = (
                await session.execute(select(RiskEvent).where(RiskEvent.rule == rule))
            ).scalars().all()
        if rows:
            return list(rows)
        await asyncio.sleep(0.02)
    raise AssertionError(f"未写入风险事件 {rule}")


async def _risk_events(db: Database, rule: str) -> list[RiskEvent]:
    async with db.session() as session:
        return list(
            (await session.execute(select(RiskEvent).where(RiskEvent.rule == rule)))
            .scalars()
            .all()
        )


async def _row(db: Database, protective_id: str) -> ProtectiveOrder:
    async with db.session() as session:
        return (
            await session.execute(
                select(ProtectiveOrder).where(
                    ProtectiveOrder.protective_id == protective_id
                )
            )
        ).scalars().one()


# ---------------------------------------------------------------- 状态机全分支


async def test_td_unavailable_keeps_armed_and_writes_p0(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TD 不健康：即使 CTP/TQ 都有行情，也保持 ARMED、P0、不报单。"""
    patch_protective_database(monkeypatch, db)
    monkeypatch.setattr(tg_module, "database", db)
    [(owner_id, account_id, _)] = await _seed(db)
    now = datetime.now()
    reader = _Reader(
        health=_health(True),
        ctp=lambda **_: _available("ctp", ts=now, account_id=account_id),
        tq=lambda **_: _available("tq", ts=now, quality=QuoteQuality.DISPLAY_ONLY),
    )
    executor = _Executor(db)
    session = _session(owner_id, account_id, executor, ready=False)
    gateway = _gateway(reader, account_id)
    try:
        await gateway._check_protectives({account_id: session})  # noqa: SLF001
    finally:
        gateway._quote_redis.close()
    assert executor.commands == []
    assert (await _row(db, "po-ctp-d-0")).status == "ARMED"
    assert reader.health_calls == []
    events = await _wait_risk_event(db, "PROTECTIVE_TD_UNAVAILABLE")
    assert events[0].severity == RiskSeverity.CRITICAL
    assert events[0].detail["account_id"] == str(account_id)


async def test_ctp_md_healthy_triggers_with_quote_source_ctp(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TD 健康 + MD 健康：CTP tick 触发，来源落库为 ctp、非 reduce-only。"""
    patch_protective_database(monkeypatch, db)
    monkeypatch.setattr(tg_module, "database", db)
    [(owner_id, account_id, _)] = await _seed(db)
    now = datetime.now()
    reader = _Reader(
        health=_health(True),
        ctp=lambda **_: _available("ctp", ts=now, account_id=account_id),
        tq=lambda **_: _available("tq", ts=now, quality=QuoteQuality.DISPLAY_ONLY),
    )
    executor = _Executor(db)
    session = _session(owner_id, account_id, executor)
    gateway = _gateway(reader, account_id)
    try:
        await gateway._check_protectives({account_id: session})  # noqa: SLF001
    finally:
        gateway._quote_redis.close()
    assert len(executor.commands) == 1
    command = executor.commands[0]
    assert command.quote_source == "ctp"
    assert command.reduce_only is False
    assert command.offset.value in ("CLOSE", "CLOSE_TODAY", "CLOSE_YESTERDAY")
    assert reader.tq_calls == []  # CTP 健康时不得读 TQ 回退
    row = await _row(db, "po-ctp-d-0")
    assert row.status == "FILLED"
    assert row.trigger_quote_source == "ctp"
    assert row.trigger_quote_ts is not None
    async with db.session() as session_db:
        audit = (
            await session_db.execute(
                select(AuditLog).where(
                    AuditLog.action == "protective.trigger",
                    AuditLog.detail["protective_id"].astext == "po-ctp-d-0",
                )
            )
        ).scalars().one()
    assert audit.detail["quote_source"] == "ctp"
    assert audit.detail["reduce_only"] is False


async def test_retained_session_can_trigger_protective(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0：retained（active=False）但有敞口的会话，TD ready 时必须能触发保护单。"""
    patch_protective_database(monkeypatch, db)
    monkeypatch.setattr(tg_module, "database", db)
    [(owner_id, account_id, _)] = await _seed(db)
    now = datetime.now()
    reader = _Reader(
        health=_health(True),
        ctp=lambda **_: _available("ctp", ts=now, account_id=account_id),
    )
    executor = _Executor(db)
    session = _session(owner_id, account_id, executor, active=False, retained=True)
    gateway = _gateway(reader, account_id)
    try:
        await gateway._check_protectives({account_id: session})  # noqa: SLF001
    finally:
        gateway._quote_redis.close()
    assert len(executor.commands) == 1
    assert executor.commands[0].quote_source == "ctp"
    assert (await _row(db, "po-ctp-d-0")).status == "FILLED"


async def test_md_unhealthy_fresh_tq_triggers_reduce_only(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TD 健康 + MD 不健康 + TQ 4s：TQ 回退触发，订单/审计标 reduce_only。"""
    patch_protective_database(monkeypatch, db)
    monkeypatch.setattr(tg_module, "database", db)
    [(owner_id, account_id, _)] = await _seed(db)
    now = datetime.now()
    reader = _Reader(
        health=_health(False),
        tq=lambda **_: _available("tq", ts=now, quality=QuoteQuality.DISPLAY_ONLY),
    )
    executor = _Executor(db)
    session = _session(owner_id, account_id, executor)
    gateway = _gateway(reader, account_id)
    try:
        await gateway._check_protectives({account_id: session})  # noqa: SLF001
    finally:
        gateway._quote_redis.close()
    assert len(executor.commands) == 1
    command = executor.commands[0]
    assert command.quote_source == "tq_fallback"
    assert command.reduce_only is True
    assert command.offset.value in ("CLOSE", "CLOSE_TODAY", "CLOSE_YESTERDAY")
    assert reader.tq_calls[0]["max_age_seconds"] == PROTECTIVE_TQ_FALLBACK_MAX_AGE_SECONDS
    row = await _row(db, "po-ctp-d-0")
    assert row.trigger_quote_source == "tq_fallback"
    events = await _wait_risk_event(db, "PROTECTIVE_QUOTE_FALLBACK")
    assert events[0].severity == RiskSeverity.HIGH
    assert events[0].detail["quote_source"] == "tq_fallback"


@pytest.mark.parametrize(
    "reason",
    [
        QuoteUnavailableReason.TQ_STALE,
        QuoteUnavailableReason.MARKET_CLOSED,
        QuoteUnavailableReason.CONTRACT_MISMATCH,
        QuoteUnavailableReason.INVALID_PAYLOAD,
    ],
)
async def test_tq_fallback_rejected_keeps_armed_and_writes_p1(
    db: Database, monkeypatch: pytest.MonkeyPatch, reason: QuoteUnavailableReason
) -> None:
    """TQ 有快照但过期/收盘/合约不符/无价：保持 ARMED、P1 FALLBACK_REJECTED。"""
    patch_protective_database(monkeypatch, db)
    monkeypatch.setattr(tg_module, "database", db)
    [(owner_id, account_id, _)] = await _seed(db)
    reader = _Reader(
        health=_health(False),
        tq=lambda **_: _unavailable("tq", reason),
    )
    executor = _Executor(db)
    session = _session(owner_id, account_id, executor)
    gateway = _gateway(reader, account_id)
    try:
        await gateway._check_protectives({account_id: session})  # noqa: SLF001
    finally:
        gateway._quote_redis.close()
    assert executor.commands == []
    row = await _row(db, "po-ctp-d-0")
    assert row.status == "ARMED"
    assert row.trigger_quote_source is None
    events = await _wait_risk_event(db, "PROTECTIVE_FALLBACK_REJECTED")
    assert events[0].severity == RiskSeverity.HIGH
    assert events[0].detail["reason"] == reason.value
    assert events[0].detail["quote_source"] == "tq_fallback"


@pytest.mark.parametrize(
    "reason",
    [
        QuoteUnavailableReason.TQ_NO_SNAPSHOT,
        QuoteUnavailableReason.REDIS_UNAVAILABLE,
    ],
)
async def test_tq_unavailable_keeps_armed_and_writes_p0(
    db: Database, monkeypatch: pytest.MonkeyPatch, reason: QuoteUnavailableReason
) -> None:
    """完全无行情（key 缺失/Redis 不可用）：保持 ARMED、P0，不静默跳过。"""
    patch_protective_database(monkeypatch, db)
    monkeypatch.setattr(tg_module, "database", db)
    [(owner_id, account_id, _)] = await _seed(db)
    reader = _Reader(
        health=_health(False),
        tq=lambda **_: _unavailable("tq", reason),
    )
    executor = _Executor(db)
    session = _session(owner_id, account_id, executor)
    gateway = _gateway(reader, account_id)
    try:
        await gateway._check_protectives({account_id: session})  # noqa: SLF001
    finally:
        gateway._quote_redis.close()
    assert executor.commands == []
    row = await _row(db, "po-ctp-d-0")
    assert row.status == "ARMED"
    assert row.trigger_quote_source is None
    events = await _wait_risk_event(db, "PROTECTIVE_QUOTE_UNAVAILABLE")
    assert events[0].severity == RiskSeverity.CRITICAL
    assert events[0].detail["reason"] == reason.value


async def test_alert_is_throttled_but_retries_each_cycle(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1 限频只影响事件条数；每个周期继续尝试，行情恢复后立即触发。"""
    patch_protective_database(monkeypatch, db)
    monkeypatch.setattr(tg_module, "database", db)
    [(owner_id, account_id, _)] = await _seed(db)
    state = {"fresh": False}

    def tq(**_: Any) -> QuoteSnapshot:
        if state["fresh"]:
            return _available("tq", ts=datetime.now(), quality=QuoteQuality.DISPLAY_ONLY)
        return _unavailable("tq", QuoteUnavailableReason.TQ_STALE)

    reader = _Reader(health=_health(False), tq=tq)
    executor = _Executor(db)
    session = _session(owner_id, account_id, executor)
    gateway = _gateway(reader, account_id)
    try:
        await gateway._check_protectives({account_id: session})  # noqa: SLF001
        await gateway._check_protectives({account_id: session})  # noqa: SLF001  # 仍在重试
        state["fresh"] = True
        await gateway._check_protectives({account_id: session})  # noqa: SLF001
    finally:
        gateway._quote_redis.close()
    events = await _risk_events(db, "PROTECTIVE_FALLBACK_REJECTED")
    assert len(events) == 1  # 限频：未刷屏
    assert len(executor.commands) == 1  # 恢复后仍会触发
    assert executor.commands[0].quote_source == "tq_fallback"


async def test_unknown_environment_does_not_mark_tq_fallback(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """环境缓存缺失时不得默认 LIVE 走 TQ 回退（否则 SIM 被误标）。"""
    patch_protective_database(monkeypatch, db)
    monkeypatch.setattr(tg_module, "database", db)
    [(owner_id, account_id, _)] = await _seed(db)
    now = datetime.now()
    reader = _Reader(
        health=_health(False),
        tq=lambda **_: _available("tq", ts=now, quality=QuoteQuality.DISPLAY_ONLY),
    )
    executor = _Executor(db)
    session = _session(owner_id, account_id, executor)
    gateway = TradeGateway([], dry_run=True)
    gateway._quote_reader = reader  # type: ignore[assignment]  # noqa: SLF001
    # 故意不写 _account_environments：模拟 _sync_sessions 尚未填充。
    try:
        await gateway._check_protectives({account_id: session})  # noqa: SLF001
    finally:
        gateway._quote_redis.close()
    assert executor.commands == []
    assert reader.tq_calls == []  # 不得读 TQ，更不得标 tq_fallback
    assert (await _row(db, "po-ctp-d-0")).status == "ARMED"


async def test_md_healthy_but_ctp_quote_unusable_uses_tq_fallback(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """health.session_up=true 但本合约 CTP tick 不可执行：视为 MD 不健康走 TQ。"""
    patch_protective_database(monkeypatch, db)
    monkeypatch.setattr(tg_module, "database", db)
    [(owner_id, account_id, _)] = await _seed(db)
    now = datetime.now()
    reader = _Reader(
        health=_health(True),
        ctp=lambda **_: _unavailable("ctp", QuoteUnavailableReason.CTP_STALE),
        tq=lambda **_: _available("tq", ts=now, quality=QuoteQuality.DISPLAY_ONLY),
    )
    executor = _Executor(db)
    session = _session(owner_id, account_id, executor)
    gateway = _gateway(reader, account_id)
    try:
        await gateway._check_protectives({account_id: session})  # noqa: SLF001
    finally:
        gateway._quote_redis.close()
    assert len(executor.commands) == 1
    assert executor.commands[0].quote_source == "tq_fallback"
    assert executor.commands[0].reduce_only is True


async def test_account_isolation_for_health_and_trigger(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """账号隔离：A 的 CTP 健康只触发 A；B 的 MD 不健康 + TQ 过期保持 ARMED。"""
    patch_protective_database(monkeypatch, db)
    monkeypatch.setattr(tg_module, "database", db)
    seeded = await _seed(db, instances=2)
    (owner_a, account_a, _), (owner_b, account_b, _) = seeded
    now = datetime.now()

    def health(account_id: int) -> dict[str, Any]:
        return _health(account_id == account_a)

    def ctp(**kwargs: Any) -> QuoteSnapshot:
        if kwargs["account_id"] == account_a:
            return _available("ctp", ts=now, account_id=account_a)
        return _unavailable("ctp", QuoteUnavailableReason.CTP_NO_TICK)

    def tq(**_: Any) -> QuoteSnapshot:
        return _unavailable("tq", QuoteUnavailableReason.TQ_STALE)

    reader = _Reader(health=health, ctp=ctp, tq=tq)
    executor_a = _Executor(db)
    executor_b = _Executor(db)
    sessions = {
        account_a: _session(owner_a, account_a, executor_a),
        account_b: _session(owner_b, account_b, executor_b),
    }
    gateway = TradeGateway([], dry_run=True)
    gateway._account_environments[account_a] = "LIVE"  # noqa: SLF001
    gateway._account_environments[account_b] = "LIVE"  # noqa: SLF001
    gateway._quote_reader = reader  # type: ignore[assignment]  # noqa: SLF001
    try:
        await gateway._check_protectives(sessions)  # noqa: SLF001
    finally:
        gateway._quote_redis.close()
    assert [command.account_id for command in executor_a.commands] == [account_a]
    assert executor_b.commands == []
    # B 的 MD 不健康：只读自己的 health 后直接走 TQ，不能借用 A 的 CTP。
    assert {call["account_id"] for call in reader.ctp_calls} == {account_a}
    assert set(reader.health_calls) == {account_a, account_b}
    assert (await _row(db, "po-ctp-d-0")).trigger_quote_source == "ctp"
    assert (await _row(db, "po-ctp-d-1")).status == "ARMED"
    assert (await _row(db, "po-ctp-d-1")).trigger_quote_source is None


# ---------------------------------------------------------------- TQ 5s 边界（reader 层）


class _SyncClient:
    def __init__(self, payload: str | None) -> None:
        self.payload = payload
        self.keys: list[str] = []

    def get(self, key: str) -> str | None:
        self.keys.append(key)
        # 只对 TQ 品种键返回 payload；CTP 账号键必须为空，模拟“LIVE 无 CTP tick”。
        return self.payload if ":md:last:" in key else None


def _tq_payload(ts: datetime, *, last: str = "2990", contract: str = CONTRACT, **extra: Any) -> str:
    import json

    payload: dict[str, Any] = {
        "source": "tq",
        "ts": ts.isoformat(),
        "last": last,
        "contract": contract,
        "volume": "10",
    }
    payload.update(extra)
    return json.dumps(payload)


def test_tq_fallback_accepts_within_5s_and_rejects_beyond() -> None:
    """5s 是硬边界：4.9s 可用、5.1s 判 TQ_STALE；均不得 executable。"""
    now = datetime(2026, 11, 18, 10, 0)
    reader = QuoteSnapshotReader(
        sync_client=_SyncClient(_tq_payload(now.replace(second=0) - timedelta(seconds=4.9)))  # type: ignore[arg-type]
    )
    ok = reader.read_tq_fallback_sync(
        symbol=SYMBOL,
        contract=CONTRACT,
        max_age_seconds=PROTECTIVE_TQ_FALLBACK_MAX_AGE_SECONDS,
        now=now,
    )
    assert ok.available is True
    assert ok.executable is False
    assert ok.quality is QuoteQuality.DISPLAY_ONLY

    stale_reader = QuoteSnapshotReader(
        sync_client=_SyncClient(_tq_payload(now.replace(second=0) - timedelta(seconds=5.1)))  # type: ignore[arg-type]
    )
    stale = stale_reader.read_tq_fallback_sync(
        symbol=SYMBOL,
        contract=CONTRACT,
        max_age_seconds=PROTECTIVE_TQ_FALLBACK_MAX_AGE_SECONDS,
        now=now,
    )
    assert stale.available is False
    assert stale.reason is QuoteUnavailableReason.TQ_STALE


def test_tq_fallback_rejects_contract_mismatch_closed_and_zero_last() -> None:
    """合约不符 / closed / last≤0 一律不可用于回退。"""
    now = datetime(2026, 11, 18, 10, 0)
    mismatch = QuoteSnapshotReader(
        sync_client=_SyncClient(_tq_payload(now.replace(second=0), contract="rb2705"))  # type: ignore[arg-type]
    )
    result = mismatch.read_tq_fallback_sync(
        symbol=SYMBOL, contract=CONTRACT, max_age_seconds=5.0, now=now
    )
    assert result.reason is QuoteUnavailableReason.CONTRACT_MISMATCH

    zero = QuoteSnapshotReader(
        sync_client=_SyncClient(_tq_payload(now.replace(second=0), last="0"))  # type: ignore[arg-type]
    )
    result = zero.read_tq_fallback_sync(
        symbol=SYMBOL, contract=CONTRACT, max_age_seconds=5.0, now=now
    )
    assert result.available is False

    # 收盘后：TQ 最后快照属于已结束 session，不做回退（不把收盘价当触发价）。
    evening = datetime(2026, 11, 18, 16, 0)
    closed = QuoteSnapshotReader(
        sync_client=_SyncClient(_tq_payload(datetime(2026, 11, 18, 15, 0)))  # type: ignore[arg-type]
    )
    result = closed.read_tq_fallback_sync(
        symbol=SYMBOL, contract=CONTRACT, max_age_seconds=5.0, now=evening
    )
    assert result.reason is QuoteUnavailableReason.MARKET_CLOSED


def test_tq_fallback_rejects_payload_available_false_or_closed() -> None:
    """P1：payload 显式 available=false / quality=closed 时即使 ts 新鲜也拒。"""
    now = datetime(2026, 11, 18, 10, 0)
    closed = QuoteSnapshotReader(
        sync_client=_SyncClient(
            _tq_payload(now.replace(second=0), quality="closed", available=True)
        )  # type: ignore[arg-type]
    )
    result = closed.read_tq_fallback_sync(
        symbol=SYMBOL, contract=CONTRACT, max_age_seconds=5.0, now=now
    )
    assert result.available is False
    assert result.reason is QuoteUnavailableReason.MARKET_CLOSED

    unavailable = QuoteSnapshotReader(
        sync_client=_SyncClient(
            _tq_payload(now.replace(second=0), quality="unavailable", available=False)
        )  # type: ignore[arg-type]
    )
    result = unavailable.read_tq_fallback_sync(
        symbol=SYMBOL, contract=CONTRACT, max_age_seconds=5.0, now=now
    )
    assert result.available is False
    assert result.reason is QuoteUnavailableReason.INVALID_PAYLOAD


def test_tq_fallback_rejects_payload_from_other_source() -> None:
    """来源字段不是 tq（例如被混写）时必须拒绝，避免跨源拼接。"""
    now = datetime(2026, 11, 18, 10, 0)
    import json

    payload = json.dumps(
        {"source": "ctp", "ts": now.replace(second=0).isoformat(), "last": "2990", "contract": CONTRACT}
    )
    reader = QuoteSnapshotReader(sync_client=_SyncClient(payload))  # type: ignore[arg-type]
    result = reader.read_tq_fallback_sync(
        symbol=SYMBOL, contract=CONTRACT, max_age_seconds=5.0, now=now
    )
    assert result.available is False
    assert result.reason is QuoteUnavailableReason.INVALID_PAYLOAD


def test_md_health_missing_is_none() -> None:
    """health key 缺失 → None（调用方 fail-closed 判 MD 不健康）。"""
    reader = QuoteSnapshotReader(sync_client=_SyncClient(None))  # type: ignore[arg-type]
    assert reader.read_md_health_sync(7) is None


async def test_ordinary_open_unaffected_by_tq_fallback(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """普通开仓不走保护单路径：TQ 回退价格绝不进入 _read_quote 的 LIVE 执行源。"""
    monkeypatch.setattr(tg_module, "database", db)
    [(owner_id, account_id, _)] = await _seed(db)
    now = datetime.now()
    client = _SyncClient(_tq_payload(now.replace(microsecond=0)))
    reader = QuoteSnapshotReader(sync_client=client)  # type: ignore[arg-type]
    snapshot = reader.read_sync(
        environment="LIVE",
        account_id=account_id,
        symbol=SYMBOL,
        contract=CONTRACT,
        purpose=QuotePurpose.EXECUTION,
    )
    assert snapshot.available is False
    assert snapshot.reason is QuoteUnavailableReason.CTP_NO_TICK

