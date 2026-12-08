"""交易账号 API（M3-e1）：CRUD + 激活 + 连接测试。

安全：列表/详情**永不返回密文或明文密码**（_to_view 脱敏）；
连接测试走一次性 td worker（与生产同路径）。

F-115：CTP 字段（含 password/auth_code）的必填/长度校验统一由 service
承接——Pydantic 错误条目自带 ``input``，FastAPI 默认 422 会回显提交值。
本模块的入参模型只做类型与 DB 列长约束，不含敏感字段的长度校验。
"""

from __future__ import annotations

import logging
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.exc import IntegrityError

from ...common.errors import ValidationError
from ..application.account import (
    GLOBAL_SCOPE_ADMIN_ONLY,
    AccountCapacityError,
    AccountEnvironmentLockedError,
    AccountRuntimeUnavailableError,
    AccountService,
    AccountWriteScopeError,
    ActiveInstancesRunningError,
    WriteScope,
    record_account_write_denied,
)
from ..composition.account_adapters import (
    ExecutionAccountSummary,
    StrategyAccountLifecycle,
)
from ..infrastructure.messaging.bus import MessageBus
from .account_scope import resolve_write_scope
from .auth import CurrentUser

router = APIRouter(prefix="/api/accounts", tags=["accounts"])

logger = logging.getLogger(__name__)

_service: AccountService = AccountService(
    summary=ExecutionAccountSummary(),
    lifecycle=StrategyAccountLifecycle(),
)

# 拒绝审计原因码：KeyError 既可能是账号不存在，也可能是普通用户越权
# （service 按 404 口径合并处理，不泄露账号归属）。
ACCOUNT_DENIED_NOT_FOUND = "ACCOUNT_NOT_FOUND_OR_FORBIDDEN"
# 防御性兜底：resolve_write_scope 若抛出无 code 的 HTTPException 仍可审计。
WRITE_SCOPE_DENIED = "WRITE_SCOPE_DENIED"


async def _audit_request(request: Request) -> Request:
    """把 Request 显式做成依赖，供拒绝审计记录 method/path。

    路由被测试/脚本直接调用时不必构造 Request，默认 None 即可。
    """
    return request


AuditRequest = Annotated[Request | None, Depends(_audit_request)]

_EnvironmentChoice = Literal["LIVE", "SIM"]
_SessionProfileChoice = Literal["STANDARD", "SIMNOW_7X24", "DAY_ONLY"]


def _normalize_choice(value: Any) -> Any:
    """大小写/空白归一化；保留 None 供 PATCH 表示“不修改”。"""
    if isinstance(value, str):
        return value.strip().upper()
    return value


class AccountIn(BaseModel):
    # 只保留 DB 列长约束；必填/空值/CTP 字节长度由 AccountService 统一校验。
    name: str = Field(max_length=64)
    broker_id: str = Field(default="9999")
    # B-014：省略 → UNKNOWN（出口按 LIVE fail-closed）；只有显式 SIM 才放宽。
    environment: _EnvironmentChoice | None = Field(
        default=None, description="账号环境：LIVE/SIM；省略表示未分类（按实盘校验）"
    )
    # F80-D：账号级 CTP 服务窗口（行情/交易共用）；省略默认 STANDARD。
    ctp_session_profile: _SessionProfileChoice = Field(
        default="STANDARD", description="CTP 服务窗口：STANDARD / SIMNOW_7X24 / DAY_ONLY"
    )
    user_id: str
    password: str = Field(description="交易密码（加密存储，不回显）")
    # 认证开关默认 true（SimNow 等看穿式认证柜台）；NSight 等柜台显式传 false。
    # 是否必填由 service 按开关校验，Pydantic 只做类型约束（避免回显提交值）。
    auth_required: bool = Field(
        default=True,
        description="认证开关：true 时 AppID/AuthCode 必填；false 时允许为空",
    )
    auth_code: str | None = Field(
        default=None,
        description="看穿式 auth code（auth_required=true 时必填，加密存储，不回显）",
    )
    app_id: str | None = Field(
        default=None,
        description="应用标识（auth_required=true 时必填；缺省用 SimNow 默认值）",
    )
    md_front: str = Field(max_length=128)
    trade_front: str = Field(max_length=128)

    @field_validator("environment", mode="before")
    @classmethod
    def _normalize_environment(cls, value: Any) -> Any:
        return _normalize_choice(value)

    @field_validator("ctp_session_profile", mode="before")
    @classmethod
    def _normalize_ctp_session_profile(cls, value: Any) -> Any:
        return _normalize_choice(value)


