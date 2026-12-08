"""用户管理 API（M4-F-1，仅管理员）。

普通用户只能读自己的配额（/me/quota）；账号 CRUD、角色、禁用、实盘授权
和配额调整均要求 admin。角色以数据库为准，不信任 JWT 里的旧角色。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from ...common.errors import ValidationError
from ..application.account import (
    configure_user_service,
    create_user,
    delete_user,
    get_user_quota,
    list_users,
    reset_password,
    update_quota,
    update_user,
)
from ..composition.account_adapters import StrategyAccountLifecycle
from .auth import AdminUser, CurrentUser

router = APIRouter(prefix="/api/users", tags=["users"])

# 组合根装配：用户生命周期写操作经 account 端口，避免 account 反依赖 strategy。
configure_user_service(StrategyAccountLifecycle())


class UserCreate(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=8, max_length=128)
    role: str = Field(default="user", max_length=16)
    live_enabled: bool | None = None


class UserPatch(BaseModel):
    role: str | None = Field(default=None, max_length=16)
    status: str | None = Field(default=None, max_length=16)
    live_enabled: bool | None = None


class PasswordReset(BaseModel):
    password: str = Field(min_length=8, max_length=128)


class QuotaPatch(BaseModel):
    max_strategies: int | None = Field(default=None, ge=0, le=100000)
    max_versions_per_strategy: int | None = Field(default=None, ge=0, le=100000)
    max_instances: int | None = Field(default=None, ge=0, le=100000)
    max_live_instances: int | None = Field(default=None, ge=0, le=100000)
    max_daily_backtests: int | None = Field(default=None, ge=0, le=100000)
    max_symbols_per_instance: int | None = Field(default=None, ge=0, le=100000)


def _not_found(exc: KeyError) -> HTTPException:
    return HTTPException(status_code=404, detail=str(exc))


@router.get("")
async def list_all(_admin: AdminUser) -> dict[str, Any]:
    return {"users": await list_users()}


@router.get("/me/quota")
async def my_quota(user: CurrentUser) -> dict[str, Any]:
    return {"quota": await get_user_quota(user.id)}


@router.post("")
async def create(payload: UserCreate, _admin: AdminUser) -> dict[str, Any]:
    try:
        return await create_user(**payload.model_dump(), actor_name=_admin.username)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.patch("/{user_id}")
async def patch(user_id: int, payload: UserPatch, admin: AdminUser) -> dict[str, Any]:
    try:
        return await update_user(
            user_id,
            actor_id=admin.id,
            actor_name=admin.username,
            **payload.model_dump(exclude_unset=True),
        )
    except KeyError as exc:
        raise _not_found(exc) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/{user_id}/reset-password")
async def reset(user_id: int, payload: PasswordReset, _admin: AdminUser) -> dict[str, bool]:
    try:
        await reset_password(user_id, payload.password, actor_name=_admin.username)
    except KeyError as exc:
        raise _not_found(exc) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"ok": True}


@router.put("/{user_id}/quota")
async def put_quota(user_id: int, payload: QuotaPatch, _admin: AdminUser) -> dict[str, Any]:
    try:
        quota = await update_quota(
            user_id, payload.model_dump(exclude_unset=True), actor_name=_admin.username
        )
    except KeyError as exc:
        raise _not_found(exc) from exc
    return {"quota": quota}


@router.delete("/{user_id}")
async def remove(user_id: int, admin: AdminUser) -> dict[str, Any]:
    try:
        stopped_instances = await delete_user(
            user_id, actor_id=admin.id, actor_name=admin.username
        )
    except KeyError as exc:
        raise _not_found(exc) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"deleted": user_id, "stopped_instances": stopped_instances}


__all__ = ["router"]
