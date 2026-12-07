"""策略实例启停：dry-run preflight、账号绑定、风控冻结与停止。

启停状态机与账号门控保持不变；start 在同一事务内绑定 owner 当前 active 账号，
LIVE 门禁/配额失败一律拒绝且不写 STARTING。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, cast

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ...common.errors import ValidationError
from ..infrastructure.persistence.database import database
from ..infrastructure.persistence.models import (
    AuditLog,
    StrategyVersion,
    TradeAccount,
    WebUser,
)
from .account_environment import effective_environment, environment_warning
from .margin_risk import RiskConfigError, freeze_risk_limits, parse_risk_config
from .quota_service import ensure_instance_start
from .strategy_contract_schema import StrategyContractError
from .strategy_dry_run_gate import StrategyDryRunError, ensure_instance_dry_run
from .strategy_dto import instance_brief, strategy_version_run_mode
from .strategy_instance_query import (
    ACTIVE_STATUSES,
    _ensure_access,
    _get_instance_row,
)
from .strategy_intent_service import (
    CANCEL_INSTANCE_STOPPED,
    cancel_intents_for_instance_in_session,
)
from .strategy_live_gate import (
    CODE_ACCOUNT_ENV_UNKNOWN,
    CODE_CAPABILITY_UNAVAILABLE,
    evaluate_live_account_gate,
)
from .strategy_runtime_observation import record_audit
from .strategy_runtime_state import delete_runtime_state
from .strategy_state_service import ensure_risk_limits_frozen

NO_ACTIVE_ACCOUNT_MESSAGE = "请先创建并激活交易账号"
# F-87：权限撤销留痕（audit_log.action / risk_events.rule 共用的风险规则名）。
PERMISSION_REVOKED_RULE = "PERMISSION_REVOKED"
PERMISSION_USER_DISABLED = "用户已被管理员禁用"
PERMISSION_LIVE_DISABLED = "实盘权限已关闭"
PERMISSION_OWNER_MISSING = "实例缺少有效归属用户"
PERMISSION_USER_DELETED = "用户已被删除"
# B-014：手动单目标账号环境缺失/UNKNOWN/非法，按 LIVE 处理且实盘权限关闭。
PERMISSION_ACCOUNT_ENV_UNKNOWN = "账号环境未知，已按实盘处理且实盘权限已关闭"


@dataclass(frozen=True)
class _StartDryRunSnapshot:
    """启动前 dry-run 的只读 preflight 指纹，用于短写事务重检。"""

    version_pk: int
    account_id: int
    environment: str


async def _preflight_start_dry_run(
    instance_id: str,
    *,
    actor_id: int | None,
    actor_name: str,
    is_admin: bool,
) -> _StartDryRunSnapshot | None:
    """启动写 ``STARTING`` 前的只读 dry-run preflight（事务外，不持锁）。

    返回 ``None`` 表示“无需 dry-run，交给原写事务按既有逻辑报错/幂等返回”：
    实例已在线、无权限、LEGACY/版本不匹配、无 active 账号、LIVE 门禁不通过。
    其余情况必须真实执行 dry-run；失败写审计并抛 ``StrategyDryRunError``，
    绝不进入写事务。长耗时阶段不持有任何 DB 锁（INV-B2-16）。
    """
    async with database.session() as session:
        try:
            instance = await _get_instance_row(session, instance_id)
        except ValidationError:
            return None
        try:
            _ensure_access(instance.owner_id, actor_id, is_admin)
        except StrategyContractError:
            return None
        if instance.status in ACTIVE_STATUSES:
            return None
        if instance.strategy_version_pk is None:
            return None
        version = await session.get(StrategyVersion, instance.strategy_version_pk)
        if version is None:
            return None
        runtime_kind = str(instance.runtime_kind or "LEGACY").upper()
        if runtime_kind not in ("IR", "CODE") or strategy_version_run_mode(version) != runtime_kind:
            return None
        if instance.owner_id is None:
            return None
        owner = await session.get(WebUser, instance.owner_id)
        if owner is None or owner.status != "active":
            return None
        account = await _get_active_account(session, instance.owner_id)
        if account is None:
            return None
        environment = effective_environment(account.environment)
        if environment == "LIVE":
            if not is_admin and not bool(owner.live_enabled):
                return None
            gate = evaluate_live_account_gate(
                instance_id=instance_id,
                instance_owner_id=instance.owner_id,
                declared_environment=environment,
                account=account,
                owner=owner,
            )
            if not gate.allowed:
                return None
        snapshot = _StartDryRunSnapshot(
            version_pk=int(instance.strategy_version_pk),
            account_id=int(account.id),
            environment=environment,
        )
        owner_id = instance.owner_id

    # 事务已提交/关闭；detached ORM 属性已加载（expire_on_commit=False），
    # 只读组装请求，不触发额外 IO。
    try:
        await ensure_instance_dry_run(
            instance, version, account_id=snapshot.account_id
        )
    except StrategyDryRunError as exc:
        await record_audit(
            "strategy.start_rejected",
            actor_name,
            {
                "instance_id": instance_id,
                "owner_id": owner_id,
                "account_id": snapshot.account_id,
                "environment": snapshot.environment,
                "reason_code": exc.code,
                "reason": exc.message,
                "gate": "dry_run",
                "failed_layer": exc.context.get("layer"),
            },
        )
        raise
    return snapshot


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
    - 实盘配额按“绑定 LIVE 账号的活动实例数”在启动时校验（D-16-8）；
      F-102=A：管理员同样受 ``max_live_instances`` 限制，不允许在运行时跳过。

    F-87 / D-87-5：对 owner 行取 ``FOR SHARE``，与用户禁用/撤销的
    ``FOR UPDATE`` 串行；``web_users`` 行锁与 per-user 配额 advisory lock
    共同防止并发 start 突破配额。

    B8-A：LEGACY/NULL 实例返回 422 ``LEGACY_STRATEGY_RETIRED``；实例
    ``runtime_kind`` 与绑定版本 kind 不一致返回 422 ``INSTANCE_RUNTIME_MISMATCH``。
    """
    preflight = await _preflight_start_dry_run(
        instance_id,
        actor_id=actor_id,
        actor_name=actor_name,
        is_admin=is_admin,
    )
    async with database.session() as session:
        instance = await _get_instance_row(session, instance_id, for_update=True)
        _ensure_access(instance.owner_id, actor_id, is_admin)
        version = (
            await session.get(StrategyVersion, instance.strategy_version_pk)
            if instance.strategy_version_pk is not None
            else None
        )
        # B8-A 硬切换：旧 runtime 已无表可写（pending 已归档），LEGACY/NULL
        # 实例不得启动；实例 runtime_kind 还必须与绑定版本一致。
        runtime_kind = str(instance.runtime_kind or "LEGACY").upper()
        version_mode = strategy_version_run_mode(version)
        if runtime_kind not in ("IR", "CODE") or version_mode != runtime_kind:
            reason_code = (
                "LEGACY_STRATEGY_RETIRED"
                if runtime_kind not in ("IR", "CODE")
                else "INSTANCE_RUNTIME_MISMATCH"
            )
            reason = (
                "历史策略实例只读，不能启动；请新建 IR/CODE 版本与实例"
                if reason_code == "LEGACY_STRATEGY_RETIRED"
                else "实例运行时类型与绑定版本不一致，拒绝启动"
            )
            await record_audit(
                "strategy.start_rejected",
                actor_name,
                {
                    "instance_id": instance_id,
                    "owner_id": instance.owner_id,
                    "reason_code": reason_code,
                    "reason": reason,
                    "runtime_kind": instance.runtime_kind,
                    "version_kind": version.kind if version is not None else None,
                },
            )
            raise StrategyContractError(
                422,
                reason_code,
                reason,
                instance_id=instance_id,
            )
        if instance.status in ACTIVE_STATUSES:
            # INV-16-3：重复 start 幂等，绑定不变；仅对升级前遗留的 NULL
            # risk_limits 做一次性补冻结，已有值不重写（INV-R10-2）。
            await ensure_risk_limits_frozen(session, instance)
            return instance_brief(instance)
        # dry-run preflight 之后、写 STARTING 之前重检版本快照；若并发切换版本，
        # 不在长耗时检查与写事务之间启动错误版本（INV-B2-16，可重试）。
        if preflight is not None and int(instance.strategy_version_pk or 0) != preflight.version_pk:
            raise StrategyContractError(
                409,
                "INSTANCE_CHANGED",
                "实例绑定的版本已变化，请重试启动",
                instance_id=instance_id,
                expected_version_pk=preflight.version_pk,
                actual_version_pk=instance.strategy_version_pk,
            )
        # R-10：启动时在**同一事务**读取绑定版本的 params.risk，校验后冻结到
        # strategy_instances.risk_limits；非法/读取失败 → 实例保持 STOPPED。
        if version is None:  # pragma: no cover - 上面的 runtime_kind 门禁已拦截
            raise StrategyContractError(
                422,
                "LEGACY_STRATEGY_RETIRED",
                "历史策略实例只读，不能启动；请新建 IR/CODE 版本与实例",
                instance_id=instance_id,
            )
        try:
            risk_config = parse_risk_config(version.params or {})
        except RiskConfigError as exc:
            await record_audit(
                "strategy.start_rejected",
                actor_name,
                {
                    "instance_id": instance_id,
                    "owner_id": instance.owner_id,
                    "reason_code": exc.code,
                    "reason": exc.message,
                },
            )
            raise StrategyContractError(
                422,
                exc.code,
                exc.message,
                instance_id=instance_id,
            ) from exc
        instance.risk_limits = freeze_risk_limits(
            risk_config, version=int(version.version)
        )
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
        if preflight is not None and int(account.id) != preflight.account_id:
            raise StrategyContractError(
                409,
                "INSTANCE_CHANGED",
                "绑定的交易账号已变化，请重试启动",
                instance_id=instance_id,
                expected_account_id=preflight.account_id,
                actual_account_id=int(account.id),
            )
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
        # B8-C4 P0：API 同步执行启动门禁（环境声明/权限/能力）。LIVE 能力
        # 未 PASS 或账号环境未声明时立即 422，不能用“先写 STARTING、等
        # supervisor 再拒绝”的异步窗口放行；supervisor 仍保留同一门禁兜底。
        if environment == "LIVE":
            gate = evaluate_live_account_gate(
                instance_id=instance_id,
                instance_owner_id=instance.owner_id,
                declared_environment=environment,
                account=account,
                owner=owner,
            )
            if not gate.allowed:
                reason_code = gate.reason_code or CODE_CAPABILITY_UNAVAILABLE
                if reason_code in (
                    CODE_ACCOUNT_ENV_UNKNOWN,
                    CODE_CAPABILITY_UNAVAILABLE,
                ):
                    # 环境未知与能力未通过对外统一为不可执行实盘（D-B8-01）。
                    reason_code = "EXECUTION_CAPABILITY_UNAVAILABLE"
                reason = gate.reason or "LIVE 实盘启动门禁未通过，拒绝启动"
                await record_audit(
                    "strategy.start_rejected",
                    actor_name,
                    {
                        "instance_id": instance_id,
                        "owner_id": instance.owner_id,
                        "account_id": int(account.id),
                        "reason_code": reason_code,
                        "reason": reason,
                        "environment": environment,
                        "gate": "startup",
                    },
                )
                raise StrategyContractError(
                    422,
                    reason_code,
                    reason,
                    instance_id=instance_id,
                    account_id=int(account.id),
                    environment=environment,
                    gate_detail=gate.detail,
                )
        if instance.owner_id is not None:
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
        return instance_brief(instance)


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
    """主动停止：状态与活动 intent 取消在同一事务内提交（INV-16-9）。"""
    async with database.session() as session:
        instance = await _get_instance_row(session, instance_id, for_update=True)
        _ensure_access(instance.owner_id, actor_id, is_admin)
        instance.status = "STOPPED"
        instance.updated_at = datetime.now(UTC)
        # F-82 A1-6c / INV-82-12 / INV-16-9：主动停止必须取消该实例活动
        # intent（含 EXECUTING），否则重新 start 后旧意图会被恢复执行。
        await cancel_intents_for_instance_in_session(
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
    # B8-C3：实例停止后清理 Redis 当前态（超出事务，失败只告警）。
    await delete_runtime_state(instance_id)
    return instance_brief(instance)
