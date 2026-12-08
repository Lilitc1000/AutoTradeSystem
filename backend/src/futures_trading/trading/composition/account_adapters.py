"""account kernel 端口的组合根适配器（G-08-C）。

C 批时 execution（F）/strategy（H）尚未成包，这里只转发既有实现、不含业务
规则（设计 §4.3 注）。F/H 成包后把本文件内容归位对应域，account 端口不变。

- ``ExecutionAccountSummary``：复用 ``projections.project_account_trades`` 与
  ``broker_snapshot`` 的既有口径，行为与迁移前 ``account_service`` 一致；
- ``StrategyAccountLifecycle``：转发 ``strategy_intent_service`` /
  ``strategy_service`` 的取消 intent、停实例、seed 默认策略函数。
"""

from __future__ import annotations

import logging
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ...common.account_ports import (
    INTENT_ACTIVE_STATUSES,
    AccountLifecyclePort,
    AccountSummaryReadPort,
)
from ...common.broker_snapshot import snapshot_is_fresh
from ...common.types import ZERO
from ..application import strategy as strategy_service
from ..application.execution import project_account_trades
from ..application.execution import read_broker_position_snapshot as _read_snapshot
from ..application.strategy import intent as strategy_intent_service
from ..application.strategy.intent import CANCEL_ACCOUNT_INACTIVE, CANCEL_ACCOUNT_RETAINED_OPEN, CANCEL_INSTANCE_STOPPED
from ..infrastructure.persistence.models import Order, StrategyOrderIntent, Trade

logger = logging.getLogger(__name__)


class ExecutionAccountSummary(AccountSummaryReadPort):
    """账号摘要端口实现：柜台快照 + 本地成交投影 + 活动 intent 计数。"""

    async def broker_position_count(self, account_id: int) -> tuple[bool, int]:
        """按柜台持仓快照统计持仓行数；快照不可用或行数据非法时 ``(False, 0)``。"""
        rows_by_account, checked_at, ok, available, error = await _read_snapshot([account_id])
        if not available or error is not None:
            if error is not None:
                logger.warning("切换预检柜台持仓快照不可用 account=%s：%s", account_id, error)
            return False, 0
        if not ok:
            logger.warning("切换预检柜台持仓快照 ok=false account=%s：不当作 0 持仓", account_id)
            return False, 0
        if not snapshot_is_fresh(checked_at):
            logger.warning(
                "切换预检柜台持仓快照过期/时间非法 account=%s checked_at=%s",
                account_id,
                checked_at,
            )
            return False, 0
        count = 0
        for row in rows_by_account.get(account_id, []):
            try:
                quantity = Decimal(str(row.get("Position", "0") or "0"))
            except (InvalidOperation, ValueError):
                # 行数据非法时整批视为不可用，不能少计后当成“持仓数”上报。
                logger.warning(
                    "切换预检柜台持仓行数量非法 account=%s contract=%s",
                    account_id,
                    row.get("InstrumentID"),
                )
                return False, 0
            if quantity > ZERO:
                count += 1
        return True, count

    async def local_position_count(self, session: AsyncSession, account_id: int) -> tuple[bool, int]:
        """按本地成交**账号级**投影统计该账号当前持仓（LOCAL 口径）。"""
        try:
            async with session.begin_nested():
                rows = (
                    await session.execute(
                        select(Trade, Order)
                        .join(Order, Trade.order_pk == Order.id)
                        .where(func.coalesce(Trade.account_id, Order.account_id) == account_id)
                        .order_by(Trade.ts)
                    )
                ).all()
            trade_dicts: list[dict[str, object]] = [
                {
                    "instance_id": order.instance_id,
                    "contract": order.contract,
                    "symbol": order.symbol,
                    "direction": order.direction,
                    "offset": order.offset,
                    "quantity": str(trade.quantity),
                    "price": str(trade.price),
                    "ts": trade.ts.isoformat(),
                }
                for trade, order in rows
            ]
            count = 0
            for item in project_account_trades(trade_dicts).positions:
                if item.quantity > 0:
                    count += 1
            return True, count
        except Exception as exc:  # noqa: BLE001 - 预检数据不可用不阻断切换
            logger.warning("切换预检本地持仓查询失败 account=%s：%s", account_id, exc)
            return False, 0

    async def active_intent_count(self, session: AsyncSession, account_id: int) -> tuple[bool, int]:
        """统计该账号活动 intent（PENDING/EXECUTING/UNKNOWN）。"""
        try:
            async with session.begin_nested():
                count = (
                    await session.execute(
                        select(func.count())
                        .select_from(StrategyOrderIntent)
                        .where(
                            StrategyOrderIntent.account_id == account_id,
                            StrategyOrderIntent.status.in_(INTENT_ACTIVE_STATUSES),
                        )
                    )
                ).scalar_one()
            return True, int(count)
        except Exception as exc:  # noqa: BLE001 - 预检数据不可用不阻断切换
            logger.warning("切换预检 intent 查询失败 account=%s：%s", account_id, exc)
            return False, 0


class StrategyAccountLifecycle(AccountLifecyclePort):
    """账号/用户生命周期写操作端口实现（转发 strategy 现有函数）。"""

    async def cancel_intents_for_instance_in_session(
        self,
        session: Any,
        instance_id: str,
        *,
        reason: str = CANCEL_INSTANCE_STOPPED,
        actor: str = "system",
    ) -> list[dict[str, Any]]:
        return await strategy_intent_service.cancel_intents_for_instance_in_session(
            session, instance_id, reason=reason, actor=actor
        )

    async def cancel_intents_for_account_in_session(
        self,
        session: Any,
        account_id: int,
        *,
        reason: str = CANCEL_ACCOUNT_INACTIVE,
        actor: str = "system",
    ) -> list[dict[str, Any]]:
        return await strategy_intent_service.cancel_intents_for_account_in_session(
            session, account_id, reason=reason, actor=actor
        )

    async def cancel_open_intents_for_account(
        self,
        account_id: int,
        *,
        reason: str = CANCEL_ACCOUNT_RETAINED_OPEN,
        actor: str = "system",
    ) -> list[dict[str, Any]]:
        return await strategy_intent_service.cancel_open_intents_for_account(account_id, reason=reason, actor=actor)

    async def cancel_intents_for_owner(
        self,
        owner_id: int,
        *,
        reason: str,
        live_only: bool = False,
        actor: str = "system",
        session: Any | None = None,
    ) -> list[dict[str, Any]]:
        return await strategy_intent_service.cancel_intents_for_owner(
            owner_id,
            reason=reason,
            live_only=live_only,
            actor=actor,
            session=session,
        )

    async def stop_instances_by_owner(
        self,
        owner_id: int | None,
        *,
        reason: str,
        last_error: str,
        live_only: bool = False,
        actor: str = "system",
        session: Any | None = None,
    ) -> list[str]:
        return await strategy_service.stop_instances_by_owner(
            owner_id,
            reason=reason,
            last_error=last_error,
            live_only=live_only,
            actor=actor,
            session=session,
        )

    async def seed_default_strategy(
        self,
        session: Any,
        user: Any,
        *,
        actor_name: str = "system",
    ) -> dict[str, Any] | None:
        return await strategy_service.seed_default_strategy(session, user, actor_name=actor_name)


__all__ = ["ExecutionAccountSummary", "StrategyAccountLifecycle"]
