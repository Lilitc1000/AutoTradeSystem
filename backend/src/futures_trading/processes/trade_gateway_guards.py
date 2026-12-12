"""trade_gateway 报单入口守卫：权限/行情/占位与拒绝（LF6 拆分，行为不变）。

只承载模块级 async helper，不改变 TradeGateway 的报单顺序、权限规则与
fail-closed 语义；函数体逐字迁移自原模块。
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

from sqlalchemy import select

from ..common.account_environment import (
    ENVIRONMENT_SIM,
    ENVIRONMENT_UNKNOWN,
    normalize_environment,
)
from ..common.order_dto import OrderCommand
from ..trading.application.account import effective_environment, environment_warning
from ..trading.application.execution.order_projection import (
    claim_order_idempotency,
    command_reservation_record,
    reject_order_reservation,
)
from ..trading.application.execution.outbox_consumer_support import (
    ORDER_CHANNEL,
    QUOTE_UNAVAILABLE,
    ExecutionQuoteDenial,
    OrderPermissionDenial,
    is_reduce_only,
)
from ..trading.application.strategy import (
    PERMISSION_ACCOUNT_ENV_UNKNOWN,
    PERMISSION_LIVE_DISABLED,
    PERMISSION_OWNER_MISSING,
    PERMISSION_USER_DISABLED,
)
from ..trading.infrastructure.market_data.quote_reader import (
    QuoteQuality,
    QuoteSnapshot,
    QuoteUnavailableReason,
)
from ..trading.infrastructure.persistence.database import database
from ..trading.infrastructure.persistence.models import StrategyInstance, TradeAccount, WebUser

# 与主模块同名的日志通道（原 ``logging.getLogger(__name__)``）；迁移不改日志去向。
logger = logging.getLogger(__package__ + ".trade_gateway")


async def _reserve_order(command: OrderCommand) -> bool:
    """生产路径：以 idempotency_key 原子占位，重复返回 False。"""
    return await claim_order_idempotency(command_reservation_record(command))


async def _reject_order(command: OrderCommand, reason: str, submitted: bool) -> None:
    """未下发柜台即失败：把占位行置 REJECTED，避免对账把它当活动委托。

    ``submitted=True`` 表示订单已经交给 OrderPort（提交后的等待/撤单阶段
    异常）——必须保留 PENDING 等投影/对账，不能误置为废单；此时占位行
    仍受 ``compare_orders`` 的占位标记保护，不会阻断账号。
    """
    if submitted:
        logger.warning(
            "订单已交柜台、执行期异常，保留占位行等投影/对账: idempotency_key=%s contract=%s reason=%s",
            command.idempotency_key,
            command.contract,
            reason,
        )
        return
    order_id = f"{command.instance_id}-{command.idempotency_key}"
    try:
        rejected = await reject_order_reservation(order_id, reason)
    except Exception as exc:  # noqa: BLE001 - 终态失败不得拖垮出口；对账按占位标记跳过
        logger.error(
            "占位行置 REJECTED 失败（对账将按占位标记跳过）order_id=%s: %s",
            order_id,
            exc,
        )
        return
    if not rejected:
        logger.warning(
            "占位行已推进或不存在，未置 REJECTED: order_id=%s contract=%s",
            order_id,
            command.contract,
        )


def _permission_detail(
    command: OrderCommand,
    *,
    order_kind: str,
    reason_code: str,
    reason: str,
    account: TradeAccount | None = None,
    user: WebUser | None = None,
    instance_bound_account_id: int | None = None,
    owner_id: int | None = None,
) -> dict[str, Any]:
    """拒绝事件 detail（INV-87-14/15：环境原始值、判定值、broker 提示与权限依据）。"""
    raw_environment = account.environment if account is not None else None
    broker_id = account.broker_id if account is not None else None
    return {
        "order_kind": order_kind,
        "instance_id": command.instance_id,
        "account_id": command.account_id,
        "owner_id": owner_id,
        "account_environment": raw_environment,
        "effective_environment": (effective_environment(raw_environment) if account is not None else None),
        "broker_id": broker_id,
        "environment_warning": (environment_warning(raw_environment, broker_id) if account is not None else None),
        "live_enabled": bool(user.live_enabled) if user is not None else None,
        "instance_bound_account_id": instance_bound_account_id,
        "reason_code": reason_code,
        "reason": reason,
        "contract": command.contract,
        "signal_id": command.signal_id,
        "source": ORDER_CHANNEL,
    }


async def _order_permission_denied(
    command: OrderCommand,
) -> OrderPermissionDenial | None:
    """F-87 INV-87-3/7 + B-014/B-016：报单出口前的权限校验。

    - 策略单：instance → owner → user，要求 status=active；订单 ``account_id``
      必须非空且等于实例启动绑定账号，账号归属必须等于实例 owner；执行环境
      按绑定账号 ``effective_environment`` 实时重算，LIVE 要求 live_enabled
      （INV-16-5/6/7）；
    - 手动单（instance_id 为 ``manual``/空）：account → owner → user →
      effective_environment；只有显式 SIM 跳过 live_enabled，其余（LIVE/
      UNKNOWN/缺失/非法）按 LIVE 处理（INV-87-9/10/11）；
    - ``broker_id`` 仅生成 environment_warning，不参与判定、不降级（INV-87-18）；
    - owner_id 为空、实例无绑定账号一律拒绝（fail-closed，不视为管理员实例）。

    返回拒绝原因；``None`` 表示放行。查库异常向上抛，由调用方按
    DB 不可用 fail-closed 拒绝报单（不缓存“允许”结论）。
    """
    async with database.session() as session:
        if command.instance_id in ("", "manual"):
            if command.account_id is None:
                reason_code = "PERMISSION_ACCOUNT_MISSING"
                reason = "手动单缺少交易账号"
                return OrderPermissionDenial(
                    reason_code,
                    reason,
                    _permission_detail(
                        command,
                        order_kind="MANUAL",
                        reason_code=reason_code,
                        reason=reason,
                    ),
                )
            account = await session.get(TradeAccount, command.account_id)
            if account is None or account.owner_id is None:
                reason_code = "PERMISSION_OWNER_MISSING"
                reason = PERMISSION_OWNER_MISSING
                return OrderPermissionDenial(
                    reason_code,
                    reason,
                    _permission_detail(
                        command,
                        order_kind="MANUAL",
                        reason_code=reason_code,
                        reason=reason,
                        account=account,
                    ),
                )
            user = await session.get(WebUser, int(account.owner_id))
            if user is None or user.status != "active":
                reason_code = "PERMISSION_USER_DISABLED"
                reason = PERMISSION_USER_DISABLED
                return OrderPermissionDenial(
                    reason_code,
                    reason,
                    _permission_detail(
                        command,
                        order_kind="MANUAL",
                        reason_code=reason_code,
                        reason=reason,
                        account=account,
                        user=user,
                        owner_id=int(account.owner_id),
                    ),
                )
            warning = environment_warning(account.environment, account.broker_id)
            if warning is not None:
                logger.warning(
                    "手动单账号声明 SIM 但 broker 不在仿真提示集合"
                    "（仅警告，不改变判定）account_id=%s broker_id=%s environment_warning=%s",
                    command.account_id,
                    account.broker_id,
                    warning,
                )
            if effective_environment(account.environment) == ENVIRONMENT_SIM:
                return None
            if bool(user.live_enabled):
                return None
            if normalize_environment(account.environment) == ENVIRONMENT_UNKNOWN:
                reason_code = "PERMISSION_ACCOUNT_ENV_UNKNOWN"
                reason = PERMISSION_ACCOUNT_ENV_UNKNOWN
            else:
                reason_code = "PERMISSION_LIVE_DISABLED"
                reason = PERMISSION_LIVE_DISABLED
            return OrderPermissionDenial(
                reason_code,
                reason,
                _permission_detail(
                    command,
                    order_kind="MANUAL",
                    reason_code=reason_code,
                    reason=reason,
                    account=account,
                    user=user,
                    owner_id=int(account.owner_id),
                ),
            )
        instance = (
            await session.execute(select(StrategyInstance).where(StrategyInstance.instance_id == command.instance_id))
        ).scalar_one_or_none()
        if instance is None or instance.owner_id is None:
            reason_code = "PERMISSION_OWNER_MISSING"
            reason = PERMISSION_OWNER_MISSING
            return OrderPermissionDenial(
                reason_code,
                reason,
                _permission_detail(
                    command,
                    order_kind="STRATEGY",
                    reason_code=reason_code,
                    reason=reason,
                    instance_bound_account_id=(
                        int(instance.account_id) if instance is not None and instance.account_id is not None else None
                    ),
                ),
            )
        user = await session.get(WebUser, int(instance.owner_id))
        if user is None or user.status != "active":
            reason_code = "PERMISSION_USER_DISABLED"
            reason = PERMISSION_USER_DISABLED
            return OrderPermissionDenial(
                reason_code,
                reason,
                _permission_detail(
                    command,
                    order_kind="STRATEGY",
                    reason_code=reason_code,
                    reason=reason,
                    user=user,
                    instance_bound_account_id=(int(instance.account_id) if instance.account_id is not None else None),
                    owner_id=int(instance.owner_id),
                ),
            )
        # INV-16-7：策略订单账号必须非空、等于实例启动绑定账号，且账号归属
        # 与实例 owner 一致；任一不满足即拒绝，不下发柜台。
        if command.account_id is None:
            reason_code = "PERMISSION_ACCOUNT_MISSING"
            reason = "策略订单缺少交易账号"
            return OrderPermissionDenial(
                reason_code,
                reason,
                _permission_detail(
                    command,
                    order_kind="STRATEGY",
                    reason_code=reason_code,
                    reason=reason,
                    user=user,
                    instance_bound_account_id=(int(instance.account_id) if instance.account_id is not None else None),
                    owner_id=int(instance.owner_id),
                ),
            )
        if instance.account_id is None:
            reason_code = "PERMISSION_ACCOUNT_MISSING"
            reason = "策略实例缺少启动绑定的交易账号"
            return OrderPermissionDenial(
                reason_code,
                reason,
                _permission_detail(
                    command,
                    order_kind="STRATEGY",
                    reason_code=reason_code,
                    reason=reason,
                    user=user,
                    owner_id=int(instance.owner_id),
                ),
            )
        bound_account_id = int(instance.account_id)
        if int(command.account_id) != bound_account_id:
            reason_code = "PERMISSION_ACCOUNT_BINDING_MISMATCH"
            reason = "策略订单账号与实例绑定账号不一致"
            return OrderPermissionDenial(
                reason_code,
                reason,
                _permission_detail(
                    command,
                    order_kind="STRATEGY",
                    reason_code=reason_code,
                    reason=reason,
                    user=user,
                    instance_bound_account_id=bound_account_id,
                    owner_id=int(instance.owner_id),
                ),
            )
        account = await session.get(TradeAccount, bound_account_id)
        if account is None or account.owner_id is None or int(account.owner_id) != int(instance.owner_id):
            reason_code = "PERMISSION_ACCOUNT_BINDING_MISMATCH"
            reason = "策略实例绑定账号不存在或不属于实例归属用户"
            return OrderPermissionDenial(
                reason_code,
                reason,
                _permission_detail(
                    command,
                    order_kind="STRATEGY",
                    reason_code=reason_code,
                    reason=reason,
                    account=account,
                    user=user,
                    instance_bound_account_id=bound_account_id,
                    owner_id=int(instance.owner_id),
                ),
            )
        warning = environment_warning(account.environment, account.broker_id)
        if warning is not None:
            logger.warning(
                "策略单绑定账号声明 SIM 但 broker 不在仿真提示集合"
                "（仅警告，不改变判定）instance_id=%s account_id=%s broker_id=%s "
                "environment_warning=%s",
                command.instance_id,
                bound_account_id,
                account.broker_id,
                warning,
            )
        if effective_environment(account.environment) == ENVIRONMENT_SIM:
            return None
        if bool(user.live_enabled):
            return None
        reason_code = "PERMISSION_LIVE_DISABLED"
        reason = PERMISSION_LIVE_DISABLED
        return OrderPermissionDenial(
            reason_code,
            reason,
            _permission_detail(
                command,
                order_kind="STRATEGY",
                reason_code=reason_code,
                reason=reason,
                account=account,
                user=user,
                instance_bound_account_id=bound_account_id,
                owner_id=int(instance.owner_id),
            ),
        )


def _execution_quality(environment: str) -> QuoteQuality:
    """LIVE 只认 ``executable``，SIM 只认 ``sim_executable``（设计 §7.3）。"""
    return QuoteQuality.SIM_EXECUTABLE if environment == ENVIRONMENT_SIM else QuoteQuality.EXECUTABLE


async def _order_quote_check(
    command: OrderCommand,
    *,
    read_quote: Callable[[str, str | None, int | None], QuoteSnapshot],
    environment_for: Callable[[int | None], str],
    ensure_symbol: Callable[[str, int | None], Awaitable[None]] | None = None,
) -> ExecutionQuoteDenial | None:
    """所有 OPEN（含手工单/未开 R-10 的策略单）的 LIVE 执行行情门。

    - LIVE：必须是本账号 CTP ``executable`` 快照；TQ/日线/旧 tick 永不替代
      （INV-80-5/6）；``session_down`` 即使快照仍在 TTL 内也会被 reader 置为
      unavailable；
    - SIM：``sim_executable``（TQ 主、必要时整体切 CTP）；
    - 平仓/撤单不依赖行情，不阻断（设计 §10.1）；行情读取异常同样拒绝。
    """
    if is_reduce_only(command):
        return None
    environment = environment_for(command.account_id)
    # SIM 首单可能尚未订阅 TQ：沿用原有按需订阅等待后再判定；LIVE 的
    # ensure_symbol 直接返回（LIVE 只由 md_gateway 动态订阅 CTP）。
    if environment == ENVIRONMENT_SIM and ensure_symbol is not None:
        try:
            await ensure_symbol(command.symbol, command.account_id)
        except Exception as exc:  # noqa: BLE001 - 订阅失败仍需 fail-closed 判定行情
            logger.warning(
                "SIM 执行前行情订阅失败 symbol=%s account_id=%s: %s",
                command.symbol,
                command.account_id,
                exc,
            )
    try:
        snapshot = read_quote(command.symbol, command.contract, command.account_id)
    except Exception as exc:  # noqa: BLE001 - 行情读取异常必须拒绝报单
        # 显式标注：两个分支的 detail 值类型不同（int/str/None/float），
        # 不能由第一处赋值把变量窄化成 str | int | None。
        detail: dict[str, Any] = {
            "reason": QuoteUnavailableReason.REDIS_UNAVAILABLE.value,
            "environment": environment,
            "account_id": command.account_id,
            "contract": command.contract,
            "error": str(exc),
        }
        return ExecutionQuoteDenial(
            QUOTE_UNAVAILABLE,
            f"执行行情不可用：{detail['reason']}",
            detail,
        )
    expected = _execution_quality(environment)
    if snapshot.quality is expected:
        return None
    reason = snapshot.reason.value if snapshot.reason is not None else "QUOTE_UNAVAILABLE"
    detail = {
        "reason": reason,
        "environment": environment,
        "account_id": command.account_id,
        "contract": command.contract,
        "symbol": command.symbol,
        "source": snapshot.source,
        "quality": snapshot.quality.value,
        "capability": snapshot.capability,
        "age_seconds": snapshot.age_seconds,
        "expected_quality": expected.value,
    }
    return ExecutionQuoteDenial(
        QUOTE_UNAVAILABLE,
        f"执行行情不可用（{reason}）：{command.contract} 需要 {expected.value}，实际 {snapshot.quality.value}",
        detail,
    )
