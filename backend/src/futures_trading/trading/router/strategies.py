"""策略库/版本/实例 API（M4-B 基础）。

代码只做语法/导入白名单校验；真正执行在 strategy supervisor/runner。
R-10 风控配置随版本 ``params.risk`` 保存，路由只做入参/错误状态码映射。
"""

from __future__ import annotations

from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from ...common.errors import ValidationError
from ..application.risk_protection import RiskConfigError
from ..application.strategy import (
    StrategyContractError,
    add_version,
    create_instance,
    create_strategy,
    delete_instance,
    delete_strategy,
    delete_version,
    get_instance_state,
    get_strategy,
    list_instance_events,
    list_instance_resting_orders,
    list_instances,
    list_logs,
    list_strategies,
    load_version_snapshot_for_dry_run,
    normalize_strategy_mode,
    owner_exists,
    record_audit,
    start_instance,
    start_strategy_instances,
    stop_instance,
    stop_strategy_instances,
    switch_current_version,
)
from ..application.strategy.default_strategies import list_template_payloads
from ..application.strategy.dry_run.gate import (
    StrategyDryRunError,
    execute_dry_run,
    input_from_draft,
    input_from_version_snapshot,
)
from ..application.strategy.live.strategy_ir_validate import (
    expand_ir_payload,
    validate_ir_payload,
    validate_plan_payload,
)
from ..domain.strategy_contract import StrategyContractViolation
from .auth import CurrentUser

router = APIRouter(prefix="/api/strategies", tags=["strategies"])


class StrategyCreate(BaseModel):
    """新建策略：契约（IR/CODE）与模板入口二选一。

    - ``mode=IR``：``plan + ir``；``mode=CODE``（``custom_code`` 别名）：
      ``plan + source_code + code.entrypoints``；
    - ``template_key``：服务端从模板自动生成 PLAN，前端不提交 PLAN；
    - ``template_key + universe_policy``：模板生成 auto_turnover PLAN；
      ``universe_policy`` 仅模板创建可用，且不得同时提交非空 ``universe``；
    - 新策略必须 IR/CODE；无 PLAN 或 LEGACY 请求一律 422。
    """

    name: str = Field(min_length=1, max_length=64)
    mode: str | None = Field(default=None, max_length=32)
    plan: dict[str, Any] | None = None
    ir: dict[str, Any] | None = None
    source_code: str | None = None
    # CODE 只承载入口映射 ``{entrypoints: {rule_id: class_name}}``。
    code: dict[str, Any] | None = None
    template_key: str | None = Field(default=None, max_length=64)
    params_schema: dict[str, Any] = Field(default_factory=dict)
    universe: list[str] = Field(default_factory=list)
    universe_policy: dict[str, Any] | None = None
    params: dict[str, Any] = Field(default_factory=dict)


class VersionCreate(BaseModel):
    """新增版本：CODE 需 ``plan + source_code + code.entrypoints``，IR 需 ``plan + ir``。"""

    mode: str | None = Field(default=None, max_length=32)
    plan: dict[str, Any] | None = None
    ir: dict[str, Any] | None = None
    source_code: str | None = None
    code: dict[str, Any] | None = None
    params_schema: dict[str, Any] = Field(default_factory=dict)
    params: dict[str, Any] = Field(default_factory=dict)
    changelog: str = ""


class VersionSwitch(BaseModel):
    version: int = Field(ge=1)


class DryRunRequest(BaseModel):
    """显式 ``POST /api/strategies/dry-run``：已保存版本与草稿二选一。"""

    # 已保存版本：两者必须同时提供；服务端按 owner/admin 鉴权读取快照。
    strategy_id: str | None = Field(default=None, max_length=64)
    version: int | None = Field(default=None, ge=1)
    # 草稿：mode 必填，其余按 IR/CODE 契约提交；不落库。
    mode: str | None = Field(default=None, max_length=32)
    plan: dict[str, Any] | None = None
    ir: dict[str, Any] | None = None
    source_code: str | None = None
    code: str | dict[str, Any] | None = None
    params_schema: dict[str, Any] | None = None
    params: dict[str, Any] | None = None
    runtime_config: dict[str, Any] | None = None
    sample_profile: str = Field(default="default", max_length=16)


class InstanceCreate(BaseModel):
    # B-016：不再接收 mode；执行环境由 start_instance 绑定的账号决定。
    version: int = Field(ge=1)
    # 可省略，由 PLAN universe × (evaluation ∪ execution) 推导；
    # 显式传入必须与 PLAN 一致（服务层 422）。
    subscriptions: list[Any] | None = None
    capital_slice: Decimal = Decimal("1000000")


