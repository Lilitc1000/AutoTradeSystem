"""交易账号写操作 owner scope（B3-C）：默认只能写本人账号。

HTTP 写接口的 scope 来源是 query（与读接口 ``owner_id`` 同源）：
``owner_id`` 表示当前查看的 owner 视图，``scope=global`` 表示显式全局
管理员写入。本模块只表达“谁能在什么范围写”，不承载事务、锁与审计。

不变量（与设计页 INV-B3C-02/03/04/08 对齐）：
- 无显式 scope：只允许写 ``owner_id == actor_id`` 的账号；
- 显式 ``owner_id``：表示当前处于该 owner 的查看视图；仅当视图就是 actor
  本人（``owner_id == actor_id``）且目标账号也属于该 owner 时可写，
  他人视图（含 admin）一律 403；
- ``scope=global``：仅 admin 可跨 owner 写；普通用户一律 403；
- ``owner_id IS NULL`` 的历史账号：只能由 ``scope=global`` 的 admin 写；
- 普通用户越权沿用 404（``KeyError``），不泄露账号归属。

``WriteScope`` 为 ``None`` 仅用于进程内部系统调用（如创建账号后的自动激活），
HTTP 路由必须显式解析后传入，禁止把 None 当作“管理员放行”使用。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

# 错误码（API detail.code 与测试断言共用，保持英文）。
READ_ONLY_OWNER_SCOPE = "READ_ONLY_OWNER_SCOPE"
CROSS_OWNER_SCOPE_REQUIRED = "CROSS_OWNER_SCOPE_REQUIRED"
GLOBAL_SCOPE_ADMIN_ONLY = "GLOBAL_SCOPE_ADMIN_ONLY"
SCOPE_CONFLICT = "SCOPE_CONFLICT"

WriteScopeMode = Literal["self", "global"]


class AccountWriteScopeError(PermissionError):
    """账号写操作被 owner scope 拒绝（HTTP 403）。

    ``code`` 是稳定的机器可读错误码；``message`` 面向用户，不含凭证。
    """

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


@dataclass(frozen=True)
class WriteScope:
    """账号写操作的作用域（self / global）。

    - ``mode="self"``：``view_owner_id`` 为空时只写 ``actor_id`` 自己的账号；
      非空时表示当前处于该 owner 的查看视图——仅当
      ``view_owner_id == actor_id`` 且目标账号也属于该 owner 时允许写
      （``owner_id=自己`` 可写自己的账号），他人视图（含 admin）一律 403；
    - ``mode="global"``：仅 admin，跨 owner 写；与 ``view_owner_id`` 互斥。
    """

    mode: WriteScopeMode
    actor_id: int | None
    actor_role: str
    view_owner_id: int | None = None

    def __post_init__(self) -> None:
        if self.mode == "global" and self.view_owner_id is not None:
            raise ValueError("scope=global 不能与 owner_id 同时使用")
        if self.mode == "global" and not self.is_admin:
            raise ValueError("scope=global 仅管理员可用")

    @property
    def is_admin(self) -> bool:
        """当前 actor 是否为管理员（只信服务端会话角色，不信客户端参数）。"""
        return self.actor_role == "admin"

    def ensure_can_write(self, target_owner_id: int | None, *, account_id: int) -> None:
        """校验能否写目标账号；拒绝抛 ``AccountWriteScopeError``/``KeyError``。

        - 显式 owner 视图：目标必须属于该视图且视图就是 actor 本人，否则
          ``READ_ONLY_OWNER_SCOPE``（admin 在他人视图同样不能写）；
        - self：普通用户越权抛 ``KeyError``（路由映射 404）；admin 无
          ``scope=global`` 写他人/NULL 账号抛 ``CROSS_OWNER_SCOPE_REQUIRED``。
        """
        if self.mode == "global":
            if not self.is_admin:
                raise AccountWriteScopeError(
                    GLOBAL_SCOPE_ADMIN_ONLY, "仅管理员可使用全局写入范围"
                )
            return
        if self.view_owner_id is not None:
            if (
                self.view_owner_id != self.actor_id
                or target_owner_id != self.view_owner_id
            ):
                raise AccountWriteScopeError(
                    READ_ONLY_OWNER_SCOPE,
                    f"当前处于用户 {self.view_owner_id} 的只读视图，"
                    "账号写操作已禁用；如需全局运维请显式使用 scope=global",
                )
            return
        if target_owner_id is None or target_owner_id != self.actor_id:
            if self.is_admin:
                raise AccountWriteScopeError(
                    CROSS_OWNER_SCOPE_REQUIRED,
                    "管理员写入他人账号需显式使用 scope=global",
                )
            raise KeyError(f"账号不存在: {account_id}")
