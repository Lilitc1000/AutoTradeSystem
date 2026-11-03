"""Web 工作台安全原语（P0 鉴权）：密码哈希（pbkdf2）+ 会话令牌（JWT HS256）。

设计取舍：
- 密码哈希用 stdlib hashlib.pbkdf2_hmac（不引 passlib/bcrypt——单管理员
  自托管系统，31 万迭代的 pbkdf2-sha256 已足够，且零新依赖）。
  存储格式：pbkdf2_sha256$<iterations>$<salt_hex>$<hash_hex>。
- 会话令牌用 PyJWT（HS256），载荷 {sub, role, exp}；前端经 httpOnly
  cookie 携带（见 router/auth.py），不落 localStorage。
- 密钥来源：settings.jwt_secret_key（.env）。未配置时进程内随机生成并
  warning——重启即全部掉线（安全默认）；生产必须在 .env 固化。
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt

from .settings import settings

logger = logging.getLogger(__name__)

ALGORITHM = "HS256"
_ITERATIONS = 310_000

_ephemeral_secret: str | None = None


def _secret() -> str:
    """会话签名密钥；未配置时进程内随机（重启失效，见模块 docstring）。"""
    global _ephemeral_secret  # noqa: PLW0603 - 进程内单例，避免重复生成
    if settings.jwt_secret_key:
        return settings.jwt_secret_key
    if _ephemeral_secret is None:
        _ephemeral_secret = secrets.token_hex(32)
        logger.warning(
            "JWT_SECRET_KEY 未配置——使用进程内随机密钥（重启后所有会话失效）。"
            "生产环境请在 .env 配置固定密钥。"
        )
    return _ephemeral_secret


def hash_password(password: str) -> str:
    """明文密码 → pbkdf2 哈希串（含随机盐，不可逆）。"""
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, _ITERATIONS)
    return f"pbkdf2_sha256${_ITERATIONS}${salt.hex()}${digest.hex()}"


def verify_password(password: str, hashed: str) -> bool:
    """校验密码；格式损坏/算法不匹配一律 False（不抛异常）。"""
    try:
        algorithm, iterations, salt_hex, hash_hex = hashed.split("$")
        if algorithm != "pbkdf2_sha256":
            return False
        digest = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), int(iterations)
        )
    except (AttributeError, TypeError, ValueError):
        return False
    return hmac.compare_digest(digest.hex(), hash_hex)


def create_access_token(
    username: str,
    role: str,
    expires_delta: timedelta | None = None,
    *,
    token_version: int = 0,
) -> str:
    """签发会话令牌（默认有效期 settings.web_session_days 天）。

    token_version 用于改密/重置密码/禁用时让旧会话立即失效。
    """
    expire = datetime.now(UTC) + (
        expires_delta if expires_delta is not None else timedelta(days=settings.web_session_days)
    )
    payload: dict[str, Any] = {
        "sub": username,
        "role": role,
        "ver": int(token_version),
        "exp": expire,
    }
    return jwt.encode(payload, _secret(), algorithm=ALGORITHM)


def decode_access_token(token: str) -> dict[str, Any] | None:
    """解码并校验（含过期）；任何失败返回 None。"""
    try:
        payload: dict[str, Any] = jwt.decode(token, _secret(), algorithms=[ALGORITHM])
    except jwt.PyJWTError:
        return None
    return payload


__all__ = [
    "hash_password",
    "verify_password",
    "create_access_token",
    "decode_access_token",
]
