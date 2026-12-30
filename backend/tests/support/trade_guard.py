"""Trade Guard 测试共享种子与假 OrderPort（不触网、不碰生产库）。"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

from futures_trading.common.market_data_dto import Tick
from futures_trading.common.order_contract import Direction, Offset, PriceType
from futures_trading.common.order_dto import OrderCommand
from futures_trading.common.types import Price, Quantity
from futures_trading.trading.domain.model.order import Order, OrderStatus
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import (
    AccountTradeGuard,
    TradeAccount,
    TradeControl,
    TradeOrderAttempt,
    WebUser,
)
from futures_trading.trading.infrastructure.persistence.models import Order as OrderRow


def _build_guard_test_user(username: str | None = None, *, role: str = "user") -> WebUser:
    return WebUser(username=username or f"tg-{uuid4().hex[:8]}", password_hash="x", role=role)


async def seed_user(db: Database, username: str | None = None, *, role: str = "user") -> WebUser:
    async with db.session() as session:
        user = _build_guard_test_user(username, role=role)
        session.add(user)
        await session.flush()
        session.expunge(user)
    return user


async def seed_guard_account(
    db: Database,
    *,
    owner_id: int | None,
    environment: str = "SIM",
    name: str | None = None,
    is_active: bool = True,
) -> TradeAccount:
    async with db.session() as session:
        account = TradeAccount(
            owner_id=owner_id,
            name=name or f"tg-acct-{uuid4().hex[:8]}",
            broker_id="9999",
            environment=environment,
            user_id=f"tg-{uuid4().hex[:8]}",
            encrypted_password="x",
            app_id="",
            encrypted_auth_code="",
            md_front="tcp://md",
            trade_front=f"tcp://td-{uuid4().hex[:8]}",
            is_active=is_active,
        )
        session.add(account)
        await session.flush()
        session.expunge(account)
    return account


async def seed_guard_config(
    db: Database,
    account_id: int,
    config: dict[str, int],
    *,
    approved: bool = False,
    reference: str | None = None,
) -> None:
    async with db.session() as session:
        row = await session.get(AccountTradeGuard, account_id)
        if row is None:
            row = AccountTradeGuard(account_id=account_id, config=config)
            session.add(row)
        else:
            row.config = config
        row.programmatic_approved = approved
        row.approval_reference = reference
        row.updated_by = "test"


async def set_control(db: Database, scope_key: str, mode: str, *, reason: str = "test") -> None:
    async with db.session() as session:
        row = await session.get(TradeControl, scope_key)
        if row is None:
            session.add(
                TradeControl(
                    scope_key=scope_key,
                    mode=mode,
                    reason=reason,
                    updated_by="test",
                    version=1,
                )
            )
        else:
            row.mode = mode
            row.reason = reason
            row.updated_by = "test"
            row.version = int(row.version) + 1


async def seed_order_row(
    db: Database,
    *,
    account_id: int,
    order_id: str | None = None,
    status: str = "SUBMITTED",
    quantity: str = "1",
    filled_quantity: str = "0",
    contract: str = "rb2701",
    symbol: str = "rb",
    instance_id: str = "i1",
    direction: str = "LONG",
    offset: str = "OPEN",
    price_type: str = "LIMIT",
    limit_price: str = "3000",
) -> OrderRow:
    async with db.session() as session:
        row = OrderRow(
            order_id=order_id or f"ord-{uuid4().hex[:10]}",
            idempotency_key=f"idem-{uuid4().hex[:16]}",
            account_id=account_id,
            instance_id=instance_id,
            contract=contract,
            symbol=symbol,
            direction=direction,
            offset=offset,
            quantity=Decimal(quantity),
            price_type=price_type,
            limit_price=Decimal(limit_price) if limit_price is not None else None,
            status=status,
            filled_quantity=Decimal(filled_quantity),
        )
        session.add(row)
        await session.flush()
        session.expunge(row)
    return row


async def seed_attempt(
    db: Database,
    *,
    account_id: int,
    action: str = "ORDER",
    status: str = "SUBMITTED",
    submitted_at: datetime | None = None,
    trading_day: datetime | None = None,
    contract: str = "rb2701",
    direction: str = "LONG",
    quantity: str = "1",
    price_type: str = "LIMIT",
    price: str | None = "3000",
    attempt_id: str | None = None,
) -> None:
    moment = submitted_at or datetime.now(UTC)
    async with db.session() as session:
        session.add(
            TradeOrderAttempt(
                attempt_id=attempt_id or f"seed-{uuid4().hex}",
                account_id=account_id,
                action=action,
                status=status,
                trading_day=(trading_day or moment).date(),
                submitted_at=moment,
                updated_at=moment,
                contract=contract,
                symbol="rb",
                exchange="SHFE",
                direction=direction,
                offset="OPEN",
                price_type=price_type,
                price=Decimal(price) if price is not None else None,
                quantity=Decimal(quantity),
                order_id=f"o-{uuid4().hex[:8]}",
                instance_id="i1",
                source="strategy",
                detail={},
            )
        )


def make_command(
    *,
    account_id: int,
    signal_id: str | None = None,
    price_type: PriceType = PriceType.LIMIT,
    limit_price: str | None = "3000",
    quantity: str = "1",
    offset: Offset = Offset.OPEN,
    direction: Direction = Direction.LONG,
    contract: str = "rb2701",
    symbol: str = "rb",
) -> OrderCommand:
    return OrderCommand(
        instance_id="i1",
        contract=contract,
        symbol=symbol,
        direction=direction,
        offset=offset,
        quantity=Quantity(Decimal(quantity)),
        price_type=price_type,
        limit_price=Price(Decimal(limit_price)) if limit_price is not None else None,
        signal_id=signal_id or f"s-{uuid4().hex[:10]}",
        account_id=account_id,
    )


def guard_tick(*, ask: str = "3001", bid: str = "2999", last: str = "3000") -> Tick:
    return Tick(
        symbol="rb",
        ts=datetime.now(UTC),
        last_price=Price(Decimal(last)),
        bid_price=Price(Decimal(bid)),
        ask_price=Price(Decimal(ask)),
    )


class FakeTradeGuardOrderPort:
    """同步 OrderPort 替身：记录真实 submit/cancel 调用，可按需成交/回调。"""

    def __init__(
        self,
        *,
        fill_on_submit: Decimal | None = None,
        on_submit: Callable[[OrderCommand], None] | None = None,
        fail_submit: Exception | None = None,
        cancel_settle_queries: int = 2,
    ) -> None:
        self.fill_on_submit = fill_on_submit
        self.on_submit = on_submit
        self.fail_submit = fail_submit
        self.cancel_settle_queries = cancel_settle_queries
        self.submitted: list[OrderCommand] = []
        self.cancelled: list[str] = []
        self.orders: dict[str, Order] = {}
        self._pending_cancel: dict[str, int] = {}

    def submit(self, command: OrderCommand) -> Order:
        if self.fail_submit is not None:
            raise self.fail_submit
        self.submitted.append(command)
        order_id = f"{command.instance_id}-{command.idempotency_key}"
        order = Order(
            order_id=order_id,
            idempotency_key=command.idempotency_key,
            instance_id=command.instance_id,
            contract=command.contract,
            symbol=command.symbol,
            direction=command.direction,
            offset=command.offset,
            quantity=command.quantity,
            price_type=command.price_type,
            limit_price=command.limit_price,
            signal_id=command.signal_id,
            status=OrderStatus.SUBMITTED,
        )
        if self.fill_on_submit is not None and self.fill_on_submit > 0:
            price = Decimal(command.limit_price or 3000)
            if self.fill_on_submit >= Decimal(command.quantity):
                order.fill(Decimal(command.quantity), price)
            else:
                order.partial_fill(self.fill_on_submit, price)
        self.orders[order.order_id] = order
        if self.on_submit is not None:
            self.on_submit(command)
        return order

    def query(self, order_id: str) -> Order | None:
        order = self.orders.get(order_id)
        if order is not None and order_id in self._pending_cancel:
            remaining = self._pending_cancel[order_id]
            if remaining <= 0:
                self._pending_cancel.pop(order_id, None)
                if not order.is_final:
                    order.cancel()
            else:
                self._pending_cancel[order_id] = remaining - 1
        return order

    def cancel(self, order_id: str) -> Order:
        self.cancelled.append(order_id)
        order = self.orders.get(order_id)
        if order is not None and not order.is_final:
            if self.cancel_settle_queries <= 0:
                order.cancel()
            else:
                self._pending_cancel[order_id] = self.cancel_settle_queries - 1
        return order
