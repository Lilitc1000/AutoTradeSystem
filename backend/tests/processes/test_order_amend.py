"""W12-B1-C05 手工单改单（amend = 撤单 + 重下剩余量）测试。

O4-D 硬切后 amend 两腿（CANCEL + replacement ORDER）永远写 outbox，
由 dispatcher 投递；本文件用真实 PG + 后台模拟 gateway 推进终态。

覆盖契约 §8.1.4 的失败语义：
- 成功：CANCEL outbox + 请求审计同事务 → PG 确认 CANCELLED →
  replacement ORDER outbox（新 signal_id、剩余量）同事务；
- 撤单未确认 504 且绝不重下；重下入队失败 502（旧单已撤）；
- 策略单 / PARTIAL / 无变化 / 非 LIMIT 改价 / 目标量低于已成交 → 4xx；
- 越权/不存在 404；
- 并发单飞：同一订单同时只允许一个 amend（DB 部分唯一索引），冲突 409；
- 撤单确认窗口内成交/被拒是终态 409，不是 504。
"""

from __future__ import annotations

import asyncio
from decimal import Decimal
from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy import select, update

from futures_trading.trading.application import account_service as account_service_module
from futures_trading.trading.application import (
    strategy_catalog,
    strategy_instance_batch,
    strategy_instance_lifecycle,
    strategy_instance_query,
    strategy_instance_service,
    strategy_runtime_observation,
    strategy_state_payload,
    strategy_state_service,
    strategy_version_service,
)
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.router import order_amend as amend_module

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


def _wire_api(monkeypatch: pytest.MonkeyPatch, db: Database) -> None:
    monkeypatch.setattr(
        "futures_trading.trading.router.trading_shared.database", db
    )
    monkeypatch.setattr(account_service_module, "database", db)
    monkeypatch.setattr(strategy_catalog, "database", db)
    monkeypatch.setattr(strategy_instance_batch, "database", db)
    monkeypatch.setattr(strategy_instance_query, "database", db)
    monkeypatch.setattr(strategy_instance_lifecycle, "database", db)
    monkeypatch.setattr(strategy_instance_service, "database", db)
    monkeypatch.setattr(strategy_runtime_observation, "database", db)
    monkeypatch.setattr(strategy_state_payload, "database", db)
    monkeypatch.setattr(strategy_state_service, "database", db)
    monkeypatch.setattr(strategy_version_service, "database", db)
    monkeypatch.setattr(amend_module, "ORDER_AMEND_CANCEL_CONFIRM_SECONDS", 0.2)
    monkeypatch.setattr(amend_module, "ORDER_AMEND_POLL_INTERVAL_SECONDS", 0.01)


async def _owner_with_active_account(
    db: Database, username: str = "amend-owner"
) -> tuple[models.WebUser, int]:
    user = await _seed_user(db, username)
    account_id = await _seed_account(db, owner_id=user.id)
    return user, account_id


# ------------------------------------------------------------------ 成功


