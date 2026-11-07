"""策略库/版本/实例服务 + 运行日志。

M4-B 范围：策略代码托管、不可变版本、参数 schema、单实例启停状态。
运行由 strategy_supervisor/runner 消费 active instance；API 不执行用户代码。
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, cast

from sqlalchemy import select

from ...common.errors import ValidationError
from ...strategy_sdk import code_hash, validate_strategy_code
from ..infrastructure.persistence.database import database
from ..infrastructure.persistence.models import (
    AuditLog,
    Order,
    RiskEvent,
    Strategy,
    StrategyInstance,
    StrategyLog,
    StrategyVersion,
    Trade,
)
from .pending_signal_service import CANCEL_INSTANCE_STOPPED, cancel_pending_for_instance
from .projections import project_trades
from .quota_service import (
    ensure_instance_create,
    ensure_strategy_create,
    ensure_version_create,
)

ACTIVE_STATUSES = ("STARTING", "RECOVERING", "RUNNING")
VALID_MODES = ("SHADOW", "SIM", "LIVE")


def _require_str(value: object, name: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise ValidationError(f"{name} 不能为空")
    return text


def parse_subscriptions(raw: list[Any]) -> list[dict[str, str]]:
    """支持 [{"symbol":"rb","interval":"15m"}] 或 ["rb@15m"]。"""
    out: list[dict[str, str]] = []
    for item in raw:
        if isinstance(item, str):
            try:
                symbol, interval = item.split("@", 1)
            except ValueError as exc:
                raise ValidationError(f"订阅格式应为 symbol@interval：{item}") from exc
        elif isinstance(item, dict):
            symbol = str(item.get("symbol", ""))
            interval = str(item.get("interval", ""))
        else:
            raise ValidationError(f"非法订阅项：{item!r}")
        symbol = _require_str(symbol, "订阅品种")
        interval = _require_str(interval, "订阅周期")
        normalized = {"symbol": symbol, "interval": interval}
        if normalized not in out:
            out.append(normalized)
    if not out:
        raise ValidationError("至少需要一个订阅")
    return out


async def create_strategy(
    *,
    name: str,
    code: str,
    params_schema: dict[str, Any] | None = None,
    universe: list[str] | None = None,
    params: dict[str, Any] | None = None,
    owner_id: int | None = None,
    is_admin: bool = True,
) -> dict[str, Any]:
    """创建策略 + 首版（版本 1）。"""
    name = _require_str(name, "策略名称")
    validate_strategy_code(code)
    strategy_id = f"stg-{uuid.uuid4().hex[:12]}"
    symbols = list(dict.fromkeys(universe or []))
    async with database.session() as session:
        if owner_id is not None and not is_admin:
            await ensure_strategy_create(session, owner_id)
        strategy = Strategy(
            strategy_id=strategy_id,
            name=name,
            owner_id=owner_id,
            type="USER",
            universe=symbols,
            code=code,
            params_schema=params_schema or {},
            status="READY",
        )
        session.add(strategy)
        await session.flush()
        version = StrategyVersion(
            strategy_pk=strategy.id,
            version=1,
            params=dict(params or {}),
            code=code,
            code_hash=code_hash(code),
            params_schema=params_schema or {},
            changelog="初始版本",
        )
        session.add(version)
        await session.flush()
        return _strategy_dict(strategy, [version])


async def add_version(
    strategy_id: str,
    *,
    code: str,
    params_schema: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
    changelog: str = "",
    owner_id: int | None = None,
    is_admin: bool = True,
) -> dict[str, Any]:
    """新增不可变版本（只增不改），并更新策略当前代码。"""
    validate_strategy_code(code)
    async with database.session() as session:
        strategy = await _get_strategy_row(session, strategy_id)
        _ensure_access(strategy.owner_id, owner_id, is_admin)
        if strategy.owner_id is not None and not is_admin:
            await ensure_version_create(session, strategy.owner_id, strategy.id)
        versions = (
            (
                await session.execute(
                    select(StrategyVersion)
                    .where(StrategyVersion.strategy_pk == strategy.id)
                    .order_by(StrategyVersion.version.desc())
                    .limit(1)
                )
            )
            .scalars()
            .one_or_none()
        )
        next_version = (versions.version + 1) if versions else 1
        version = StrategyVersion(
            strategy_pk=strategy.id,
            version=next_version,
            params=dict(params or {}),
            code=code,
            code_hash=code_hash(code),
            params_schema=params_schema or {},
            changelog=changelog,
        )
        session.add(version)
        strategy.code = code
        strategy.params_schema = params_schema or {}
        strategy.status = "READY"
        await session.flush()
        all_versions = (
            (
                await session.execute(
                    select(StrategyVersion)
                    .where(StrategyVersion.strategy_pk == strategy.id)
                    .order_by(StrategyVersion.version)
                )
            )
            .scalars()
            .all()
        )
        return _strategy_dict(strategy, list(all_versions))


async def list_strategies(
    *, owner_id: int | None = None, is_admin: bool = True
) -> list[dict[str, Any]]:
    async with database.session() as session:
        stmt = select(Strategy).order_by(Strategy.created_at.desc())
        if not is_admin:
            stmt = stmt.where(Strategy.owner_id == owner_id)
        rows = (await session.execute(stmt)).scalars().all()
        return [_strategy_brief(row) for row in rows]


async def get_strategy(
    strategy_id: str, *, owner_id: int | None = None, is_admin: bool = True
) -> dict[str, Any]:
    async with database.session() as session:
        strategy = await _get_strategy_row(session, strategy_id)
        _ensure_access(strategy.owner_id, owner_id, is_admin)
        versions = (
            (
                await session.execute(
                    select(StrategyVersion)
                    .where(StrategyVersion.strategy_pk == strategy.id)
                    .order_by(StrategyVersion.version)
                )
            )
            .scalars()
            .all()
        )
        return _strategy_dict(strategy, list(versions))


async def create_instance(
    strategy_id: str,
    *,
    version: int,
    subscriptions: list[Any],
    mode: str = "SIM",
    capital_slice: Decimal = Decimal("1000000"),
    params: dict[str, Any] | None = None,
    owner_id: int | None = None,
    is_admin: bool = True,
    live_enabled: bool = True,
) -> dict[str, Any]:
    """创建 STOPPED 实例；启动由 start_instance 显式触发。"""
    mode = mode.upper()
    if mode not in VALID_MODES:
        raise ValidationError(f"mode 必须是 {VALID_MODES}")
    if capital_slice <= 0:
        raise ValidationError("资金切片必须为正")
    subs = parse_subscriptions(subscriptions)
    universe = list(dict.fromkeys(item["symbol"] for item in subs))
    async with database.session() as session:
        strategy = await _get_strategy_row(session, strategy_id)
        _ensure_access(strategy.owner_id, owner_id, is_admin)
        if strategy.owner_id is not None and not is_admin:
            await ensure_instance_create(
                session,
                strategy.owner_id,
                mode=mode,
                symbols=len(subs),
                live_enabled=live_enabled,
            )
        strategy_version = (
            await session.execute(
                select(StrategyVersion).where(
                    StrategyVersion.strategy_pk == strategy.id,
                    StrategyVersion.version == version,
                )
            )
        ).scalar_one_or_none()
        if strategy_version is None:
            raise ValidationError(f"策略 {strategy_id} 不存在版本 {version}")
        strategy.universe = list(dict.fromkeys([*strategy.universe, *universe]))
        instance = StrategyInstance(
            instance_id=f"si-{uuid.uuid4().hex[:12]}",
            owner_id=strategy.owner_id,
            strategy_pk=strategy.id,
            strategy_version_pk=strategy_version.id,
            param_version=version,
            mode=mode,
            status="STOPPED",
            subscriptions=subs,
            state={},
            capital_slice=capital_slice,
            slice_peak=capital_slice,
            daily_pnl=Decimal("0"),
        )
        session.add(instance)
        await session.flush()
        return _instance_dict(instance, strategy, strategy_version, params)


async def list_instances(
    *, owner_id: int | None = None, is_admin: bool = True
) -> list[dict[str, Any]]:
    async with database.session() as session:
        stmt = select(StrategyInstance).order_by(StrategyInstance.created_at.desc())
        if not is_admin:
            stmt = stmt.where(StrategyInstance.owner_id == owner_id)
        rows = (await session.execute(stmt)).scalars().all()
        return [_instance_brief(row) for row in rows]


async def start_instance(
    instance_id: str,
    *,
    actor_id: int | None = None,
    actor_name: str = "system",
    is_admin: bool = True,
    live_enabled: bool = True,
) -> dict[str, Any]:
    """置为 STARTING；实际执行由 supervisor 在 bwrap 沙箱内启动。"""
    async with database.session() as session:
        instance = await _get_instance_row(session, instance_id)
        _ensure_access(instance.owner_id, actor_id, is_admin)
        if instance.mode == "LIVE" and not live_enabled:
            raise ValidationError("未开通实盘权限，不能启动 LIVE 实例；请联系管理员")
        instance.status = "STARTING"
        instance.last_error = None
        instance.updated_at = datetime.now(UTC)
        await record_audit(
            "strategy.start", actor_name, {"instance_id": instance_id, "mode": instance.mode}
        )
        return _instance_brief(instance)


async def stop_instance(
    instance_id: str,
    *,
    actor_id: int | None = None,
    actor_name: str = "system",
    is_admin: bool = True,
) -> dict[str, Any]:
    async with database.session() as session:
        instance = await _get_instance_row(session, instance_id)
        _ensure_access(instance.owner_id, actor_id, is_admin)
        instance.status = "STOPPED"
        instance.updated_at = datetime.now(UTC)
        await record_audit("strategy.stop", actor_name, {"instance_id": instance_id})
        brief = _instance_brief(instance)
    # F-82 A1-6c / INV-82-12：主动停止必须取消该实例 ACTIVE PENDING，
    # 否则重新 start 后旧意图会在无用户授权的情况下被恢复执行。
    await cancel_pending_for_instance(
        instance_id, reason=CANCEL_INSTANCE_STOPPED, actor=actor_name
    )
    return brief


async def get_active_instances() -> list[dict[str, Any]]:
    """supervisor 启动/巡检时取全部活动实例（M4-F-2 多实例 worker）。"""
    async with database.session() as session:
        instances = (
            (
                await session.execute(
                    select(StrategyInstance)
                    .where(StrategyInstance.status.in_(ACTIVE_STATUSES))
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
            result.append(_instance_dict(instance, strategy, version, None))
        return result


async def get_active_instance() -> dict[str, Any] | None:
    """兼容旧调用：返回一个活动实例（新 supervisor 用 get_active_instances）。"""
    rows = await get_active_instances()
    return rows[0] if rows else None


async def load_runtime_payload(
    instance_id: str, *, account_id: int | None = None
) -> dict[str, Any] | None:
    """supervisor 启动/恢复所需完整快照：代码、参数、订阅、持仓、state。

    ``account_id`` 非空时只恢复该账号的成交/持仓，避免多账号实例把 A/B
    仓位混在一起；为空保持旧行为（仅 SHADOW/无账号实例）。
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
        data = _instance_dict(instance, strategy, version, None)
        data["positions"] = positions
        data["runtime_account_id"] = account_id
        return data


