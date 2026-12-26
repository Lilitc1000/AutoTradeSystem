"""账号域 kernel 端口与跨域契约。

account 位于目标层序的低层，禁止 import execution / strategy 的 application
实现。本模块定义 account 唯一可依赖的端口、DTO 与跨域状态/原因常量：

- ``RetainedProbePort``：运行态判定所需的柜台持仓快照与“未完成减仓 intent”
  摘要；execution/strategy 侧实现通过组合根注入。
- ``AccountSummaryReadPort``：账号切换预检使用的成交/持仓摘要。
- ``AccountLifecyclePort``：切换/删除账号、禁用用户时对策略实例/intent 的
  写操作；由 strategy 实现经组合根注入。
- ``ActiveAccountCredentialPort`` / ``AccountCredential``：CTP 适配层读取
  激活账号凭证的 kernel 契约（替代直接 import ``AccountService``）。

本模块不 import 任何 application/infrastructure 实现，行为常量原样迁移并被
原 strategy 模块 re-export，保证单一来源。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

# ---- 跨域状态集合（原 strategy_instance_query / strategy_intent_service） ----

ACTIVE_INSTANCE_STATUSES = ("STARTING", "RECOVERING", "RUNNING")
DRAINING_STATUS = "DRAINING"
ONLINE_INSTANCE_STATUSES = (*ACTIVE_INSTANCE_STATUSES, DRAINING_STATUS)
INTENT_ACTIVE_STATUSES = ("PENDING", "EXECUTING", "UNKNOWN")

# ---- 跨域原因码/文案（原 strategy_intent_service / strategy_instance_lifecycle） ----

CANCEL_INSTANCE_STOPPED = "实例已停止"
CANCEL_USER_DISABLED = "用户已禁用"
CANCEL_LIVE_DISABLED = "实盘权限已撤销"
CANCEL_ACCOUNT_INACTIVE = "交易账号已停用/切换"
CANCEL_ACCOUNT_RETAINED_OPEN = "交易账号已切换，未执行的开仓意图不执行"

PERMISSION_REVOKED_RULE = "PERMISSION_REVOKED"
PERMISSION_USER_DISABLED = "用户已被管理员禁用"
PERMISSION_LIVE_DISABLED = "实盘权限已关闭"
PERMISSION_OWNER_MISSING = "实例缺少有效归属用户"
PERMISSION_USER_DELETED = "用户已被删除"
PERMISSION_ACCOUNT_ENV_UNKNOWN = "账号环境未知，已按实盘处理且实盘权限已关闭"


@dataclass(frozen=True)
class BrokerPositionProbeResult:
    """柜台持仓快照摘要：确认有敞口的账号 + 快照是否完整覆盖。"""

    hit_ids: frozenset[int]
    complete: bool


@dataclass(frozen=True)
class AccountCredential:
    """激活交易账号凭证（仅 CTP 适配层构造连接使用，禁止打印/审计）。"""

    account_id: int
    owner_id: int | None
    environment: str
    ctp_session_profile: str
    broker_id: str
    user_id: str
    password: str
    app_id: str
    auth_code: str
    md_front: str
    trade_front: str


@runtime_checkable
class RetainedProbePort(Protocol):
    """运行态判定端口：柜台持仓快照 + 未完成减仓 intent。"""

    async def broker_position_probe(self, account_ids: Sequence[int]) -> BrokerPositionProbeResult:
        """读取柜台持仓快照，返回 ``Position > 0`` 的账号及快照完整性。"""
        ...

    async def pending_close_intent_ids(self, account_ids: Sequence[int]) -> set[int]:
        """返回存在活动 CLOSE intent 且实例在线的账号集合。"""
        ...


@runtime_checkable
class AccountSummaryReadPort(Protocol):
    """账号摘要/预检端口：成交、持仓与活动 intent 计数。"""

    async def broker_position_count(self, account_id: int) -> tuple[bool, int]:
        """按柜台快照统计 ``Position > 0`` 的持仓行数。"""
        ...

    async def local_position_count(self, session: Any, account_id: int) -> tuple[bool, int]:
        """按本地成交账号级投影统计当前持仓行数。"""
        ...

    async def active_intent_count(self, session: Any, account_id: int) -> tuple[bool, int]:
        """统计账号活动 intent 数（PENDING/EXECUTING/UNKNOWN）。"""
        ...


@runtime_checkable
class AccountLifecyclePort(Protocol):
    """账号/用户生命周期所需的 strategy 写操作端口。"""

    async def cancel_intents_for_instance_in_session(
        self,
        session: Any,
        instance_id: str,
        *,
        reason: str = CANCEL_INSTANCE_STOPPED,
        actor: str = "system",
    ) -> list[dict[str, Any]]:
        """同事务取消实例全部活动 intent。"""
        ...

    async def cancel_intents_for_account_in_session(
        self,
        session: Any,
        account_id: int,
        *,
        reason: str = CANCEL_ACCOUNT_INACTIVE,
        actor: str = "system",
    ) -> list[dict[str, Any]]:
        """同事务取消账号全部活动 intent。"""
        ...

    async def cancel_open_intents_for_account(
        self,
        account_id: int,
        *,
        reason: str = CANCEL_ACCOUNT_RETAINED_OPEN,
        actor: str = "system",
    ) -> list[dict[str, Any]]:
        """独立事务取消切换后旧账号未执行的 OPEN intent。"""
        ...

    async def cancel_intents_for_owner(
        self,
        owner_id: int,
        *,
        reason: str,
        live_only: bool = False,
        actor: str = "system",
        session: Any | None = None,
    ) -> list[dict[str, Any]]:
        """取消 owner 名下实例的活动 intent（可复用调用方事务）。"""
        ...

    async def stop_instances_by_owner(
        self,
        owner_id: int | None,
        *,
        reason: str,
        last_error: str,
        live_only: bool = False,
        actor: str = "system",
        session: Any | None = None,
    ) -> list[str]:
        """按 owner 批量停止活动实例（可复用调用方事务）。"""
        ...

    async def seed_default_strategy(
        self,
        session: Any,
        user: Any,
        *,
        actor_name: str = "system",
    ) -> dict[str, Any] | None:
        """在用户创建事务内创建新用户默认策略（普通 CODE）。"""
        ...


@runtime_checkable
class ActiveAccountCredentialPort(Protocol):
    """激活账号凭证端口（CTP 适配层唯一依赖）。"""

    async def active_credentials(self) -> Sequence[AccountCredential]:
        """返回全部激活账号凭证；无激活账号返回空序列。"""
        ...


__all__ = [
    "ACTIVE_INSTANCE_STATUSES",
    "CANCEL_ACCOUNT_INACTIVE",
    "CANCEL_ACCOUNT_RETAINED_OPEN",
    "CANCEL_INSTANCE_STOPPED",
    "CANCEL_LIVE_DISABLED",
    "CANCEL_USER_DISABLED",
    "DRAINING_STATUS",
    "INTENT_ACTIVE_STATUSES",
    "ONLINE_INSTANCE_STATUSES",
    "PERMISSION_ACCOUNT_ENV_UNKNOWN",
    "PERMISSION_LIVE_DISABLED",
    "PERMISSION_OWNER_MISSING",
    "PERMISSION_REVOKED_RULE",
    "PERMISSION_USER_DELETED",
    "PERMISSION_USER_DISABLED",
    "AccountCredential",
    "AccountLifecyclePort",
    "AccountSummaryReadPort",
    "ActiveAccountCredentialPort",
    "BrokerPositionProbeResult",
    "RetainedProbePort",
]
