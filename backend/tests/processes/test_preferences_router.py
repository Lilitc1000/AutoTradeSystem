"""偏好路由测试（F-12）：全局 TQSDK 凭据写入口仅管理员可用。

TQ 凭据是所有用户共用的全局资源；普通用户写入必须 403，读取（脱敏状态）
保持登录用户可用。用例直接调用路由函数（无 HTTP 栈），并 monkeypatch 掉
真实 .env 读写，避免测试触碰凭据文件。
"""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import HTTPException

from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.router import preferences as preferences_module

pytestmark = pytest.mark.asyncio


def _user(role: str) -> models.WebUser:
    return models.WebUser(username=f"{role}-tester", password_hash="x", role=role)


@pytest.fixture
def fake_env(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """隔离 .env 读写，并记录写入调用（不产生任何真实凭据）。"""
    calls: dict[str, Any] = {"writes": []}
    monkeypatch.setattr(preferences_module, "is_configured", lambda: True)

    def _write(user: str, password: str) -> None:
        calls["writes"].append((user, password))

    monkeypatch.setattr(preferences_module, "_write_env_credentials", _write)
    monkeypatch.setattr(
        preferences_module, "_read_env_credentials", lambda: ("tq-user@example.com", "fake")
    )
    return calls


class TestTqCredentialsWrite:
    async def test_normal_user_is_403_and_does_not_write(self, fake_env: dict[str, Any]) -> None:
        with pytest.raises(HTTPException) as exc_info:
            await preferences_module.save_tq_credentials(
                preferences_module.TqCredentials(user="tq-user@example.com", password="fake-pass"),
                _user("user"),
            )
        assert exc_info.value.status_code == 403
        assert fake_env["writes"] == []

    async def test_admin_can_write(self, fake_env: dict[str, Any]) -> None:
        result = await preferences_module.save_tq_credentials(
            preferences_module.TqCredentials(user="tq-user@example.com", password="fake-pass"),
            _user("admin"),
        )
        assert result["ok"] is True
        assert fake_env["writes"] == [("tq-user@example.com", "fake-pass")]


class TestTqCredentialsRead:
    async def test_normal_user_can_read_masked_status(self, fake_env: dict[str, Any]) -> None:
        """读取行为保持不变：普通用户也能看脱敏状态（不含明文）。"""
        result = await preferences_module.tq_credentials_status(_user("user"))
        assert result == {"has_credentials": True, "user_masked": "tq-***@example.com"}
        assert fake_env["writes"] == []
