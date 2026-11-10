"""Web 工作台鉴权 API（P0）：首启引导 / 登录 / 当前用户 / 登出。

会话机制：httpOnly cookie（ats_session）承载 JWT——
- 同源部署（vite 代理 /api）下 EventSource 自动携带 cookie，SSE 无需
  query token（token 进 URL 会落日志/历史记录，不安全）；
- SameSite=Strict 防 CSRF（单机自托管，无跨域场景）；
- HttpOnly 防 XSS 窃取（前端 JS 读不到，只能靠 /me 探知状态）。

首启引导（bootstrap）：零用户时允许创建首个管理员（已有用户则 409）——
前端 /setup 页消费，对齐 doc_process_studio 的首启自建模式。
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from ...common.security import (
    create_access_token,
    decode_access_token,
    hash_password,
    verify_password,
)
from ...common.settings import settings
from ..infrastructure.persistence.database import database
from ..infrastructure.persistence.models import WebUser

router = APIRouter(prefix="/api/auth", tags=["auth"])

COOKIE_NAME = "ats_session"


class CredentialsIn(BaseModel):
    """登录凭据。"""

    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=128)


class BootstrapIn(CredentialsIn):
    """首启建号（带确认密码，前端 /setup 用）。"""

    password_confirm: str = Field(min_length=1, max_length=128)


class PasswordChangeIn(BaseModel):
    """修改密码（需校验当前密码——防会话劫持后无声改密）。"""

    old_password: str = Field(min_length=1, max_length=128)
    new_password: str = Field(min_length=8, max_length=128)


async def get_current_user(request: Request) -> WebUser:
    """鉴权依赖：解析会话 cookie → 校验 JWT → 加载用户。

    任何一步失败都 401（fail-closed）；供其它 router 以
    `dependencies=[Depends(get_current_user)]` 或 Annotated 注入复用。
    """
    token = request.cookies.get(COOKIE_NAME)
    if not token:
        raise HTTPException(status_code=401, detail="未登录")
    payload = decode_access_token(token)
    if payload is None:
        raise HTTPException(status_code=401, detail="会话无效或已过期，请重新登录")
    username = str(payload.get("sub", ""))
    async with database.session() as session:
        user = (
            (await session.execute(select(WebUser).where(WebUser.username == username)))
            .scalars()
            .one_or_none()
        )
    if user is None:
        raise HTTPException(status_code=401, detail="用户不存在或已被删除")
    if user.status != "active":
        raise HTTPException(status_code=401, detail="账号已被禁用")
    if int(payload.get("ver", 0)) != int(user.token_version):
        raise HTTPException(status_code=401, detail="会话已失效，请重新登录")
    return user


CurrentUser = Annotated[WebUser, Depends(get_current_user)]


async def require_admin(user: CurrentUser) -> WebUser:
    """管理员依赖：角色以数据库为准，不信任 JWT 内的旧 role。"""
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="需要管理员权限")
    return user


AdminUser = Annotated[WebUser, Depends(require_admin)]


def _set_session_cookie(
    response: Response, username: str, role: str, token_version: int = 0
) -> None:
    token = create_access_token(username, role, token_version=token_version)
    response.set_cookie(
        COOKIE_NAME,
        token,
        max_age=settings.web_session_days * 86400,
        httponly=True,
        samesite="strict",
        secure=settings.web_cookie_secure,
        path="/",
    )


def _clear_session_cookie(response: Response) -> None:
    response.delete_cookie(
        COOKIE_NAME, path="/", httponly=True, samesite="strict", secure=settings.web_cookie_secure
    )


@router.get("/status")
async def auth_status() -> dict[str, Any]:
    """是否需要首启建号（零用户时 True）。公开——登录前就要知道。"""
    async with database.session() as session:
        count = (await session.execute(select(func.count()).select_from(WebUser))).scalar_one()
    return {"needs_setup": count == 0}


@router.post("/bootstrap")
async def bootstrap(payload: BootstrapIn, response: Response) -> dict[str, Any]:
    """创建首个管理员（零用户时可用；建完即发会话 cookie）。"""
    if payload.password != payload.password_confirm:
        raise HTTPException(status_code=422, detail="两次输入的密码不一致")
    async with database.session() as session:
        count = (await session.execute(select(func.count()).select_from(WebUser))).scalar_one()
        if count > 0:
            raise HTTPException(status_code=409, detail="系统已初始化——请直接登录")
        user = WebUser(
            username=payload.username,
            password_hash=hash_password(payload.password),
            role="admin",
            status="active",
            live_enabled=True,
        )
        session.add(user)
        await session.flush()
    _set_session_cookie(response, payload.username, "admin", 0)
    return {"username": payload.username, "role": "admin"}


@router.post("/login")
async def login(payload: CredentialsIn, response: Response) -> dict[str, Any]:
    """登录成功发会话 cookie；用户名不存在或密码错误统一 401（不泄露存在性）。"""
    async with database.session() as session:
        user = (
            (await session.execute(select(WebUser).where(WebUser.username == payload.username)))
            .scalars()
            .one_or_none()
        )
        if user is None or not verify_password(payload.password, user.password_hash):
            raise HTTPException(status_code=401, detail="用户名或密码错误")
        if user.status != "active":
            raise HTTPException(status_code=401, detail="账号已被禁用")
        user.last_login_at = datetime.now(UTC)
    _set_session_cookie(response, user.username, user.role, user.token_version)
    return {"username": user.username, "role": user.role}


@router.post("/logout")
async def logout(response: Response) -> dict[str, bool]:
    """登出（清 cookie；无状态 JWT 自然过期，服务端不存会话）。"""
    _clear_session_cookie(response)
    return {"ok": True}


@router.post("/change-password")
async def change_password(
    payload: PasswordChangeIn, user: CurrentUser, response: Response
) -> dict[str, bool]:

    """修改当前账号密码：校验旧密码 → 重哈希。

    改密后其它会话（同一用户的旧 cookie）仍有效——无状态 JWT，
    如需强制下线可配合 token 版本号（P4 待办）。
    """
    if not verify_password(payload.old_password, user.password_hash):
        raise HTTPException(status_code=400, detail="当前密码不正确")
    if verify_password(payload.new_password, user.password_hash):
        raise HTTPException(status_code=422, detail="新密码不能与当前密码相同")
    async with database.session() as session:
        row = await session.get(WebUser, user.id)
        if row is None:
            raise HTTPException(status_code=404, detail="用户不存在或已被删除")
        row.password_hash = hash_password(payload.new_password)
        row.token_version = int(row.token_version) + 1
        await session.flush()
        _set_session_cookie(response, row.username, row.role, row.token_version)
    return {"ok": True}


@router.get("/me")
async def me(user: CurrentUser) -> dict[str, Any]:
    """当前登录用户（前端引导探活 + 顶栏展示）。

    `id` 是资源归属判定的唯一依据（W12-B1-C01）：前端用它判断
    `TradeAccountView.owner_id === me.id` 与订阅 `*.owner.<id>` 作用域频道。
    """
    return {
        "id": int(user.id),
        "username": user.username,
        "role": user.role,
        "live_enabled": bool(user.live_enabled),
    }


__all__ = ["router", "get_current_user", "require_admin", "COOKIE_NAME"]
