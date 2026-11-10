"""策略库/版本/实例服务 + 运行日志。

M4-B 范围：策略代码托管、不可变版本、参数 schema、单实例启停状态。
运行由 strategy_supervisor/runner 消费 active instance；API 不执行用户代码。
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, cast

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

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
    TradeAccount,
    WebUser,
)
from .account_environment import effective_environment, environment_warning
from .pending_signal_service import (
    CANCEL_INSTANCE_STOPPED,
    cancel_pending_for_instance_in_session,
)
from .projections import project_trades
from .quota_service import (
    ensure_instance_create,
    ensure_instance_start,
    ensure_strategy_create,
    ensure_version_create,
)

ACTIVE_STATUSES = ("STARTING", "RECOVERING", "RUNNING")
NO_ACTIVE_ACCOUNT_MESSAGE = "请先创建并激活交易账号"
logger = logging.getLogger(__name__)
# F-87：权限撤销留痕（audit_log.action / risk_events.rule 共用的风险规则名）。
PERMISSION_REVOKED_RULE = "PERMISSION_REVOKED"
PERMISSION_USER_DISABLED = "用户已被管理员禁用"
PERMISSION_LIVE_DISABLED = "实盘权限已关闭"
PERMISSION_OWNER_MISSING = "实例缺少有效归属用户"
PERMISSION_USER_DELETED = "用户已被删除"
# B-014：手动单目标账号环境缺失/UNKNOWN/非法，按 LIVE 处理且实盘权限关闭。
PERMISSION_ACCOUNT_ENV_UNKNOWN = "账号环境未知，已按实盘处理且实盘权限已关闭"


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
            current_version=1,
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
        # 维持既有语义：add_version 已把顶层 code/params_schema 更新为最新版本，
        # 当前版本指针同步跟随；C2 的显式切换端点/UI 不在本批范围。
        strategy.current_version = next_version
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
    capital_slice: Decimal = Decimal("1000000"),
    params: dict[str, Any] | None = None,
    owner_id: int | None = None,
    is_admin: bool = True,
) -> dict[str, Any]:
    """创建 STOPPED 实例；启动由 start_instance 绑定账号后显式触发。

    B-016/D-16-3=A：创建时不查账号、不选模式，允许先配置后开账号；实例
    ``account_id/execution_environment/bound_at`` 均为 NULL，``mode`` 写 SIM
    legacy 占位（不参与任何判定）。
    """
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
                # 配额按去重品种计数：同品种多周期只占一个品种额度。
                symbols=len(universe),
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
            mode="SIM",  # legacy 占位：执行环境由 start_instance 绑定账号决定。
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
) -> dict[str, Any]:
    """启动并绑定实例 owner 当前 active 交易账号（B-016 唯一绑定点）。

    - 已 STARTING/RECOVERING/RUNNING 的实例重复 start 幂等返回，不改绑定；
    - 无 active 账号同步拒绝（实例保持 STOPPED，不写 STARTING），写
      ``strategy.start_rejected`` 审计；
    - 环境由 ``effective_environment(bound_account.environment)`` 推导并写快照，
      LIVE 且非管理员要求 owner ``live_enabled=true``；
    - 实盘配额按“绑定 LIVE 账号的活动实例数”在启动时校验（D-16-8）。

    F-87 / D-87-5：对 owner 行取 ``FOR SHARE``，与用户禁用/撤销的
    ``FOR UPDATE`` 串行；``web_users`` 行锁与 per-user 配额 advisory lock
    共同防止并发 start 突破配额。
    """
    async with database.session() as session:
        instance = await _get_instance_row(session, instance_id, for_update=True)
        _ensure_access(instance.owner_id, actor_id, is_admin)
        if instance.status in ACTIVE_STATUSES:
            # INV-16-3：重复 start 幂等，绑定保持不变。
            return _instance_brief(instance)
        owner = await _lock_active_owner(session, instance.owner_id, instance_id=instance_id)
        account = await _get_active_account(session, instance.owner_id)
        if account is None:
            await record_audit(
                "strategy.start_rejected",
                actor_name,
                {
                    "instance_id": instance_id,
                    "owner_id": instance.owner_id,
                    "reason_code": "NO_ACTIVE_ACCOUNT",
                    "reason": NO_ACTIVE_ACCOUNT_MESSAGE,
                },
            )
            raise ValidationError(NO_ACTIVE_ACCOUNT_MESSAGE)
        environment = effective_environment(account.environment)
        if environment == "LIVE" and not is_admin and not bool(owner.live_enabled):
            await record_audit(
                "strategy.start_rejected",
                actor_name,
                {
                    "instance_id": instance_id,
                    "owner_id": instance.owner_id,
                    "account_id": int(account.id),
                    "reason_code": "LIVE_DISABLED",
                    "reason": PERMISSION_LIVE_DISABLED,
                    "environment": environment,
                },
            )
            raise ValidationError("实盘权限已关闭，不能启动绑定实盘账号的实例；请联系管理员")
        if instance.owner_id is not None and not is_admin:
            try:
                await ensure_instance_start(
                    session, instance.owner_id, environment=environment
                )
            except ValidationError as exc:
                await record_audit(
                    "strategy.start_rejected",
                    actor_name,
                    {
                        "instance_id": instance_id,
                        "owner_id": instance.owner_id,
                        "account_id": int(account.id),
                        "reason_code": "QUOTA_EXCEEDED",
                        "reason": str(exc),
                        "environment": environment,
                    },
                )
                raise
        old_account_id = instance.account_id
        now = datetime.now(UTC)
        instance.account_id = int(account.id)
        instance.execution_environment = environment
        instance.bound_at = now
        instance.status = "STARTING"
        instance.last_error = None
        instance.updated_at = now
        session.add(
            AuditLog(
                action="strategy.start",
                actor=actor_name,
                detail={
                    "instance_id": instance_id,
                    "owner_id": instance.owner_id,
                    "account_id": int(account.id),
                    "environment": environment,
                    "old_account_id": old_account_id,
                    "account_environment": account.environment,
                    "environment_warning": environment_warning(
                        account.environment, account.broker_id
                    ),
                },
            )
        )
        await session.flush()
        return _instance_brief(instance)


async def _get_active_account(
    session: AsyncSession, owner_id: int | None
) -> TradeAccount | None:
    """事务内读取 owner 当前 active 账号（与 start 绑定同事务，避免竞态）。"""
    if owner_id is None:
        return None
    row = (
        await session.execute(
            select(TradeAccount)
            .where(TradeAccount.owner_id == owner_id, TradeAccount.is_active.is_(True))
            .order_by(TradeAccount.id)
            .limit(1)
        )
    ).scalars().first()
    return cast(TradeAccount | None, row)


async def _lock_active_owner(
    session: AsyncSession, owner_id: int | None, *, instance_id: str
) -> WebUser:
    """启动前锁定并校验实例 owner（INV-87-7 fail-closed）。"""
    if owner_id is None:
        raise ValidationError(f"策略实例 {instance_id} 缺少归属用户，拒绝启动")
    owner = (
        await session.execute(
            select(WebUser).where(WebUser.id == owner_id).with_for_update(read=True)
        )
    ).scalar_one_or_none()
    if owner is None or owner.status != "active":
        raise ValidationError("用户已被管理员禁用，不能启动策略实例")
    return cast(WebUser, owner)


async def stop_instance(
    instance_id: str,
    *,
    actor_id: int | None = None,
    actor_name: str = "system",
    is_admin: bool = True,
) -> dict[str, Any]:
    """主动停止：状态与 ACTIVE PENDING 取消在同一事务内提交（INV-16-9）。"""
    async with database.session() as session:
        instance = await _get_instance_row(session, instance_id, for_update=True)
        _ensure_access(instance.owner_id, actor_id, is_admin)
        instance.status = "STOPPED"
        instance.updated_at = datetime.now(UTC)
        # F-82 A1-6c / INV-82-12 / INV-16-9：主动停止必须取消该实例 ACTIVE
        # PENDING（含 EXECUTING），否则重新 start 后旧意图会被恢复执行。
        await cancel_pending_for_instance_in_session(
            session, instance_id, reason=CANCEL_INSTANCE_STOPPED, actor=actor_name
        )
        session.add(
            AuditLog(
                action="strategy.stop",
                actor=actor_name,
                detail={"instance_id": instance_id, "source": "user"},
            )
        )
        await session.flush()
        return _instance_brief(instance)


async def stop_instances_by_owner(
    owner_id: int | None,
    *,
    reason: str,
    last_error: str,
    live_only: bool = False,
    actor: str = "system",
    session: AsyncSession | None = None,
) -> list[str]:
    """F-87 权限撤销的唯一写点：按 owner 批量停止活动实例。

    - ``owner_id=None`` 只停 owner 缺失的实例（INV-87-7 fail-closed）；
    - ``live_only=True`` 只停 LIVE（关闭 live_enabled，D-87-2）；
    - 幂等：只处理 STARTING/RECOVERING/RUNNING，已 STOPPED 不重复写审计；
    - ``session`` 传入时复用调用方事务（用户更新与停实例原子提交）；
    - 审计/风险事件写入失败不回滚停止结果（INV-87-5），只告警。
    """
    if session is not None:
        return await _stop_instances_by_owner(
            session,
            owner_id,
            reason=reason,
            last_error=last_error,
            live_only=live_only,
            actor=actor,
        )
    async with database.session() as own_session:
        return await _stop_instances_by_owner(
            own_session,
            owner_id,
            reason=reason,
            last_error=last_error,
            live_only=live_only,
            actor=actor,
        )


async def _stop_instances_by_owner(
    session: AsyncSession,
    owner_id: int | None,
    *,
    reason: str,
    last_error: str,
    live_only: bool,
    actor: str,
) -> list[str]:
    owner_filter = (
        StrategyInstance.owner_id.is_(None)
        if owner_id is None
        else StrategyInstance.owner_id == owner_id
    )
    stmt = select(StrategyInstance).where(
        owner_filter, StrategyInstance.status.in_(ACTIVE_STATUSES)
    )
    rows = list((await session.execute(stmt.with_for_update())).scalars().all())
    if live_only:
        # B-016：按绑定账号 effective_environment 判定；无绑定/账号缺失按
        # LIVE fail-closed。行锁已覆盖同 owner 全部活动实例，避免 join 锁歧义。
        envs: dict[int, str | None] = {}
        account_ids = {int(row.account_id) for row in rows if row.account_id is not None}
        if account_ids:
            env_rows = (
                await session.execute(
                    select(TradeAccount.id, TradeAccount.environment).where(
                        TradeAccount.id.in_(account_ids)
                    )
                )
            ).all()
            envs = {int(account_id): environment for account_id, environment in env_rows}
        rows = [
            row
            for row in rows
            if effective_environment(envs.get(int(row.account_id)) if row.account_id else None)
            == "LIVE"
        ]
    if not rows:
        return []

    now = datetime.now(UTC)
    instance_ids = [row.instance_id for row in rows]
    for row in rows:
        row.status = "STOPPED"
        row.last_error = last_error
        row.updated_at = now
    await session.flush()

    # INV-16-9：停止必须取消 ACTIVE PENDING。单实例失败用 savepoint 隔离，
    # 不得回滚“已停止”这一安全结果（INV-87-5）。
    for instance_id in instance_ids:
        try:
            async with session.begin_nested():
                await cancel_pending_for_instance_in_session(
                    session,
                    instance_id,
                    reason=reason,
                    actor=actor,
                )
        except Exception as exc:  # noqa: BLE001 - 停止已生效，PENDING 交巡检兜底
            logger.error("停止实例 %s 后取消 PENDING 失败（巡检兜底）：%s", instance_id, exc)

    detail = {
        "target_user_id": owner_id,
        "instance_ids": instance_ids,
        "reason": reason,
        "actor": actor,
    }
    # 审计失败不得回滚“已停止”这一安全结果：放进 savepoint 单独提交。
    try:
        async with session.begin_nested():
            session.add(
                AuditLog(
                    action="strategy.permission_revoked",
                    actor=actor,
                    detail=dict(detail),
                )
            )
            for instance_id in instance_ids:
                session.add(
                    RiskEvent(
                        rule=PERMISSION_REVOKED_RULE,
                        severity="P0",
                        instance_id=instance_id,
                        detail=dict(detail),
                    )
                )
    except Exception as exc:  # noqa: BLE001 - INV-87-5：审计失败不回滚停止
        logger.error(
            "权限撤销审计写入失败（实例已停止）owner=%s instances=%s: %s",
            owner_id,
            instance_ids,
            exc,
        )
    return instance_ids


async def list_permission_revoked_owners() -> list[dict[str, Any]]:
    """F-87 supervisor 巡检：单条 JOIN 查出权限已不合规的活动实例。

    返回按 owner 去重的 ``{owner_id, reason, live_only}``：
    - owner 缺失/用户不存在 → 全停；
    - 用户 disabled → 全停（含 SIM/LIVE，D-87-1）；
    - 用户 active 但绑定 LIVE（或无绑定/账号缺失，fail-closed）
      ``live_enabled=false`` → 只停 LIVE（D-87-2 / INV-16-5）。
    """
    async with database.session() as session:
        rows = (
            await session.execute(
                select(
                    StrategyInstance.owner_id,
                    TradeAccount.environment.label("account_environment"),
                    WebUser.status.label("user_status"),
                    WebUser.live_enabled.label("live_enabled"),
                )
                .outerjoin(WebUser, WebUser.id == StrategyInstance.owner_id)
                .outerjoin(
                    TradeAccount, TradeAccount.id == StrategyInstance.account_id
                )
                .where(StrategyInstance.status.in_(ACTIVE_STATUSES))
            )
        ).all()

    grouped: dict[int | None, dict[str, Any]] = {}
    for row in rows:
        owner_id = row.owner_id
        if owner_id is None or row.user_status is None:
            grouped[owner_id] = {
                "owner_id": owner_id,
                "reason": PERMISSION_OWNER_MISSING,
                "live_only": False,
            }
            continue
        if str(row.user_status) != "active":
            grouped[owner_id] = {
                "owner_id": owner_id,
                "reason": PERMISSION_USER_DISABLED,
                "live_only": False,
            }
            continue
        if (
            effective_environment(row.account_environment) == "LIVE"
            and not bool(row.live_enabled)
        ):
            grouped.setdefault(
                owner_id,
                {
                    "owner_id": owner_id,
                    "reason": PERMISSION_LIVE_DISABLED,
                    "live_only": True,
                },
            )
    return list(grouped.values())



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
        # F-82 A1-6c / INV-82-12 / INV-16-9：任何 STOPPED 终态（账号切换/
        # 无激活账号/日切歧义）统一取消 ACTIVE PENDING；RECOVERING 不取消
        # （崩溃恢复保留意图）。
        if status.upper() == "STOPPED":
            await cancel_pending_for_instance_in_session(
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


async def _get_strategy_row(session: Any, strategy_id: str) -> Strategy:
    row = (
        await session.execute(select(Strategy).where(Strategy.strategy_id == strategy_id))
    ).scalar_one_or_none()
    if row is None:
        raise ValidationError(f"策略 {strategy_id} 不存在")
    return cast(Strategy, row)


async def _get_instance_row(
    session: Any, instance_id: str, *, for_update: bool = False
) -> StrategyInstance:
    stmt = select(StrategyInstance).where(
        StrategyInstance.instance_id == instance_id
    )
    if for_update:
        stmt = stmt.with_for_update()
    row = (await session.execute(stmt)).scalar_one_or_none()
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
    # C1-0 的默认版本指针；C19 未显式指定版本时据此回测。
    data["current_version"] = row.current_version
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
        "mode": row.mode,  # legacy：仅展示，不参与执行/权限判定。
        "account_id": row.account_id,
        "execution_environment": row.execution_environment,
        "bound_at": row.bound_at.isoformat() if row.bound_at else None,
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
    "PERMISSION_ACCOUNT_ENV_UNKNOWN",
    "PERMISSION_LIVE_DISABLED",
    "PERMISSION_OWNER_MISSING",
    "PERMISSION_REVOKED_RULE",
    "PERMISSION_USER_DELETED",
    "PERMISSION_USER_DISABLED",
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
    "list_permission_revoked_owners",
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
    "stop_instances_by_owner",
]
