"""策略实盘账号绑定：启动绑定解析与运行期 retained 校验（B-016/W-MA-D）。

fail-closed 口径不变：启动缺绑定拒绝；运行期绑定账号离线（既非 active 也无
retained 敞口）抛 ``AccountBindingChanged``；运行态判定失败保守继续，不误停
正在保护仓位的实例。本模块只读运行态快照，不写 DB/Redis。
"""

from __future__ import annotations

import logging

from .account_runtime import AccountRuntimeRegistry

logger = logging.getLogger(__name__)


class NoActiveAccountError(RuntimeError):
    """用户实例没有启动绑定账号（fail-closed：拒绝启动，不查/不猜当前 active）。"""


class AccountBindingChanged(RuntimeError):
    """绑定账号已离线（非 active 且无 retained 敞口）：停止实例，禁止跨账号发单。"""

    def __init__(
        self,
        instance_id: str,
        bound_account_id: int | None,
        current_account_id: int | None,
    ) -> None:
        self.instance_id = instance_id
        self.bound_account_id = bound_account_id
        self.current_account_id = current_account_id
        super().__init__(
            f"策略实例 {instance_id} 的绑定账号 {bound_account_id} 已不在线"
            f"（当前 active={current_account_id}，且无 retained 敞口），已停止实例"
        )


async def resolve_runtime_account(
    *, instance_id: str, bound_account_id: int | None
) -> int:
    """启动时读取实例持久绑定账号（B-016：不再重新解析 owner 当前 active）。

    绑定由 ``start_instance`` 事务写入；supervisor 只读取该绑定。为 NULL
    说明历史/异常数据，按 fail-closed 抛 ``NoActiveAccountError`` 并停止实例。
    """
    if bound_account_id is None:
        raise NoActiveAccountError(
            f"策略实例 {instance_id} 缺少启动绑定的交易账号，拒绝启动；"
            "请先停止后在网页重新启动以绑定当前激活账号"
        )
    return int(bound_account_id)


async def ensure_runtime_account(
    *, instance_id: str, runtime_account_id: int | None
) -> int:
    """运行期校验绑定账号仍在线（active ∪ retained）；离线抛 AccountBindingChanged。

    W-MA-D：账号切换不再等于“立刻停实例”。旧实例转 DRAINING 后，只要绑定账号
    仍有持仓/保护单/减仓 PENDING（retained），就继续供减仓/保护使用。
    运行态判定失败时保守继续（INV-MA-5），不误停正在保护仓位的实例。
    """
    if runtime_account_id is None:
        raise AccountBindingChanged(instance_id, None, None)
    try:
        snapshot = await AccountRuntimeRegistry().snapshot(force=True)
    except Exception as exc:  # noqa: BLE001 - 判定失败不得误停保护中的实例
        logger.warning("实例 %s 运行态判定失败，保守继续：%s", instance_id, exc)
        return int(runtime_account_id)
    if not snapshot.accounts_available:
        logger.warning("实例 %s 账号清单不可用，保守继续", instance_id)
        return int(runtime_account_id)
    account_id = int(runtime_account_id)
    if not snapshot.is_retained(account_id):
        raise AccountBindingChanged(instance_id, account_id, None)
    return account_id
