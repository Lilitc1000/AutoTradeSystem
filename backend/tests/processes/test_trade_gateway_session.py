"""trade_gateway 会话同步 / 服务窗口 / 账号切换与停止用例。

由 ``test_trade_gateway.py`` 按场景拆出；仅移动定义与 import，
测试函数体/断言/parametrize/fixture 语义不变。
"""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime
from typing import Any, cast

import pytest
from sqlalchemy import select

from futures_trading.processes import trade_gateway as tg_module
from futures_trading.processes import trade_gateway_session_resync as tg_resync
from futures_trading.processes import trade_gateway_session_sync as tg_session_sync
from futures_trading.processes.trade_gateway import GatewaySession, TradeGateway
from futures_trading.processes.trade_gateway_helpers import INACTIVE_DRAIN_SECONDS
from futures_trading.processes.trade_gateway_support import _ScopedBus
from futures_trading.trading.application.execution import broker_sync as broker_sync_module
from futures_trading.trading.application.execution import fill_writer as fill_writer_module
from futures_trading.trading.application.execution import reconcile_status_store as reconcile_status_store_module
from futures_trading.trading.application.execution.fill_writer import FillWriter
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database
from tests.support.protective import patch_protective_database

from ._outbox_gateway_support import patch_gateway_db
from ._trade_gateway_core_support import PAYLOAD, FakeExecutor, _CaptureBus, _outbox_envelope, _StopGateway
from ._trade_gateway_core_support import _stub_outbox_store as _stub_outbox_store
from ._trade_gateway_resync_support import (
    _account_snapshot,
    _broker_snapshot,
    _FlakyResyncGateway,
    _patch_window_gateway,
    _ResyncGateway,
    _seed_resync_account,
    _silence_redis,
    _wait_until,
    _window_config,
    _WindowGateway,
)


async def test_deactivated_session_is_drained_before_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway = TradeGateway([], dry_run=True)
    fake_gateway = _StopGateway()
    session = GatewaySession(
        account_id=7,
        owner_id=1,
        user_id="u",
        gateway=fake_gateway,
        executor=None,
        deactivated_at=asyncio.get_running_loop().time(),
    )
    session.active = False
    sessions = {7: session}

    async def no_configs() -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(gateway, "_active_configs", no_configs)
    try:
        await gateway._sync_sessions(sessions, {}, lambda _c: None, cast(tg_module.MessageBus, object()))
        assert 7 in sessions  # drain 窗口内保留旧会话
        assert fake_gateway.stopped is False
        session.deactivated_at = asyncio.get_running_loop().time() - INACTIVE_DRAIN_SECONDS - 1
        await gateway._sync_sessions(sessions, {}, lambda _c: None, cast(tg_module.MessageBus, object()))
        assert 7 not in sessions
        assert fake_gateway.stopped is True
    finally:
        gateway._quote_redis.close()


