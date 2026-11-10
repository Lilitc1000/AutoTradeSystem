"""鉴权 API 测试（P0）：首启引导 / 登录 / 会话依赖 / 登出。

路由即 async 函数——直接调用验证（不绕 HTTP 栈）；Response/Request 手工
构造（FastAPI 注入的同款对象）。真 PG 由 db fixture 提供（未设置
ATS_TEST_DATABASE_URL / DATABASE_URL 时自动跳过）。
"""

from __future__ import annotations

import pytest
from fastapi import HTTPException, Request, Response
from sqlalchemy import select

from futures_trading.common.security import create_access_token, hash_password
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.router import auth as auth_module

pytestmark = pytest.mark.asyncio

SEEDED_PASSWORD = "correct horse battery staple"


@pytest.fixture
async def auth_db(db: Database, monkeypatch: pytest.MonkeyPatch) -> Database:
    """注入 fixture DB 到 auth 模块（与 test_trading_router 同款模式）。"""
    monkeypatch.setattr(auth_module, "database", db)
    return db


@pytest.fixture
async def seeded_db(auth_db: Database) -> Database:
    """种子管理员用户（login / me 测试用）。"""
    async with auth_db.session() as session:
        session.add(models.WebUser(username="admin", password_hash=hash_password(SEEDED_PASSWORD)))
    return auth_db


def _request_with_cookie(token: str | None) -> Request:
    cookie = f"ats_session={token}" if token else ""
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/auth/me",
            "headers": [(b"cookie", cookie.encode())] if cookie else [],
        }
    )


class TestStatus:
    async def test_needs_setup_when_empty(self, auth_db: Database) -> None:
        result = await auth_module.auth_status()
        assert result == {"needs_setup": True}

    async def test_no_setup_needed_after_bootstrap(self, seeded_db: Database) -> None:
        result = await auth_module.auth_status()
        assert result == {"needs_setup": False}


class TestBootstrap:
    async def test_creates_first_admin_and_sets_cookie(self, auth_db: Database) -> None:
        response = Response()
        result = await auth_module.bootstrap(
            auth_module.BootstrapIn(username="boss", password="pw123456", password_confirm="pw123456"),
            response,
        )
        assert result == {"username": "boss", "role": "admin"}
        set_cookie = response.headers.get("set-cookie", "")
        assert "ats_session=" in set_cookie
        assert "HttpOnly" in set_cookie
        assert "SameSite=strict" in set_cookie

    async def test_second_bootstrap_rejected(self, seeded_db: Database) -> None:
        response = Response()
        with pytest.raises(HTTPException, match="系统已初始化") as exc_info:
            await auth_module.bootstrap(
                auth_module.BootstrapIn(username="hacker", password="pw123456", password_confirm="pw123456"),
                response,
            )
        assert exc_info.value.status_code == 409

    async def test_password_mismatch_rejected(self, auth_db: Database) -> None:
        response = Response()
        with pytest.raises(HTTPException, match="两次输入的密码不一致"):
            await auth_module.bootstrap(
                auth_module.BootstrapIn(username="boss", password="pw123456", password_confirm="different"),
                response,
            )