async def test_amend_strategy_order_is_409(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    user, account_id = await _owner_with_active_account(db, "amend-strategy")
    await _seed_order(db, account_id=account_id, instance_id="inst-1")
    _wire_api(monkeypatch, db)

    with pytest.raises(HTTPException) as exc:
        await amend_module.amend_order(
            "o-1", amend_module.AmendOrderIn(quantity=4), user
        )

    assert exc.value.status_code == 409
    assert exc.value.detail["code"] == "ORDER_NOT_AMENDABLE_STRATEGY"


async def test_amend_partial_or_terminal_is_409(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    user, account_id = await _owner_with_active_account(db, "amend-partial")
    await _seed_order(db, account_id=account_id, order_id="o-partial", status="PARTIAL")
    await _seed_order(db, account_id=account_id, order_id="o-filled", status="FILLED")
    _wire_api(monkeypatch, db)

    for order_id in ("o-partial", "o-filled"):
        with pytest.raises(HTTPException) as exc:
            await amend_module.amend_order(
                order_id, amend_module.AmendOrderIn(quantity=4), user
            )
        assert exc.value.status_code == 409
        assert exc.value.detail["code"] == "ORDER_NOT_AMENDABLE"


async def test_amend_pending_order_is_allowed(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    user, account_id = await _owner_with_active_account(db, "amend-pending")
    await _seed_order(db, account_id=account_id, status="PENDING", filled="0")
    _wire_api(monkeypatch, db)

    confirmer = asyncio.create_task(_confirm_after_cancel_outbox(db))
    result = await amend_module.amend_order(
        "o-1", amend_module.AmendOrderIn(limit_price="3068"), user
    )
    await asyncio.wait_for(confirmer, timeout=3)

    assert result["cancel_status"] == "CANCELLED"
    rows = await _outbox_rows(db)
    assert [row.command_type for row in rows] == ["CANCEL", "ORDER"]
    assert Decimal(str(rows[1].payload["limit_price"])) == Decimal("3068")


# ------------------------------------------------------------------ 参数校验


async def test_amend_no_change_is_422(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    user, account_id = await _owner_with_active_account(db, "amend-nochange")
    await _seed_order(
        db, account_id=account_id, quantity="3", filled="1", limit_price="3067"
    )
    _wire_api(monkeypatch, db)

    cases = [
        amend_module.AmendOrderIn(),
        amend_module.AmendOrderIn(limit_price="3067"),
        amend_module.AmendOrderIn(quantity=3),
    ]
    for payload in cases:
        with pytest.raises(HTTPException) as exc:
            await amend_module.amend_order("o-1", payload, user)
        assert exc.value.status_code == 422
        assert exc.value.detail["code"] == "AMEND_NO_CHANGE"


async def test_amend_price_change_requires_limit_order(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    user, account_id = await _owner_with_active_account(db, "amend-market")
    await _seed_order(
        db, account_id=account_id, price_type="MARKET", limit_price=None
    )
    _wire_api(monkeypatch, db)

    with pytest.raises(HTTPException) as exc:
        await amend_module.amend_order(
            "o-1", amend_module.AmendOrderIn(limit_price="3070"), user
        )
    assert exc.value.status_code == 422
    assert exc.value.detail["code"] == "AMEND_PRICE_TYPE"


async def test_amend_invalid_price_string_is_422(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    user, account_id = await _owner_with_active_account(db, "amend-bad-price")
    await _seed_order(db, account_id=account_id)
    _wire_api(monkeypatch, db)

    for value in ("abc", "NaN", "0", "-1"):
        with pytest.raises(HTTPException) as exc:
            await amend_module.amend_order(
                "o-1", amend_module.AmendOrderIn(limit_price=value), user
            )
        assert exc.value.status_code == 422
        assert exc.value.detail["code"] in {"AMEND_PRICE_INVALID", "AMEND_PRICE_TYPE"}


async def test_amend_quantity_not_above_filled_is_422(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    user, account_id = await _owner_with_active_account(db, "amend-below")
    await _seed_order(db, account_id=account_id, quantity="3", filled="2")
    _wire_api(monkeypatch, db)

    for quantity in (2, 1):
        with pytest.raises(HTTPException) as exc:
            await amend_module.amend_order(
                "o-1", amend_module.AmendOrderIn(quantity=quantity), user
            )
        assert exc.value.status_code == 422
        assert exc.value.detail["code"] == "AMEND_QUANTITY_BELOW_FILLED"


# ------------------------------------------------------------------ 归属 / 审计


async def test_amend_rejects_other_users_order_as_404(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = await _seed_user(db, "amend-victim")
    attacker = await _seed_user(db, "amend-attacker")
    victim_account = await _seed_account(db, owner_id=owner.id, name="victim")
    await _seed_account(db, owner_id=attacker.id, name="attacker")
    await _seed_order(db, account_id=victim_account)
    _wire_api(monkeypatch, db)

    with pytest.raises(HTTPException) as exc:
        await amend_module.amend_order(
            "o-1", amend_module.AmendOrderIn(quantity=4), attacker
        )
    assert exc.value.status_code == 404
    assert exc.value.detail["code"] == "ORDER_NOT_FOUND"


async def test_amend_missing_order_is_404(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    user, _account_id = await _owner_with_active_account(db, "amend-missing")
    _wire_api(monkeypatch, db)

    with pytest.raises(HTTPException) as exc:
        await amend_module.amend_order(
            "nope", amend_module.AmendOrderIn(quantity=4), user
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
    _wire_api(monkeypatch, db)

    confirmer = asyncio.create_task(_confirm_after_cancel_outbox(db))
    result = await amend_module.amend_order(
        "o-1", amend_module.AmendOrderIn(quantity=4), admin
    )
    await asyncio.wait_for(confirmer, timeout=3)

    assert result["account_id"] == account_id
    rows = await _outbox_rows(db)
    assert [row.command_type for row in rows] == ["CANCEL", "ORDER"]
    assert rows[1].account_id == account_id


async def test_amend_route_is_registered_as_202() -> None:
    routes = [
        route
        for route in amend_module.router.routes
        if getattr(route, "path", "") == "/orders/{order_id}/amend"
    ]
    assert routes, "改单路由未注册"
    assert routes[0].status_code == 202
    assert amend_module.ORDER_AMEND_CANCEL_CONFIRM_SECONDS == 10.0


# ------------------------------------------------------------------ 并发单飞


async def test_amend_without_active_account_is_409_not_404(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """普通用户无激活账号是前置条件缺失（409，与 C04 一致），不是 404。"""
    user = await _seed_user(db, "amend-noactive")
    account_id = await _seed_account(
        db, owner_id=user.id, name="noactive", active=False
    )
    await _seed_order(db, account_id=account_id)
    _wire_api(monkeypatch, db)

    with pytest.raises(HTTPException) as exc:
        await amend_module.amend_order(
            "o-1", amend_module.AmendOrderIn(quantity=4), user
        )
    assert exc.value.status_code == 409
    assert exc.value.detail["code"] == "NO_ACTIVE_ACCOUNT"
    assert await _intents(db) == []


# ------------------------------------------------------------------ O4-A2 outbox 路径


async def _outbox_rows(db: Database) -> list[models.OrderOutbox]:
    async with db.session() as session:
        return list(
            (
                await session.execute(
                    select(models.OrderOutbox).order_by(models.OrderOutbox.id)
                )
            )
            .scalars()
            .all()
        )


async def _confirm_after_cancel_outbox(
    db: Database,
    *,
    order_id: str = "o-1",
    status: str = "CANCELLED",
    timeout: float = 5.0,
) -> models.OrderOutbox:
    """模拟 dispatcher/gateway：CANCEL outbox 出现后推进订单终态。"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        async with db.session() as session:
            row = (
                await session.execute(
                    select(models.OrderOutbox).where(
                        models.OrderOutbox.command_type == "CANCEL",
                        models.OrderOutbox.target_order_id == order_id,
                    )
                )
            ).scalar_one_or_none()
            if row is not None:
                await session.execute(
                    update(models.Order)
                    .where(models.Order.order_id == order_id)
                    .values(status=status)
                )
                return row
        await asyncio.sleep(0.01)
    raise AssertionError("CANCEL outbox 未出现")


async def test_amend_outbox_504_enqueues_cancel_but_never_replaces(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """撤单 outbox + 请求审计同事务；未确认 504 绝不写 replacement、无 direct publish。"""
    user, account_id = await _owner_with_active_account(db, "amend-outbox-504")
    await _seed_order(db, account_id=account_id, quantity="3", filled="0")
    _wire_api(monkeypatch, db)

    async def _timeout(_order_pk: int) -> str:
        return "TIMEOUT"

    monkeypatch.setattr(amend_module, "_wait_for_cancel_confirmation", _timeout)

    with pytest.raises(HTTPException) as exc:
        await amend_module.amend_order(
            "o-1", amend_module.AmendOrderIn(quantity=4), user
        )

    assert exc.value.status_code == 504
    assert exc.value.detail["code"] == "CANCEL_NOT_CONFIRMED"
    rows = await _outbox_rows(db)
    assert [row.command_type for row in rows] == ["CANCEL"]
    assert rows[0].target_order_id == "o-1"
    assert rows[0].status == "PENDING"
    request_audits = await _audits(db, "order.amend.request")
    assert len(request_audits) == 1
    assert request_audits[0].detail["outbox_id"] == rows[0].outbox_id
    assert request_audits[0].detail["delivery"] == "outbox"
    result_audits = await _audits(db, "order.amend.result")
    assert result_audits[0].detail["result"] == "cancel_not_confirmed"
    assert [row.status for row in await _intents(db)] == [
        amend_module.AMEND_INTENT_CANCEL_NOT_CONFIRMED
    ]


@pytest.mark.parametrize("terminal", ["FILLED", "REJECTED"])
async def test_amend_outbox_terminal_during_wait_is_409_without_replacement(
    db: Database, monkeypatch: pytest.MonkeyPatch, terminal: str
) -> None:
    """窗口内 FILLED/REJECTED → 409，不写 replacement，撤单行保留待 gateway 收敛。"""
    user, account_id = await _owner_with_active_account(
        db, f"amend-outbox-terminal-{terminal}"
    )
    await _seed_order(db, account_id=account_id, quantity="3", filled="0")
    _wire_api(monkeypatch, db)

    async def _terminal(_order_pk: int) -> str:
        return terminal

    monkeypatch.setattr(amend_module, "_wait_for_cancel_confirmation", _terminal)

    with pytest.raises(HTTPException) as exc:
        await amend_module.amend_order(
            "o-1", amend_module.AmendOrderIn(quantity=4), user
        )

    assert exc.value.status_code == 409
    assert exc.value.detail["code"] == "ORDER_NOT_AMENDABLE"
    assert exc.value.detail["context"]["after_status"] == terminal
    rows = await _outbox_rows(db)
    assert [row.command_type for row in rows] == ["CANCEL"]
    result_audits = await _audits(db, "order.amend.result")
    assert result_audits[0].detail["result"] == "order_terminal"
    assert [row.status for row in await _intents(db)] == [
        amend_module.AMEND_INTENT_TERMINAL
    ]


async def test_amend_outbox_cancelled_enqueues_replacement_and_returns_ids(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CANCELLED 后 result 审计 + replacement outbox 同事务，202 返回 outbox IDs。"""
    user, account_id = await _owner_with_active_account(db, "amend-outbox-ok")
    await _seed_order(db, account_id=account_id, quantity="3", filled="1")
    _wire_api(monkeypatch, db)
    # 真轮询 + 后台模拟 gateway 推进 CANCELLED；给足窗口避免偶发 504。
    monkeypatch.setattr(amend_module, "ORDER_AMEND_CANCEL_CONFIRM_SECONDS", 2.0)

    confirmer = asyncio.create_task(_confirm_after_cancel_outbox(db))
    result = await amend_module.amend_order(
        "o-1",
        amend_module.AmendOrderIn(limit_price="3070", quantity=3, reason="追价"),
        user,
    )
    await asyncio.wait_for(confirmer, timeout=3)

    assert result["accepted"] is True
    assert result["queued"] is True
    assert result["cancel_status"] == "CANCELLED"
    assert result["remaining_quantity"] == "2"
    rows = await _outbox_rows(db)
    assert [row.command_type for row in rows] == ["CANCEL", "ORDER"]
    cancel_row, replace_row = rows
    assert result["cancel_outbox_ids"] == [cancel_row.outbox_id]
    assert result["replace_outbox_ids"] == [replace_row.outbox_id]
    # 撤单腿：target=原订单、在途 PENDING。
    assert cancel_row.target_order_id == "o-1"
    assert cancel_row.status == "PENDING"
    # 重下腿：ORDER、新 signal_id、剩余量、MANUAL，且不复用旧幂等键。
    assert replace_row.status == "PENDING"
    assert replace_row.source == "MANUAL"
    assert replace_row.signal_id == result["new_signal_id"]
    assert replace_row.quantity == Decimal("2")
    assert replace_row.contract == "rb2701"
    assert replace_row.idempotency_key != "ctp:o-1"
    assert replace_row.order_id != "o-1"
    intents = await _intents(db)
    assert [row.status for row in intents] == [amend_module.AMEND_INTENT_REPLACED]
    assert replace_row.client_request_id == f"amend-{intents[0].id}"

    request_audits = await _audits(db, "order.amend.request")
    assert len(request_audits) == 1
    assert request_audits[0].detail["outbox_id"] == cancel_row.outbox_id
    result_audits = await _audits(db, "order.amend.result")
    assert len(result_audits) == 1
    assert result_audits[0].detail["result"] == "replaced"
    assert result_audits[0].detail["outbox_id"] == replace_row.outbox_id


async def test_amend_outbox_cancel_enqueue_failure_rolls_back_request_audit(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """撤单入队失败 → 502，请求审计与 outbox 全回滚，无 publish，租约释放。"""
    user, account_id = await _owner_with_active_account(db, "amend-outbox-enq-fail")
    await _seed_order(db, account_id=account_id, quantity="3", filled="0")
    _wire_api(monkeypatch, db)

    async def _fail(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("outbox down")

    monkeypatch.setattr(amend_module, "enqueue_cancel", _fail)

    with pytest.raises(HTTPException) as exc:
        await amend_module.amend_order(
            "o-1", amend_module.AmendOrderIn(quantity=4), user
        )

    assert exc.value.status_code == 502
    assert exc.value.detail["code"] == "AMEND_CANCEL_OUTBOX_FAILED"
    assert await _outbox_rows(db) == []
    assert await _audits(db, "order.amend.request") == []
    assert [row.status for row in await _intents(db)] == [
        amend_module.AMEND_INTENT_FAILED
    ]


async def test_amend_outbox_replacement_enqueue_failure_rolls_back_result_audit(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """重下入队失败 → 502；replaced 审计随事务回滚，只留失败审计，不重复重下。"""
    user, account_id = await _owner_with_active_account(db, "amend-outbox-rep-fail")
    await _seed_order(db, account_id=account_id, quantity="3", filled="0")
    _wire_api(monkeypatch, db)

    async def _cancelled(_order_pk: int) -> str:
        return "CANCELLED"

    async def _fail(**_kwargs: Any) -> Any:
        raise RuntimeError("outbox down")

    monkeypatch.setattr(amend_module, "_wait_for_cancel_confirmation", _cancelled)
    monkeypatch.setattr(amend_module, "enqueue", _fail)

    with pytest.raises(HTTPException) as exc:
        await amend_module.amend_order(
            "o-1", amend_module.AmendOrderIn(quantity=4), user
        )

    assert exc.value.status_code == 502
    assert exc.value.detail["code"] == "REPLACE_FAILED"
    rows = await _outbox_rows(db)
    assert [row.command_type for row in rows] == ["CANCEL"]
    result_audits = await _audits(db, "order.amend.result")
    assert [item.detail["result"] for item in result_audits] == ["replace_failed"]
    assert [row.status for row in await _intents(db)] == [
        amend_module.AMEND_INTENT_REPLACE_FAILED
    ]


async def test_amend_outbox_concurrent_single_flight_one_cancel_one_replacement(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """并发改单：单飞租约只放行一个，撤单/重下各只一行，无 direct publish。"""
    user, account_id = await _owner_with_active_account(db, "amend-outbox-race")
    await _seed_order(db, account_id=account_id, quantity="3", filled="0")
    _wire_api(monkeypatch, db)
    started = asyncio.Event()
    release = asyncio.Event()

    async def _blocking(_order_pk: int) -> str:
        started.set()
        await release.wait()
        return "CANCELLED"

    monkeypatch.setattr(amend_module, "_wait_for_cancel_confirmation", _blocking)

    first = asyncio.create_task(
        amend_module.amend_order(
            "o-1", amend_module.AmendOrderIn(quantity=4), user
        )
    )
    await asyncio.wait_for(started.wait(), timeout=2)

    with pytest.raises(HTTPException) as exc:
        await amend_module.amend_order(
            "o-1", amend_module.AmendOrderIn(quantity=5), user
        )
    assert exc.value.status_code == 409
    assert exc.value.detail["code"] == "ORDER_AMEND_IN_PROGRESS"
    # 抢占失败方不得产生任何副作用。
    assert [row.command_type for row in await _outbox_rows(db)] == ["CANCEL"]
    assert len(await _audits(db, "order.amend.request")) == 1

    release.set()
    result = await asyncio.wait_for(first, timeout=5)
    assert result["queued"] is True
    assert [row.command_type for row in await _outbox_rows(db)] == ["CANCEL", "ORDER"]
    assert [row.status for row in await _intents(db)] == [
        amend_module.AMEND_INTENT_REPLACED
    ]
