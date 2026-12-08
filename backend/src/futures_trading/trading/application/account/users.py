"""用户管理服务（M4-F-1）。

只处理管理员侧账号生命周期：创建、角色/状态、实盘授权、配额、重置密码。
登录/会话仍由 router/auth.py 负责；密码只存不可逆哈希。
"""

from __future__ import annotations

import logging
from typing import Any, cast

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from ....common.account_ports import (
    CANCEL_LIVE_DISABLED,
    CANCEL_USER_DISABLED,
    PERMISSION_LIVE_DISABLED,
    PERMISSION_USER_DELETED,
    PERMISSION_USER_DISABLED,
    AccountLifecyclePort,
)
from ....common.errors import ValidationError
from ....common.security import hash_password
from ...infrastructure.persistence.database import database
from ...infrastructure.persistence.models import AuditLog, UserQuota, WebUser
from .quota import DEFAULT_QUOTA, QUOTA_FIELDS, _quota_dict

logger = logging.getLogger(__name__)
VALID_ROLES = ("admin", "user")
VALID_STATUSES = ("active", "disabled")

# F-95：全局管理员保留锁。任何可能减少 active admin 数量的写路径必须先取该
# 事务级 advisory lock，再计数 + 更新，否则两个事务各锁不同用户行后都会按旧
# 计数通过，最终把管理员数量减到 0。单参数 key 等价于 (classid, objid) =
# (7, 1)，与配额锁命名空间 1264846501 不重叠；锁随事务提交/回滚自动释放，
# 不跨 session 持有。
_ADMIN_GUARD_LOCK_KEY = (7 << 32) | 1

# 组合根（router / processes）装配 strategy 写操作端口；测试可显式传入。
_configured_lifecycle: AccountLifecyclePort | None = None


def configure_user_service(lifecycle: AccountLifecyclePort) -> None:
    """注入用户生命周期所需的 strategy 端口（组合根调用）。"""
    global _configured_lifecycle
    _configured_lifecycle = lifecycle


def _require_lifecycle(
    lifecycle: AccountLifecyclePort | None = None,
) -> AccountLifecyclePort:
    resolved = lifecycle or _configured_lifecycle
    if resolved is None:
        raise RuntimeError("UserService 需要注入 AccountLifecyclePort（组合根装配）")
    return resolved


class UserService:
    """用户管理服务；strategy 写操作通过 AccountLifecyclePort 注入。"""

    def __init__(self, lifecycle: AccountLifecyclePort | None = None) -> None:
        self._lifecycle = lifecycle

    async def list_users(self) -> list[dict[str, Any]]:
        return await list_users()

    async def create_user(self, **kwargs: Any) -> dict[str, Any]:
        return await create_user(**kwargs, lifecycle=self._lifecycle)

    async def update_user(self, user_id: int, **kwargs: Any) -> dict[str, Any]:
        return await update_user(user_id, lifecycle=self._lifecycle, **kwargs)

    async def reset_password(self, user_id: int, password: str, *, actor_name: str = "system") -> None:
        await reset_password(user_id, password, actor_name=actor_name)

    async def update_quota(
        self,
        user_id: int,
        values: dict[str, int],
        *,
        actor_name: str = "system",
    ) -> dict[str, int]:
        return await update_quota(user_id, values, actor_name=actor_name)

    async def get_user_quota(self, user_id: int) -> dict[str, int]:
        return await get_user_quota(user_id)

    async def delete_user(
        self,
        user_id: int,
        *,
        actor_id: int,
        actor_name: str = "system",
    ) -> list[str]:
        return await delete_user(
            user_id,
            actor_id=actor_id,
            actor_name=actor_name,
            lifecycle=self._lifecycle,
        )


def _user_dict(user: WebUser, quota: UserQuota | None) -> dict[str, Any]:
    return {
        "id": user.id,
        "username": user.username,
        "role": user.role,
        "status": user.status,
        "live_enabled": bool(user.live_enabled),
        "last_login_at": user.last_login_at,
        "created_at": user.created_at,
        "quota": _quota_dict(quota),
    }