class ActivateIn(BaseModel):
    # B-016：默认拒绝切换（有活动实例时 409）；显式 true 才“停实例→切 active”。
    stop_instances: bool = Field(
        default=False, description="有活动策略实例时是否先停止并取消待执行信号"
    )


class EnvironmentCorrectIn(BaseModel):
    environment: _EnvironmentChoice = Field(description="纠正后的账号环境：LIVE/SIM")

    @field_validator("environment", mode="before")
    @classmethod
    def _normalize_environment(cls, value: Any) -> Any:
        return _normalize_choice(value)


class AccountPatch(BaseModel):
    # 只做类型约束；显式传入的必填字段 strip 后为空、DB 列长（name 64 /
    # md_front、trade_front 128 字符）与 CTP 字节超长均由 AccountService
    # 拒绝（避免 Pydantic 422 回显提交值）。
    name: str | None = None
    broker_id: str | None = None
    # 保留字段仅用于识别旧客户端并给出明确拒绝；普通 PATCH 不允许修改环境。
    environment: _EnvironmentChoice | None = Field(
        default=None, description="不可通过普通编辑修改；请使用管理员环境纠正接口"
    )
    # F80-D：仅影响 CTP 建连窗口，可随账号编辑修改；非法值由 Pydantic 422。
    ctp_session_profile: _SessionProfileChoice | None = Field(
        default=None, description="CTP 服务窗口：STANDARD / SIMNOW_7X24 / DAY_ONLY"
    )
    user_id: str | None = None
    password: str | None = None
    auth_required: bool | None = Field(
        default=None,
        description="认证开关：true 时 AppID/AuthCode 必填；false 时允许为空",
    )
    auth_code: str | None = None
    app_id: str | None = None
    md_front: str | None = None
    trade_front: str | None = None

    @field_validator("environment", mode="before")
    @classmethod
    def _normalize_environment(cls, value: Any) -> Any:
        return _normalize_choice(value)

    @field_validator("ctp_session_profile", mode="before")
    @classmethod
    def _normalize_ctp_session_profile(cls, value: Any) -> Any:
        return _normalize_choice(value)


def _not_found(exc: KeyError) -> HTTPException:
    return HTTPException(status_code=404, detail=str(exc))


def _scope_denied(exc: AccountWriteScopeError) -> HTTPException:
    """写 scope 拒绝 → 403（detail 带稳定错误码，前端/脚本可判定）。"""
    return HTTPException(
        status_code=403, detail={"code": exc.code, "message": str(exc)}
    )


async def _write_denied_audit(
    *,
    scope: WriteScope | None,
    account_id: int,
    reason: str,
    operation: str,
    request: Request | None = None,
) -> None:
    """B3.5：拒绝请求尽力写 ``account.write_denied``，失败只告警。

    拒绝审计是旁路：任何失败都不得把原 403/404/422 变成 5xx，也不得影响
    业务回滚。只记录路由 method/path（不含 query/payload），不落请求凭证。
    """
    try:
        await record_account_write_denied(
            scope=scope,
            account_id=account_id,
            reason=reason,
            operation=operation,
            method=request.method if request is not None else None,
            path=request.url.path if request is not None else None,
        )
    except Exception as exc:  # noqa: BLE001 - 拒绝审计失败不得改变 403/404/422
        logger.warning(
            "账号写拒绝审计失败（不影响响应） account=%s operation=%s：%s",
            account_id,
            operation,
            exc,
        )