class PlanValidateRequest(BaseModel):
    """PLAN v1 校验（IR/CODE 共用）；``mode`` 决定入口一致性校验。"""

    plan: dict[str, Any] | None = None
    mode: str = "ir"
    # CODE 的 code.entrypoints key 集合（可选；缺失只给 warning，不阻断）。
    entrypoints: list[str] | dict[str, Any] | None = None


class IrValidateRequest(BaseModel):
    """IR v1 校验，并校验 PLAN↔IR 的 rule id/universe/timeframes 一致。"""

    plan: dict[str, Any] | None = None
    ir: dict[str, Any] | None = None
    params_schema: dict[str, Any] | None = None


class IrExpandRequest(BaseModel):
    """预设展开只读预览（不写库）。"""

    stage: dict[str, Any]
    universe: dict[str, Any] | list[Any]
    timeframes: dict[str, Any]
    params_schema: dict[str, Any] | None = None


def _admin(user: object) -> bool:
    return str(getattr(user, "role", "")) == "admin"


def _error(status_code: int, code: str, message: str, **context: object) -> HTTPException:
    """新增端点统一错误体（§8.1.1）：detail={code,message,path?,context}。

    ``path`` 通过关键字参数传入（JSON Pointer），放入 detail 顶层而不是 context，
    便于前端直接定位字段；其余关键字统一进 context。
    """
    payload = dict(context)
    path = payload.pop("path", None)
    detail: dict[str, object] = {"code": code, "message": message, "context": payload}
    if path is not None:
        detail["path"] = path
    return HTTPException(status_code=status_code, detail=detail)


def _contract_violation(exc: StrategyContractViolation) -> HTTPException:
    """PLAN/IR/预设契约错误 → 422 统一错误体（含 JSON Pointer）。"""
    return _error(exc.status_code, exc.code, exc.message, path=exc.path, **exc.context)


def _contract_error(exc: StrategyContractError) -> HTTPException:
    return _error(exc.status_code, exc.code, exc.message, **exc.context)


def _dry_run_error(exc: StrategyDryRunError) -> HTTPException:
    """dry-run 失败/不可用/超时 → 统一错误体（413/429/503/504/422）。"""
    return _error(exc.status_code, exc.code, exc.message, **exc.context)


def _not_found() -> HTTPException:
    """不存在与越权统一 404（不泄露资源存在性）。"""
    return _error(404, "STRATEGY_NOT_FOUND", "策略不存在或无权访问")


@router.post("/dry-run")
async def dry_run(payload: DryRunRequest, user: CurrentUser) -> dict[str, Any]:
    """显式运行检查：已保存版本或草稿二选一，投递给 strategy_validation worker。

    API 只做鉴权/快照读取/投递/等待/错误映射，不执行用户代码、不加沙箱权限。
    """
    saved = payload.strategy_id is not None or payload.version is not None
    if payload.sample_profile not in ("default", "minimal"):
        raise _error(
            422,
            "DRY_RUN_INPUT_INVALID",
            "sample_profile 只允许 default 或 minimal",
            path="/sample_profile",
        )
    has_draft = any(
        value is not None
        for value in (
            payload.mode,
            payload.plan,
            payload.ir,
            payload.source_code,
            payload.code,
            payload.params_schema,
            payload.params,
            payload.runtime_config,
        )
    )
    if saved and has_draft:
        raise _error(
            422,
            "DRY_RUN_INPUT_CONFLICT",
            "strategy_id/version 与草稿字段不能同时提交",
        )
    if saved and (payload.strategy_id is None or payload.version is None):
        raise _error(
            422,
            "DRY_RUN_INPUT_CONFLICT",
            "已保存版本必须同时提供 strategy_id 与 version",
        )
    try:
        if saved:
            snapshot = await load_version_snapshot_for_dry_run(
                str(payload.strategy_id),
                int(payload.version or 0),
                owner_id=user.id,
                is_admin=_admin(user),
            )
            dry_input = input_from_version_snapshot(snapshot, sample_profile=payload.sample_profile)
        else:
            mode = normalize_strategy_mode(payload.mode)
            if mode not in ("IR", "CODE"):
                raise _error(
                    422,
                    "DRY_RUN_INPUT_INVALID",
                    "草稿必须提供 mode=IR 或 mode=CODE",
                )
            dry_input = input_from_draft(
                mode=mode,
                plan=payload.plan,
                ir=payload.ir,
                source_code=payload.source_code,
                code=payload.code,
                params_schema=payload.params_schema,
                params=payload.params,
                runtime_config=payload.runtime_config,
                sample_profile=payload.sample_profile,
            )
        return await execute_dry_run(dry_input)
    except StrategyDryRunError as exc:
        raise _dry_run_error(exc) from exc
    except StrategyContractError as exc:
        raise _contract_error(exc) from exc
    except ValidationError as exc:
        raise _not_found() from exc


