"""策略运行观测：在线实例、运行快照、日志与审计/风险事件写入。

供 supervisor 启动/恢复与 API 观测使用；Redis 只作当前态缓存，DB 为权威。
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select

from futures_trading.common.risk_severity import RiskSeverity

from ....infrastructure.persistence.database import database
from ....infrastructure.persistence.models import (
    AuditLog,
    Order,
    RiskEvent,
    Strategy,
    StrategyInstance,
    StrategyLog,
    StrategyVersion,
    Trade,
    WebUser,
)
from ...execution import project_trades
from ..contract.dto import instance_dict
from ..instance.query import ONLINE_STATUSES, _ensure_access, _get_instance_row
from ..intent import CANCEL_INSTANCE_STOPPED, cancel_intents_for_instance_in_session
from ..state.service import ensure_risk_limits_frozen


async def get_active_instances() -> list[dict[str, Any]]:
    """supervisor 启动/巡检时取全部在线实例（含 DRAINING）。

    DRAINING 必须被 supervisor 加载，才能继续消费已落库 CLOSE PENDING 与保护单。
    """
    async with database.session() as session:
        instances = (
            (
                await session.execute(
                    select(StrategyInstance)
                    .where(StrategyInstance.status.in_(ONLINE_STATUSES))
                    .order_by(StrategyInstance.updated_at.desc())
                )
            )
            .scalars()
            .all()
        )
        result: list[dict[str, Any]] = []
        for instance in instances:
            strategy = await session.get(Strategy, instance.strategy_pk)
            version = (
                await session.get(StrategyVersion, instance.strategy_version_pk)
                if instance.strategy_version_pk
                else None
            )
            if strategy is None:
                continue
            result.append(instance_dict(instance, strategy, version, None))
        return result


async def load_runtime_payload(
    instance_id: str, *, account_id: int | None = None
) -> dict[str, Any] | None:
    """supervisor 启动/恢复所需完整快照：代码、参数、订阅、持仓、state。

    ``account_id`` 非空时只恢复该账号的成交/持仓，避免多账号实例把 A/B
    仓位混在一起；为空仅用于历史/异常的无绑定账号实例（不会执行 PENDING）。
    """
    async with database.session() as session:
        instance = (
            await session.execute(
                select(StrategyInstance).where(StrategyInstance.instance_id == instance_id)
            )
        ).scalar_one_or_none()
        if instance is None:
            return None
        strategy = await session.get(Strategy, instance.strategy_pk)
        version = (
            await session.get(StrategyVersion, instance.strategy_version_pk)
            if instance.strategy_version_pk
            else None
        )
        if strategy is None:
            return None
        trade_stmt = (
            select(Trade, Order)
            .join(Order, Trade.order_pk == Order.id)
            .where(Order.instance_id == instance_id)
            .order_by(Trade.ts)
        )
        if account_id is not None:
            trade_stmt = trade_stmt.where(Order.account_id == account_id)
        rows = (await session.execute(trade_stmt)).all()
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
        projection = project_trades(trade_dicts)
        positions = [
            {
                "contract": position.contract,
                "symbol": position.symbol,
                "direction": position.direction,
                "quantity": str(position.quantity),
                "avg_price": str(position.avg_price),
                "today_quantity": str(position.today_quantity),
                "yesterday_quantity": str(position.yesterday_quantity),
            }
            for position in projection.positions
            if position.instance_id == instance_id and position.quantity > 0
        ]
        data = instance_dict(instance, strategy, version, None)
        data["positions"] = positions
        data["runtime_account_id"] = account_id
        return data


async def owner_exists(owner_id: int) -> bool:
    """C10：admin 指定 ``owner_id`` 时校验存在性（不存在 404，不泄露资源）。"""
    async with database.session() as session:
        row = (
            await session.execute(
                select(WebUser.id).where(WebUser.id == owner_id)
            )
        ).first()
        return row is not None


async def record_audit(action: str, actor: str, detail: dict[str, Any]) -> None:
    """事故/人工干预审计（append-only）。"""
    async with database.session() as session:
        session.add(AuditLog(action=action, actor=actor, detail=dict(detail)))


async def record_risk_event(
    rule: str,
    severity: RiskSeverity,
    instance_id: str | None,
    detail: dict[str, Any],
) -> None:
    """写策略运行期风险事件（append-only，P0 隔离事件等）。"""
    async with database.session() as session:
        session.add(
            RiskEvent(
                rule=rule,
                severity=severity,
                instance_id=instance_id,
                detail=dict(detail),
            )
        )


async def get_instance_status(instance_id: str) -> str | None:
    async with database.session() as session:
        instance = (
            await session.execute(
                select(StrategyInstance).where(StrategyInstance.instance_id == instance_id)
            )
        ).scalar_one_or_none()
        return instance.status if instance else None


async def heartbeat(instance_id: str) -> None:
    async with database.session() as session:
        instance = await _get_instance_row(session, instance_id)
        instance.last_heartbeat_at = datetime.now(UTC)


async def set_instance_status(instance_id: str, status: str, error: str | None = None) -> None:
    async with database.session() as session:
        instance = await _get_instance_row(session, instance_id)
        instance.status = status
        instance.last_error = error
        instance.updated_at = datetime.now(UTC)
        # R-10：进程升级后恢复/首次进入 RUNNING 时补冻结 NULL 快照；
        # 已有值不重写（升级前已 RUNNING 的实例必须能正常继续开仓）。
        if status.upper() == "RUNNING":
            await ensure_risk_limits_frozen(session, instance)
        # F-82 A1-6c / INV-82-12 / INV-16-9：任何 STOPPED 终态（账号切换/
        # 无激活账号/日切歧义）统一取消活动 intent；RECOVERING 不取消
        # （崩溃恢复保留意图）。
        if status.upper() == "STOPPED":
            await cancel_intents_for_instance_in_session(
                session, instance_id, reason=CANCEL_INSTANCE_STOPPED, actor="system"
            )


async def log_message(
    instance_id: str,
    message: str,
    level: str = "INFO",
    ts: datetime | None = None,
) -> None:
    async with database.session() as session:
        session.add(
            StrategyLog(
                instance_id=instance_id,
                level=level.upper(),
                message=message,
                ts=ts or datetime.now(UTC),
            )
        )


async def list_logs(
    instance_id: str,
    limit: int = 100,
    *,
    owner_id: int | None = None,
    is_admin: bool = True,
) -> list[dict[str, Any]]:
    async with database.session() as session:
        instance = await _get_instance_row(session, instance_id)
        _ensure_access(instance.owner_id, owner_id, is_admin)
        rows = (
            (
                await session.execute(
                    select(StrategyLog)
                    .where(StrategyLog.instance_id == instance_id)
                    .order_by(StrategyLog.ts.desc())
                    .limit(limit)
                )
            )
            .scalars()
            .all()
        )
        return [
            {
                "ts": row.ts.isoformat(),
                "level": row.level,
                "message": row.message,
            }
            for row in rows
        ]


# ----------------------------------------------------- B8-D 实例状态/事件
