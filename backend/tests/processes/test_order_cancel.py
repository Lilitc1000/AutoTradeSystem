"""W1-06 系统撤单测试：API 权限/审计/幂等 + trade_gateway 总线消费 + 终态/对账。

覆盖：
- `POST /api/trading/orders/{order_id}/cancel`：账号归属、缺省激活账号、
  终态 409、重复撤单、审计先行；
- `trade.order.cancel` 总线事件发布与 trade_gateway 消费（Fake gateway）：
  路由到账号会话、未激活/未对账/resync 未完成/三件套缺失 fail-closed；
- 撤单终态投影 CANCELLED + audit_log + reconcile order_diffs 为空。
"""

from __future__ import annotations

import asyncio
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from futures_trading.processes import trade_gateway as tg_module
from futures_trading.processes.trade_gateway import (
    CANCEL_CHANNEL,
    STATUS_CHANNEL,
    _AccountRouter,
    _consume_cancels,
)
from futures_trading.trading.application import account_service as account_service_module
from futures_trading.trading.application import order_projection as order_projection_module
from futures_trading.trading.application import strategy_service as strategy_service_module
from futures_trading.trading.application.broker_sync import (
    apply_cancelled_orders_from_snapshot,
)
from futures_trading.trading.application.order_projection import persist_order_record
from futures_trading.trading.application.reconciliation import (
    broker_order,
    reconcile,
)
from futures_trading.trading.infrastructure.ctp.mapping import ctp_to_order_status
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.router import trading as trading_module

pytestmark = pytest.mark.asyncio


# ------------------------------------------------------------------ helpers


async def _seed_user(
    db: Database, username: str, *, role: str = "user"
) -> models.WebUser:
    async with db.session() as session:
        user = models.WebUser(username=username, password_hash="x", role=role)
        session.add(user)
        await session.flush()
        return user


async def _seed_account(
    db: Database,
    *,
    owner_id: int | None,
    name: str = "acct",
    active: bool = True,
    user_id: str | None = None,
) -> int:
    async with db.session() as session:
        agent_user_id = user_id or f"{name}-{owner_id}-{active}"
        account = models.TradeAccount(
            owner_id=owner_id,
            name=name,
            broker_id="9999",
            user_id=agent_user_id,
            encrypted_password="x",
            app_id="",
            encrypted_auth_code="",
            md_front="tcp://a",
            trade_front=f"tcp://{name}",
            is_active=active,
        )
        session.add(account)
        await session.flush()
        return int(account.id)


async def _seed_order(
    db: Database,
    *,
    account_id: int | None,
    order_id: str = "o-1",
    status: str = "SUBMITTED",
    filled: str = "0",
    order_ref: str | None = "101",
    front_id: int | None = 1,
    session_id: int | None = 2,
    instance_id: str = "manual",
) -> None:
    async with db.session() as session:
        session.add(
            models.Order(
                order_id=order_id,
                idempotency_key=f"ctp:{order_id}",
                account_id=account_id,
                instance_id=instance_id,
                contract="rb2701",
                symbol="rb",
                direction="LONG",
                offset="OPEN",
                quantity=Decimal("1"),
                price_type="LIMIT",
                limit_price=Decimal("3067"),
                status=status,
                filled_quantity=Decimal(filled),
                order_ref=order_ref,
                front_id=front_id,
                session_id=session_id,
            )
        )


async def _audits(db: Database, action: str) -> list[models.AuditLog]:
    async with db.session() as session:
        return list(
            (
                await session.execute(
                    select(models.AuditLog).where(models.AuditLog.action == action)
                )
            )
            .scalars()
            .all()
        )


class _FakeApiBus:
    """API 侧总线替身：只记录撤单事件。"""

    def __init__(self) -> None:
        self.cancels: list[dict[str, Any]] = []

    async def publish_order_cancel(self, payload: dict[str, Any]) -> None:
        self.cancels.append(payload)

    async def close(self) -> None:
        return None


