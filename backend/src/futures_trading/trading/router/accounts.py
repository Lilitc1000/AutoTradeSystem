"""交易账号 API（M3-e1）：CRUD + 激活 + 连接测试。

安全：列表/详情**永不返回密文或明文密码**（_to_view 脱敏）；
连接测试走一次性 td worker（与生产同路径）。
"""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.exc import IntegrityError

from ..application.account_service import AccountService
from ..infrastructure.messaging.bus import MessageBus
from .auth import CurrentUser

router = APIRouter(prefix="/api/accounts", tags=["accounts"])

_service: AccountService = AccountService()

_EnvironmentChoice = Literal["LIVE", "SIM"]


def _normalize_choice(value: Any) -> Any:
    """大小写/空白归一化；保留 None 供 PATCH 表示“不修改”。"""
    if isinstance(value, str):
        return value.strip().upper()
    return value


class AccountIn(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    broker_id: str = Field(default="9999", max_length=16)
    # B-014：省略 → UNKNOWN（出口按 LIVE fail-closed）；只有显式 SIM 才放宽。
    environment: _EnvironmentChoice | None = Field(
        default=None, description="账号环境：LIVE/SIM；省略表示未分类（按实盘校验）"
    )
    user_id: str = Field(min_length=1, max_length=32)
    password: str = Field(min_length=1, description="交易密码（加密存储，不回显）")
    auth_code: str = Field(default="", description="看穿式 auth code（可空）")
    app_id: str = Field(default="simnow_client_test", max_length=32)
    md_front: str = Field(min_length=1, max_length=128)
    trade_front: str = Field(min_length=1, max_length=128)

    @field_validator("environment", mode="before")
    @classmethod
    def _normalize_environment(cls, value: Any) -> Any:
        return _normalize_choice(value)


class AccountPatch(BaseModel):
    name: str | None = None
    broker_id: str | None = None
    environment: _EnvironmentChoice | None = None
    user_id: str | None = None
    password: str | None = None
    auth_code: str | None = None
    app_id: str | None = None
    md_front: str | None = None
    trade_front: str | None = None

    @field_validator("environment", mode="before")
    @classmethod
    def _normalize_environment(cls, value: Any) -> Any:
        return _normalize_choice(value)


def _not_found(exc: KeyError) -> HTTPException:
    return HTTPException(status_code=404, detail=str(exc))


def _is_admin(user: CurrentUser) -> bool:
    return user.role == "admin"


@router.get("")
async def list_accounts(user: CurrentUser) -> dict[str, Any]:
    return {
        "accounts": await _service.list_accounts(
            owner_id=user.id, is_admin=_is_admin(user)
        )
    }


@router.post("")
async def create_account(payload: AccountIn, user: CurrentUser) -> dict[str, Any]:
    try:
        created: dict[str, Any] = await _service.create_account(
            payload.model_dump(), owner_id=user.id, actor=user.username
        )
    except IntegrityError as exc:
        raise HTTPException(
            status_code=409,
            detail="该 BrokerID / 资金账号 / 交易前置已存在；同一资金账号可用不同交易前置保存多套环境",
        ) from exc
    return created


@router.put("/{account_id}")
async def update_account(
    account_id: int, payload: AccountPatch, user: CurrentUser
) -> dict[str, Any]:
    try:
        updated: dict[str, Any] = await _service.update_account(
            account_id,
            payload.model_dump(exclude_unset=True),
            owner_id=user.id,
            is_admin=_is_admin(user),
            actor=user.username,
        )
        return updated
    except KeyError as exc:
        raise _not_found(exc) from exc
    except IntegrityError as exc:
        raise HTTPException(
            status_code=409,
            detail="修改后的账号与已有账号冲突（BrokerID / 资金账号 / 交易前置重复）",
        ) from exc


@router.delete("/{account_id}")
async def delete_account(account_id: int, user: CurrentUser) -> dict[str, Any]:
    try:
        await _service.delete_account(
            account_id, owner_id=user.id, is_admin=_is_admin(user)
        )
    except KeyError as exc:
        raise _not_found(exc) from exc
    return {"deleted": account_id}


@router.post("/{account_id}/activate")
async def activate_account(account_id: int, user: CurrentUser) -> dict[str, Any]:
    """设为该用户激活账号（原子撤销同 owner 其他），并广播变更。"""
    try:
        activated: dict[str, Any] = await _service.activate(
            account_id, owner_id=user.id, is_admin=_is_admin(user)
        )
    except KeyError as exc:
        raise _not_found(exc) from exc
    # 热切换：网关进程收到后自动断线重连（无需重启容器）
    try:
        bus = MessageBus()
        try:
            await bus.publish_account_change(
                {
                    "account_id": account_id,
                    "owner_id": activated.get("owner_id"),
                    "user_id": str(activated.get("user_id", "")),
                    "broker_id": str(activated.get("broker_id", "")),
                }
            )
        finally:
            await bus.close()
    except Exception as exc:  # noqa: BLE001 广播失败不影响激活结果
        print(f"[accounts] 账号变更广播失败（网关需手动重启）: {exc}", flush=True)
    return activated


@router.post("/{account_id}/test")
async def test_account(account_id: int, user: CurrentUser) -> dict[str, Any]:
    """连接测试（同步等待 worker 就绪，约 5-25 秒）。"""
    try:
        result: dict[str, Any] = await _service.test_connection(
            account_id, owner_id=user.id, is_admin=_is_admin(user)
        )
        return result
    except KeyError as exc:
        raise _not_found(exc) from exc