async def _get_user(session: Any, user_id: int, *, for_update: bool = False) -> WebUser:
    stmt = select(WebUser).where(WebUser.id == user_id)
    if for_update:
        # F-87 D-87-5：撤销事务锁定用户行，与 start_instance 的 FOR SHARE 互斥。
        stmt = stmt.with_for_update()
    user = (await session.execute(stmt)).scalar_one_or_none()
    if user is None:
        raise KeyError(f"用户 {user_id} 不存在")
    return cast(WebUser, user)


async def _get_quota_row(session: Any, user_id: int) -> UserQuota | None:
    return cast(
        UserQuota | None,
        (await session.execute(select(UserQuota).where(UserQuota.user_id == user_id))).scalar_one_or_none(),
    )


async def _active_admin_count(session: Any) -> int:
    return int(
        (
            await session.execute(
                select(func.count()).select_from(WebUser).where(WebUser.role == "admin", WebUser.status == "active")
            )
        ).scalar_one()
    )


async def _lock_admin_guard(session: Any) -> None:
    """获取全局管理员保留锁（事务级，提交/回滚自动释放）。"""
    await session.execute(
        text("SELECT pg_advisory_xact_lock(:key)"),
        {"key": _ADMIN_GUARD_LOCK_KEY},
    )


def _is_active_admin(user: WebUser) -> bool:
    return user.role == "admin" and user.status == "active"


def _loses_active_admin(user: WebUser, role: str | None, status: str | None) -> bool:
    """本次 patch 是否会让目标用户从 active admin 变为非 active admin。"""
    return _is_active_admin(user) and (
        (role is not None and role != "admin") or (status is not None and status != "active")
    )


def _audit(session: Any, action: str, actor: str, detail: dict[str, Any]) -> None:
    session.add(AuditLog(action=action, actor=actor, detail=dict(detail)))


def _validate_password(password: str) -> None:
    if len(password) < 8:
        raise ValidationError("密码至少 8 位")


async def list_users() -> list[dict[str, Any]]:
    async with database.session() as session:
        users = (await session.execute(select(WebUser).order_by(WebUser.id))).scalars().all()
        quotas = {row.user_id: row for row in (await session.execute(select(UserQuota))).scalars().all()}
        return [_user_dict(user, quotas.get(user.id)) for user in users]


async def create_user(
    *,
    username: str,
    password: str,
    role: str = "user",
    live_enabled: bool | None = None,
    quota: dict[str, int] | None = None,
    actor_name: str = "system",
    lifecycle: AccountLifecyclePort | None = None,
) -> dict[str, Any]:
    username = username.strip()
    if not username:
        raise ValidationError("用户名不能为空")
    if role not in VALID_ROLES:
        raise ValidationError(f"角色必须是 {VALID_ROLES}")
    _validate_password(password)
    enabled = bool(live_enabled) if live_enabled is not None else role == "admin"
    async with database.session() as session:
        exists = (await session.execute(select(WebUser.id).where(WebUser.username == username))).scalar_one_or_none()
        if exists is not None:
            raise ValidationError(f"用户名 {username} 已存在")
        user = WebUser(
            username=username,
            password_hash=hash_password(password),
            role=role,
            status="active",
            live_enabled=enabled,
        )
        session.add(user)
        await session.flush()
        values = dict(DEFAULT_QUOTA)
        if quota:
            for field in QUOTA_FIELDS:
                if quota.get(field) is not None:
                    values[field] = max(0, int(quota[field]))
        quota_row = UserQuota(user_id=user.id, **values)
        session.add(quota_row)
        await session.flush()
        _audit(
            session,
            "user.create",
            actor_name,
            {
                "target_user_id": user.id,
                "username": user.username,
                "role": user.role,
                "live_enabled": bool(user.live_enabled),
            },
        )
        # B7 / R-22 INV-S03：默认副本与用户创建同事务；失败整体回滚（5xx）。
        await _require_lifecycle(lifecycle).seed_default_strategy(session, user, actor_name=actor_name)
        return _user_dict(user, quota_row)