class _FakeConsumeBus:
    """trade_gateway 消费侧总线替身：可注入消息 + 收集发布。"""

    def __init__(self, messages: list[tuple[str, dict[str, Any]]] | None = None) -> None:
        self._messages = messages or []
        self.published: list[tuple[str, dict[str, Any]]] = []

    async def subscribe(self, *channels):  # noqa: ARG002 - 对齐真 bus 签名
        for channel, payload in self._messages:
            yield channel, payload
        await asyncio.sleep(0)

    async def publish(self, channel: str, payload: dict[str, Any]) -> None:
        self.published.append((channel, payload))


def _wire_api(monkeypatch: pytest.MonkeyPatch, db: Database, bus: _FakeApiBus) -> None:
    monkeypatch.setattr(trading_module, "database", db)
    monkeypatch.setattr(account_service_module, "database", db)
    monkeypatch.setattr(strategy_service_module, "database", db)
    monkeypatch.setattr(trading_module, "MessageBus", lambda *_a, **_k: bus)


class _FakeCancelExecutor:
    def __init__(self, *, error: Exception | None = None) -> None:
        self.cancelled: list[str] = []
        self.error = error

    def cancel(self, order_id: str) -> Any:
        if self.error is not None:
            raise self.error
        self.cancelled.append(order_id)
        return SimpleNamespace(order_id=order_id, status="SUBMITTED")


class _FakeCancelSession:
    def __init__(
        self,
        account_id: int,
        *,
        active: bool = True,
        reconciled: bool = True,
        resync_complete: bool = True,
        epoch: int = 0,
        gateway_epoch: int = 0,
        error: Exception | None = None,
    ) -> None:
        self.account_id = account_id
        self.active = active
        self.reconciled = reconciled
        self.resync_complete = resync_complete
        self.epoch = epoch
        self.gateway = SimpleNamespace(session_epoch=gateway_epoch)
        self.executor = _FakeCancelExecutor(error=error)


def _router(
    sessions: dict[int, _FakeCancelSession],
    *,
    refreshed: list[int] | None = None,
) -> _AccountRouter:
    refreshed = refreshed if refreshed is not None else []

    async def prepare(_symbol: str) -> None:
        return None

    async def refresh(session: Any) -> None:
        refreshed.append(int(session.account_id))

    return _AccountRouter(sessions, prepare, refresh=refresh)


def _cancel_payload(order_id: str = "o-1", account_id: int | None = 1) -> dict[str, Any]:
    return {
        "order_id": order_id,
        "account_id": account_id,
        "actor": "alice",
        "reason": "unit-test",
        "requested_at": "2026-11-05T10:00:00+08:00",
    }


async def _status_payloads(bus: _FakeConsumeBus) -> list[dict[str, Any]]:
    return [payload for channel, payload in bus.published if channel == STATUS_CHANNEL]


# ------------------------------------------------------------------ API


