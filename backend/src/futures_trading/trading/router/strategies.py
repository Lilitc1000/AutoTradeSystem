"""策略库/版本/实例 API（M4-B 基础）。

代码只做语法/导入白名单校验；真正执行在 strategy supervisor/runner。
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from ...common.errors import ValidationError
from ...strategy_sdk import code_hash, validate_strategy_code
from ..application.strategy_service import (
    add_version,
    create_instance,
    create_strategy,
    get_strategy,
    list_instances,
    list_logs,
    list_strategies,
    record_audit,
    start_instance,
    stop_instance,
)
from .auth import CurrentUser

router = APIRouter(prefix="/api/strategies", tags=["strategies"])


class StrategyCreate(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    code: str = Field(min_length=1)
    params_schema: dict[str, Any] = Field(default_factory=dict)
    universe: list[str] = Field(default_factory=list)
    params: dict[str, Any] = Field(default_factory=dict)


class VersionCreate(BaseModel):
    code: str = Field(min_length=1)
    params_schema: dict[str, Any] = Field(default_factory=dict)
    params: dict[str, Any] = Field(default_factory=dict)
    changelog: str = ""


class CodeValidate(BaseModel):
    code: str = Field(min_length=1)


class InstanceCreate(BaseModel):
    version: int = Field(ge=1)
    subscriptions: list[Any] = Field(min_length=1)
    mode: str = "SIM"
    capital_slice: Decimal = Decimal("1000000")


@router.post("/validate")
async def validate_code(payload: CodeValidate) -> dict[str, Any]:
    try:
        validate_strategy_code(payload.code)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"ok": True, "code_hash": code_hash(payload.code)}


def _admin(user: object) -> bool:
    return str(getattr(user, "role", "")) == "admin"


@router.post("")
async def create(payload: StrategyCreate, user: CurrentUser) -> dict[str, Any]:
    try:
        result = await create_strategy(
            name=payload.name,
            code=payload.code,
            params_schema=payload.params_schema,
            universe=payload.universe,
            params=payload.params,
            owner_id=user.id,
            is_admin=_admin(user),
        )
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    await record_audit("strategy.create", user.username, {"strategy_id": result["strategy_id"]})
    return result


@router.get("")
async def list_all(user: CurrentUser) -> dict[str, Any]:
    return {
        "strategies": await list_strategies(owner_id=user.id, is_admin=_admin(user))
    }


@router.get("/instances")
async def instances(user: CurrentUser) -> dict[str, Any]:
    return {
        "instances": await list_instances(owner_id=user.id, is_admin=_admin(user))
    }


@router.post("/instances/{instance_id}/start")
async def start(instance_id: str, user: CurrentUser) -> dict[str, Any]:
    try:
        return await start_instance(
            instance_id,
            actor_id=user.id,
            actor_name=user.username,
            is_admin=_admin(user),
            live_enabled=_admin(user) or bool(user.live_enabled),
        )
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/instances/{instance_id}/stop")
async def stop(instance_id: str, user: CurrentUser) -> dict[str, Any]:
    try:
        return await stop_instance(
            instance_id,
            actor_id=user.id,
            actor_name=user.username,
            is_admin=_admin(user),
        )
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/instances/{instance_id}/logs")
async def logs(instance_id: str, user: CurrentUser, limit: int = 100) -> dict[str, Any]:
    try:
        rows = await list_logs(
            instance_id,
            limit=min(max(limit, 1), 500),
            owner_id=user.id,
            is_admin=_admin(user),
        )
    except ValidationError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"logs": rows}


@router.get("/{strategy_id}")
async def detail(strategy_id: str, user: CurrentUser) -> dict[str, Any]:
    try:
        return await get_strategy(
            strategy_id, owner_id=user.id, is_admin=_admin(user)
        )
    except ValidationError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/{strategy_id}/versions")
async def new_version(
    strategy_id: str, payload: VersionCreate, user: CurrentUser
) -> dict[str, Any]:
    try:
        result = await add_version(
            strategy_id,
            code=payload.code,
            params_schema=payload.params_schema,
            params=payload.params,
            changelog=payload.changelog,
            owner_id=user.id,
            is_admin=_admin(user),
        )
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    await record_audit(
        "strategy.version", user.username, {"strategy_id": strategy_id, "version": len(result["versions"])}
    )
    return result


@router.post("/{strategy_id}/instances")
async def new_instance(
    strategy_id: str, payload: InstanceCreate, user: CurrentUser
) -> dict[str, Any]:
    try:
        result = await create_instance(
            strategy_id,
            version=payload.version,
            subscriptions=payload.subscriptions,
            mode=payload.mode,
            capital_slice=payload.capital_slice,
            owner_id=user.id,
            is_admin=_admin(user),
            live_enabled=_admin(user) or bool(user.live_enabled),
        )
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    await record_audit(
        "strategy.instance",
        user.username,
        {"strategy_id": strategy_id, "instance_id": result["instance_id"]},
    )
    return result


__all__ = ["router"]
