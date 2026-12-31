"""trade_gateway 保护单测试共享助手（从冻结测试文件拆出）。

由 ``test_trade_gateway.py`` 按场景拆出；仅移动定义与 import，
测试函数体/断言/parametrize/fixture 语义不变。
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import uuid4

from sqlalchemy import select

from futures_trading.common.market_data_dto import Tick
from futures_trading.common.order_dto import OrderCommand
from futures_trading.common.security import hash_password
from futures_trading.common.types import Quantity
from futures_trading.processes.trade_gateway import GatewaySession, TradeGateway
from futures_trading.trading.application.execution import ExecutionResult
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database

from ._trade_gateway_core_support import _persist_simulated_protective_fill

# ---- 保护单与对账解耦 ----


class _ProtectiveGateway:
    ready = True

    def __init__(self, *, total: str | int = "3", today: str | int | None = None, yesterday: str | int = "0") -> None:
        self._total = str(total)
        self._today = str(total if today is None else today)
        self._yesterday = str(yesterday)

    def position_snapshot(self) -> list[dict[str, Any]]:
        return [
            {
                "InstrumentID": "rb2701",
                "PosiDirection": "2",
                "Position": self._total,
                "TodayPosition": self._today,
                "YdPosition": self._yesterday,
            }
        ]


def _protective_session(
    account_id: int,
    owner_id: int,
    executor: Any,
    *,
    gateway: Any | None = None,
) -> GatewaySession:
    """保护单 tick/恢复用例的统一会话：SIM、已 resync、未对账。"""
    return GatewaySession(
        account_id=account_id,
        owner_id=owner_id,
        user_id="u",
        gateway=_ProtectiveGateway() if gateway is None else gateway,
        executor=executor,
        reconciled=False,
        resync_complete=True,
        active=True,
    )


async def _fetch_protective_row(db: Database) -> models.ProtectiveOrder:
    async with db.session() as db_session:
        return (await db_session.execute(select(models.ProtectiveOrder))).scalars().one()


async def _fetch_risk_events(db: Database, rule: str) -> list[models.RiskEvent]:
    async with db.session() as db_session:
        return (await db_session.execute(select(models.RiskEvent).where(models.RiskEvent.rule == rule))).scalars().all()


async def _recover_protective_orders(session: GatewaySession) -> None:
    """用独立 dry-run 网关执行一次重启保护单恢复。"""
    gateway = TradeGateway([], dry_run=True)
    try:
        await gateway._recover_protective_orders(session)
    finally:
        gateway._quote_redis.close()


async def _seed_protective(
    db: Database,
    *,
    quantity: str = "2",
    instance_id: str | None = None,
    parent_order_id: str | None = None,
    status: str = "ARMED",
    protective_id: str = "po-w1-09",
) -> tuple[int, int]:
    async with db.session() as session:
        user = models.WebUser(
            username=f"w1-09-{datetime.now(UTC).timestamp()}",
            password_hash=hash_password("password8"),
            role="user",
        )
        session.add(user)
        await session.flush()
        account = models.TradeAccount(
            owner_id=user.id,
            name="w1-09",
            broker_id="9999",
            user_id="w1-09",
            encrypted_password="x",
            app_id="",
            encrypted_auth_code="",
            md_front="tcp://a",
            trade_front="tcp://a",
        )
        session.add(account)
        await session.flush()
        session.add(
            models.ProtectiveOrder(
                protective_id=protective_id,
                owner_id=user.id,
                account_id=account.id,
                instance_id=instance_id,
                parent_order_id=parent_order_id,
                contract="rb2701",
                symbol="rb",
                position_direction="LONG",
                kind="STOP_LOSS",
                trigger_price=Decimal("3000"),
                trigger_when="LTE",
                quantity=Decimal(quantity),
                status=status,
            )
        )
        return int(user.id), int(account.id)


async def _seed_parent_fill(
    db: Database,
    *,
    account_id: int,
    order_id: str,
    quantity: str = "6",
    filled: str = "6",
    contract: str = "rb2701",
) -> None:
    """父开仓单 + 成交投影（用于保护单本单剩余量口径）。"""
    async with db.session() as session:
        order = models.Order(
            order_id=order_id,
            idempotency_key=order_id,
            account_id=account_id,
            instance_id="manual",
            contract=contract,
            symbol="".join(ch for ch in contract if not ch.isdigit()),
            direction="LONG",
            offset="OPEN",
            quantity=Decimal(quantity),
            price_type="LIMIT",
            limit_price=Decimal("3000"),
            status="FILLED" if Decimal(filled) >= Decimal(quantity) else "PARTIAL",
            filled_quantity=Decimal(filled),
            avg_fill_price=Decimal("3000"),
        )
        session.add(order)
        await session.flush()
        if Decimal(filled) > 0:
            session.add(
                models.Trade(
                    order_pk=order.id,
                    quantity=Decimal(filled),
                    price=Decimal("3000"),
                    trade_id=f"TR-{order_id}",
                    trade_date=datetime.now(UTC).strftime("%Y%m%d"),
                    ts=datetime.now(UTC),
                )
            )


async def _seed_protective_close(
    db: Database,
    *,
    account_id: int,
    protective_id: str,
    quantity: str,
    order_ref: str | None = None,
    status: str = "FILLED",
) -> None:
    """本保护单历史平仓成交（signal_id=protective-{id}）。"""
    suffix = uuid4().hex[:8]
    async with db.session() as session:
        order = models.Order(
            order_id=f"close-{protective_id}-{suffix}",
            idempotency_key=f"close-{protective_id}-{suffix}",
            account_id=account_id,
            instance_id="protective",
            signal_id=f"protective-{protective_id}",
            contract="rb2701",
            symbol="rb",
            direction="SHORT",
            offset="CLOSE_TODAY",
            quantity=Decimal(quantity),
            price_type="LIMIT",
            limit_price=Decimal("2990"),
            status=status,
            filled_quantity=Decimal(quantity) if status == "FILLED" else Decimal("0"),
            order_ref=order_ref,
        )
        session.add(order)
        await session.flush()
        if status == "FILLED":
            session.add(
                models.Trade(
                    order_pk=order.id,
                    quantity=Decimal(quantity),
                    price=Decimal("2990"),
                    trade_id=f"TR-CLOSE-{protective_id}-{suffix}",
                    trade_date=datetime.now(UTC).strftime("%Y%m%d"),
                    ts=datetime.now(UTC),
                )
            )


async def _seed_residual_order(
    db: Database,
    *,
    account_id: int,
    protective_id: str,
    order_ref: str = "9001",
    status: str = "SUBMITTED",
) -> str:
    order_id = f"residual-{protective_id}-{uuid4().hex[:8]}"
    async with db.session() as session:
        session.add(
            models.Order(
                order_id=order_id,
                idempotency_key=order_id,
                account_id=account_id,
                instance_id="protective",
                signal_id=f"protective-{protective_id}",
                contract="rb2701",
                symbol="rb",
                direction="SHORT",
                offset="CLOSE_TODAY",
                quantity=Decimal("1"),
                price_type="LIMIT",
                limit_price=Decimal("2990"),
                status=status,
                filled_quantity=Decimal("0"),
                order_ref=order_ref,
            )
        )
    return order_id


async def _seed_instance_fill(
    db: Database,
    *,
    instance_id: str,
    quantity: str = "2",
    contract: str = "rb2701",
    account_id: int | None = None,
) -> None:
    async with db.session() as session:
        order = models.Order(
            order_id=f"seed-{instance_id}",
            idempotency_key=f"seed-{instance_id}",
            account_id=account_id,
            instance_id=instance_id,
            contract=contract,
            symbol="".join(ch for ch in contract if not ch.isdigit()),
            direction="LONG",
            offset="OPEN",
            quantity=Decimal(quantity),
            price_type="LIMIT",
            limit_price=Decimal("3000"),
            status="FILLED",
            filled_quantity=Decimal(quantity),
            avg_fill_price=Decimal("3000"),
        )
        session.add(order)
        await session.flush()
        session.add(
            models.Trade(
                order_pk=order.id,
                quantity=Decimal(quantity),
                price=Decimal("3000"),
                ts=datetime.now(UTC),
            )
        )


async def _seed_instance_close_fill(
    db: Database,
    *,
    instance_id: str,
    quantity: str = "1",
    contract: str = "rb2701",
    account_id: int | None = None,
) -> None:
    """种一笔策略平仓成交（卖出平多），用于实例持仓投影减量。"""
    async with db.session() as session:
        order = models.Order(
            order_id=f"seed-close-{instance_id}",
            idempotency_key=f"seed-close-{instance_id}",
            account_id=account_id,
            instance_id=instance_id,
            contract=contract,
            symbol="".join(ch for ch in contract if not ch.isdigit()),
            direction="SHORT",
            offset="CLOSE_TODAY",
            quantity=Decimal(quantity),
            price_type="LIMIT",
            limit_price=Decimal("3000"),
            status="FILLED",
            filled_quantity=Decimal(quantity),
            avg_fill_price=Decimal("3000"),
        )
        session.add(order)
        await session.flush()
        session.add(
            models.Trade(
                order_pk=order.id,
                quantity=Decimal(quantity),
                price=Decimal("3000"),
                ts=datetime.now(UTC),
            )
        )


class _FailingProtectiveGateway:
    ready = True

    def position_snapshot(self) -> list[dict[str, Any]]:
        raise TimeoutError("柜台持仓查询超时")


# ---- 新 P1：保护单部分成交与 tick 传递 ----


class _ScriptedExecutor:
    """按脚本返回成交/抛异常的保护单执行器替身。

    ``db`` 传入时模拟 FillWriter 把成交落库（以 DB 成交投影为准）；
    ``query_status`` 用于模拟撤单后仍然活动的残留订单。
    """

    def __init__(
        self,
        script: list[Any],
        *,
        db: Database | None = None,
        query_status: str | None = None,
        cancel_error: Exception | None = None,
    ) -> None:
        self.script = list(script)
        self.calls: list[tuple[OrderCommand, Tick | None]] = []
        self._db = db
        self._query_status = query_status
        self._cancel_error = cancel_error
        self._seq = 0
        self.cancelled: list[str] = []

    def cancel(self, order_id: str) -> None:
        self.cancelled.append(order_id)
        if self._cancel_error is not None:
            raise self._cancel_error

    def query(self, order_id: str) -> Any:  # noqa: ARG002 - OrderPort 查询协议要求保留 order_id 参数
        if self._query_status is None:
            return None

        class _Status:
            status = self._query_status

        return _Status()

    async def execute(self, command: OrderCommand, tick: Tick | None = None) -> Any:
        self.calls.append((command, tick))
        item = self.script.pop(0) if self.script else command.quantity
        if isinstance(item, Exception):
            raise item
        if isinstance(item, ExecutionResult):
            result = item
        else:
            filled = min(Decimal(str(item)), Decimal(str(command.quantity)))
            result = ExecutionResult(
                requested=command.quantity,
                filled=Quantity(filled),
                remaining=Quantity(Decimal(str(command.quantity)) - filled),
                attempts=1,
                avg_price=Decimal("2990"),
                completed=filled >= Decimal(str(command.quantity)),
            )
        order_id: str | None = None
        if self._db is not None and result.filled > 0:
            self._seq += 1
            order_id = await _persist_simulated_protective_fill(self._db, command, result.filled, seq=self._seq)
        if order_id is not None:
            result = replace(result, order_ids=(order_id,), filled_order_ids=(order_id,))
        return result


class _SequenceProtectiveGateway:
    """position_snapshot 按调用顺序返回不同持仓（用于执行前后对比）。"""

    ready = True

    def __init__(self, totals: list[str]) -> None:
        self._totals = list(totals)
        self.calls = 0

    def position_snapshot(self) -> list[dict[str, Any]]:
        index = min(self.calls, len(self._totals) - 1)
        self.calls += 1
        total = self._totals[index]
        if Decimal(total) <= 0:
            return []
        return [
            {
                "InstrumentID": "rb2701",
                "PosiDirection": "2",
                "Position": total,
                "TodayPosition": total,
                "YdPosition": "0",
            }
        ]


async def _seed_stuck_protective(
    db: Database,
    *,
    status: str,
    quantity: str = "2",
    parent_order_id: str | None = None,
) -> tuple[int, int]:
    owner_id, account_id = await _seed_protective(db, quantity=quantity, parent_order_id=parent_order_id)
    async with db.session() as session:
        row = (await session.execute(select(models.ProtectiveOrder))).scalars().one()
        row.status = status
        row.triggered_at = datetime.now(UTC)
    return owner_id, account_id