def _audit_scope_for(user: CurrentUser, owner_id: int | None) -> WriteScope:
    """scope 解析失败时构造仅用于归因的 self scope（不参与业务判定）。"""
    actor_id = int(user.id) if getattr(user, "id", None) is not None else None
    return WriteScope(
        mode="self",
        actor_id=actor_id,
        actor_role=str(getattr(user, "role", "") or ""),
        view_owner_id=owner_id,
    )


def _http_error_code(exc: HTTPException) -> str:
    """从路由层 HTTPException.detail 提取稳定错误码（无则兜底）。"""
    detail = exc.detail
    if isinstance(detail, dict):
        code = detail.get("code")
        if isinstance(code, str):
            return code
    return WRITE_SCOPE_DENIED


async def _resolve_write_scope_audited(
    user: CurrentUser,
    *,
    owner_id: int | None,
    scope: str | None,
    account_id: int,
    operation: str,
    request: Request | None,
) -> WriteScope:
    """解析写作用域；普通用户越权 403 / 参数冲突 422 也尽力写拒绝审计。"""
    try:
        return resolve_write_scope(user, owner_id=owner_id, scope=scope)
    except HTTPException as exc:
        await _write_denied_audit(
            scope=_audit_scope_for(user, owner_id),
            account_id=account_id,
            reason=_http_error_code(exc),
            operation=operation,
            request=request,
        )
        raise


def _is_admin(user: CurrentUser) -> bool:
    return user.role == "admin"


@router.get("")
async def list_accounts(
    user: CurrentUser,
    # 不用 Query(...)：路由被测试直接调用时默认值必须是真正的 None。
    owner_id: int | None = None,
) -> dict[str, Any]:
    """交易账号列表（P2-01）：默认只看自己的账号；管理员显式 owner_id 才看他人。

    返回 ``owner_id``/``owner_name``/``scope`` 作为筛选上下文；普通用户传
    ``owner_id`` 一律 403（不静默忽略，避免误以为筛选生效）。
    """
    if owner_id is not None and not _is_admin(user):
        raise HTTPException(status_code=403, detail="仅管理员可按 owner_id 查看他人交易账号")
    target_owner = owner_id if owner_id is not None else getattr(user, "id", None)
    if target_owner is None:
        # 测试替身用户可能无主键：返回空范围，绝不放大成全量。
        return {"accounts": [], "owner_id": None, "owner_name": None, "scope": "self"}
    owner_name = await _service.get_owner_name(int(target_owner))
    if owner_id is not None and owner_name is None:
        raise HTTPException(status_code=404, detail=f"用户 {owner_id} 不存在")
    return {
        "accounts": await _service.list_accounts(
            owner_id=user.id,
            is_admin=_is_admin(user),
            owner_filter=int(target_owner),
        ),
        "owner_id": int(target_owner),
        "owner_name": owner_name,
        "scope": "owner" if owner_id is not None else "self",
    }


@router.post("")
async def create_account(payload: AccountIn, user: CurrentUser) -> dict[str, Any]:
    try:
        created: dict[str, Any] = await _service.create_account(
            payload.model_dump(), owner_id=user.id, actor=user.username
        )
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except IntegrityError as exc:
        raise HTTPException(
            status_code=409,
            detail="该 BrokerID / 资金账号 / 交易前置已存在；同一资金账号可用不同交易前置保存多套环境",
        ) from exc
    return created