class TestLogin:
    async def test_login_success_sets_cookie(self, seeded_db: Database) -> None:
        response = Response()
        result = await auth_module.login(
            auth_module.CredentialsIn(username="admin", password=SEEDED_PASSWORD), response
        )
        assert result == {"username": "admin", "role": "admin"}
        assert "ats_session=" in response.headers.get("set-cookie", "")

    async def test_login_wrong_password(self, seeded_db: Database) -> None:
        response = Response()
        with pytest.raises(HTTPException, match="用户名或密码错误") as exc_info:
            await auth_module.login(auth_module.CredentialsIn(username="admin", password="nope"), response)
        assert exc_info.value.status_code == 401

    async def test_login_unknown_user(self, seeded_db: Database) -> None:
        response = Response()
        with pytest.raises(HTTPException) as exc_info:
            await auth_module.login(auth_module.CredentialsIn(username="ghost", password="nope"), response)
        assert exc_info.value.status_code == 401  # 不泄露用户存在性

    async def test_login_rejects_disabled_user(self, seeded_db: Database) -> None:
        async with seeded_db.session() as session:
            user = (
                await session.execute(
                    select(models.WebUser).where(models.WebUser.username == "admin")
                )
            ).scalar_one()
            user.status = "disabled"
        with pytest.raises(HTTPException, match="禁用") as exc_info:
            await auth_module.login(
                auth_module.CredentialsIn(username="admin", password=SEEDED_PASSWORD),
                Response(),
            )
        assert exc_info.value.status_code == 401

    async def test_login_rejects_when_zero_users(self, auth_db: Database) -> None:
        """未初始化时登录一律 401（前端应先走 /setup）。"""
        response = Response()
        with pytest.raises(HTTPException) as exc_info:
            await auth_module.login(
                auth_module.CredentialsIn(username="admin", password=SEEDED_PASSWORD), response
            )
        assert exc_info.value.status_code == 401


class TestCurrentUser:
    async def test_me_with_valid_cookie(self, seeded_db: Database) -> None:
        token = create_access_token("admin", "admin")
        user = await auth_module.get_current_user(_request_with_cookie(token))
        result = await auth_module.me(user)
        # W12-B1-C01：/me 必须带 id（前端据此判定资源归属与 owner 作用域订阅）
        assert result == {
            "id": int(user.id),
            "username": "admin",
            "role": "admin",
            "live_enabled": False,
        }
        assert isinstance(result["id"], int)

    async def test_no_cookie_rejected(self, seeded_db: Database) -> None:
        with pytest.raises(HTTPException, match="未登录") as exc_info:
            await auth_module.get_current_user(_request_with_cookie(None))
        assert exc_info.value.status_code == 401

    async def test_tampered_cookie_rejected(self, seeded_db: Database) -> None:
        token = create_access_token("admin", "admin")
        head, payload, sig = token.split(".")
        tampered = f"{head}.{payload[:-4]}AAAA.{sig}"
        with pytest.raises(HTTPException, match="会话无效") as exc_info:
            await auth_module.get_current_user(_request_with_cookie(tampered))
        assert exc_info.value.status_code == 401

    async def test_old_token_version_rejected(self, seeded_db: Database) -> None:
        """改密/重置密码递增 token_version 后，旧 JWT 必须失效。"""
        async with seeded_db.session() as session:
            user = (
                await session.execute(
                    select(models.WebUser).where(models.WebUser.username == "admin")
                )
            ).scalar_one()
            user.token_version = 1
        token = create_access_token("admin", "admin", token_version=0)
        with pytest.raises(HTTPException, match="会话已失效") as exc_info:
            await auth_module.get_current_user(_request_with_cookie(token))
        assert exc_info.value.status_code == 401

    async def test_disabled_user_session_rejected(self, seeded_db: Database) -> None:
        """禁用后旧 JWT 仍有效也不能继续访问（每次请求从 DB 校验状态）。"""
        async with seeded_db.session() as session:
            user = (
                await session.execute(
                    select(models.WebUser).where(models.WebUser.username == "admin")
                )
            ).scalar_one()
            user.status = "disabled"
        token = create_access_token("admin", "admin")
        with pytest.raises(HTTPException, match="禁用") as exc_info:
            await auth_module.get_current_user(_request_with_cookie(token))
        assert exc_info.value.status_code == 401

    async def test_deleted_user_rejected(self, seeded_db: Database) -> None:
        """token 有效但用户已删 → 401（防删号后旧会话复用）。"""
        token = create_access_token("deleted-user", "admin")
        with pytest.raises(HTTPException, match="用户不存在") as exc_info:
            await auth_module.get_current_user(_request_with_cookie(token))
        assert exc_info.value.status_code == 401


class TestLogout:
    async def test_logout_clears_cookie(self) -> None:
        response = Response()
        result = await auth_module.logout(response)
        assert result == {"ok": True}
        set_cookie = response.headers.get("set-cookie", "")
        assert "ats_session=" in set_cookie  # Max-Age=0 清除