async def update_user(
    user_id: int,
    *,
    actor_id: int,
    role: str | None = None,
    status: str | None = None,
    live_enabled: bool | None = None,
    actor_name: str = "system",
    lifecycle: AccountLifecyclePort | None = None,
) -> dict[str, Any]:
    if role is not None and role not in VALID_ROLES:
        raise ValidationError(f"角色必须是 {VALID_ROLES}")
    if status is not None and status not in VALID_STATUSES:
        raise ValidationError(f"状态必须是 {VALID_STATUSES}")
    async with database.session() as session:
        user = await _get_user(session, user_id, for_update=True)
        if status == "disabled" and user.id == actor_id:
            raise ValidationError("不能禁用当前登录的自己")
        if _loses_active_admin(user, role, status):
            # F-95：先取全局保留锁，锁内重新读取目标行并计数，串行化所有会
            # 减少 active admin 的写路径（行锁只能互斥同一用户，挡不住两个
            # 管理员互相禁用/降级）。
            await _lock_admin_guard(session)
            user = await _get_user(session, user_id, for_update=True)
            if _loses_active_admin(user, role, status) and await _active_admin_count(session) <= 1:
                raise ValidationError("至少保留一个可用管理员，不能禁用/降级最后一个管理员")
        changes: dict[str, Any] = {}
        if role is not None and role != user.role:
            changes["role"] = role
            user.role = role
            if role == "admin" and live_enabled is None:
                user.live_enabled = True
        if status is not None and status != user.status:
            changes["status"] = status
            if status == "disabled":
                user.token_version = int(user.token_version) + 1
            user.status = status
        if live_enabled is not None and bool(live_enabled) != bool(user.live_enabled):
            changes["live_enabled"] = bool(live_enabled)
            user.live_enabled = bool(live_enabled)
        await session.flush()
        # F-87 INV-87-1/2：权限撤销与用户状态变更在同一事务内提交，
        # 提交返回时该 owner 不得再存在活动实例。重新启用/恢复 live_enabled
        # 不写实例状态（INV-87-4：只能显式 start）。
        stopped_instances = await _stop_instances_for_permission_change(
            session,
            user_id,
            changes=changes,
            actor_name=actor_name,
            lifecycle=lifecycle,
        )
        if changes:
            _audit(
                session,
                "user.update",
                actor_name,
                {"target_user_id": user.id, "username": user.username, **changes},
            )
        result = _user_dict(user, await _get_quota_row(session, user.id))
    await _cancel_intents_after_user_change(user_id, changes, lifecycle=lifecycle)
    result["stopped_instances"] = stopped_instances
    return result


async def _stop_instances_for_permission_change(
    session: AsyncSession,
    user_id: int,
    *,
    changes: dict[str, Any],
    actor_name: str,
    lifecycle: AccountLifecyclePort | None = None,
) -> list[str]:
    """在同一事务内停止失权实例；返回实例 id 列表（INV-87-1/2/5）。"""
    if changes.get("status") == "disabled":
        reason = last_error = PERMISSION_USER_DISABLED
        live_only = False
    elif changes.get("live_enabled") is False:
        reason = last_error = PERMISSION_LIVE_DISABLED
        live_only = True
    else:
        return []
    return await _require_lifecycle(lifecycle).stop_instances_by_owner(
        user_id,
        reason=reason,
        last_error=last_error,
        live_only=live_only,
        actor=actor_name,
        session=session,
    )


