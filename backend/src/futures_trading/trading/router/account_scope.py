"""交易账号列表的归属范围解析（P2-01）。

默认口径：任何角色（含管理员）只看**自己**的交易账号；只有显式
``account_id`` / ``owner_id`` 参数才扩到他人，``aggregate=true`` 才请求
跨 owner 全量。普通用户传 ``owner_id``/``aggregate`` 一律 403，不静默降级
（避免前端误以为筛选生效）。

返回 ``account_ids=None`` 仅出现在显式 aggregate 场景——管理员身份本身
不再隐含全量视图。本模块只做归属解析与 HTTP 状态码映射，不承载业务查询。
"""

from __future__ import annotations

from typing import Any

from fastapi import HTTPException

from ..application.account_service import AccountService
from ..infrastructure.persistence.database import database
from ..infrastructure.persistence.models import TradeAccount
from .auth import CurrentUser


async def _account_ids_for_owner(owner_id: int) -> list[int]:
    rows = await AccountService().list_accounts(owner_id=owner_id, is_admin=False)
    return [int(row["id"]) for row in rows]


async def resolve_account_scope(
    user: CurrentUser,
    *,
    account_id: int | None = None,
    owner_id: int | None = None,
    aggregate: bool = False,
    db: Any | None = None,
) -> dict[str, Any]:
    """解析列表归属范围 → ``{account_ids, account_id, owner_id, scope, aggregate}``。

    - 默认（无参数）：``account_ids`` = 当前用户自有账号，``scope=self``
    - 显式 ``account_id``：单账号，``scope=account``（普通用户越权 404）
    - 显式 ``owner_id``：该 owner 的账号，``scope=owner``（仅管理员）
    - 显式 ``aggregate``：不过滤，``scope=aggregate``（仅管理员；与上述互斥）

    ``db`` 允许调用方传入自己的 ``Database``（路由模块级变量，测试会
    monkeypatch 它）；省略则用本模块导入的全局 ``database``。
    """
    is_admin = bool(getattr(user, "role", None) == "admin")
    user_id = int(user.id) if getattr(user, "id", None) is not None else None
    if not is_admin and (owner_id is not None or aggregate):
        raise HTTPException(
            status_code=403, detail="普通用户不能跨交易账号或全量查看交易数据"
        )
    if aggregate and (account_id is not None or owner_id is not None):
        raise HTTPException(
            status_code=422,
            detail="aggregate 不能与 account_id/owner_id 同时使用",
        )
    if aggregate:
        return {
            "account_ids": None,
            "account_id": None,
            "owner_id": None,
            "scope": "aggregate",
            "aggregate": True,
        }
    if account_id is not None:
        if is_admin:
            session_factory = db or database
            async with session_factory.session() as session:
                row = await session.get(TradeAccount, int(account_id))
            if row is None:
                raise HTTPException(
                    status_code=404, detail=f"交易账号 {account_id} 不存在"
                )
            scope_owner = int(row.owner_id) if row.owner_id is not None else None
        else:
            if user_id is None or int(account_id) not in await _account_ids_for_owner(
                user_id
            ):
                # 不区分“不存在/他人账号”，避免泄露账号归属。
                raise HTTPException(
                    status_code=404, detail=f"交易账号 {account_id} 不存在"
                )
            scope_owner = user_id
        return {
            "account_ids": [int(account_id)],
            "account_id": int(account_id),
            "owner_id": scope_owner,
            "scope": "account",
            "aggregate": False,
        }
    target_owner = int(owner_id) if owner_id is not None else user_id
    account_ids = (
        await _account_ids_for_owner(target_owner) if target_owner is not None else []
    )
    return {
        "account_ids": account_ids,
        "account_id": None,
        "owner_id": target_owner,
        "scope": "owner" if owner_id is not None else "self",
        "aggregate": False,
    }