@router.put("/{account_id}")
async def update_account(
    account_id: int,
    payload: AccountPatch,
    user: CurrentUser,
    owner_id: int | None = None,
    scope: str | None = None,
    request: AuditRequest = None,
) -> dict[str, Any]:
    """编辑账号（B3-C）：默认只能写本人；他人视图/跨 owner 写 fail-closed。"""
    write_scope = await _resolve_write_scope_audited(
        user,
        owner_id=owner_id,
        scope=scope,
        account_id=account_id,
        operation="update",
        request=request,
    )
    try:
        updated: dict[str, Any] = await _service.update_account(
            account_id,
            payload.model_dump(exclude_unset=True),
            scope=write_scope,
        )
        return updated
    except KeyError as exc:
        await _write_denied_audit(
            scope=write_scope,
            account_id=account_id,
            reason=ACCOUNT_DENIED_NOT_FOUND,
            operation="update",
            request=request,
        )
        raise _not_found(exc) from exc
    except AccountWriteScopeError as exc:
        await _write_denied_audit(
            scope=write_scope,
            account_id=account_id,
            reason=exc.code,
            operation="update",
            request=request,
        )
        raise _scope_denied(exc) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except IntegrityError as exc:
        raise HTTPException(
            status_code=409,
            detail="修改后的账号与已有账号冲突（BrokerID / 资金账号 / 交易前置重复）",
        ) from exc


@router.patch("/{account_id}/environment")
async def correct_environment(
    account_id: int,
    payload: EnvironmentCorrectIn,
    user: CurrentUser,
    owner_id: int | None = None,
    scope: str | None = None,
    request: AuditRequest = None,
) -> dict[str, Any]:
    """管理员纠正账号环境；有绑定实例（任何状态）时 409。

    B3-C：仍仅管理员；`owner_id` 视图只读，跨 owner 需显式 `scope=global`。
    """
    write_scope = await _resolve_write_scope_audited(
        user,
        owner_id=owner_id,
        scope=scope,
        account_id=account_id,
        operation="environment",
        request=request,
    )
    if not write_scope.is_admin:
        await _write_denied_audit(
            scope=write_scope,
            account_id=account_id,
            reason=GLOBAL_SCOPE_ADMIN_ONLY,
            operation="environment",
            request=request,
        )
        raise HTTPException(
            status_code=403,
            detail={
                "code": GLOBAL_SCOPE_ADMIN_ONLY,
                "message": "仅管理员可纠正账号环境",
            },
        )
    try:
        return await _service.correct_environment(
            account_id,
            payload.environment,
            scope=write_scope,
            actor=user.username,
        )
    except KeyError as exc:
        await _write_denied_audit(
            scope=write_scope,
            account_id=account_id,
            reason=ACCOUNT_DENIED_NOT_FOUND,
            operation="environment",
            request=request,
        )
        raise _not_found(exc) from exc
    except AccountWriteScopeError as exc:
        await _write_denied_audit(
            scope=write_scope,
            account_id=account_id,
            reason=exc.code,
            operation="environment",
            request=request,
        )
        raise _scope_denied(exc) from exc
    except AccountEnvironmentLockedError as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "message": str(exc),
                "account_id": exc.account_id,
                "instance_count": exc.instance_count,
            },
        ) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.delete("/{account_id}")
async def delete_account(
    account_id: int,
    user: CurrentUser,
    owner_id: int | None = None,
    scope: str | None = None,
    request: AuditRequest = None,
) -> dict[str, Any]:
    """删除账号（B3-C）：默认只能删本人；跨 owner 需 admin + scope=global。"""
    write_scope = await _resolve_write_scope_audited(
        user,
        owner_id=owner_id,
        scope=scope,
        account_id=account_id,
        operation="delete",
        request=request,
    )
    try:
        await _service.delete_account(account_id, scope=write_scope)
    except KeyError as exc:
        await _write_denied_audit(
            scope=write_scope,
            account_id=account_id,
            reason=ACCOUNT_DENIED_NOT_FOUND,
            operation="delete",
            request=request,
        )
        raise _not_found(exc) from exc
    except AccountWriteScopeError as exc:
        await _write_denied_audit(
            scope=write_scope,
            account_id=account_id,
            reason=exc.code,
            operation="delete",
            request=request,
        )
        raise _scope_denied(exc) from exc
    return {"deleted": account_id}


