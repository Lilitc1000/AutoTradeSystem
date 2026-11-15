"""策略库/版本/实例 API（M4-B 基础 + W12-C2 C10–C15）。

代码只做语法/导入白名单校验；真正执行在 strategy supervisor/runner。
R-10 风控配置随版本 ``params.risk`` 保存，路由只做入参/错误状态码映射。
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from ...common.errors import ValidationError
from ...strategy_sdk import code_hash, validate_strategy_code
from ..application.default_strategies import list_template_payloads
from ..application.margin_risk import RiskConfigError
from ..application.strategy_service import (
    StrategyContractError,
    add_version,
    create_instance,
    create_strategy,
    delete_instance,
    delete_strategy,
    delete_version,
    get_strategy,
    list_instances,
    list_logs,
    list_strategies,
    owner_exists,
    record_audit,
    start_instance,
    start_strategy_instances,
    stop_instance,
    stop_strategy_instances,
    switch_current_version,
)
from .auth import CurrentUser

router = APIRouter(prefix="/api/strategies", tags=["strategies"])


class StrategyCreate(BaseModel):
    """新建策略：常用模板（template_key）与自定义（code）二选一。

    B7 / R-24：常用模式只提交 name/universe/template_key/params，code 与
    params_schema 由服务端从模板注入；自定义模式沿用旧契约。
    """

    name: str = Field(min_length=1, max_length=64)
    code: str = ""
    template_key: str | None = Field(default=None, max_length=64)
    params_schema: dict[str, Any] = Field(default_factory=dict)
    universe: list[str] = Field(default_factory=list)
    params: dict[str, Any] = Field(default_factory=dict)


class VersionCreate(BaseModel):
    code: str = Field(min_length=1)
    params_schema: dict[str, Any] = Field(default_factory=dict)
    params: dict[str, Any] = Field(default_factory=dict)
    changelog: str = ""


class VersionSwitch(BaseModel):
    version: int = Field(ge=1)


class CodeValidate(BaseModel):
    code: str = Field(min_length=1)


class InstanceCreate(BaseModel):
    # B-016：不再接收 mode；执行环境由 start_instance 绑定的账号决定。
    version: int = Field(ge=1)
    subscriptions: list[Any] = Field(min_length=1)
    capital_slice: Decimal = Decimal("1000000")


def _admin(user: object) -> bool:
    return str(getattr(user, "role", "")) == "admin"


def _error(
    status_code: int, code: str, message: str, **context: object
) -> HTTPException:
    """新增端点统一错误体（§8.1.1）：detail={code,message,context}。"""
    return HTTPException(
        status_code=status_code,
        detail={"code": code, "message": message, "context": dict(context)},
    )


def _contract_error(exc: StrategyContractError) -> HTTPException:
    return _error(exc.status_code, exc.code, exc.message, **exc.context)


def _not_found() -> HTTPException:
    """不存在与越权统一 404（不泄露资源存在性）。"""
    return _error(404, "STRATEGY_NOT_FOUND", "策略不存在或无权访问")


@router.post("/validate")
async def validate_code(payload: CodeValidate) -> dict[str, Any]:
    try:
        validate_strategy_code(payload.code)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"ok": True, "code_hash": code_hash(payload.code)}


@router.post("")
async def create(payload: StrategyCreate, user: CurrentUser) -> dict[str, Any]:
    try:
        result = await create_strategy(
            name=payload.name,
            code=payload.code,
            template_key=payload.template_key,
            params_schema=payload.params_schema,
            universe=payload.universe,
            params=payload.params,
            owner_id=user.id,
            is_admin=_admin(user),
            actor_name=user.username,
        )
    except StrategyContractError as exc:
        raise _contract_error(exc) from exc
    except RiskConfigError as exc:
        raise _error(422, exc.code, exc.message, **exc.context) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    await record_audit(
        "strategy.create", user.username, {"strategy_id": result["strategy_id"]}
    )
    return result


@router.get("")
async def list_all(
    user: CurrentUser,
    scope: str = "mine",
    owner_id: int | None = None,
) -> dict[str, Any]:
    """C10：普通用户强制 mine；admin 默认 mine，``scope=all`` 或 ``owner_id`` 才扩展。"""
    if scope not in ("mine", "all"):
        raise _error(422, "INVALID_SCOPE", "scope 只能是 mine 或 all")
    is_admin = _admin(user)
    if scope == "all" and not is_admin:
        raise _error(403, "SCOPE_FORBIDDEN", "只有管理员可以查看全部策略")
    if not is_admin:
        return {
            "strategies": await list_strategies(owner_id=user.id)
        }
    if owner_id is not None:
        if not await owner_exists(owner_id):
            raise _error(404, "OWNER_NOT_FOUND", "指定用户不存在")
        return {"strategies": await list_strategies(owner_id=owner_id)}
    if scope == "all":
        return {"strategies": await list_strategies(all_owners=True)}
    return {"strategies": await list_strategies(owner_id=user.id)}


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
        )
    except StrategyContractError as exc:
        raise _contract_error(exc) from exc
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


@router.delete("/instances/{instance_id}")
async def remove_instance(instance_id: str, user: CurrentUser) -> dict[str, Any]:
    """F-53：删除已停止实例（运行中 409）；同事务清理该实例 strategy_logs。"""
    try:
        return await delete_instance(
            instance_id,
            actor_id=user.id,
            actor_name=user.username,
            is_admin=_admin(user),
        )
    except StrategyContractError as exc:
        raise _contract_error(exc) from exc
    except ValidationError as exc:
        raise _not_found() from exc


@router.get("/templates")
async def templates(_user: CurrentUser) -> dict[str, Any]:
    """B7 / R-24：常用策略模板元数据（不含 code；登录即可读）。"""
    return {"templates": list_template_payloads()}


@router.get("/{strategy_id}")
async def detail(strategy_id: str, user: CurrentUser) -> dict[str, Any]:
    try:
        return await get_strategy(
            strategy_id, owner_id=user.id, is_admin=_admin(user)
        )
    except ValidationError as exc:
        raise _not_found() from exc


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
            actor_name=user.username,
        )
    except RiskConfigError as exc:
        raise _error(422, exc.code, exc.message, **exc.context) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    await record_audit(
        "strategy.version",
        user.username,
        {"strategy_id": strategy_id, "version": len(result["versions"])},
    )
    return result


@router.put("/{strategy_id}/current-version")
async def switch_version(
    strategy_id: str, payload: VersionSwitch, user: CurrentUser
) -> dict[str, Any]:
    """C12：切换默认版本指针（运行中实例需先停止）。"""
    try:
        return await switch_current_version(
            strategy_id,
            version=payload.version,
            owner_id=user.id,
            is_admin=_admin(user),
            actor_name=user.username,
        )
    except StrategyContractError as exc:
        raise _contract_error(exc) from exc
    except ValidationError as exc:
        raise _not_found() from exc


@router.delete("/{strategy_id}/versions/{version}")
async def remove_version(
    strategy_id: str, version: int, user: CurrentUser
) -> dict[str, Any]:
    """C13：删除未被实例/回测引用的版本。"""
    try:
        return await delete_version(
            strategy_id,
            version=version,
            owner_id=user.id,
            is_admin=_admin(user),
            actor_name=user.username,
        )
    except StrategyContractError as exc:
        raise _contract_error(exc) from exc
    except ValidationError as exc:
        raise _not_found() from exc


@router.delete("/{strategy_id}")
async def remove_strategy(strategy_id: str, user: CurrentUser) -> dict[str, Any]:
    """C14：显式检查实例/回测引用后删除策略。"""
    try:
        return await delete_strategy(
            strategy_id,
            owner_id=user.id,
            is_admin=_admin(user),
            actor_name=user.username,
        )
    except StrategyContractError as exc:
        raise _contract_error(exc) from exc
    except ValidationError as exc:
        raise _not_found() from exc


async def _bulk_result(
    strategy_id: str,
    user: CurrentUser,
    *,
    start: bool,
) -> Any:
    runner = start_strategy_instances if start else stop_strategy_instances
    try:
        result = await runner(
            strategy_id,
            actor_id=user.id,
            actor_name=user.username,
            is_admin=_admin(user),
        )
    except StrategyContractError as exc:
        raise _contract_error(exc) from exc
    except ValidationError as exc:
        raise _not_found() from exc
    if not result["results"]:
        raise _error(
            409,
            "ALL_INSTANCES_FAILED",
            "全部实例操作失败",
            results=result["results"],
            failed=result["failed"],
        )
    if result["failed"]:
        return JSONResponse(
            status_code=207,
            content={
                "ok": False,
                "results": result["results"],
                "failed": result["failed"],
            },
        )
    return {"results": result["results"]}


@router.post("/{strategy_id}/start")
async def start_all(strategy_id: str, user: CurrentUser) -> Any:
    """C15：批量启动该策略全部实例（部分失败 207）。"""
    return await _bulk_result(strategy_id, user, start=True)


@router.post("/{strategy_id}/stop")
async def stop_all(strategy_id: str, user: CurrentUser) -> Any:
    """C15：批量停止该策略全部实例（部分失败 207）。"""
    return await _bulk_result(strategy_id, user, start=False)


@router.post("/{strategy_id}/instances")
async def new_instance(
    strategy_id: str, payload: InstanceCreate, user: CurrentUser
) -> dict[str, Any]:
    try:
        result = await create_instance(
            strategy_id,
            version=payload.version,
            subscriptions=payload.subscriptions,
            capital_slice=payload.capital_slice,
            owner_id=user.id,
            is_admin=_admin(user),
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
