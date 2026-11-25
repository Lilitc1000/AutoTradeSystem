"""鉴权 API 测试（P0）：首启引导 / 登录 / 会话依赖 / 登出 / 改密与审计。

路由即 async 函数——直接调用验证（不绕 HTTP 栈）；Response/Request 手工
构造（FastAPI 注入的同款对象）。真 PG 由 db fixture 提供（未设置
ATS_TEST_DATABASE_URL / DATABASE_URL 时自动跳过）。

F-13/F-14/F-107 覆盖：bootstrap 密码 ≥8、并发只成功一次、鉴权动作写
audit_log 且不含密码明文。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest
from fastapi import HTTPException, Request, Response
from pydantic import ValidationError
from sqlalchemy import func, select

from futures_trading.common.security import create_access_token, hash_password
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.router import auth as auth_module

pytestmark = pytest.mark.asyncio

SEEDED_PASSWORD = "correct horse battery staple"


@pytest.fixture(autouse=True)
async def _stub_login_backfill(monkeypatch: pytest.MonkeyPatch):
    """默认隔离登录补拉：不访问真实 DB/CTP；测试内可覆盖为慢/异常替身。"""
    calls: list[int] = []

    async def _noop(owner_id: int) -> int:
        calls.append(owner_id)
        return 0

    monkeypatch.setattr(auth_module, "enqueue_login_backfill", _noop)
    yield calls
    pending = list(auth_module._LOGIN_BACKFILL_TASKS)  # noqa: SLF001
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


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


async def _audits(db: Database) -> list[models.AuditLog]:
    async with db.session() as session:
        return list(
            (await session.execute(select(models.AuditLog).order_by(models.AuditLog.id)))
            .scalars()
            .all()
        )


def _assert_no_secret(detail: dict[str, Any], *secrets: str) -> None:
    """审计 detail 不得含密码类字段，也不得出现任何密码/token 值。"""
    keys = {str(key).lower() for key in detail}
    assert not any("password" in key or "authcode" in key for key in keys)
    text = str(detail).lower()
    for secret in secrets:
        assert secret.lower() not in text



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
        async with auth_db.session() as session:
            user = (
                await session.execute(
                    select(models.WebUser).where(models.WebUser.username == "boss")
                )
            ).scalar_one()
            copies = (
                await session.execute(
                    select(models.Strategy).where(models.Strategy.owner_id == user.id)
                )
            ).scalars().all()
        assert user.default_strategy_seeded_at is not None
        assert len(copies) == 1
        assert copies[0].source_template_key == "DEFAULT_TREND_ATR"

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

    async def test_password_shorter_than_8_rejected(self, auth_db: Database) -> None:
        """F-107：bootstrap 密码策略与前端 /setup 一致（≥8）。"""
        with pytest.raises(ValidationError):
            auth_module.BootstrapIn(username="boss", password="short", password_confirm="short")
        async with auth_db.session() as session:
            count = (
                await session.execute(select(func.count()).select_from(models.WebUser))
            ).scalar_one()
        assert count == 0

    async def test_concurrent_bootstrap_creates_single_admin(self, auth_db: Database) -> None:
        """F-13：Enter 连按/并发 bootstrap 只允许一次成功，其余 409。"""
        password = "pw123456"

        async def _attempt(username: str) -> dict[str, Any] | HTTPException:
            try:
                return await auth_module.bootstrap(
                    auth_module.BootstrapIn(
                        username=username, password=password, password_confirm=password
                    ),
                    Response(),
                )
            except HTTPException as exc:
                return exc

        results = await asyncio.gather(_attempt("boss-a"), _attempt("boss-b"))
        successes = [row for row in results if isinstance(row, dict)]
        rejected = [row for row in results if isinstance(row, HTTPException)]
        assert len(successes) == 1
        assert len(rejected) == 1
        assert rejected[0].status_code == 409
        async with auth_db.session() as session:
            count = (
                await session.execute(select(func.count()).select_from(models.WebUser))
            ).scalar_one()
        assert count == 1

    async def test_bootstrap_is_audited_without_password(self, auth_db: Database) -> None:
        password = "pw123456"
        await auth_module.bootstrap(
            auth_module.BootstrapIn(username="boss", password=password, password_confirm=password),
            Response(),
        )
        rows = await _audits(auth_db)
        assert [row.action for row in rows] == ["auth.bootstrap", "strategy.seed_default"]
        assert rows[0].actor == "system"
        assert rows[0].detail["username"] == "boss"
        assert rows[1].detail["template_key"] == "DEFAULT_TREND_ATR"
        _assert_no_secret(rows[0].detail, password)


class TestLogin:
    async def test_login_success_sets_cookie(self, seeded_db: Database) -> None:
        response = Response()
        result = await auth_module.login(
            auth_module.CredentialsIn(username="admin", password=SEEDED_PASSWORD), response
        )
        assert result == {"username": "admin", "role": "admin"}
        assert "ats_session=" in response.headers.get("set-cookie", "")
        rows = await _audits(seeded_db)
        assert [row.action for row in rows] == ["auth.login"]
        assert rows[0].actor == "admin"
        _assert_no_secret(rows[0].detail, SEEDED_PASSWORD)

    async def test_login_schedules_backfill_for_self_without_blocking(
        self, seeded_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """W3-16：登录 200 立即返回；补拉只对本人、后台执行、不 spawn 进程。"""
        async with seeded_db.session() as session:
            user = (
                await session.execute(
                    select(models.WebUser).where(models.WebUser.username == "admin")
                )
            ).scalar_one()
            user_id = int(user.id)

        started = asyncio.Event()
        release = asyncio.Event()
        calls: list[int] = []

        async def _slow(owner_id: int) -> int:
            calls.append(owner_id)
            started.set()
            await release.wait()
            return 0

        monkeypatch.setattr(auth_module, "enqueue_login_backfill", _slow)
        began = time.perf_counter()
        result = await auth_module.login(
            auth_module.CredentialsIn(username="admin", password=SEEDED_PASSWORD),
            Response(),
        )
        elapsed = time.perf_counter() - began
        assert result == {"username": "admin", "role": "admin"}
        # 入队尚未完成（release 未放行），但登录已返回。
        assert elapsed < 0.2
        await asyncio.wait_for(started.wait(), timeout=1)
        assert calls == [user_id]  # 只处理本人账号
        release.set()
        pending = list(auth_module._LOGIN_BACKFILL_TASKS)  # noqa: SLF001
        await asyncio.gather(*pending, return_exceptions=True)

    async def test_login_backfill_failure_does_not_affect_login(
        self, seeded_db: Database, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """W3-16：入队异常只记 warning，登录仍 200/cookie。"""

        async def _boom(_owner_id: int) -> int:
            raise RuntimeError("db down")

        monkeypatch.setattr(auth_module, "enqueue_login_backfill", _boom)
        response = Response()
        result = await auth_module.login(
            auth_module.CredentialsIn(username="admin", password=SEEDED_PASSWORD),
            response,
        )
        assert result == {"username": "admin", "role": "admin"}
        assert "ats_session=" in response.headers.get("set-cookie", "")
        pending = list(auth_module._LOGIN_BACKFILL_TASKS)  # noqa: SLF001
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        assert "登录补拉入队失败" in caplog.text
        assert "db down" in caplog.text

    async def test_failed_login_does_not_schedule_backfill(
        self, seeded_db: Database
    ) -> None:
        with pytest.raises(HTTPException):
            await auth_module.login(
                auth_module.CredentialsIn(username="admin", password="nope"),
                Response(),
            )
        assert not auth_module._LOGIN_BACKFILL_TASKS  # noqa: SLF001

    async def test_login_wrong_password(self, seeded_db: Database) -> None:
        response = Response()
        with pytest.raises(HTTPException, match="用户名或密码错误") as exc_info:
            await auth_module.login(auth_module.CredentialsIn(username="admin", password="nope"), response)
        assert exc_info.value.status_code == 401
        rows = await _audits(seeded_db)
        assert [row.action for row in rows] == ["auth.login_failed"]
        assert rows[0].actor == "admin"
        assert rows[0].detail["reason"] == "invalid_credentials"
        _assert_no_secret(rows[0].detail, "nope")

    async def test_login_unknown_user(self, seeded_db: Database) -> None:
        response = Response()
        with pytest.raises(HTTPException) as exc_info:
            await auth_module.login(auth_module.CredentialsIn(username="ghost", password="nope"), response)
        assert exc_info.value.status_code == 401  # 不泄露用户存在性
        rows = await _audits(seeded_db)
        assert [row.action for row in rows] == ["auth.login_failed"]
        assert rows[0].actor == "ghost"  # 记录提交的用户名，便于排查撞库
        assert rows[0].detail["user_id"] is None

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
        rows = await _audits(seeded_db)
        assert [row.action for row in rows] == ["auth.login_failed"]
        assert rows[0].detail["reason"] == "disabled"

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
    async def test_logout_clears_cookie(self, auth_db: Database) -> None:
        response = Response()
        result = await auth_module.logout(_request_with_cookie(None), response)
        assert result == {"ok": True}
        set_cookie = response.headers.get("set-cookie", "")
        assert "ats_session=" in set_cookie  # Max-Age=0 清除
        rows = await _audits(auth_db)
        assert [row.action for row in rows] == ["auth.logout"]
        assert rows[0].actor == "anonymous"
        assert rows[0].detail["had_session"] is False

    async def test_logout_with_session_is_audited(self, auth_db: Database) -> None:
        token = create_access_token("admin", "admin")
        response = Response()
        await auth_module.logout(_request_with_cookie(token), response)
        rows = await _audits(auth_db)
        assert rows[0].action == "auth.logout"
        assert rows[0].actor == "admin"
        assert rows[0].detail["had_session"] is True
        _assert_no_secret(rows[0].detail, token)


class TestChangePassword:
    async def _user(self, db: Database) -> models.WebUser:
        async with db.session() as session:
            return (
                await session.execute(
                    select(models.WebUser).where(models.WebUser.username == "admin")
                )
            ).scalar_one()

    async def test_change_password_is_audited_and_bumps_token_version(
        self, seeded_db: Database
    ) -> None:
        user = await self._user(seeded_db)
        new_password = "newpassword8"
        result = await auth_module.change_password(
            auth_module.PasswordChangeIn(
                old_password=SEEDED_PASSWORD, new_password=new_password
            ),
            user,
            Response(),
        )
        assert result == {"ok": True}
        async with seeded_db.session() as session:
            row = await session.get(models.WebUser, user.id)
        assert row is not None
        assert int(row.token_version) == 1
        audits = await _audits(seeded_db)
        assert [item.action for item in audits] == ["auth.password_change"]
        assert audits[0].actor == "admin"
        _assert_no_secret(audits[0].detail, SEEDED_PASSWORD, new_password)

    async def test_wrong_old_password_is_rejected_and_audited(self, seeded_db: Database) -> None:
        user = await self._user(seeded_db)
        with pytest.raises(HTTPException, match="当前密码不正确") as exc_info:
            await auth_module.change_password(
                auth_module.PasswordChangeIn(
                    old_password="wrong-old", new_password="newpassword8"
                ),
                user,
                Response(),
            )
        assert exc_info.value.status_code == 400
        audits = await _audits(seeded_db)
        assert [item.action for item in audits] == ["auth.password_change_failed"]
        assert audits[0].detail["reason"] == "old_password_mismatch"
        _assert_no_secret(audits[0].detail, "wrong-old")
