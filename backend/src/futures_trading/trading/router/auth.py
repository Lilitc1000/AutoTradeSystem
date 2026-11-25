"""Web 工作台鉴权 API（P0）：首启引导 / 登录 / 当前用户 / 登出。

会话机制：httpOnly cookie（ats_session）承载 JWT——
- 同源部署（vite 代理 /api）下 EventSource 自动携带 cookie，SSE 无需
  query token（token 进 URL 会落日志/历史记录，不安全）；
- SameSite=Strict 防 CSRF（单机自托管，无跨域场景）；
- HttpOnly 防 XSS 窃取（前端 JS 读不到，只能靠 /me 探知状态）。

首启引导（bootstrap）：零用户时允许创建首个管理员（已有用户则 409）——
前端 /setup 页消费，对齐 doc_process_studio 的首启自建模式。

安全审计（F-14）：bootstrap / 登录成功与失败 / 登出 / 自助改密写 audit_log，
detail 只记用户名与结果原因，绝不记录密码明文。
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select, text

from ...common.security import (
    create_access_token,
    decode_access_token,
    hash_password,
    verify_password,
)
from ...common.settings import settings
from ..application.settlement_fetch import enqueue_login_backfill
from ..application.strategy_service import seed_default_strategy
from ..infrastructure.persistence.database import database
from ..infrastructure.persistence.models import AuditLog, WebUser

router = APIRouter(prefix="/api/auth", tags=["auth"])

logger = logging.getLogger(__name__)

COOKIE_NAME = "ats_session"

# F-13：首启 bootstrap 的“零用户判定 + 插入”必须串行化——否则 Enter 连按或
# 并发请求会各自看到零用户并建出多个管理员。事务级 advisory lock（与
# user_service 的管理员保留锁 (7,1) 同表不同 key），锁随提交/回滚释放。
_BOOTSTRAP_LOCK_KEY = (7 << 32) | 2

# 登录补拉：响应发出后才执行，绝不等待 CTP/拉取；task 引用保存在模块级
# 防止被 GC，失败只记 warning（INV-S3-12）。
_LOGIN_BACKFILL_TASKS: set[asyncio.Task[None]] = set()


async def _enqueue_login_backfill_safely(user_id: int) -> None:
    try:
        await enqueue_login_backfill(user_id)
    except Exception as exc:  # noqa: BLE001 - 补拉入队失败不得影响登录结果
        logger.warning("登录补拉入队失败（不影响登录，仅本人账号）：%s", exc)


def _schedule_login_backfill(user_id: int) -> None:
    """登录成功后 fire-and-forget 入队；不 spawn 进程、不阻塞响应。"""
    task = asyncio.create_task(_enqueue_login_backfill_safely(int(user_id)))
    _LOGIN_BACKFILL_TASKS.add(task)
    task.add_done_callback(_LOGIN_BACKFILL_TASKS.discard)


class CredentialsIn(BaseModel):
    """登录凭据。"""

    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=128)


class BootstrapIn(CredentialsIn):
    """首启建号（带确认密码，前端 /setup 用）。

    F-107：新账号密码策略与前端 Setup 一致，至少 8 位（登录仍允许旧账号
    用短口令，只在建号/改密入口限制）。
    """

    password: str = Field(min_length=8, max_length=128)
    password_confirm: str = Field(min_length=8, max_length=128)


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


def _audit(session: Any, action: str, actor: str, detail: dict[str, Any]) -> None:
    """在当前事务内写一条鉴权审计（detail 不得含密码/令牌明文）。"""
    session.add(AuditLog(action=action, actor=actor, detail=dict(detail)))


async def _audit_detached(action: str, actor: str, detail: dict[str, Any]) -> None:
    """独立事务写审计（用于会回滚的失败路径，如登录失败）。

    审计失败只告警，不把 401 变成 500——鉴权结论优先，审计靠日志兜底排查。
    """
    try:
        async with database.session() as session:
            _audit(session, action, actor, detail)
    except Exception as exc:  # noqa: BLE001 - 审计落库失败不能改变鉴权结果
        logger.warning("鉴权审计写入失败（%s/%s）：%s", action, actor, exc)


def _session_username(request: Request) -> str | None:
    """从会话 cookie 解析用户名（仅用于登出审计，不查库、不抛 401）。"""
    token = request.cookies.get(COOKIE_NAME)
    if not token:
        return None
    payload = decode_access_token(token)
    if payload is None:
        return None
    username = str(payload.get("sub", "")).strip()
    return username or None


@router.get("/status")
async def auth_status() -> dict[str, Any]:
    """是否需要首启建号（零用户时 True）。公开——登录前就要知道。"""
    async with database.session() as session:
        count = (await session.execute(select(func.count()).select_from(WebUser))).scalar_one()
    return {"needs_setup": count == 0}


@router.post("/bootstrap")
async def bootstrap(payload: BootstrapIn, response: Response) -> dict[str, Any]:
    """创建首个管理员（零用户时可用；建完即发会话 cookie）。

    F-13：计数与插入在同一事务内并先取 advisory lock，并发/连按只允许一次成功。
    """
    if payload.password != payload.password_confirm:
        raise HTTPException(status_code=422, detail="两次输入的密码不一致")
    async with database.session() as session:
        await session.execute(
            text("SELECT pg_advisory_xact_lock(:key)"), {"key": _BOOTSTRAP_LOCK_KEY}
        )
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
        _audit(
            session,
            "auth.bootstrap",
            "system",
            {"user_id": int(user.id), "username": user.username, "role": "admin"},
        )
        # B7 / R-22 INV-S03/S08：首个管理员也必须持有默认副本；失败整体回滚。
        await seed_default_strategy(session, user, actor_name="system")
    _set_session_cookie(response, payload.username, "admin", 0)
    return {"username": payload.username, "role": "admin"}


@router.post("/login")
async def login(payload: CredentialsIn, response: Response) -> dict[str, Any]:
    """登录成功发会话 cookie；用户名不存在或密码错误统一 401（不泄露存在性）。"""
    failure: str | None = None
    user: WebUser | None = None
    async with database.session() as session:
        user = (
            (await session.execute(select(WebUser).where(WebUser.username == payload.username)))
            .scalars()
            .one_or_none()
        )
        if user is None or not verify_password(payload.password, user.password_hash):
            failure = "invalid_credentials"
        elif user.status != "active":
            failure = "disabled"
        else:
            user.last_login_at = datetime.now(UTC)
            _audit(
                session,
                "auth.login",
                user.username,
                {"user_id": int(user.id), "username": user.username, "role": user.role},
            )
    if failure is not None or user is None:
        # 失败审计独立事务：上面的 401 会回滚当前事务，不能把审计一起丢。
        await _audit_detached(
            "auth.login_failed",
            payload.username,
            {
                "username": payload.username,
                "user_id": int(user.id) if user is not None else None,
                "reason": failure or "invalid_credentials",
            },
        )
        detail = "账号已被禁用" if failure == "disabled" else "用户名或密码错误"
        raise HTTPException(status_code=401, detail=detail)
    _set_session_cookie(response, user.username, user.role, user.token_version)
    # 登录补拉：只对本人账号做幂等入队；异步执行，不改变 200 与时延。
    _schedule_login_backfill(int(user.id))
    return {"username": user.username, "role": user.role}


@router.post("/logout")
async def logout(request: Request, response: Response) -> dict[str, bool]:
    """登出（清 cookie；无状态 JWT 自然过期，服务端不存会话）。"""
    username = _session_username(request)
    await _audit_detached(
        "auth.logout",
        username or "anonymous",
        {"username": username, "had_session": username is not None},
    )
    _clear_session_cookie(response)
    return {"ok": True}


@router.post("/change-password")
async def change_password(
    payload: PasswordChangeIn, user: CurrentUser, response: Response
) -> dict[str, bool]:
    """修改当前账号密码：校验旧密码 → 重哈希。

    改密/rehash 后递增 token_version，旧 JWT 立即失效；审计只记用户名。
    """
    if not verify_password(payload.old_password, user.password_hash):
        await _audit_detached(
            "auth.password_change_failed",
            user.username,
            {"user_id": int(user.id), "username": user.username, "reason": "old_password_mismatch"},
        )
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
        _audit(
            session,
            "auth.password_change",
            row.username,
            {"user_id": int(row.id), "username": row.username},
        )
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
