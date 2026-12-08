"""``PositionReadPort`` 的 execution 实现（G-08-G）。

U-11/U-12：risk_protection 需要本地成交投影的持仓只读视图，但不得 import
projections、也不得复制投影规则。本实现直接复用既有 ``project_trades`` /
``project_account_trades`` 与既有查询条件，只做 ORM 行 → kernel DTO 的映射。

三种查询口径逐字保留迁移前的调用点：

- ``instance_positions``：``Order.instance_id``（可选 ``Order.account_id``），
  实例级投影（R-10 出口）；
- ``account_positions``：``Order.account_id``，实例级投影（R-10 账号预检）；
- ``account_positions_coalesced``：``coalesce(Trade.account_id, Order.account_id)``，
  账号级投影（保护单持仓均价）。
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ....common.risk_ports import PositionReadPort, PositionSnapshot
from ...infrastructure.persistence.models import Order, Trade
from .projections import DerivedPosition, project_account_trades, project_trades


def _row_payload(trade: Any, order: Any) -> dict[str, object]:
    """ORM 行 → 投影输入（字段与迁移前调用点一致）。"""
    return {
        "instance_id": order.instance_id,
        "account_id": (
            trade.account_id if trade.account_id is not None else order.account_id
        ),
        "contract": order.contract,
        "symbol": order.symbol,
        "direction": order.direction,
        "offset": order.offset,
        "quantity": str(trade.quantity),
        "price": str(trade.price),
        "ts": trade.ts.isoformat(),
    }


def _snapshot(position: DerivedPosition) -> PositionSnapshot:
    """投影结果 → kernel 只读视图（保留平均价 None 语义）。"""
    return PositionSnapshot(
        instance_id=position.instance_id,
        contract=position.contract,
        symbol=position.symbol,
        direction=position.direction,
        quantity=position.quantity,
        avg_price=position.avg_price,
    )


class ExecutionPositionReadPort(PositionReadPort):
    """复用 execution 成交投影的持仓端口实现。"""

    async def instance_positions(
        self,
        session: AsyncSession,
        instance_id: str,
        *,
        account_id: int | None = None,
    ) -> Sequence[PositionSnapshot]:
        """按订单实例（可选账号）投影持仓。"""
        stmt = (
            select(Trade, Order)
            .join(Order, Trade.order_pk == Order.id)
            .where(Order.instance_id == instance_id)
        )
        if account_id is not None:
            stmt = stmt.where(Order.account_id == account_id)
        rows = (await session.execute(stmt)).all()
        projection = project_trades([_row_payload(trade, order) for trade, order in rows])
        return tuple(_snapshot(position) for position in projection.positions)

    async def account_positions(
        self, session: AsyncSession, account_id: int
    ) -> Sequence[PositionSnapshot]:
        """按 ``Order.account_id`` 投影持仓（R-10 账号预检口径）。"""
        rows = (
            await session.execute(
                select(Trade, Order)
                .join(Order, Trade.order_pk == Order.id)
                .where(Order.account_id == account_id)
            )
        ).all()
        projection = project_trades([_row_payload(trade, order) for trade, order in rows])
        return tuple(_snapshot(position) for position in projection.positions)

    async def account_positions_coalesced(
        self, session: AsyncSession, account_id: int
    ) -> Sequence[PositionSnapshot]:
        """按成交/订单账号兜底关系做账号级投影（保护单均价口径）。"""
        rows = (
            await session.execute(
                select(Trade, Order)
                .join(Order, Trade.order_pk == Order.id)
                .where(func.coalesce(Trade.account_id, Order.account_id) == account_id)
                .order_by(Trade.ts)
            )
        ).all()
        projection = project_account_trades(
            [_row_payload(trade, order) for trade, order in rows]
        )
        return tuple(_snapshot(position) for position in projection.positions)


__all__ = ["ExecutionPositionReadPort"]