@router.post("")
async def create(payload: StrategyCreate, user: CurrentUser) -> dict[str, Any]:
    try:
        result = await create_strategy(
            name=payload.name,
            code=payload.code,
            template_key=payload.template_key,
            params_schema=payload.params_schema,
            universe=payload.universe,
            universe_policy=payload.universe_policy,
            params=payload.params,
            mode=payload.mode,
            plan=payload.plan,
            ir=payload.ir,
            source_code=payload.source_code,
            owner_id=user.id,
            is_admin=_admin(user),
            actor_name=user.username,
        )
    except StrategyContractError as exc:
        raise _contract_error(exc) from exc
    except StrategyContractViolation as exc:
        raise _contract_violation(exc) from exc
    except RiskConfigError as exc:
        raise _error(422, exc.code, exc.message, **exc.context) from exc
    except StrategyDryRunError as exc:
        raise _dry_run_error(exc) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    await record_audit("strategy.create", user.username, {"strategy_id": result["strategy_id"]})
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
        return {"strategies": await list_strategies(owner_id=user.id)}
    if owner_id is not None:
        if not await owner_exists(owner_id):
            raise _error(404, "OWNER_NOT_FOUND", "指定用户不存在")
        return {"strategies": await list_strategies(owner_id=owner_id)}
    if scope == "all":
        return {"strategies": await list_strategies(all_owners=True)}
    return {"strategies": await list_strategies(owner_id=user.id)}


@router.get("/instances")
async def instances(user: CurrentUser) -> dict[str, Any]:
    return {"instances": await list_instances(owner_id=user.id, is_admin=_admin(user))}


@router.post("/instances/{instance_id}/start")
async def start(instance_id: str, user: CurrentUser) -> dict[str, Any]:
    try:
        return await start_instance(
            instance_id,
            actor_id=user.id,
            actor_name=user.username,
            is_admin=_admin(user),
        )
    except StrategyDryRunError as exc:
        raise _dry_run_error(exc) from exc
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
    except StrategyContractError as exc:
        raise _contract_error(exc) from exc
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


@router.get("/instances/{instance_id}/events")
async def instance_events(
    instance_id: str,
    user: CurrentUser,
    symbol: str | None = None,
    event_type: Annotated[str | None, Query(alias="type")] = None,
    limit: int = 200,
    since_seq: int = 0,
) -> dict[str, Any]:
    """实例状态事件时间线（seq 升序；symbol/type/增量分页）。

    ``event_type`` 的查询参数名为 ``type``（UI 规格 §4 的筛选口径）；空结果返回
    ``{items: [], has_more: false, next_seq: since_seq}``，不返回 null。
    """
    if limit < 1:
        raise _error(422, "INVALID_LIMIT", "limit 必须为正")
    if since_seq < 0:
        raise _error(422, "INVALID_SINCE_SEQ", "since_seq 不能为负")
    try:
        return await list_instance_events(
            instance_id,
            symbol=symbol or None,
            event_type=event_type or None,
            limit=limit,
            since_seq=since_seq,
            owner_id=user.id,
            is_admin=_admin(user),
        )
    except ValidationError as exc:
        raise _not_found() from exc


@router.get("/instances/{instance_id}/resting-orders")
async def instance_resting_orders(
    instance_id: str,
    user: CurrentUser,
    symbol: str | None = None,
) -> dict[str, Any]:
    """当前活动 resting LIMIT 挂单（PENDING/EXECUTING/UNKNOWN）；只读 DB 权威表。"""
    try:
        return await list_instance_resting_orders(
            instance_id,
            symbol=symbol or None,
            owner_id=user.id,
            is_admin=_admin(user),
        )
    except ValidationError as exc:
        raise _not_found() from exc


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
    """R-24：常用策略模板元数据（不含 code；登录即可读）。"""
    return {"templates": list_template_payloads()}