async def test_cancel_publishes_event_and_writes_request_audit(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = await _seed_user(db, "cancel-owner")
    account_id = await _seed_account(db, owner_id=user.id)
    await _seed_order(db, account_id=account_id)
    bus = _FakeApiBus()
    _wire_api(monkeypatch, db, bus)

    result = await trading_module.cancel_order(
        "o-1", user, trading_module.CancelOrderIn(reason="risk off")
    )

    assert result["accepted"] is True
    assert result["order_id"] == "o-1"
    assert result["account_id"] == account_id
    assert result["status"] == "SUBMITTED"
    assert bus.cancels == [
        {
            "order_id": "o-1",
            "account_id": account_id,
            "actor": "cancel-owner",
            "reason": "risk off",
            "requested_at": bus.cancels[0]["requested_at"],
        }
    ]
    audits = await _audits(db, "order.cancel.request")
    assert len(audits) == 1
    assert audits[0].actor == "cancel-owner"
    assert audits[0].detail["result"] == "requested"
    assert audits[0].detail["order_ref"] == "101"
    assert audits[0].detail["front_id"] == 1
    assert audits[0].detail["session_id"] == 2


async def test_cancel_route_returns_202() -> None:
    paths = {getattr(route, "path", "") for route in trading_module.router.routes}
    # 撤单接口新增不得挤掉既有查询路由（曾因装饰器被替换误删 /trades）。
    assert "/api/trading/trades" in paths
    routes = [
        route
        for route in trading_module.router.routes
        if getattr(route, "path", "") == "/api/trading/orders/{order_id}/cancel"
    ]
    assert routes, "撤单路由未注册"
    assert routes[0].status_code == 202


async def test_cancel_defaults_to_active_account(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = await _seed_user(db, "cancel-active")
    first = await _seed_account(db, owner_id=user.id, name="a1", active=False)
    second = await _seed_account(db, owner_id=user.id, name="a2", active=True)
    await _seed_order(db, account_id=second, order_id="o-active")
    bus = _FakeApiBus()
    _wire_api(monkeypatch, db, bus)

    result = await trading_module.cancel_order("o-active", user, None)

    assert result["account_id"] == second
    assert bus.cancels[0]["account_id"] == second
    # 非激活账号的订单不能借缺省路由撤单。
    await _seed_order(db, account_id=first, order_id="o-inactive-account")
    with pytest.raises(HTTPException) as exc:
        await trading_module.cancel_order("o-inactive-account", user, None)
    assert exc.value.status_code == 404
    assert len(bus.cancels) == 1


async def test_cancel_explicit_account_must_match_order(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = await _seed_user(db, "cancel-explicit")
    first = await _seed_account(db, owner_id=user.id, name="e1")
    second = await _seed_account(db, owner_id=user.id, name="e2", active=False)
    await _seed_order(db, account_id=first, order_id="o-explicit")
    bus = _FakeApiBus()
    _wire_api(monkeypatch, db, bus)

    with pytest.raises(HTTPException) as exc:
        await trading_module.cancel_order(
            "o-explicit", user, trading_module.CancelOrderIn(account_id=second)
        )
    assert exc.value.status_code == 404
    assert bus.cancels == []


async def test_cancel_rejects_other_users_account_as_404(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = await _seed_user(db, "cancel-victim")
    attacker = await _seed_user(db, "cancel-attacker")
    victim_account = await _seed_account(db, owner_id=owner.id, name="victim")
    await _seed_order(db, account_id=victim_account, order_id="o-victim")
    bus = _FakeApiBus()
    _wire_api(monkeypatch, db, bus)

    with pytest.raises(HTTPException) as exc:
        await trading_module.cancel_order(
            "o-victim", attacker, trading_module.CancelOrderIn(account_id=victim_account)
        )
    assert exc.value.status_code == 404
    with pytest.raises(HTTPException) as exc:
        await trading_module.cancel_order("o-victim", attacker, None)
    assert exc.value.status_code == 409  # 攻击者无激活账号
    assert bus.cancels == []


async def test_cancel_terminal_order_is_409_and_idempotent(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = await _seed_user(db, "cancel-terminal")
    account_id = await _seed_account(db, owner_id=user.id)
    await _seed_order(db, account_id=account_id, status="CANCELLED")
    bus = _FakeApiBus()
    _wire_api(monkeypatch, db, bus)

    with pytest.raises(HTTPException) as exc:
        await trading_module.cancel_order("o-1", user, None)
    assert exc.value.status_code == 409
    assert "已撤销" in str(exc.value.detail)
    assert bus.cancels == []
    audits = await _audits(db, "order.cancel.request")
    assert len(audits) == 1
    assert audits[0].detail["result"] == "already_terminal"
    assert audits[0].detail["before_status"] == "CANCELLED"


async def test_cancel_filled_or_rejected_is_409(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = await _seed_user(db, "cancel-filled")
    account_id = await _seed_account(db, owner_id=user.id)
    await _seed_order(db, account_id=account_id, order_id="o-filled", status="FILLED")
    await _seed_order(db, account_id=account_id, order_id="o-rejected", status="REJECTED")
    bus = _FakeApiBus()
    _wire_api(monkeypatch, db, bus)

    for order_id in ("o-filled", "o-rejected"):
        with pytest.raises(HTTPException) as exc:
            await trading_module.cancel_order(order_id, user, None)
        assert exc.value.status_code == 409
        assert "终态" in str(exc.value.detail)
    assert bus.cancels == []


async def test_cancel_missing_order_is_404(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = await _seed_user(db, "cancel-missing")
    await _seed_account(db, owner_id=user.id)
    bus = _FakeApiBus()
    _wire_api(monkeypatch, db, bus)

    with pytest.raises(HTTPException) as exc:
        await trading_module.cancel_order("does-not-exist", user, None)
    assert exc.value.status_code == 404
    assert bus.cancels == []


async def test_cancel_without_active_account_is_409(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = await _seed_user(db, "cancel-no-active")
    account_id = await _seed_account(db, owner_id=user.id, active=False)
    await _seed_order(db, account_id=account_id)
    bus = _FakeApiBus()
    _wire_api(monkeypatch, db, bus)

    with pytest.raises(HTTPException) as exc:
        await trading_module.cancel_order("o-1", user, None)
    assert exc.value.status_code == 409
    assert "激活" in str(exc.value.detail)
    assert bus.cancels == []


async def test_cancel_admin_defaults_to_order_account(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = await _seed_user(db, "cancel-admin-target")
    admin = await _seed_user(db, "cancel-admin", role="admin")
    account_id = await _seed_account(db, owner_id=owner.id, name="admin-target")
    await _seed_order(db, account_id=account_id)
    bus = _FakeApiBus()
    _wire_api(monkeypatch, db, bus)

    result = await trading_module.cancel_order("o-1", admin, None)

    assert result["account_id"] == account_id
    assert bus.cancels[0]["account_id"] == account_id


async def test_cancel_audit_failure_blocks_publish(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = await _seed_user(db, "cancel-audit-fail")
    account_id = await _seed_account(db, owner_id=user.id)
    await _seed_order(db, account_id=account_id)
    bus = _FakeApiBus()
    _wire_api(monkeypatch, db, bus)

    async def _fail(*_args, **_kwargs) -> None:
        raise RuntimeError("audit down")

    monkeypatch.setattr(trading_module, "record_audit", _fail)
    with pytest.raises(RuntimeError, match="audit down"):
        await trading_module.cancel_order("o-1", user, None)
    assert bus.cancels == []  # 审计失败不得投递撤单


# ------------------------------------------------------------------ trade_gateway


async def test_consume_cancel_routes_to_account_and_audits(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tg_module, "database", db)
    account_id = await _seed_account(db, owner_id=None, name="gateway-route")
    await _seed_order(db, account_id=account_id, order_id="o-route")
    session = _FakeCancelSession(account_id)
    other = _FakeCancelSession(account_id + 100)
    router = _router({account_id: session, other.account_id: other})
    bus = _FakeConsumeBus([(CANCEL_CHANNEL, _cancel_payload("o-route", account_id))])

    await _consume_cancels(router, bus, tg_module.logger)

    assert session.executor.cancelled == ["o-route"]
    assert other.executor.cancelled == []
    statuses = await _status_payloads(bus)
    assert statuses[0]["order_id"] == "o-route"
    assert statuses[0]["account_id"] == account_id
    assert statuses[0]["status"] == "CANCEL_REQUESTED"
    audits = await _audits(db, "order.cancel.result")
    assert len(audits) == 1
    assert audits[0].actor == "trade_gateway"
    assert audits[0].detail["result"] == "accepted"
    assert audits[0].detail["order_ref"] == "101"
    assert audits[0].detail["actor"] == "alice"


async def test_consume_cancel_refreshes_order_refs_before_cancel(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tg_module, "database", db)
    account_id = await _seed_account(db, owner_id=None, name="gateway-refresh")
    await _seed_order(db, account_id=account_id, order_id="o-refresh")
    session = _FakeCancelSession(account_id)
    refreshed: list[int] = []
    router = _router({account_id: session}, refreshed=refreshed)
    bus = _FakeConsumeBus([(CANCEL_CHANNEL, _cancel_payload("o-refresh", account_id))])

    await _consume_cancels(router, bus, tg_module.logger)

    assert refreshed == [account_id]
    assert session.executor.cancelled == ["o-refresh"]


async def test_consume_cancel_allows_unreconciled_after_resync(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F-09=B：对账未通过但 resync 完成时，撤单（降风险）仍放行。"""
    monkeypatch.setattr(tg_module, "database", db)
    account_id = await _seed_account(db, owner_id=None, name="gateway-reduce-only")
    await _seed_order(db, account_id=account_id, order_id="o-reduce-only")
    session = _FakeCancelSession(account_id, reconciled=False)
    router = _router({account_id: session})
    bus = _FakeConsumeBus(
        [(CANCEL_CHANNEL, _cancel_payload("o-reduce-only", account_id))]
    )

    await _consume_cancels(router, bus, tg_module.logger)

    assert session.executor.cancelled == ["o-reduce-only"]
    statuses = await _status_payloads(bus)
    assert statuses[0]["status"] == "CANCEL_REQUESTED"


@pytest.mark.parametrize(
    ("kwargs", "message", "label"),
    [
        ({"reconciled": False, "resync_complete": False}, "重启同步未完成", "resync-blocked"),
        ({"active": False}, "已停用", "inactive"),
        ({"resync_complete": False}, "重启同步未完成", "resync-pending"),
        ({"epoch": 1, "gateway_epoch": 2}, "会话已重建", "epoch-changed"),
    ],
)
async def test_consume_cancel_fail_closed_states(
    db: Database,
    monkeypatch: pytest.MonkeyPatch,
    kwargs: dict[str, Any],
    message: str,
    label: str,
) -> None:
    monkeypatch.setattr(tg_module, "database", db)
    account_id = await _seed_account(db, owner_id=None, name=f"gateway-{label}")
    await _seed_order(db, account_id=account_id, order_id="o-blocked")
    session = _FakeCancelSession(account_id, **kwargs)
    router = _router({account_id: session})
    bus = _FakeConsumeBus([(CANCEL_CHANNEL, _cancel_payload("o-blocked", account_id))])

    await _consume_cancels(router, bus, tg_module.logger)

    assert session.executor.cancelled == []
    statuses = await _status_payloads(bus)
    assert statuses[0]["status"] == "ERROR"
    assert message in statuses[0]["msg"]
    audits = await _audits(db, "order.cancel.result")
    assert len(audits) == 1
    assert audits[0].detail["result"] == "failed"
    assert message in audits[0].detail["error"]


async def test_consume_cancel_missing_session_is_fail_closed(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tg_module, "database", db)
    account_id = await _seed_account(db, owner_id=None, name="gateway-no-session")
    await _seed_order(db, account_id=account_id, order_id="o-no-session")
    router = _router({})
    bus = _FakeConsumeBus([(CANCEL_CHANNEL, _cancel_payload("o-no-session", account_id))])

    await _consume_cancels(router, bus, tg_module.logger)

    statuses = await _status_payloads(bus)
    assert statuses[0]["status"] == "ERROR"
    assert "未激活" in statuses[0]["msg"]
    assert (await _audits(db, "order.cancel.result"))[0].detail["result"] == "failed"


async def test_consume_cancel_unknown_order_is_fail_closed(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tg_module, "database", db)
    account_id = await _seed_account(db, owner_id=None, name="gateway-unknown")
    session = _FakeCancelSession(account_id)
    router = _router({account_id: session})
    bus = _FakeConsumeBus([(CANCEL_CHANNEL, _cancel_payload("nope", account_id))])

    await _consume_cancels(router, bus, tg_module.logger)

    assert session.executor.cancelled == []
    statuses = await _status_payloads(bus)
    assert statuses[0]["status"] == "ERROR"
    assert "不存在" in statuses[0]["msg"]


async def test_consume_cancel_terminal_order_is_explicit_not_error(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tg_module, "database", db)
    account_id = await _seed_account(db, owner_id=None, name="gateway-terminal")
    await _seed_order(
        db, account_id=account_id, order_id="o-terminal", status="CANCELLED"
    )
    session = _FakeCancelSession(account_id)
    router = _router({account_id: session})
    bus = _FakeConsumeBus([(CANCEL_CHANNEL, _cancel_payload("o-terminal", account_id))])

    await _consume_cancels(router, bus, tg_module.logger)

    assert session.executor.cancelled == []
    statuses = await _status_payloads(bus)
    assert statuses[0]["status"] == "CANCELLED"
    assert statuses[0]["already_terminal"] is True
    audits = await _audits(db, "order.cancel.result")
    assert audits[0].detail["result"] == "already_terminal"


async def test_consume_cancel_missing_order_ref_fails_closed(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """三件套缺失必须 fail-closed（不得用 order_id 尾号兜底）。"""
    monkeypatch.setattr(tg_module, "database", db)
    account_id = await _seed_account(db, owner_id=None, name="gateway-no-ref")
    await _seed_order(
        db, account_id=account_id, order_id="o-no-ref", order_ref=None
    )
    session = _FakeCancelSession(
        account_id, error=RuntimeError("订单 o-no-ref 缺少 OrderRef，无法撤单（需先从 DB 恢复映射）")
    )
    router = _router({account_id: session})
    bus = _FakeConsumeBus([(CANCEL_CHANNEL, _cancel_payload("o-no-ref", account_id))])

    await _consume_cancels(router, bus, tg_module.logger)

    statuses = await _status_payloads(bus)
    assert statuses[0]["status"] == "ERROR"
    assert "OrderRef" in statuses[0]["msg"]
    audits = await _audits(db, "order.cancel.result")
    assert audits[0].detail["result"] == "failed"
    assert audits[0].detail["error"]


async def test_consume_cancel_ignores_other_channels_and_bad_payload(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tg_module, "database", db)
    account_id = await _seed_account(db, owner_id=None, name="gateway-other")
    await _seed_order(db, account_id=account_id, order_id="o-other")
    session = _FakeCancelSession(account_id)
    router = _router({account_id: session})
    bus = _FakeConsumeBus(
        [
            ("trade.order", _cancel_payload("o-other", account_id)),
            (CANCEL_CHANNEL, {"order_id": "", "account_id": account_id}),
            (CANCEL_CHANNEL, {"order_id": "o-other", "account_id": "abc"}),
        ]
    )

    await _consume_cancels(router, bus, tg_module.logger)

    assert session.executor.cancelled == []
    assert await _status_payloads(bus) == []


async def test_consume_cancel_dry_run_never_touches_ctp() -> None:
    bus = _FakeConsumeBus([(CANCEL_CHANNEL, _cancel_payload())])
    await _consume_cancels(None, bus, tg_module.logger, dry_run=True)
    assert bus.published == []


# ------------------------------------------------------------------ 终态 / 对账


async def test_cancel_end_to_end_projects_cancelled_and_reconciles_clean(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """撤单请求 → OnRtnOrder 撤单终态投影 → 本地 CANCELLED → 对账无差异。"""
    monkeypatch.setattr(tg_module, "database", db)
    monkeypatch.setattr(order_projection_module, "database", db)
    account_id = await _seed_account(db, owner_id=None, name="gateway-e2e")
    await _seed_order(
        db,
        account_id=account_id,
        order_id="o-e2e",
        order_ref="501",
        front_id=11,
        session_id=22,
    )
    session = _FakeCancelSession(account_id)
    router = _router({account_id: session})
    bus = _FakeConsumeBus([(CANCEL_CHANNEL, _cancel_payload("o-e2e", account_id))])

    await _consume_cancels(router, bus, tg_module.logger)
    assert session.executor.cancelled == ["o-e2e"]
    # 撤单请求下发后仍是活动状态（终态依赖柜台回报/对账，不臆测 CANCELLED）。
    async with db.session() as db_session:
        row = (
            await db_session.execute(
                select(models.Order).where(models.Order.order_id == "o-e2e")
            )
        ).scalars().one()
        assert row.status == "SUBMITTED"

    # 模拟 CTP OnRtnOrder 撤单终态回报 → 订单投影单写点落库。
    await persist_order_record(
        {
            "order_id": "o-e2e",
            "account_id": account_id,
            "instance_id": "manual",
            "contract": "rb2701",
            "symbol": "rb",
            "direction": "LONG",
            "offset": "OPEN",
            "quantity": "1",
            "price_type": "LIMIT",
            "status": "CANCELLED",
            "filled_quantity": "0",
            "order_ref": "501",
            "front_id": 11,
            "session_id": 22,
        }
    )
    async with db.session() as db_session:
        row = (
            await db_session.execute(
                select(models.Order).where(models.Order.order_id == "o-e2e")
            )
        ).scalars().one()
        assert row.status == "CANCELLED"
        assert row.filled_quantity == Decimal("0")
        assert row.order_ref == "501"

    # 对账：本地已 CANCELLED 不参与活动委托匹配；柜台 5/3 快照映射 CANCELLED。
    _positions, local_orders, _trades, _skipped = await tg_module._local_snapshot(
        account_id
    )
    report = reconcile(
        local_positions=[],
        broker_positions=[],
        local_orders=local_orders,
        broker_orders=[
            broker_order(
                {
                    "OrderRef": "501",
                    "InstrumentID": "rb2701",
                    "FrontID": "11",
                    "SessionID": "22",
                    "OrderStatus": "5",
                    "OrderSubmitStatus": "3",
                    "VolumeTotalOriginal": "1",
                    "VolumeTraded": "0",
                },
                str(ctp_to_order_status("5", "3", authoritative=True)),
            )
        ],
        local_trades=[],
        broker_trades=[],
        trade_date=None,
    )
    assert report.order_diffs == ()
    assert report.ok is True


async def test_cancelled_snapshot_marks_order_and_audits_once(
    db: Database,
) -> None:
    """柜台 ReqQryOrder 撤单终态快照兜底：三件套精确匹配 + 幂等审计。"""
    account_id = await _seed_account(db, owner_id=None, name="gateway-snapshot")
    await _seed_order(
        db,
        account_id=account_id,
        order_id="o-snapshot",
        order_ref="777",
        front_id=3,
        session_id=4,
    )
    snapshot = {
        "orders": [
            {
                "OrderRef": "777",
                "InstrumentID": "rb2701",
                "FrontID": "3",
                "SessionID": "4",
                "OrderStatus": "5",
                "OrderSubmitStatus": "3",
                "VolumeTotalOriginal": "1",
                "VolumeTraded": "0",
            }
        ]
    }
    async with db.session() as session:
        assert await apply_cancelled_orders_from_snapshot(
            session, snapshot, account_id=account_id
        ) == ["o-snapshot"]
    async with db.session() as session:
        row = (
            await session.execute(
                select(models.Order).where(models.Order.order_id == "o-snapshot")
            )
        ).scalars().one()
        assert row.status == "CANCELLED"
    audits = await _audits(db, "order.cancelled_from_broker_snapshot")
    assert len(audits) == 1
    assert audits[0].detail["order_id"] == "o-snapshot"
    assert audits[0].detail["broker_status"] == "5"
    # 重复应用：终态幂等，不重复写审计。
    async with db.session() as session:
        assert await apply_cancelled_orders_from_snapshot(
            session, snapshot, account_id=account_id
        ) == []
    assert len(await _audits(db, "order.cancelled_from_broker_snapshot")) == 1
