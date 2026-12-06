"""交易域路由共享层（G-01-E1-A/D）：DB 会话、格式化与账号 helper。

本模块只承载被多个资源域复用的**无业务分支**辅助能力：``database`` 引用、
``_session``、``_fmt``、``_is_admin``、``_owned_account_ids``、``_row_to_dict``、
``_api_error``、``_load_trade_dicts``、``_trade_time_bound``、``_account_environment``。
端点、DTO 与领域 helper 仍留在聚合器/后续资源子模块，避免共享层变成第二套业务实现。

``database`` 是测试唯一 DB patch 点：子模块必须通过 ``shared.database`` 动态
读取，不得各自 ``from ... import database`` 持有副本（E1-INV-07）。
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from fastapi import HTTPException
from sqlalchemy import func, select

from ..application.account_environment import effective_environment
from ..application.account_service import AccountService
from ..infrastructure.persistence.database import database
from ..infrastructure.persistence.models import Order, Trade, TradeAccount
from .auth import CurrentUser

logger = logging.getLogger(__name__)


def _fmt(value: Decimal | None) -> str | None:
    """Decimal → str（去尾零；format 'f' 避开 normalize 的科学计数法）。"""
    if value is None:
        return None
    return format(value.normalize(), "f")


def _is_admin(user: CurrentUser) -> bool:
    return user.role == "admin"


async def _owned_account_ids(user: CurrentUser) -> list[int] | None:
    """当前用户自有账号 ids；管理员 → None（可跨账号）。

    仅用于**单条资源**（撤单/改单/成交详情）的归属校验；列表接口的默认
    范围见 ``resolve_account_scope``（P2-01：管理员默认也只看自有账号）。
    """
    if _is_admin(user):
        return None
    rows = await AccountService().list_accounts(owner_id=user.id, is_admin=False)
    return [int(row["id"]) for row in rows]


def _row_to_dict(row: Any) -> dict[str, Any]:
    """SQLAlchemy 行 → JSON 字典（Decimal → str 保精度，去尾零）。"""
    out: dict[str, Any] = {}
    for column in row.__table__.columns:
        value = getattr(row, column.name)
        if isinstance(value, Decimal):
            value = _fmt(value)
        elif isinstance(value, datetime):
            value = value.isoformat()
        out[column.name] = value
    return out


def _api_error(
    status_code: int, code: str, message: str, **context: object
) -> HTTPException:
    """本批新增端点统一错误体（W12-B1 §8.1.1）。"""
    return HTTPException(
        status_code=status_code,
        detail={"code": code, "message": message, "context": dict(context)},
    )


@asynccontextmanager
async def _session() -> AsyncIterator[Any]:
    async with database.session() as session:
        yield session


async def _account_environment(account_id: int | None) -> str | None:
    """账号环境（展示选源用）；无账号/查库失败返回 None（按无 active 账号处理）。

    G-01-E1-D 从聚合器下沉：positions 的柜台快照与 account-summary 的最低价
    都按账号环境选源，本函数被两域复用，放共享层而非任一子模块。
    """
    if account_id is None:
        return None
    try:
        async with _session() as session:
            row = await session.get(TradeAccount, int(account_id))
    except Exception as exc:  # noqa: BLE001 - 展示选源失败降级为无账号，不拖垮接口
        logger.warning("读取账号 %s 环境失败（展示按无 active 账号处理）: %s", account_id, exc)
        return None
    return effective_environment(row.environment) if row is not None else None


async def _load_trade_dicts(account_ids: list[int] | None = None) -> list[dict[str, Any]]:
    """trades JOIN orders → projections 输入 dict 列表（按 ts 正序）。

    P1-2：账号归属以 ``coalesce(Trade.account_id, Order.account_id)`` 为准。
    不能用 OR 匹配两侧——否则「订单 A + 成交 B」这类不一致历史行会同时出现
    在 A、B 两个账号的投影里（跨账号混算）。

    每条 dict 显式带 ``account_id``（同一 coalesce 口径）：账号级投影
    （``project_account_trades``）按账号 + 合约分组，``aggregate=true``
    跨账号取数时绝不能把不同账号的同合约持仓合并/互抵。
    """
    async with _session() as session:
        stmt = select(Trade, Order).join(Order, Trade.order_pk == Order.id).order_by(Trade.ts)
        if account_ids is not None:
            stmt = stmt.where(
                func.coalesce(Trade.account_id, Order.account_id).in_(account_ids)
            )
        result = await session.execute(stmt)
        rows = result.all()
    trades: list[dict[str, Any]] = []
    for trade, order in rows:
        trades.append(
            {
                "instance_id": order.instance_id,
                "account_id": (
                    trade.account_id
                    if trade.account_id is not None
                    else order.account_id
                ),
                "contract": order.contract,
                "symbol": order.symbol,
                "direction": order.direction,
                "offset": order.offset,
                "quantity": str(trade.quantity),
                "price": str(trade.price),
                "ts": trade.ts.isoformat() if isinstance(trade.ts, datetime) else str(trade.ts),
            }
        )
    return trades


def _trade_time_bound(value: str | None, field: str) -> datetime | None:
    """解析 ISO 时间 query（C06）：非法格式 422（结构化错误体）。

    无时区的时间按 UTC 解释（与 ``projections._parse_ts`` 一致）；
    带时区的先转 UTC 再比较，避免本地/UTC 混用。
    """
    if value is None or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "TRADE_TIME_INVALID",
                "message": f"{field} 不是合法的 ISO 时间",
                "context": {"field": field, "value": value},
            },
        ) from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)