async def test_sync_sessions_runs_full_resync_on_first_connect(db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    """网关进程重启后首次连接也要补拉快照（不只是周期对账）。"""
    patch_gateway_db(monkeypatch, db)
    monkeypatch.setattr(broker_sync_module, "database", db)
    await _silence_redis(monkeypatch)
    account_id = await _seed_resync_account(db)
    fake_gateway = _ResyncGateway(_broker_snapshot(), epoch=1)

    import futures_trading.trading.infrastructure.ctp.adapters as adapters_module

    monkeypatch.setattr(adapters_module, "CtpTradeGateway", lambda *_a, **_kw: fake_gateway)
    gateway = TradeGateway([], dry_run=True)

    async def active_configs() -> list[dict[str, Any]]:
        return [
            {
                "account_id": account_id,
                "owner_id": None,
                "user_id": "resync-user",
                "broker_id": "9999",
                "password": "x",
                "app_id": "",
                "auth_code": "",
                "md_front": "tcp://a",
                "trade_front": "tcp://a",
            }
        ]

    sessions: dict[int, GatewaySession] = {}
    monkeypatch.setattr(gateway, "_active_configs", active_configs)
    # 本用例验证重启补拉，不验证窗口门控；固定为允许，避免依赖真实时钟。
    monkeypatch.setattr(tg_session_sync, "trade_connection_allowed", lambda *_a, **_k: True)
    try:
        await gateway._sync_sessions(sessions, {}, lambda _c: None, object())
    finally:
        gateway._quote_redis.close()
    assert account_id in sessions
    assert sessions[account_id].reconciled is True
    assert sessions[account_id].epoch == 1
    async with db.session() as db_session:
        orders = (await db_session.execute(select(models.Order))).scalars().all()
        trades = (await db_session.execute(select(models.Trade))).scalars().all()
    assert [order.order_id for order in orders] == ["ctp:1:2:101"]
    assert [trade.trade_id for trade in trades] == ["TR-1"]


async def test_sync_sessions_does_not_start_simnow_7x24_outside_service_window(
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    """SIMNOW_7X24 窗口外不启动交易 worker，只打一条含下次窗口的 INFO。"""
    gateway = TradeGateway([], dry_run=True)

    async def active_configs() -> list[dict[str, Any]]:
        return [_window_config()]

    monkeypatch.setattr(gateway, "_active_configs", active_configs)
    monkeypatch.setattr(tg_session_sync, "trade_connection_allowed", lambda *_a, **_k: False)
    created = _patch_window_gateway(monkeypatch, gateway)
    sessions: dict[int, GatewaySession] = {}
    try:
        await gateway._sync_sessions(sessions, {}, lambda _c: None, object())
        # 5s 周期重复调用不得刷屏：同一关闭期只记录一次。
        await gateway._sync_sessions(sessions, {}, lambda _c: None, object())
    finally:
        gateway._quote_redis.close()

    assert sessions == {}
    assert created == []
    output = capfd.readouterr().out
    assert output.count("不在交易连接窗口") == 1
    assert "SIMNOW_7X24" in output
    assert "下次窗口开启" in output


async def test_sync_sessions_stops_existing_session_outside_service_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """窗口外已有会话：主动停止交易 worker（不重连），避免持续 4097。"""
    gateway = TradeGateway([], dry_run=True)
    fake_gateway = _WindowGateway()
    session = GatewaySession(
        account_id=318,
        owner_id=None,
        user_id="window-user",
        gateway=fake_gateway,
        executor=None,
    )
    sessions = {318: session}

    async def active_configs() -> list[dict[str, Any]]:
        return [_window_config()]

    monkeypatch.setattr(gateway, "_active_configs", active_configs)
    monkeypatch.setattr(tg_session_sync, "trade_connection_allowed", lambda *_a, **_k: False)
    _patch_window_gateway(monkeypatch, gateway)
    try:
        await gateway._sync_sessions(sessions, {}, lambda _c: None, object())
    finally:
        gateway._quote_redis.close()

    assert sessions == {}
    assert fake_gateway.stopped is True


async def test_sync_sessions_recovers_simnow_7x24_when_window_reopens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """窗口关闭 → 停止/不启动；窗口恢复后下一个 5s 周期自动重新建连。"""
    gateway = TradeGateway([], dry_run=True)
    state = {"allowed": False}

    async def active_configs() -> list[dict[str, Any]]:
        return [_window_config()]

    monkeypatch.setattr(gateway, "_active_configs", active_configs)
    monkeypatch.setattr(tg_session_sync, "trade_connection_allowed", lambda *_a, **_k: state["allowed"])
    created = _patch_window_gateway(monkeypatch, gateway)
    sessions: dict[int, GatewaySession] = {}
    try:
        await gateway._sync_sessions(sessions, {}, lambda _c: None, object())
        assert sessions == {}
        assert created == []

        state["allowed"] = True
        await gateway._sync_sessions(sessions, {}, lambda _c: None, object())
        assert 318 in sessions
        assert sessions[318].gateway.started is True

        state["allowed"] = False
        await gateway._sync_sessions(sessions, {}, lambda _c: None, object())
        assert 318 not in sessions
        assert created[0].stopped is True

        state["allowed"] = True
        await gateway._sync_sessions(sessions, {}, lambda _c: None, object())
        assert 318 in sessions
        assert len(created) == 2
    finally:
        gateway._quote_redis.close()


# ---- P1：启动窗口先订阅再连 CTP ----


class _LiveBus:
    """可动态投递的消息总线替身（模拟 Redis pub/sub，无回放）。"""

    def __init__(self) -> None:
        self._subscribers: dict[str, list[asyncio.Queue[tuple[str, dict[str, Any]]]]] = {}
        self.published: list[tuple[str, dict[str, Any]]] = []

    async def subscribe(self, *channels: str):
        queue: asyncio.Queue[tuple[str, dict[str, Any]]] = asyncio.Queue()
        for channel in channels:
            self._subscribers.setdefault(channel, []).append(queue)
        try:
            while True:
                yield await queue.get()
        finally:
            for channel in channels:
                if queue in self._subscribers.get(channel, []):
                    self._subscribers[channel].remove(queue)

    async def publish(self, channel: str, payload: dict[str, Any]) -> None:
        self.published.append((channel, payload))
        for subscriber in list(self._subscribers.get(channel, [])):
            subscriber.put_nowait((channel, payload))

    async def close(self) -> None:
        return None


class _SessionStopGateway:
    session_epoch = 0

    async def stop(self) -> None:
        return None


async def test_order_consumer_starts_before_ctp_connect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """先启动 trade.order 消费者再连接 CTP；启动窗口指令不被丢弃。"""
    gateway = TradeGateway([], dry_run=False)
    events: list[str] = []
    executor = FakeExecutor()

    async def no_prepare(_symbol: str, _account_id: int | None = None) -> None:
        return None

    async def no_refresh(_session: Any) -> None:
        return None

    async def no_lock(_command: Any) -> None:
        return None

    monkeypatch.setattr(gateway, "_ensure_symbol", no_prepare)
    monkeypatch.setattr(gateway, "_refresh_session_orders", no_refresh)
    monkeypatch.setattr(tg_module, "_ensure_not_locked", no_lock)

    # F-82：本用例验证"消费者先于 CTP 连接启动"，不建真实 PG 账号；
    # 出口幂等占位用测试替身放行（占位失败路径由 idempot 专用用例覆盖）。
    async def allow_reserve(_command: Any) -> bool:
        return True

    monkeypatch.setattr(tg_module, "_reserve_order", allow_reserve)

    # F-87：本用例不建真实用户/实例，权限校验用测试替身放行（权限拒绝
    # 路径由 TestOrderPermission 覆盖）。
    async def allow_permission(_command: Any) -> str | None:
        return None

    monkeypatch.setattr(tg_module, "_order_permission_denied", allow_permission)
    monkeypatch.setattr(tg_module, "MessageBus", _LiveBus)

    # 本用例只验"消费者先于 CTP 连接启动"，不验启动预检本身：
    # 打桩预检直接通过并跳过 degraded 状态写 Redis，避免真实 DB/Redis 探测与
    # 失败退避（10s×N）造成慢测；预检失败/恢复路径由专用用例覆盖。
    async def preflight_ok() -> reconcile_status_store_module.StartupPreflight:
        return reconcile_status_store_module.StartupPreflight(ok=True, checked_at=datetime.now(UTC))

    async def no_write_preflight_status(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(tg_resync, "_run_startup_preflight", preflight_ok)
    monkeypatch.setattr(reconcile_status_store_module, "write_preflight_status", no_write_preflight_status)

    original_consume = tg_module.consume_orders

    async def marked_consumer(*args: Any, **kwargs: Any) -> None:
        events.append("consumer_start")
        await original_consume(*args, **kwargs)

    monkeypatch.setattr(tg_module, "consume_orders", marked_consumer)

    session = GatewaySession(
        account_id=7,
        owner_id=None,
        user_id="u",
        gateway=_SessionStopGateway(),
        executor=executor,
        reconciled=True,
        resync_complete=True,
        epoch=0,
    )

    async def fake_sync(
        sessions: dict[int, GatewaySession],
        _instruments: dict[str, Any],
        _tick_provider: Any,
        bus: Any,
    ) -> None:
        # 让已创建的消费任务先订阅（真实 _sync_sessions 首行就是 await DB/CTP）
        await asyncio.sleep(0)
        events.append("sync_start")
        sessions[7] = session
        # 模拟“连接/重启同步尚未完成”的启动窗口内到达的报单
        await bus.publish(
            tg_module.ORDER_CHANNEL,
            _outbox_envelope({**PAYLOAD, "account_id": 7}),
        )
        for _ in range(200):
            if executor.calls:
                break
            await asyncio.sleep(0.01)
        raise RuntimeError("stop-after-startup-window")

    monkeypatch.setattr(gateway, "_sync_sessions", fake_sync)
    with pytest.raises(RuntimeError, match="stop-after-startup-window"):
        await gateway._run()

    assert events.index("consumer_start") < events.index("sync_start")
    assert len(executor.calls) == 1  # 启动窗口的 trade.order 已被消费
    assert executor.calls[0].contract == "rb2701"


async def test_sync_sessions_reschedules_incomplete_resync(db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    """P0：周期会话同步发现 resync_complete=False 且无任务时重新发起。"""
    patch_gateway_db(monkeypatch, db)
    monkeypatch.setattr(broker_sync_module, "database", db)
    await _silence_redis(monkeypatch)
    account_id = await _seed_resync_account(db)
    fake = _FlakyResyncGateway([{"positions": [], "orders": [], "trades": []}], epoch=2)
    session = GatewaySession(
        account_id=account_id,
        owner_id=None,
        user_id="u",
        gateway=fake,
        executor=FakeExecutor(),
        reconciled=False,
        epoch=2,
        resync_complete=False,
        active=True,
    )
    sessions = {account_id: session}
    gateway = TradeGateway([], dry_run=True)

    async def active_configs() -> list[dict[str, Any]]:
        return [
            {
                "account_id": account_id,
                "owner_id": None,
                "user_id": "resync-user",
                "broker_id": "9999",
                "password": "x",
                "app_id": "",
                "auth_code": "",
                "md_front": "tcp://a",
                "trade_front": "tcp://a",
            }
        ]

    monkeypatch.setattr(gateway, "_active_configs", active_configs)
    # 本用例验证 resync 重排，不验证窗口门控；固定为允许，避免依赖真实时钟。
    monkeypatch.setattr(tg_session_sync, "trade_connection_allowed", lambda *_a, **_k: True)
    try:
        await gateway._sync_sessions(sessions, {}, lambda _c: None, object())
        task = gateway._resync_tasks.get(account_id)
        assert task is not None
        await task
        assert session.resync_complete is True
        assert session.reconciled is True
    finally:
        for task in list(gateway._resync_tasks.values()):
            task.cancel()
        await asyncio.gather(*gateway._resync_tasks.values(), return_exceptions=True)
        gateway._quote_redis.close()


async def test_reactivated_account_triggers_resync(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """inactive→active 必须作废旧对账结论并重新调度 resync。

    resync 成功后调用 ``_reconcile_session``，同轮执行柜台 flat 保护单 sweep
    （重新激活覆盖，无需额外 retained 周期轮询）。
    """
    gateway = TradeGateway([], dry_run=True)
    session = GatewaySession(
        account_id=7,
        owner_id=None,
        user_id="u",
        gateway=_SessionStopGateway(),
        executor=FakeExecutor(),
        reconciled=True,
        resync_complete=True,
        active=False,
        epoch=2,
    )
    sessions = {7: session}
    calls: list[tuple[int, float]] = []

    def fake_schedule(account_id: int, _sessions: dict[int, GatewaySession], *, delay: float = 0.0) -> None:
        calls.append((account_id, delay))

    async def active_configs() -> list[dict[str, Any]]:
        return [
            {
                "account_id": 7,
                "owner_id": None,
                "user_id": "u",
                "broker_id": "9999",
                "password": "x",
                "app_id": "",
                "auth_code": "",
                "md_front": "tcp://a",
                "trade_front": "tcp://a",
            }
        ]

    monkeypatch.setattr(gateway, "_schedule_resync", fake_schedule)
    monkeypatch.setattr(gateway, "_active_configs", active_configs)
    try:
        await gateway._sync_sessions(sessions, {}, lambda _c: None, object())
    finally:
        gateway._quote_redis.close()

    assert session.active is True
    assert session.reconciled is False
    assert session.resync_complete is False
    assert len(calls) == 1 and calls[0][0] == 7


async def test_account_switch_a_b_a_isolated_and_completes_within_180s(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A→B→A 切换各触发 resync；A/B 数据不串，单测模拟耗时 <180s。"""
    patch_gateway_db(monkeypatch, db)
    monkeypatch.setattr(broker_sync_module, "database", db)
    await _silence_redis(monkeypatch)
    a_id = await _seed_resync_account(db, user_id="user-a", trade_front="tcp://a")
    b_id = await _seed_resync_account(db, user_id="user-b", trade_front="tcp://b")
    fake_a = _ResyncGateway(_account_snapshot(order_ref="101", trade_id="TR-A"), epoch=1)
    fake_b = _ResyncGateway(_account_snapshot(order_ref="201", trade_id="TR-B"), epoch=1)
    now = asyncio.get_running_loop().time()
    session_a = GatewaySession(
        account_id=a_id,
        owner_id=None,
        user_id="user-a",
        gateway=fake_a,
        executor=FakeExecutor(),
        active=True,
        resync_complete=True,
        reconciled=True,
        epoch=1,
    )
    session_b = GatewaySession(
        account_id=b_id,
        owner_id=None,
        user_id="user-b",
        gateway=fake_b,
        executor=FakeExecutor(),
        active=False,
        deactivated_at=now,
        resync_complete=False,
        reconciled=False,
        epoch=1,
    )
    sessions = {a_id: session_a, b_id: session_b}
    gateway = TradeGateway([], dry_run=True)
    active: list[int] = [b_id]

    def config(account_id: int, user_id: str, front: str) -> dict[str, Any]:
        return {
            "account_id": account_id,
            "owner_id": None,
            "user_id": user_id,
            "broker_id": "9999",
            "password": "x",
            "app_id": "",
            "auth_code": "",
            "md_front": "tcp://a",
            "trade_front": front,
        }

    async def active_configs() -> list[dict[str, Any]]:
        return [
            config(a_id, "user-a", "tcp://a") if item == a_id else config(b_id, "user-b", "tcp://b") for item in active
        ]

    monkeypatch.setattr(gateway, "_active_configs", active_configs)
    # 本用例验证 A→B→A 切换，不验证窗口门控；固定为允许，避免依赖真实时钟。
    monkeypatch.setattr(tg_session_sync, "trade_connection_allowed", lambda *_a, **_k: True)
    started = time.monotonic()
    try:
        # A → B：A 进入 drain，B 重新激活并补拉
        await gateway._sync_sessions(sessions, {}, lambda _c: None, object())
        await _wait_until(lambda: session_b.resync_complete and not gateway._resync_tasks)
        assert session_a.active is False
        assert a_id in sessions  # drain 窗口内保留旧会话
        # B → A：B 进入 drain，A 重新激活并补拉
        active[:] = [a_id]
        await gateway._sync_sessions(sessions, {}, lambda _c: None, object())
        await _wait_until(lambda: session_a.resync_complete and not gateway._resync_tasks)
        elapsed = time.monotonic() - started
        assert elapsed < 180.0
        assert session_a.active is True
        assert session_b.active is False
        assert a_id in sessions and b_id in sessions
        async with db.session() as db_session:
            trades = (await db_session.execute(select(models.Trade).order_by(models.Trade.id))).scalars().all()
            orders = (await db_session.execute(select(models.Order))).scalars().all()
        # A/B 各自一行，同 trade_id 也不跨账号合并
        assert {(int(row.account_id), row.trade_id) for row in trades} == {
            (a_id, "TR-A"),
            (b_id, "TR-B"),
        }
        assert {int(row.account_id) for row in orders} == {a_id, b_id}
        # A 的查询口径只看到 A 的成交
        assert [row.trade_id for row in trades if int(row.account_id) == a_id] == ["TR-A"]
    finally:
        for task in list(gateway._resync_tasks.values()):
            task.cancel()
        await asyncio.gather(*gateway._resync_tasks.values(), return_exceptions=True)
        gateway._quote_redis.close()


async def test_draining_account_delayed_fill_persists_to_old_account(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """账号停用 drain 窗口内到达的延迟成交仍写入旧账号。"""
    monkeypatch.setattr(fill_writer_module, "database", db)
    patch_protective_database(monkeypatch, db)
    a_id = await _seed_resync_account(db)
    session = GatewaySession(
        account_id=a_id,
        owner_id=None,
        user_id="u",
        gateway=_SessionStopGateway(),
        executor=FakeExecutor(),
        active=False,
        deactivated_at=asyncio.get_running_loop().time(),
        resync_complete=True,
        reconciled=True,
    )
    sessions = {a_id: session}
    gateway = TradeGateway([], dry_run=True)

    async def no_configs() -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(gateway, "_active_configs", no_configs)
    try:
        await gateway._sync_sessions(sessions, {}, lambda _c: None, object())
        assert a_id in sessions  # drain 窗口内旧会话未断开
        parent = _CaptureBus()
        scoped = _ScopedBus(cast(tg_module.MessageBus, parent), a_id)
        await scoped.publish(
            "trade.fill",
            {
                "order_id": f"drain-{a_id}",
                "instance_id": "manual",
                "contract": "rb2701",
                "symbol": "rb",
                "direction": "LONG",
                "offset": "OPEN",
                "quantity": "1",
                "filled_quantity": "1",
                "avg_fill_price": "3067",
                "price": "3067",
                "commission": "0",
                "trade_id": "drain-trade-1",
                "status": "FILLED",
                "ts": "14:05:30",
            },
        )
        payload = parent.published[0][1]
        assert payload["account_id"] == a_id
        assert await FillWriter().persist(payload) is True
    finally:
        gateway._quote_redis.close()
    async with db.session() as db_session:
        trades = (await db_session.execute(select(models.Trade))).scalars().all()
    assert len(trades) == 1
    assert trades[0].trade_id == "drain-trade-1"
    assert int(trades[0].account_id) == a_id


async def test_cancel_resync_tasks_clears_pending_and_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P2：退出时统一取消 resync 任务并清空 pending/retries。"""
    gateway = TradeGateway([], dry_run=True)

    async def never(_session: GatewaySession, *, sessions: Any = None) -> bool:
        del sessions
        await asyncio.sleep(3600)
        return True

    monkeypatch.setattr(gateway, "_resync_session", never)
    session = GatewaySession(
        account_id=7,
        owner_id=None,
        user_id="u",
        gateway=_SessionStopGateway(),
        executor=FakeExecutor(),
        resync_complete=False,
        active=True,
    )
    sessions = {7: session}
    try:
        gateway._schedule_resync(7, sessions, delay=0)
        gateway._resync_pending.add(7)
        gateway._resync_retries[7] = 3
        await asyncio.sleep(0)
        task = gateway._resync_tasks[7]
        await gateway._cancel_resync_tasks()
        assert task.cancelled()
        assert gateway._resync_tasks == {}
        assert gateway._resync_pending == set()
        assert gateway._resync_retries == {}
    finally:
        gateway._quote_redis.close()
