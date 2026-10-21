"""安全原语单测（P0）：pbkdf2 密码哈希 + JWT 会话令牌。"""

from __future__ import annotations

from datetime import timedelta

from futures_trading.common import security


def test_hash_password_format_and_salt_uniqueness() -> None:
    h1 = security.hash_password("s3cret!")
    h2 = security.hash_password("s3cret!")
    assert h1.startswith("pbkdf2_sha256$")
    assert h1 != h2  # 随机盐：同一密码两次哈希不同（防彩虹表）


def test_verify_password_roundtrip() -> None:
    hashed = security.hash_password("correct horse battery staple")
    assert security.verify_password("correct horse battery staple", hashed) is True


def test_verify_password_wrong_password() -> None:
    hashed = security.hash_password("correct horse battery staple")
    assert security.verify_password("wrong password", hashed) is False


def test_verify_password_malformed_hash() -> None:
    """格式损坏/算法不匹配一律 False，不抛异常（登录接口不能 500）。"""
    assert security.verify_password("x", "") is False
    assert security.verify_password("x", "garbage") is False
    assert security.verify_password("x", "md5$1000$aa$bb") is False
    assert security.verify_password("x", "pbkdf2_sha256$notanumber$aa$bb") is False


def test_token_roundtrip() -> None:
    token = security.create_access_token("admin", "admin")
    payload = security.decode_access_token(token)
    assert payload is not None
    assert payload["sub"] == "admin"
    assert payload["role"] == "admin"


def test_token_expired_rejected() -> None:
    token = security.create_access_token("admin", "admin", expires_delta=timedelta(seconds=-10))
    assert security.decode_access_token(token) is None


def test_token_tampered_rejected() -> None:
    token = security.create_access_token("admin", "admin")
    head, payload, sig = token.split(".")
    tampered = f"{head}.{payload[:-4]}AAAA.{sig}"
    assert security.decode_access_token(tampered) is None


def test_token_garbage_rejected() -> None:
    assert security.decode_access_token("not.a.token") is None
    assert security.decode_access_token("") is None
