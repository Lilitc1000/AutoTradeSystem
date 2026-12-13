"""柜台快照修复测试共享种子、快照构造与保护单助手。"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database

pytestmark = pytest.mark.asyncio


def _trade_date() -> str:
    return datetime.now(UTC).strftime("%Y%m%d")


def _insert_time_fields() -> dict[str, str]:
    """当前北京时间的 InsertTime/TradingDay（用于业务键回填的时间校验）。"""
    now = datetime.now(ZoneInfo("Asia/Shanghai"))
    return {
        "InsertTime": now.strftime("%H:%M:%S"),
        "TradingDay": now.strftime("%Y%m%d"),
    }


async def _seed_account(db: Database) -> int:
    async with db.session() as session:
        user = models.WebUser(
            username=f"broker-sync-{datetime.now(UTC).timestamp()}",
            password_hash="x",
            role="user",
        )
        session.add(user)
        await session.flush()
        account = models.TradeAccount(
            owner_id=user.id,
            name="broker-sync-account",
            broker_id="9999",
            user_id=f"broker-sync-{datetime.now(UTC).timestamp()}",
            encrypted_password="x",
            app_id="",
            encrypted_auth_code="",
            md_front="tcp://a",
            trade_front="tcp://a",
        )
        session.add(account)
        await session.flush()
        return int(account.id)


async def _seed_order(
    db: Database,
    *,
    account_id: int,
    order_id: str,
    order_ref: str | None,
    front_id: int | None,
    session_id: int | None,
    quantity: str,
    filled: str = "0",
    status: str = "SUBMITTED",
    contract: str = "rb2701",
    stop_loss_price: str | None = None,
    take_profit_price: str | None = None,
    trailing_mode: str | None = None,
    trail_distance: str | None = None,
) -> int:
    async with db.session() as session:
        order = models.Order(
            order_id=order_id,
            idempotency_key=f"ctp:{order_id}",
            account_id=account_id,
            instance_id="manual",
            contract=contract,
            symbol="".join(ch for ch in contract if not ch.isdigit()),
            direction="LONG",
            offset="OPEN",
            quantity=Decimal(quantity),
            price_type="LIMIT",
            limit_price=Decimal("3067"),
            status=status,
            filled_quantity=Decimal(filled),
            order_ref=order_ref,
            front_id=front_id,
            session_id=session_id,
            stop_loss_price=(Decimal(stop_loss_price) if stop_loss_price is not None else None),
            take_profit_price=(Decimal(take_profit_price) if take_profit_price is not None else None),
            trailing_mode=trailing_mode,
            trail_distance=(Decimal(trail_distance) if trail_distance is not None else None),
        )
        session.add(order)
        await session.flush()
        return int(order.id)


def _order_snapshot(**overrides: Any) -> dict[str, str]:
    payload = {
        "OrderRef": "101",
        "InstrumentID": "rb2701",
        "OrderStatus": "0",
        "OrderSubmitStatus": "0",
        "StatusMsg": "",
        "VolumeTotalOriginal": "2",
        "VolumeTraded": "2",
        "Direction": "0",
        "CombOffsetFlag": "0",
        "LimitPrice": "3067",
        "FrontID": "1",
        "SessionID": "2",
    }
    payload.update(overrides)
    return payload


def _trade_snapshot(**overrides: Any) -> dict[str, str]:
    payload = {
        "OrderRef": "101",
        "InstrumentID": "rb2701",
        "TradeID": "TR-1",
        "Volume": "2",
        "Price": "3067",
        "Direction": "0",
        "OffsetFlag": "0",
        "TradeDate": _trade_date(),
        "TradeTime": "10:00:00",
    }
    payload.update(overrides)
    return payload


async def _seed_existing_protective(
    db: Database,
    *,
    account_id: int,
    parent_order_id: str,
    quantity: str,
    protective_id: str,
) -> None:
    async with db.session() as session:
        owner_id = (
            await session.execute(select(models.TradeAccount.owner_id).where(models.TradeAccount.id == account_id))
        ).scalar_one()
        session.add(
            models.ProtectiveOrder(
                protective_id=protective_id,
                owner_id=owner_id,
                account_id=account_id,
                contract="rb2701",
                symbol="rb",
                position_direction="LONG",
                kind="STOP_LOSS",
                trigger_price=Decimal("2950"),
                trigger_when="LTE",
                quantity=Decimal(quantity),
                parent_order_id=parent_order_id,
                status="ARMED",
            )
        )