@router.get("/{strategy_id}/instances/{instance_id}/state")
async def instance_state(
    strategy_id: str,
    instance_id: str,
    user: CurrentUser,
    symbol: str | None = None,
) -> dict[str, Any]:
    """实例运行监控当前态（每品种 phase/reason/持仓/更新时间）。

    未声明字段返回 ``null`` 且在该品种 ``declared`` 中给 ``false``；不伪造 0/空串。
    实例必须属于路径中的策略，越权与不存在统一 404（不泄露存在性）。
    """
    try:
        return await get_instance_state(
            instance_id,
            strategy_id=strategy_id,
            symbol=symbol or None,
            owner_id=user.id,
            is_admin=_admin(user),
        )
    except ValidationError as exc:
        raise _not_found() from exc


@router.post("/plan/validate")
async def validate_plan_endpoint(payload: PlanValidateRequest, _user: CurrentUser) -> dict[str, Any]:
    """校验 STRATEGY_PLAN v1；不写库。"""
    if payload.plan is None:
        raise _error(422, "PLAN_MISSING", "缺少 STRATEGY_PLAN", path="/plan")
    try:
        return validate_plan_payload(payload.plan, mode=payload.mode, entrypoints=payload.entrypoints)
    except StrategyContractViolation as exc:
        raise _contract_violation(exc) from exc


@router.post("/ir/validate")
async def validate_ir_endpoint(payload: IrValidateRequest, _user: CurrentUser) -> dict[str, Any]:
    """校验/编译 IR v1 并校验 PLAN 一致性；不写库。"""
    if payload.plan is None:
        raise _error(422, "PLAN_MISSING", "缺少 STRATEGY_PLAN", path="/plan")
    if payload.ir is None:
        raise _error(422, "IR_INVALID", "缺少 IR 本体", path="/ir")
    try:
        return validate_ir_payload(payload.plan, payload.ir, params_schema=payload.params_schema)
    except StrategyContractViolation as exc:
        raise _contract_violation(exc) from exc


@router.post("/ir/expand")
async def expand_ir_endpoint(payload: IrExpandRequest, _user: CurrentUser) -> dict[str, Any]:
    """预设展开只读预览；不写库。"""
    try:
        return expand_ir_payload(
            stage=payload.stage,
            universe=payload.universe,
            timeframes=payload.timeframes,
            params_schema=payload.params_schema,
        )
    except StrategyContractViolation as exc:
        raise _contract_violation(exc) from exc


@router.get("/{strategy_id}")
async def detail(strategy_id: str, user: CurrentUser) -> dict[str, Any]:
    try:
        return await get_strategy(strategy_id, owner_id=user.id, is_admin=_admin(user))
    except ValidationError as exc:
        raise _not_found() from exc


@router.post("/{strategy_id}/versions")
async def new_version(strategy_id: str, payload: VersionCreate, user: CurrentUser) -> dict[str, Any]:
    try:
        result = await add_version(
            strategy_id,
            code=payload.code,
            params_schema=payload.params_schema,
            params=payload.params,
            changelog=payload.changelog,
            mode=payload.mode,
            plan=payload.plan,
            ir=payload.ir,
            source_code=payload.source_code,
            owner_id=user.id,
            is_admin=_admin(user),
            actor_name=user.username,
        )
    except StrategyContractError as exc:
        raise _contract_error(exc) from exc
    except StrategyContractViolation as exc:
        raise _contract_violation(exc) from exc
    except RiskConfigError as exc:
        raise _error(422, exc.code, exc.message, **exc.context) from exc
    except StrategyDryRunError as exc:
        raise _dry_run_error(exc) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    await record_audit(
        "strategy.version",
        user.username,
        {"strategy_id": strategy_id, "version": len(result["versions"])},
    )
    return result


@router.put("/{strategy_id}/current-version")
async def switch_version(strategy_id: str, payload: VersionSwitch, user: CurrentUser) -> dict[str, Any]:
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
async def remove_version(strategy_id: str, version: int, user: CurrentUser) -> dict[str, Any]:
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
async def new_instance(strategy_id: str, payload: InstanceCreate, user: CurrentUser) -> dict[str, Any]:
    try:
        result = await create_instance(
            strategy_id,
            version=payload.version,
            subscriptions=payload.subscriptions,
            capital_slice=payload.capital_slice,
            owner_id=user.id,
            is_admin=_admin(user),
        )
    except StrategyContractError as exc:
        raise _contract_error(exc) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    await record_audit(
        "strategy.instance",
        user.username,
        {"strategy_id": strategy_id, "instance_id": result["instance_id"]},
    )
    return result


__all__ = ["router"]