@router.get("/{account_id}/switch-preflight")
async def switch_preflight(account_id: int, user: CurrentUser) -> dict[str, Any]:
    """只读切换预检：活动实例数 + 旧账号持仓/挂单数（D-16-5=A）。"""
    try:
        return await _service.switch_preflight(
            account_id, owner_id=user.id, is_admin=_is_admin(user)
        )
    except KeyError as exc:
        raise _not_found(exc) from exc


@router.post("/{account_id}/activate")
async def activate_account(
    account_id: int,
    user: CurrentUser,
    payload: ActivateIn | None = None,
    owner_id: int | None = None,
    scope: str | None = None,
    request: AuditRequest = None,
) -> dict[str, Any]:
    """设为该用户激活账号；有活动实例时默认 409，显式 stop_instances 才切换。

    B3-C：admin 设他人账号为激活同样需显式 `scope=global`；预检/容量/取消
    PENDING 均按目标账号 owner 执行（不切到 actor 自己的 owner）。
    """
    write_scope = await _resolve_write_scope_audited(
        user,
        owner_id=owner_id,
        scope=scope,
        account_id=account_id,
        operation="activate",
        request=request,
    )
    try:
        activated: dict[str, Any] = await _service.activate(
            account_id,
            scope=write_scope,
            stop_instances=bool(payload and payload.stop_instances),
            actor=user.username,
        )
    except KeyError as exc:
        await _write_denied_audit(
            scope=write_scope,
            account_id=account_id,
            reason=ACCOUNT_DENIED_NOT_FOUND,
            operation="activate",
            request=request,
        )
        raise _not_found(exc) from exc
    except AccountWriteScopeError as exc:
        await _write_denied_audit(
            scope=write_scope,
            account_id=account_id,
            reason=exc.code,
            operation="activate",
            request=request,
        )
        raise _scope_denied(exc) from exc
    except ActiveInstancesRunningError as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "message": str(exc),
                "active_instance_ids": exc.instance_ids,
            },
        ) from exc
    except AccountCapacityError as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "message": str(exc),
                "projected_md_sessions": exc.projected,
                "max_accounts": exc.max_accounts,
                "blocked_reason": "MD_CAPACITY",
            },
        ) from exc
    except AccountRuntimeUnavailableError as exc:
        raise HTTPException(
            status_code=422,
            detail={"message": str(exc), "blocked_reason": "UNKNOWN"},
        ) from exc
    if not activated.get("changed"):
        # 目标已是 active：幂等返回，不重复广播（避免“无切换却停实例/断线重连”）。
        return activated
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
async def test_account(
    account_id: int,
    user: CurrentUser,
    owner_id: int | None = None,
    scope: str | None = None,
    request: AuditRequest = None,
) -> dict[str, Any]:
    """连接测试（同步等待 worker 就绪，约 5-25 秒）。

    B3-C：test 会起 worker 并写 `last_test_*`，按写操作校验 scope。
    """
    write_scope = await _resolve_write_scope_audited(
        user,
        owner_id=owner_id,
        scope=scope,
        account_id=account_id,
        operation="test",
        request=request,
    )
    try:
        result: dict[str, Any] = await _service.test_connection(
            account_id, scope=write_scope
        )
        return result
    except KeyError as exc:
        await _write_denied_audit(
            scope=write_scope,
            account_id=account_id,
            reason=ACCOUNT_DENIED_NOT_FOUND,
            operation="test",
            request=request,
        )
        raise _not_found(exc) from exc
    except AccountWriteScopeError as exc:
        await _write_denied_audit(
            scope=write_scope,
            account_id=account_id,
            reason=exc.code,
            operation="test",
            request=request,
        )
        raise _scope_denied(exc) from exc
    except ValidationError as exc:
        # 历史数据可能已有超长字段：明确 422，不能把配置问题变成 500。
        raise HTTPException(status_code=422, detail=str(exc)) from exc
