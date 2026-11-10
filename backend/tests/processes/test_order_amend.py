"""W12-B1-C05 手工单改单（amend = 撤单 + 重下剩余量）测试。

覆盖契约 §8.1.4 的失败语义：
- 成功：审计先行 → 发布撤单 → PG 确认 CANCELLED → 新 signal_id 重下剩余量；
- 撤单未确认 504 且绝不重下；重下失败 502（旧单已撤）；
- 策略单 / PARTIAL / 无变化 / 非 LIMIT 改价 / 目标量低于已成交 → 4xx；
- 越权/不存在 404；审计失败不撤单；
- 并发单飞：同一订单同时只允许一个 amend（DB 部分唯一索引），冲突 409；
  租约在成功/504/502/异常后释放，过期租约可被下一次抢占回收；
- 撤单确认窗口内成交/被拒是终态 409，不是 504。

总线一律用 fake（不做 CTP），避免真实报单。
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from futures_trading.trading.application import account_service as account_service_module
from futures_trading.trading.application import strategy_service as strategy_service_module
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.router import trading as trading_module

pytestmark = pytest.mark.asyncio


# ------------------------------------------------------------------ helpers


async def _seed_user(db: Database, username: str, *, role: str = "user") -> models.WebUser:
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
) -> int:
    async with db.session() as session:
        account = models.TradeAccount(
            owner_id=owner_id,
            name=name,
            broker_id="9999",
            user_id=f"{name}-{owner_id}-{active}",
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
    quantity: str = "3",
    filled: str = "1",
    price_type: str = "LIMIT",
    limit_price: str | None = "3067",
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
                quantity=Decimal(quantity),
                price_type=price_type,
                limit_price=Decimal(limit_price) if limit_price is not None else None,
                status=status,
                filled_quantity=Decimal(filled),
                order_ref="101",
                front_id=1,
                session_id=2,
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


async def _order(db: Database, order_id: str = "o-1") -> models.Order:
    async with db.session() as session:
        return (
            await session.execute(
                select(models.Order).where(models.Order.order_id == order_id)
            )
        ).scalars().one()


async def _intents(db: Database, order_id: str = "o-1") -> list[models.OrderAmendIntent]:
    async with db.session() as session:
        return list(
            (
                await session.execute(
                    select(models.OrderAmendIntent)
                    .where(models.OrderAmendIntent.order_id == order_id)
                    .order_by(models.OrderAmendIntent.id)
                )
            )
            .scalars()
            .all()
        )


class _FakeAmendBus:
    """API 侧总线替身：模拟 trade_gateway 撤单终态投影 + 记录重下指令。"""

    def __init__(
        self,
        db: Database,
        *,
        confirm: bool = True,
        replace_error: Exception | None = None,
    ) -> None:
        self.db = db
        self.confirm = confirm
        self.replace_error = replace_error
        self.cancels: list[dict[str, Any]] = []
        self.commands: list[dict[str, Any]] = []

    async def publish_order_cancel(self, payload: dict[str, Any]) -> None:
        self.cancels.append(payload)
        if not self.confirm:
            return
        async with self.db.session() as session:
            row = (
                await session.execute(
                    select(models.Order).where(models.Order.order_id == payload["order_id"])
                )
            ).scalars().one()
            row.status = "CANCELLED"

    async def publish_order_command(self, payload: dict[str, Any]) -> None:
        if self.replace_error is not None:
            raise self.replace_error
        self.commands.append(payload)

    async def close(self) -> None:
        return None


def _wire_api(
    monkeypatch: pytest.MonkeyPatch, db: Database, bus: _FakeAmendBus
) -> None:
    monkeypatch.setattr(trading_module, "database", db)
    monkeypatch.setattr(account_service_module, "database", db)
    monkeypatch.setattr(strategy_service_module, "database", db)
    monkeypatch.setattr(trading_module, "MessageBus", lambda *_a, **_k: bus)
    monkeypatch.setattr(trading_module, "ORDER_AMEND_CANCEL_CONFIRM_SECONDS", 0.2)
    monkeypatch.setattr(trading_module, "ORDER_AMEND_POLL_INTERVAL_SECONDS", 0.01)


async def _owner_with_active_account(
    db: Database, username: str = "amend-owner"
) -> tuple[models.WebUser, int]:
    user = await _seed_user(db, username)
    account_id = await _seed_account(db, owner_id=user.id)
    return user, account_id


# ------------------------------------------------------------------ 成功


async def test_amend_replaces_remaining_quantity_with_new_signal(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    user, account_id = await _owner_with_active_account(db)
    await _seed_order(db, account_id=account_id, quantity="3", filled="1")
    bus = _FakeAmendBus(db)
    _wire_api(monkeypatch, db, bus)

    result = await trading_module.amend_order(
        "o-1",
        trading_module.AmendOrderIn(
            limit_price="3070", quantity=3, reason="追价"
        ),
        user,
    )

    assert result["accepted"] is True
    assert result["old_order_id"] == "o-1"
    assert result["cancel_status"] == "CANCELLED"
    # 目标总量 3 − 已成交 1 = 重下 2
    assert result["remaining_quantity"] == "2"
    assert result["price_type"] == "LIMIT"
    assert result["limit_price"] == "3070"
    new_signal_id = result["new_signal_id"]
    assert isinstance(new_signal_id, str) and new_signal_id.startswith("manual-")
    assert len(new_signal_id) <= 32

    assert bus.cancels == [
        {
            "order_id": "o-1",
            "account_id": account_id,
            "actor": user.username,
            "reason": "追价",
            "requested_at": bus.cancels[0]["requested_at"],
        }
    ]
    assert len(bus.commands) == 1
    command = bus.commands[0]
    assert command["signal_id"] == new_signal_id
    assert command["quantity"] == "2"
    assert command["limit_price"] == "3070"
    assert command["instance_id"] == "manual"
    assert command["account_id"] == account_id
    # 新幂等键必须随新 signal_id 变化，不能复用旧单键
    assert command["idempotency_key"] != "ctp:o-1"

    assert (await _order(db, "o-1")).status == "CANCELLED"
    request_audits = await _audits(db, "order.amend.request")
    assert len(request_audits) == 1
    assert request_audits[0].actor == user.username
    assert request_audits[0].detail["new_signal_id"] == new_signal_id
    assert request_audits[0].detail["filled_quantity"] == "1"
    assert request_audits[0].detail["target_quantity"] == "3"
    result_audits = await _audits(db, "order.amend.result")
    assert result_audits[0].detail["result"] == "replaced"


async def test_amend_quantity_only_keeps_old_price(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    user, account_id = await _owner_with_active_account(db, "amend-qty")
    await _seed_order(db, account_id=account_id, quantity="2", filled="0")
    bus = _FakeAmendBus(db)
    _wire_api(monkeypatch, db, bus)

    result = await trading_module.amend_order(
        "o-1", trading_module.AmendOrderIn(quantity=5), user
    )

    assert result["remaining_quantity"] == "5"
    assert result["limit_price"] == "3067"
    assert bus.commands[0]["quantity"] == "5"
    assert bus.commands[0]["limit_price"] == "3067"


# ------------------------------------------------------------------ 撤单未确认 / 重下失败


async def test_amend_cancel_not_confirmed_is_504_and_never_replaces(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    user, account_id = await _owner_with_active_account(db, "amend-noconfirm")
    await _seed_order(db, account_id=account_id)
    bus = _FakeAmendBus(db, confirm=False)
    _wire_api(monkeypatch, db, bus)
    monkeypatch.setattr(trading_module, "ORDER_AMEND_CANCEL_CONFIRM_SECONDS", 0.05)

    with pytest.raises(HTTPException) as exc:
        await trading_module.amend_order(
            "o-1", trading_module.AmendOrderIn(quantity=4), user
        )

    assert exc.value.status_code == 504
    assert exc.value.detail["code"] == "CANCEL_NOT_CONFIRMED"
    assert len(bus.cancels) == 1
    assert bus.commands == []  # 未确认绝不重下
    assert (await _order(db, "o-1")).status == "SUBMITTED"
    result_audits = await _audits(db, "order.amend.result")
    assert result_audits[0].detail["result"] == "cancel_not_confirmed"


async def test_amend_replace_failure_is_502_after_cancel_confirmed(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    user, account_id = await _owner_with_active_account(db, "amend-replace-fail")
    await _seed_order(db, account_id=account_id)
    bus = _FakeAmendBus(db, replace_error=RuntimeError("bus down"))
    _wire_api(monkeypatch, db, bus)

    with pytest.raises(HTTPException) as exc:
        await trading_module.amend_order(
            "o-1", trading_module.AmendOrderIn(quantity=4), user
        )

    assert exc.value.status_code == 502
    assert exc.value.detail["code"] == "REPLACE_FAILED"
    assert "手动" in exc.value.detail["message"]
    assert (await _order(db, "o-1")).status == "CANCELLED"
    assert bus.commands == []
    result_audits = await _audits(db, "order.amend.result")
    assert result_audits[0].detail["result"] == "replace_failed"


# ------------------------------------------------------------------ 不可改单


async def test_amend_strategy_order_is_409(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    user, account_id = await _owner_with_active_account(db, "amend-strategy")
    await _seed_order(db, account_id=account_id, instance_id="inst-1")
    bus = _FakeAmendBus(db)
    _wire_api(monkeypatch, db, bus)

    with pytest.raises(HTTPException) as exc:
        await trading_module.amend_order(
            "o-1", trading_module.AmendOrderIn(quantity=4), user
        )

    assert exc.value.status_code == 409
    assert exc.value.detail["code"] == "ORDER_NOT_AMENDABLE_STRATEGY"
    assert bus.cancels == []


async def test_amend_partial_or_terminal_is_409(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    user, account_id = await _owner_with_active_account(db, "amend-partial")
    await _seed_order(db, account_id=account_id, order_id="o-partial", status="PARTIAL")
    await _seed_order(db, account_id=account_id, order_id="o-filled", status="FILLED")
    bus = _FakeAmendBus(db)
    _wire_api(monkeypatch, db, bus)

    for order_id in ("o-partial", "o-filled"):
        with pytest.raises(HTTPException) as exc:
            await trading_module.amend_order(
                order_id, trading_module.AmendOrderIn(quantity=4), user
            )
        assert exc.value.status_code == 409
        assert exc.value.detail["code"] == "ORDER_NOT_AMENDABLE"
    assert bus.cancels == []


async def test_amend_pending_order_is_allowed(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    user, account_id = await _owner_with_active_account(db, "amend-pending")
    await _seed_order(db, account_id=account_id, status="PENDING", filled="0")
    bus = _FakeAmendBus(db)
    _wire_api(monkeypatch, db, bus)

    result = await trading_module.amend_order(
        "o-1", trading_module.AmendOrderIn(limit_price="3068"), user
    )

    assert result["cancel_status"] == "CANCELLED"
    assert bus.commands[0]["limit_price"] == "3068"


# ------------------------------------------------------------------ 参数校验


async def test_amend_no_change_is_422(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    user, account_id = await _owner_with_active_account(db, "amend-nochange")
    await _seed_order(
        db, account_id=account_id, quantity="3", filled="1", limit_price="3067"
    )
    bus = _FakeAmendBus(db)
    _wire_api(monkeypatch, db, bus)

    cases = [
        trading_module.AmendOrderIn(),
        trading_module.AmendOrderIn(limit_price="3067"),
        trading_module.AmendOrderIn(quantity=3),
    ]
    for payload in cases:
        with pytest.raises(HTTPException) as exc:
            await trading_module.amend_order("o-1", payload, user)
        assert exc.value.status_code == 422
        assert exc.value.detail["code"] == "AMEND_NO_CHANGE"
    assert bus.cancels == []


async def test_amend_price_change_requires_limit_order(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    user, account_id = await _owner_with_active_account(db, "amend-market")
    await _seed_order(
        db, account_id=account_id, price_type="MARKET", limit_price=None
    )
    bus = _FakeAmendBus(db)
    _wire_api(monkeypatch, db, bus)

    with pytest.raises(HTTPException) as exc:
        await trading_module.amend_order(
            "o-1", trading_module.AmendOrderIn(limit_price="3070"), user
        )
    assert exc.value.status_code == 422
    assert exc.value.detail["code"] == "AMEND_PRICE_TYPE"
    assert bus.cancels == []


async def test_amend_invalid_price_string_is_422(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    user, account_id = await _owner_with_active_account(db, "amend-bad-price")
    await _seed_order(db, account_id=account_id)
    bus = _FakeAmendBus(db)
    _wire_api(monkeypatch, db, bus)

    for value in ("abc", "NaN", "0", "-1"):
        with pytest.raises(HTTPException) as exc:
            await trading_module.amend_order(
                "o-1", trading_module.AmendOrderIn(limit_price=value), user
            )
        assert exc.value.status_code == 422
        assert exc.value.detail["code"] in {"AMEND_PRICE_INVALID", "AMEND_PRICE_TYPE"}
    assert bus.cancels == []


async def test_amend_quantity_not_above_filled_is_422(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    user, account_id = await _owner_with_active_account(db, "amend-below")
    await _seed_order(db, account_id=account_id, quantity="3", filled="2")
    bus = _FakeAmendBus(db)
    _wire_api(monkeypatch, db, bus)

    for quantity in (2, 1):
        with pytest.raises(HTTPException) as exc:
            await trading_module.amend_order(
                "o-1", trading_module.AmendOrderIn(quantity=quantity), user
            )
        assert exc.value.status_code == 422
        assert exc.value.detail["code"] == "AMEND_QUANTITY_BELOW_FILLED"
    assert bus.cancels == []


# ------------------------------------------------------------------ 归属 / 审计


async def test_amend_rejects_other_users_order_as_404(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = await _seed_user(db, "amend-victim")
    attacker = await _seed_user(db, "amend-attacker")
    victim_account = await _seed_account(db, owner_id=owner.id, name="victim")
    await _seed_account(db, owner_id=attacker.id, name="attacker")
    await _seed_order(db, account_id=victim_account)
    bus = _FakeAmendBus(db)
    _wire_api(monkeypatch, db, bus)

    with pytest.raises(HTTPException) as exc:
        await trading_module.amend_order(
            "o-1", trading_module.AmendOrderIn(quantity=4), attacker
        )
    assert exc.value.status_code == 404
    assert exc.value.detail["code"] == "ORDER_NOT_FOUND"
    assert bus.cancels == []


async def test_amend_missing_order_is_404(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    user, _account_id = await _owner_with_active_account(db, "amend-missing")
    bus = _FakeAmendBus(db)
    _wire_api(monkeypatch, db, bus)

    with pytest.raises(HTTPException) as exc:
        await trading_module.amend_order(
            "nope", trading_module.AmendOrderIn(quantity=4), user
        )
    assert exc.value.status_code == 404
    assert exc.value.detail["code"] == "ORDER_NOT_FOUND"


async def test_amend_admin_can_amend_other_users_manual_order(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = await _seed_user(db, "amend-admin-target")
    admin = await _seed_user(db, "amend-admin", role="admin")
    account_id = await _seed_account(db, owner_id=owner.id, name="admin-target")
    await _seed_order(db, account_id=account_id)
    bus = _FakeAmendBus(db)
    _wire_api(monkeypatch, db, bus)

    result = await trading_module.amend_order(
        "o-1", trading_module.AmendOrderIn(quantity=4), admin
    )
    assert result["account_id"] == account_id
    assert bus.commands[0]["account_id"] == account_id


async def test_amend_audit_failure_blocks_cancel(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    user, _account_id = await _owner_with_active_account(db, "amend-audit")
    await _seed_order(db, account_id=_account_id)
    bus = _FakeAmendBus(db)
    _wire_api(monkeypatch, db, bus)

    async def _fail(*_args, **_kwargs) -> None:
        raise RuntimeError("audit down")

    monkeypatch.setattr(trading_module, "record_audit", _fail)
    with pytest.raises(RuntimeError, match="audit down"):
        await trading_module.amend_order(
            "o-1", trading_module.AmendOrderIn(quantity=4), user
        )
    assert bus.cancels == []  # 审计失败不得撤单


async def test_amend_route_is_registered_as_202() -> None:
    routes = [
        route
        for route in trading_module.router.routes
        if getattr(route, "path", "") == "/api/trading/orders/{order_id}/amend"
    ]
    assert routes, "改单路由未注册"
    assert routes[0].status_code == 202
    assert trading_module.ORDER_AMEND_CANCEL_CONFIRM_SECONDS == 10.0


# ------------------------------------------------------------------ 并发单飞


class _BlockingAmendBus(_FakeAmendBus):
    """撤单发布阻塞在 gate 上，稳定复现"两个 amend 同时进入"的竞态窗口。"""

    def __init__(
        self, db: Database, *, started: asyncio.Event, release: asyncio.Event
    ) -> None:
        super().__init__(db)
        self.started = started
        self.release = release

    async def publish_order_cancel(self, payload: dict[str, Any]) -> None:
        self.cancels.append(payload)
        self.started.set()
        await self.release.wait()
        if not self.confirm:
            return
        async with self.db.session() as session:
            row = (
                await session.execute(
                    select(models.Order).where(models.Order.order_id == payload["order_id"])
                )
            ).scalars().one()
            row.status = "CANCELLED"


class _FailingCancelBus(_FakeAmendBus):
    """撤单总线发布失败（Redis 不可用）。"""

    async def publish_order_cancel(self, _payload: dict[str, Any]) -> None:
        raise RuntimeError("redis down")


class _TerminalAmendBus(_FakeAmendBus):
    """撤单请求发出后订单直接进入终态（成交/被拒），模拟撤单与成交竞态。"""

    def __init__(self, db: Database, terminal: str) -> None:
        super().__init__(db, confirm=False)
        self.terminal = terminal

    async def publish_order_cancel(self, payload: dict[str, Any]) -> None:
        self.cancels.append(payload)
        async with self.db.session() as session:
            row = (
                await session.execute(
                    select(models.Order).where(models.Order.order_id == payload["order_id"])
                )
            ).scalars().one()
            row.status = self.terminal


async def test_concurrent_amend_only_one_wins_and_replaces_once(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """两个请求同时 amend：一个 202、另一个 409；总线下单命令只出现一次。"""
    user, account_id = await _owner_with_active_account(db, "amend-race")
    await _seed_order(db, account_id=account_id, quantity="3", filled="0")
    started = asyncio.Event()
    release = asyncio.Event()
    bus = _BlockingAmendBus(db, started=started, release=release)
    _wire_api(monkeypatch, db, bus)

    first = asyncio.create_task(
        trading_module.amend_order(
            "o-1", trading_module.AmendOrderIn(quantity=4), user
        )
    )
    await asyncio.wait_for(started.wait(), timeout=2)

    with pytest.raises(HTTPException) as exc:
        await trading_module.amend_order(
            "o-1", trading_module.AmendOrderIn(quantity=5), user
        )
    assert exc.value.status_code == 409
    assert exc.value.detail["code"] == "ORDER_AMEND_IN_PROGRESS"
    # 抢占失败方不得产生任何副作用（不撤单、不重下、不写请求审计）。
    assert len(bus.cancels) == 1
    assert bus.commands == []
    assert len(await _audits(db, "order.amend.request")) == 1

    release.set()
    result = await asyncio.wait_for(first, timeout=5)
    assert result["accepted"] is True
    assert len(bus.cancels) == 1
    assert len(bus.commands) == 1  # 只有一次重下
    rows = await _intents(db)
    assert [row.status for row in rows] == [trading_module.AMEND_INTENT_REPLACED]


async def test_amend_504_releases_intent_for_retry(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """撤单未确认 504 后租约必须释放，用户可立即重试。"""
    user, account_id = await _owner_with_active_account(db, "amend-retry-504")
    await _seed_order(db, account_id=account_id, quantity="3", filled="0")
    bus = _FakeAmendBus(db, confirm=False)
    _wire_api(monkeypatch, db, bus)
    monkeypatch.setattr(trading_module, "ORDER_AMEND_CANCEL_CONFIRM_SECONDS", 0.05)

    with pytest.raises(HTTPException) as exc:
        await trading_module.amend_order(
            "o-1", trading_module.AmendOrderIn(quantity=4), user
        )
    assert exc.value.status_code == 504
    assert [row.status for row in await _intents(db)] == [
        trading_module.AMEND_INTENT_CANCEL_NOT_CONFIRMED
    ]

    bus.confirm = True
    monkeypatch.setattr(trading_module, "ORDER_AMEND_CANCEL_CONFIRM_SECONDS", 0.2)
    result = await trading_module.amend_order(
        "o-1", trading_module.AmendOrderIn(quantity=4), user
    )
    assert result["accepted"] is True
    assert len(bus.commands) == 1


async def test_amend_cancel_publish_failure_releases_intent(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """撤单发布失败 500 后租约释放，重试不被上次失败卡住。"""
    user, account_id = await _owner_with_active_account(db, "amend-retry-500")
    await _seed_order(db, account_id=account_id, quantity="3", filled="0")
    _wire_api(monkeypatch, db, _FailingCancelBus(db))

    with pytest.raises(HTTPException) as exc:
        await trading_module.amend_order(
            "o-1", trading_module.AmendOrderIn(quantity=4), user
        )
    assert exc.value.status_code == 500
    assert exc.value.detail["code"] == "AMEND_CANCEL_PUBLISH_FAILED"
    assert [row.status for row in await _intents(db)] == [
        trading_module.AMEND_INTENT_FAILED
    ]

    retry_bus = _FakeAmendBus(db)
    monkeypatch.setattr(trading_module, "MessageBus", lambda *_a, **_k: retry_bus)
    result = await trading_module.amend_order(
        "o-1", trading_module.AmendOrderIn(quantity=4), user
    )
    assert result["accepted"] is True
    assert len(retry_bus.commands) == 1


@pytest.mark.parametrize("terminal", ["FILLED", "REJECTED"])
async def test_amend_terminal_during_cancel_window_is_409(
    db: Database, monkeypatch: pytest.MonkeyPatch, terminal: str
) -> None:
    """撤单确认窗口内成交/被拒：409 终态，不是 504，且绝不重下。"""
    user, account_id = await _owner_with_active_account(db, f"amend-terminal-{terminal}")
    await _seed_order(db, account_id=account_id, quantity="3", filled="0")
    bus = _TerminalAmendBus(db, terminal)
    _wire_api(monkeypatch, db, bus)

    with pytest.raises(HTTPException) as exc:
        await trading_module.amend_order(
            "o-1", trading_module.AmendOrderIn(quantity=4), user
        )
    assert exc.value.status_code == 409
    assert exc.value.detail["code"] == "ORDER_NOT_AMENDABLE"
    assert exc.value.detail["context"]["after_status"] == terminal
    assert bus.commands == []
    assert [row.status for row in await _intents(db)] == [
        trading_module.AMEND_INTENT_TERMINAL
    ]


async def test_amend_without_active_account_is_409_not_404(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """普通用户无激活账号是前置条件缺失（409，与 C04 一致），不是 404。"""
    user = await _seed_user(db, "amend-noactive")
    account_id = await _seed_account(
        db, owner_id=user.id, name="noactive", active=False
    )
    await _seed_order(db, account_id=account_id)
    bus = _FakeAmendBus(db)
    _wire_api(monkeypatch, db, bus)

    with pytest.raises(HTTPException) as exc:
        await trading_module.amend_order(
            "o-1", trading_module.AmendOrderIn(quantity=4), user
        )
    assert exc.value.status_code == 409
    assert exc.value.detail["code"] == "NO_ACTIVE_ACCOUNT"
    assert bus.cancels == []
    assert await _intents(db) == []


async def test_amend_reclaims_expired_active_intent(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """进程崩溃遗留的 ACTIVE 租约到期后被下一次抢占回收，不会永久锁单。"""
    user, account_id = await _owner_with_active_account(db, "amend-expired")
    await _seed_order(db, account_id=account_id, quantity="3", filled="0")
    now = datetime.now(UTC)
    async with db.session() as session:
        session.add(
            models.OrderAmendIntent(
                order_id="o-1",
                account_id=account_id,
                actor="crashed-worker",
                new_signal_id="manual-dead",
                status=trading_module.AMEND_INTENT_ACTIVE,
                created_at=now - timedelta(minutes=5),
                updated_at=now - timedelta(minutes=5),
                expires_at=now - timedelta(seconds=1),
            )
        )
    bus = _FakeAmendBus(db)
    _wire_api(monkeypatch, db, bus)

    result = await trading_module.amend_order(
        "o-1", trading_module.AmendOrderIn(quantity=4), user
    )
    assert result["accepted"] is True
    assert [row.status for row in await _intents(db)] == [
        trading_module.AMEND_INTENT_EXPIRED,
        trading_module.AMEND_INTENT_REPLACED,
    ]
