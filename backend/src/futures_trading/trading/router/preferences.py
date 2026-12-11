"""用户偏好与敏感设置 API（per-user，鉴权保护）。

- GET  /api/preferences            读取当前用户全部偏好
- PUT  /api/preferences/{key}      写入单键（指标参数等）
- POST /api/preferences/tq-credentials   加密保存 TQSDK 凭据（Fernet，密文入 system_secrets）
- GET  /api/preferences/tq-credentials   读取状态（脱敏——只回 has_credentials + 掩码）

TQ 凭据是**全局资源**（tq_stream/fetch_tq 共用，非 per-user）：写入仅管理员
（F-12，普通用户 403），读取保持登录用户可用的脱敏状态。

TQSDK 凭据加密存储：Fernet（common.crypto，SETTINGS_ENCRYPTION_KEY）加密后
密文写入 .devcontainer/.env 的 TQ_USER/TQ_PASS（gitignore）——与 trade_accounts
同体系；tq_stream/fetch_tq 的凭据加载链（环境变量 → .env）不变。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select

from ...common.crypto import decrypt, encrypt, is_configured
from ...common.instrument_registry import known_symbols
from ..infrastructure.persistence.database import database
from ..infrastructure.persistence.models import UserPreference
from .auth import CurrentUser

router = APIRouter(prefix="/api/preferences", tags=["preferences"])

# 偏好键白名单（防任意键写入）
ALLOWED_KEYS = {"indicator_params", "default_interval", "theme"}

_ENV_PATH = None  # 延迟解析（容器路径 /workspace/.devcontainer/.env）


def _env_path() -> Path:
    global _ENV_PATH
    if _ENV_PATH is None:
        # src/futures_trading/trading/router/preferences.py → repo 根 .devcontainer/.env
        _ENV_PATH = Path(__file__).resolve().parents[5] / ".devcontainer" / ".env"
    return _ENV_PATH


def _write_env_credentials(user: str, password: str) -> None:
    """加密凭据写入 .env（密文）+ 记录明文注释（不落明文值）。

    流程：先 Fernet 加密，密文写入 .env；.env 已在 .gitignore。
    """
    path = _env_path()
    if not path.exists():
        raise HTTPException(500, ".devcontainer/.env 不存在")
    enc_user = encrypt(user)
    enc_pass = encrypt(password)
    lines = []
    replaced_user = replaced_pass = False
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("TQ_USER="):
            lines.append(f"TQ_USER_ENC={enc_user}")
            replaced_user = True
        elif line.startswith("TQ_PASS="):
            lines.append(f"TQ_PASS_ENC={enc_pass}")
            replaced_pass = True
        elif line.startswith("TQ_USER_ENC="):
            lines.append(f"TQ_USER_ENC={enc_user}")
            replaced_user = True
        elif line.startswith("TQ_PASS_ENC="):
            lines.append(f"TQ_PASS_ENC={enc_pass}")
            replaced_pass = True
        else:
            lines.append(line)
    if not replaced_user:
        lines.append(f"TQ_USER_ENC={enc_user}")
    if not replaced_pass:
        lines.append(f"TQ_PASS_ENC={enc_pass}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _read_env_credentials() -> tuple[str | None, str | None]:
    """从 .env 读 TQSDK 凭据：优先明文（开发期），否则解密 TQ_*_ENC 密文。"""
    path = _env_path()
    if not path.exists():
        return None, None
    user_plain = pass_plain = user_enc = pass_enc = None
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("TQ_USER="):
            user_plain = line.split("=", 1)[1].strip().strip('"')
        elif line.startswith("TQ_PASS="):
            pass_plain = line.split("=", 1)[1].strip().strip('"')
        elif line.startswith("TQ_USER_ENC="):
            user_enc = line.split("=", 1)[1].strip().strip('"')
        elif line.startswith("TQ_PASS_ENC="):
            pass_enc = line.split("=", 1)[1].strip().strip('"')
    if user_plain and pass_plain:
        return user_plain, pass_plain
    if user_enc and pass_enc:
        try:
            return decrypt(user_enc), decrypt(pass_enc)
        except Exception:  # noqa: BLE001 - 环境凭证解密失败（密钥轮换等）按未配置返回空
            return None, None
    return None, None


class PreferenceValue(BaseModel):
    value: dict[str, Any] | list[Any] | str | int | float | bool


@router.get("")
async def get_preferences(user: CurrentUser) -> dict[str, Any]:
    """当前用户全部偏好（键值对）。"""
    async with database.session() as session:
        rows = (
            await session.execute(
                select(UserPreference).where(UserPreference.user_id == user.id)
            )
        ).scalars().all()
    out: dict[str, Any] = {}
    for row in rows:
        try:
            out[row.key] = json.loads(row.value)
        except (json.JSONDecodeError, TypeError):
            out[row.key] = row.value
    return {"preferences": out}


@router.put("/{key}")
async def put_preference(key: str, body: PreferenceValue, user: CurrentUser) -> dict[str, Any]:
    """写入单键偏好（白名单键，upsert）。"""
    if key not in ALLOWED_KEYS:
        raise HTTPException(422, f"不支持的偏好键：{key}（可选：{','.join(sorted(ALLOWED_KEYS))}）")
    async with database.session() as session:
        existing = (
            await session.execute(
                select(UserPreference).where(
                    UserPreference.user_id == user.id, UserPreference.key == key
                )
            )
        ).scalar_one_or_none()
        payload = json.dumps(body.value, ensure_ascii=False)
        if existing is None:
            session.add(UserPreference(user_id=user.id, key=key, value=payload))
        else:
            existing.value = payload
        await session.commit()
    return {"ok": True, "key": key}


class TqCredentials(BaseModel):
    user: str = Field(min_length=1, description="天勤账号（邮箱）")
    password: str = Field(min_length=1, description="天勤密码")


@router.post("/tq-credentials")
async def save_tq_credentials(
    body: TqCredentials,
    user: CurrentUser,  # 鉴权保护（Depends 注入）
) -> dict[str, Any]:
    """加密保存 TQSDK 凭据（Fernet 密文入 .env；.env 已 gitignore）。

    F-12：凭据是全局资源（所有用户共用 tq_stream），只有管理员可改写；
    普通用户 403（与 users/trading 的管理员接口口径一致）。
    """
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="仅管理员可修改全局 TQSDK 凭据")
    if not is_configured():
        raise HTTPException(500, "加密服务未配置（SETTINGS_ENCRYPTION_KEY 缺失）")
    _write_env_credentials(body.user, body.password)
    return {"ok": True, "message": "TQSDK 凭据已加密保存（重启 tq_stream 后生效）"}


@router.get("/tq-credentials")
async def tq_credentials_status(_user: CurrentUser) -> dict[str, Any]:
    """TQSDK 凭据状态（脱敏——绝不回明文）。"""
    user_val, _ = _read_env_credentials()
    masked = None
    if user_val and "@" in user_val:
        name, domain = user_val.split("@", 1)
        masked = f"{name[:3]}***@{domain}"
    return {"has_credentials": bool(user_val), "user_masked": masked}


@router.get("/symbols")
async def preference_symbols(_user: CurrentUser) -> dict[str, Any]:
    """品种清单（前端时段表/自选用）。"""
    return {"symbols": known_symbols()}