async def _cancel_intents_after_user_change(
    user_id: int,
    changes: dict[str, Any],
    *,
    lifecycle: AccountLifecyclePort | None = None,
) -> None:
    """F-82 A1-6c / INV-82-12：禁用或撤销实盘权限后取消其活动 intent。

    实例状态已由 F-87 的 ``_stop_instances_for_permission_change`` 在用户
    事务内停止；这里只取消活动 intent，失败不反向报错，supervisor
    巡检会在下一轮兜底。
    """
    if changes.get("status") == "disabled":
        reason, live_only = CANCEL_USER_DISABLED, False
    elif changes.get("live_enabled") is False:
        reason, live_only = CANCEL_LIVE_DISABLED, True
    else:
        return
    try:
        await _require_lifecycle(lifecycle).cancel_intents_for_owner(
            user_id, reason=reason, live_only=live_only, actor="system"
        )
    except Exception as exc:  # noqa: BLE001 - 用户状态已提交，巡检兜底
        logger.warning("用户 %s 的 intent 取消失败（巡检重试）：%s", user_id, exc)


async def reset_password(user_id: int, password: str, *, actor_name: str = "system") -> None:
    _validate_password(password)
    async with database.session() as session:
        user = await _get_user(session, user_id)
        user.password_hash = hash_password(password)
        user.token_version = int(user.token_version) + 1
        await session.flush()
        _audit(
            session,
            "user.reset_password",
            actor_name,
            {"target_user_id": user.id, "username": user.username},
        )


async def update_quota(user_id: int, values: dict[str, int], *, actor_name: str = "system") -> dict[str, int]:
    async with database.session() as session:
        user = await _get_user(session, user_id)
        row = await _get_quota_row(session, user_id)
        if row is None:
            row = UserQuota(user_id=user_id)
            session.add(row)
            await session.flush()
        changes: dict[str, int] = {}
        for field in QUOTA_FIELDS:
            if values.get(field) is not None:
                changes[field] = max(0, int(values[field]))
                setattr(row, field, changes[field])
        await session.flush()
        if changes:
            _audit(
                session,
                "user.quota",
                actor_name,
                {"target_user_id": user.id, "username": user.username, **changes},
            )
        return _quota_dict(row)


async def get_user_quota(user_id: int) -> dict[str, int]:
    async with database.session() as session:
        await _get_user(session, user_id)
        return _quota_dict(await _get_quota_row(session, user_id))


async def delete_user(
    user_id: int,
    *,
    actor_id: int,
    actor_name: str = "system",
    lifecycle: AccountLifecyclePort | None = None,
) -> list[str]:
    if user_id == actor_id:
        raise ValidationError("不能删除当前登录的自己")
    async with database.session() as session:
        user = await _get_user(session, user_id, for_update=True)
        if _is_active_admin(user):
            # F-95：删除 admin 同样会减少 active admin 数量，必须在同一事务
            # 内先取全局保留锁，锁内重读 + 计数，防止与另一个删除/禁用并发归零。
            await _lock_admin_guard(session)
            user = await _get_user(session, user_id, for_update=True)
            if _is_active_admin(user) and await _active_admin_count(session) <= 1:
                raise ValidationError("至少保留一个可用管理员，不能删除最后一个管理员")
        # F-87 §2.3：删除前在同一事务内停实例、显式取消活动 intent 并留审计；
        # 实例行随后按 FK CASCADE 删除（intent 不能只依赖 CASCADE）。
        port = _require_lifecycle(lifecycle)
        stopped_instances = await port.stop_instances_by_owner(
            user_id,
            reason=PERMISSION_USER_DELETED,
            last_error=PERMISSION_USER_DELETED,
            actor=actor_name,
            session=session,
        )
        await port.cancel_intents_for_owner(
            user_id,
            reason=PERMISSION_USER_DELETED,
            actor=actor_name,
            session=session,
        )
        _audit(
            session,
            "user.delete",
            actor_name,
            {
                "target_user_id": user.id,
                "username": user.username,
                "instance_ids": stopped_instances,
            },
        )
        await session.delete(user)
        await session.flush()
    return stopped_instances


__all__ = [
    "UserService",
    "configure_user_service",
    "create_user",
    "delete_user",
    "get_user_quota",
    "list_users",
    "reset_password",
    "update_quota",
    "update_user",
]