async def record_audit(action: str, actor: str, detail: dict[str, Any]) -> None:
    """事故/人工干预审计（append-only）。"""
    async with database.session() as session:
        session.add(AuditLog(action=action, actor=actor, detail=dict(detail)))


async def record_risk_event(
    rule: str,
    severity: str,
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


async def save_state(
    instance_id: str,
    state: dict[str, Any],
    last_bar_ts: datetime | None = None,
    daily_pnl: Decimal | None = None,
) -> None:
    async with database.session() as session:
        instance = await _get_instance_row(session, instance_id)
        instance.state = dict(state)
        instance.last_bar_ts = last_bar_ts or instance.last_bar_ts
        if daily_pnl is not None:
            instance.daily_pnl = daily_pnl
        instance.updated_at = datetime.now(UTC)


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
    # F-82 A1-6c / INV-82-12：任何 STOPPED 终态（账号切换/无激活账号/日切
    # 歧义）统一取消 ACTIVE PENDING；RECOVERING 不取消（崩溃恢复保留意图）。
    if status.upper() == "STOPPED":
        await cancel_pending_for_instance(
            instance_id, reason=CANCEL_INSTANCE_STOPPED, actor="system"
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


async def _get_strategy_row(session: Any, strategy_id: str) -> Strategy:
    row = (
        await session.execute(select(Strategy).where(Strategy.strategy_id == strategy_id))
    ).scalar_one_or_none()
    if row is None:
        raise ValidationError(f"策略 {strategy_id} 不存在")
    return cast(Strategy, row)


async def _get_instance_row(session: Any, instance_id: str) -> StrategyInstance:
    row = (
        await session.execute(
            select(StrategyInstance).where(StrategyInstance.instance_id == instance_id)
        )
    ).scalar_one_or_none()
    if row is None:
        raise ValidationError(f"策略实例 {instance_id} 不存在")
    return cast(StrategyInstance, row)


def _ensure_access(owner_id: int | None, user_id: int | None, is_admin: bool) -> None:
    if is_admin:
        return
    if owner_id is None or owner_id != user_id:
        raise ValidationError("无权访问该策略资源")


def _fmt_decimal(value: Decimal) -> str:
    return format(Decimal(value).normalize(), "f")


def _strategy_brief(row: Strategy) -> dict[str, Any]:
    return {
        "id": row.id,
        "strategy_id": row.strategy_id,
        "name": row.name,
        "type": row.type,
        "universe": row.universe,
        "status": row.status,
        "created_at": row.created_at.isoformat(),
    }


def _strategy_dict(row: Strategy, versions: list[StrategyVersion]) -> dict[str, Any]:
    data = _strategy_brief(row)
    data["code"] = row.code or ""
    data["params_schema"] = row.params_schema or {}
    data["versions"] = [
        {
            "version": version.version,
            "params": version.params,
            "code": version.code or "",
            "code_hash": version.code_hash,
            "params_schema": version.params_schema or {},
            "changelog": version.changelog or "",
            "created_at": version.created_at.isoformat(),
        }
        for version in versions
    ]
    return data


def _instance_brief(row: StrategyInstance) -> dict[str, Any]:
    return {
        "instance_id": row.instance_id,
        "owner_id": row.owner_id,
        "strategy_pk": row.strategy_pk,
        "strategy_version_pk": row.strategy_version_pk,
        "param_version": row.param_version,
        "mode": row.mode,
        "status": row.status,
        "subscriptions": row.subscriptions,
        "capital_slice": _fmt_decimal(row.capital_slice),
        "slice_peak": _fmt_decimal(row.slice_peak),
        "daily_pnl": _fmt_decimal(row.daily_pnl),
        "state": row.state,
        "last_bar_ts": row.last_bar_ts.isoformat() if row.last_bar_ts else None,
        "last_heartbeat_at": row.last_heartbeat_at.isoformat() if row.last_heartbeat_at else None,
        "last_error": row.last_error,
        "created_at": row.created_at.isoformat(),
        "updated_at": row.updated_at.isoformat(),
    }


def _instance_dict(
    row: StrategyInstance,
    strategy: Strategy,
    version: StrategyVersion | None,
    params: dict[str, Any] | None,
) -> dict[str, Any]:
    data = _instance_brief(row)
    data["strategy_id"] = strategy.strategy_id
    data["strategy_name"] = strategy.name or strategy.strategy_id
    data["code"] = (version.code if version else strategy.code) or ""
    data["params"] = dict(params or (version.params if version else {}))
    data["params_schema"] = (version.params_schema if version else strategy.params_schema) or {}
    return data


__all__ = [
    "ACTIVE_STATUSES",
    "VALID_MODES",
    "add_version",
    "create_instance",
    "create_strategy",
    "get_active_instance",
    "get_active_instances",
    "get_instance_status",
    "get_strategy",
    "heartbeat",
    "list_instances",
    "list_logs",
    "list_strategies",
    "load_runtime_payload",
    "log_message",
    "parse_subscriptions",
    "record_audit",
    "record_risk_event",
    "save_state",
    "set_instance_status",
    "start_instance",
    "stop_instance",
]
