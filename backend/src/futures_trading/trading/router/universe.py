"""滚动品种范围（Rolling Universe）只读/预览 API 与实例跟踪名单接口。

路由只做鉴权、参数校验与 HTTP 状态码映射；业务在
``application.strategy.universe``。所有路由均经 api_dashboard 的
``Depends(get_current_user)`` 统一保护；universe/preview/snapshots 无
owner/account 维度（公共行情），实例接口按 owner/admin 过滤、越权=404。
"""

from __future__ import annotations

import re
from datetime import date
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from ...common.errors import ValidationError
from ..application.account import get_quota
from ..application.strategy.contract.schema import StrategyContractError
from ..application.strategy.universe import (
    catalog_payload,
    get_instance_universe,
    get_instance_universe_history,
    get_snapshot_detail,
    list_snapshots,
    preview_universe,
)
from ..domain.strategy_contract import StrategyContractViolation
from ..domain.universe import UniverseError
from .auth import CurrentUser

router = APIRouter(prefix="/api/universe", tags=["universe"])
# 实例级跟踪名单端点也由本模块承载（设计 §7 统一 router/universe.py）。
instance_router = APIRouter(prefix="/api/strategies", tags=["universe"])

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class UniversePreviewIn(BaseModel):
    """预览请求：auto policy + 可省略 as_of_trading_day（默认最新 finalized 日）。"""

    policy: dict[str, Any] | None = None
    as_of_trading_day: str | None = Field(default=None, max_length=32)


def _admin(user: object) -> bool:
    return str(getattr(user, "role", "")) == "admin"


def _error(status_code: int, code: str, message: str, **context: object) -> HTTPException:
    payload = dict(context)
    path = payload.pop("path", None)
    detail: dict[str, object] = {"code": code, "message": message, "context": payload}
    if path is not None:
        detail["path"] = path
    return HTTPException(status_code=status_code, detail=detail)


def _contract_violation(exc: StrategyContractViolation) -> HTTPException:
    return _error(exc.status_code, exc.code, exc.message, path=exc.path, **exc.context)


def _contract_error(exc: StrategyContractError) -> HTTPException:
    return _error(exc.status_code, exc.code, exc.message, **exc.context)


def _universe_error(exc: UniverseError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=exc.to_detail())


def _not_found_instance() -> HTTPException:
    return _error(404, "STRATEGY_NOT_FOUND", "策略实例不存在或无权访问")


def _snapshot_not_found() -> HTTPException:
    return _error(404, "UNIVERSE_SNAPSHOT_NOT_FOUND", "快照不存在或查询参数非法")


@router.get("/catalog")
async def universe_catalog(_user: CurrentUser) -> dict[str, Any]:
    """组枚举/默认 policy/边界/资格映射生效日与来源；不返回 default40。"""
    return catalog_payload()


@router.post("/preview")
async def universe_preview(payload: UniversePreviewIn, user: CurrentUser) -> dict[str, Any]:
    """严格参考名单预览：stored/computed、不落库、无账号维度。

    响应按当前用户的“单实例最大订阅品种数”配额截取前 N 个（管理员同样适用）；
    快照仍保存全量合格成员。
    """
    if payload.policy is None:
        raise _error(422, "UNIVERSE_POLICY_INVALID", "缺少自动跟踪 universe policy", path="/policy")
    try:
        quota = await get_quota(int(user.id))
        return await preview_universe(
            policy=payload.policy,
            as_of_trading_day=payload.as_of_trading_day,
            member_limit=max(0, int(quota["max_symbols_per_instance"])),
        )
    except StrategyContractViolation as exc:
        raise _contract_violation(exc) from exc
    except UniverseError as exc:
        raise _universe_error(exc) from exc
    except ValidationError as exc:
        raise _error(422, "VALIDATION_ERROR", str(exc)) from exc


@router.get("/snapshots")
async def universe_snapshots(
    _user: CurrentUser,
    policy_hash: str | None = Query(default=None, max_length=64),
    as_of: str | None = Query(default=None, max_length=32),
    limit: str | None = Query(default=None, max_length=8),
) -> dict[str, Any]:
    """快照历史列表；policy_hash/as_of 过滤，limit 1..200。"""
    resolved_limit = 50
    if limit is not None:
        try:
            resolved_limit = int(limit)
        except (TypeError, ValueError) as exc:
            raise _snapshot_not_found() from exc
        if resolved_limit < 1 or resolved_limit > 200:
            raise _snapshot_not_found()
    if policy_hash is not None and not _SHA256_RE.match(policy_hash):
        raise _snapshot_not_found()
    resolved_as_of: date | None = None
    if as_of is not None:
        try:
            resolved_as_of = date.fromisoformat(as_of.strip())
        except ValueError as exc:
            raise _snapshot_not_found() from exc
    return await list_snapshots(policy_hash=policy_hash, as_of=resolved_as_of, limit=resolved_limit)


@router.get("/snapshots/{snapshot_id}")
async def universe_snapshot_detail(snapshot_id: str, _user: CurrentUser) -> dict[str, Any]:
    """快照明细（items/bars/scores/exclusions）；非法/不存在 404。"""
    try:
        parsed = int(snapshot_id)
    except (TypeError, ValueError) as exc:
        raise _snapshot_not_found() from exc
    if parsed <= 0:
        raise _snapshot_not_found()
    detail = await get_snapshot_detail(parsed)
    if detail is None:
        raise _snapshot_not_found()
    return detail


@instance_router.get("/instances/{instance_id}/universe")
async def instance_universe(instance_id: str, user: CurrentUser) -> dict[str, Any]:
    """实例当前/待生效/仅平仓/已释放状态（只读 DB；auto 未初始化给一致 blocked 空态）。"""
    try:
        return await get_instance_universe(instance_id, owner_id=user.id, is_admin=_admin(user))
    except StrategyContractError as exc:
        raise _contract_error(exc) from exc
    except UniverseError as exc:
        raise _universe_error(exc) from exc
    except ValidationError as exc:
        raise _not_found_instance() from exc


@instance_router.get("/instances/{instance_id}/universe/history")
async def instance_universe_history(
    instance_id: str,
    user: CurrentUser,
    limit: int = Query(default=50, ge=1, le=200),
) -> dict[str, Any]:
    """实例 applications/releases 状态流水（owner/admin）。"""
    try:
        return await get_instance_universe_history(
            instance_id,
            limit=limit,
            owner_id=user.id,
            is_admin=_admin(user),
        )
    except StrategyContractError as exc:
        raise _contract_error(exc) from exc
    except UniverseError as exc:
        raise _universe_error(exc) from exc
    except ValidationError as exc:
        raise _not_found_instance() from exc


__all__ = ["instance_router", "router"]
