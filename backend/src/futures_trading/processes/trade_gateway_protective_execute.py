"""trade_gateway 保护单执行 mixin：分批平仓、成交投影复核与异常伞。

从 ``processes/trade_gateway.py`` 拆出（LF7-B）。只迁移定义，方法体逐字
保留：保护单平仓按今昨仓拆批执行、本单成交投影复核、零成交退避/最大
重试、残留活动订单撤单确认，以及执行异常后按本单口径重新武装。不定义
``__init__``/``super()``。
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Callable, Coroutine
from decimal import Decimal
from typing import Any
from uuid import uuid4

from ..common.instrument import SHFE_LIKE_EXCHANGES
from ..common.instrument_registry import get_instrument
from ..common.market_data_dto import Tick
from ..common.order_contract import Direction, Offset, PriceType
from ..common.order_dto import OrderCommand
from ..common.risk_severity import RiskSeverity
from ..common.types import Quantity
from ..trading.application.execution import TradeGuardBlocked
from ..trading.application.risk_protection import (
    mark_triggered_result,
    protective_closed_quantity,
    rearm_protective,
)
from .trade_gateway_helpers import PROTECTIVE_REARM_MAX_ATTEMPTS
from .trade_gateway_support import GatewaySession

logger = logging.getLogger(__package__ + ".trade_gateway")


class _ProtectiveExecuteBase:
    logger: logging.Logger
    _persist_risk_event: Callable[..., Coroutine[Any, Any, None]]
    _note_protective_rearm: Callable[..., int]
    _cancel_residual_protective_orders: Callable[..., Coroutine[Any, Any, tuple[bool, str]]]
    _protective_position: Callable[..., Coroutine[Any, Any, tuple[Decimal, Decimal, Decimal] | None]]
    _wait_protective_closed_quantity: Callable[..., Coroutine[Any, Any, Decimal | None]]


class ProtectiveExecuteMixin(_ProtectiveExecuteBase):
    async def _execute_protective(
        self,
        session: GatewaySession,
        row: Any,
        position: tuple[Decimal, Decimal, Decimal],
        tick: Tick | None,
        *,
        quote_source: str | None = None,
        reduce_only: bool = False,
    ) -> None:
        """执行保护单平仓；按本单成交投影/剩余量分状态。

        - 全部成交（本单已平量达到计划量/对账后无持仓）→ FILLED；
        - 部分成交/撤单未确认 → 清理残留活动订单后，剩余量重新 ARMED；
        - **仅柜台明确拒单**（执行结果 rejected=True 且零成交）→ REJECTED。
        本单成交量只认 ``_protective_closed_quantity`` 的执行前后增量；
        账户/实例总持仓差仅做 sanity check（异常只告警，不直接改数量），
        避免同合约同方向其它操作开/平仓污染本单剩余量。
        rearm 前必须清理 ``signal_id=protective-{id}`` 的残留活动订单；
        撤单确认不了时保持 EXECUTING + P0 风险事件，且失败退避/限次。
        ``executed_order_id`` 记录首个已成交（否则首个已提交）订单的真实
        ``orders.order_id``；多轮追价/分批执行的全部订单可按 signal_id 查询。
        CTP-D：``quote_source=tq_fallback`` 时 ``reduce_only=True``，订单命令
        显式携带来源/只减仓标记（审计可查，执行链仍只允许 CLOSE/CLOSE_*）。
        """
        original: Decimal = Decimal(str(row.quantity))
        total_before: Decimal = position[0]
        target = Decimal("0")
        filled = Decimal("0")
        closed_before: Decimal | None = None
        signal_id = f"protective-{row.protective_id}"
        try:
            total, today, yesterday = position
            if total <= 0:
                await mark_triggered_result(row.id, status="REJECTED", error="触发时无持仓")
                return
            remaining: Decimal = original
            if total < remaining:
                remaining = total
            instrument = get_instrument(row.symbol)
            plans: list[tuple[Offset, Decimal]] = []
            if instrument.exchange in SHFE_LIKE_EXCHANGES and today + yesterday > 0:
                if today > 0:
                    close_today: Decimal = today if today < remaining else remaining
                    plans.append((Offset.CLOSE_TODAY, close_today))
                    remaining -= close_today
                if remaining > 0 and yesterday > 0:
                    close_yesterday: Decimal = yesterday if yesterday < remaining else remaining
                    plans.append((Offset.CLOSE_YESTERDAY, close_yesterday))
            else:
                plans.append((Offset.CLOSE, remaining))
            if not plans:
                plans.append((Offset.CLOSE, remaining))
            target = sum((lots for _offset, lots in plans), Decimal("0"))
            await mark_triggered_result(row.id, status="EXECUTING")
            # 执行前记录本单已平量基数；之后所有成交量都用它的增量。
            try:
                closed_before = await protective_closed_quantity(row.protective_id)
            except Exception as exc:  # noqa: BLE001 - 无法确认基数即不得猜成交量
                await self._persist_risk_event(
                    "PROTECTIVE_ORDER_UNVERIFIED",
                    {
                        "protective_id": row.protective_id,
                        "account_id": row.account_id,
                        "contract": row.contract,
                        "target": target,
                        "reason": f"执行前成交投影查询失败: {exc}",
                    },
                    severity=RiskSeverity.CRITICAL,
                    instance_id=row.instance_id,
                )
                self.logger.error(
                    "保护单 %s 执行前成交投影查询失败，保持 EXECUTING 不 rearm: %s",
                    row.protective_id,
                    exc,
                )
                return
            # 只减仓放行路径：直接走执行器（不经 _AccountRouter），因此不会
            # 被 reconciled=False 二次拦截；orders 只允许 CLOSE/CLOSE_*。
            direction = Direction.SHORT if row.position_direction == "LONG" else Direction.LONG
            errors: list[str] = []
            submitted = 0
            all_rejected = True
            guard_block: TradeGuardBlocked | None = None
            executed_order_ids: list[str] = []
            filled_order_ids: list[str] = []
            for offset, lots in plans:
                command = OrderCommand(
                    instance_id=row.instance_id or "protective",
                    contract=row.contract,
                    symbol=row.symbol,
                    direction=direction,
                    offset=offset,
                    quantity=Quantity(lots),
                    price_type=PriceType.MARKET,
                    signal_id=signal_id,
                    account_id=row.account_id,
                    quote_source=quote_source,
                    reduce_only=reduce_only,
                )
                try:
                    # tick 使用触发判断时的快照：执行链路据此走 LIMIT 追价。
                    # 保护单重复触发沿用 signal_id；显式 attempt_key 区分每次真实尝试。
                    execute_attempt = getattr(session.executor, "execute_attempt", None)
                    if callable(execute_attempt):
                        result = await execute_attempt(
                            command,
                            tick=tick,
                            attempt_key=f"protective:{row.protective_id}:{uuid4().hex[:12]}",
                        )
                    else:
                        result = await session.executor.execute(command, tick=tick)
                except TradeGuardBlocked as exc:
                    # 交易保护阻断：不继续后续计划；若一笔都未提交，保持 ARMED
                    # 并 CRITICAL 告警，绝不静默撤销保护单或取消 OCO。
                    guard_block = exc
                    errors.append(f"{offset.value}: {exc}")
                    all_rejected = False
                    self.logger.error(
                        "保护单 %s 分批执行被交易保护拦截（%s，%s 手）：%s",
                        row.protective_id,
                        offset.value,
                        lots,
                        exc,
                    )
                    break
                except Exception as exc:  # noqa: BLE001 - 分批失败单独记录，继续下一批
                    errors.append(f"{offset.value}: {exc}")
                    all_rejected = False
                    self.logger.warning(
                        "保护单 %s 分批执行失败（%s，%s 手）: %s",
                        row.protective_id,
                        offset.value,
                        lots,
                        exc,
                    )
                    continue
                executed_order_ids.extend(str(oid) for oid in getattr(result, "order_ids", ()) or ())
                filled_order_ids.extend(str(oid) for oid in getattr(result, "filled_order_ids", ()) or ())
                blocked_code = getattr(result, "blocked_code", None)
                if blocked_code:
                    # 追价中途被 guard 阻断：execute_attempt 已带出部分成交，
                    # 必须计入 submitted/filled 并按实际成交量处理剩余仓位。
                    guard_block = TradeGuardBlocked(
                        blocked_code,
                        getattr(result, "blocked_message", "") or blocked_code,
                    )
                    submitted += 1
                    filled += Decimal(str(result.filled))
                    errors.append(f"{offset.value}: {guard_block}")
                    all_rejected = False
                    self.logger.error(
                        "保护单 %s 分批执行中途被交易保护拦截（%s，已提交部分成交 %s 手）：%s",
                        row.protective_id,
                        offset.value,
                        result.filled,
                        guard_block,
                    )
                    break
                submitted += 1
                filled += Decimal(str(result.filled))
                if not bool(getattr(result, "rejected", False)):
                    all_rejected = False
                if not result.completed:
                    errors.append(f"{offset.value}: 未完全成交（剩余 {result.remaining} 手）")
            executed_order_ref: str | None = None
            if filled_order_ids:
                executed_order_ref = filled_order_ids[0]
            elif executed_order_ids:
                executed_order_ref = executed_order_ids[0]
            if guard_block is not None:
                await self._persist_risk_event(
                    "PROTECTIVE_TRIGGER_BLOCKED",
                    {
                        "protective_id": row.protective_id,
                        "account_id": row.account_id,
                        "contract": row.contract,
                        "target": target,
                        "code": guard_block.code,
                        "message": guard_block.message,
                        "submitted": submitted,
                    },
                    severity=RiskSeverity.CRITICAL,
                    instance_id=row.instance_id,
                )
                if submitted == 0:
                    # 仅 HALT_ALL/阈值/校验等在提交前阻断时：保持 ARMED（不取消 OCO），
                    # 待保护解除后由既有触发循环重试；绝不以“未成交”撤掉保护。
                    await rearm_protective(
                        row.id,
                        quantity=target if target > 0 else original,
                        error=f"交易保护拦截（{guard_block.code}）：{guard_block.message}",
                    )
                    self.logger.error(
                        "保护单 %s 触发被交易保护拦截（%s），保持 ARMED，不撤销 OCO：%s",
                        row.protective_id,
                        guard_block.code,
                        guard_block.message,
                    )
                    return
            # 等待成交投影覆盖执行器报告的本单成交量；仍不足说明投影
            # 不完整，不能用持仓差补齐，也不自动 rearm（避免重复平仓）。
            closed_after = await self._wait_protective_closed_quantity(
                row.protective_id, before=closed_before, minimum=filled
            )
            if closed_after is None:
                await self._persist_risk_event(
                    "PROTECTIVE_ORDER_UNVERIFIED",
                    {
                        "protective_id": row.protective_id,
                        "account_id": row.account_id,
                        "contract": row.contract,
                        "target": target,
                        "result_filled": filled,
                        "reason": "执行后成交投影查询失败",
                    },
                    severity=RiskSeverity.CRITICAL,
                    instance_id=row.instance_id,
                )
                return
            closed_delta = closed_after - closed_before
            if closed_delta < 0 or closed_delta < filled:
                await self._persist_risk_event(
                    "PROTECTIVE_ORDER_UNVERIFIED",
                    {
                        "protective_id": row.protective_id,
                        "account_id": row.account_id,
                        "contract": row.contract,
                        "target": target,
                        "result_filled": filled,
                        "closed_delta": closed_delta,
                        "reason": "成交投影未覆盖执行器成交量，保持 EXECUTING 不 rearm",
                    },
                    severity=RiskSeverity.CRITICAL,
                    instance_id=row.instance_id,
                )
                self.logger.error(
                    "保护单 %s 成交投影不完整：执行器 %s 手，投影增量 %s 手；保持 EXECUTING 不自动 rearm",
                    row.protective_id,
                    filled,
                    closed_delta,
                )
                return
            if closed_delta > target:
                await self._persist_risk_event(
                    "PROTECTIVE_ORDER_OVERFILL",
                    {
                        "protective_id": row.protective_id,
                        "account_id": row.account_id,
                        "contract": row.contract,
                        "target": target,
                        "closed_delta": closed_delta,
                    },
                    severity=RiskSeverity.CRITICAL,
                    instance_id=row.instance_id,
                )
            actual_filled = closed_delta if closed_delta < target else target
            actual_remaining = max(target - actual_filled, Decimal("0"))
            position_after = await self._protective_position(session, row)
            if position_after is None:
                await self._persist_risk_event(
                    "PROTECTIVE_ORDER_UNVERIFIED",
                    {
                        "protective_id": row.protective_id,
                        "account_id": row.account_id,
                        "contract": row.contract,
                        "target": target,
                        "actual_filled": actual_filled,
                        "reason": "执行后持仓查询不可信，保持 EXECUTING 不 rearm",
                    },
                    severity=RiskSeverity.CRITICAL,
                    instance_id=row.instance_id,
                )
                return
            total_after = position_after[0]
            # 持仓差只做 sanity check：其它操作开/平仓会造成差额失真，
            # 这里只告警，绝不用差额覆盖本单成交量。
            if total_before - total_after != actual_filled:
                self.logger.warning(
                    "保护单 %s 持仓差 %s 与本单成交 %s 不一致（可能混入其它批次或"
                    "成交投影滞后），仅告警采用本单成交口径",
                    row.protective_id,
                    total_before - total_after,
                    actual_filled,
                )
            detail = "；".join(errors)
            if total_after <= 0 or actual_remaining <= 0:
                await mark_triggered_result(
                    row.id,
                    status="FILLED",
                    order_id=executed_order_ref,
                    error=detail or None,
                )
                self._note_protective_rearm(row.id, success=True)
            elif submitted > 0 and all_rejected and closed_delta <= 0:
                # 柜台明确拒单（全部轮次 REJECTED 且零成交）才关闭保护单。
                await mark_triggered_result(
                    row.id,
                    status="REJECTED",
                    order_id=executed_order_ref,
                    error=detail or "柜台明确拒单",
                )
                self._note_protective_rearm(row.id, success=True)
                await self._persist_risk_event(
                    "PROTECTIVE_ORDER_REJECTED",
                    {
                        "protective_id": row.protective_id,
                        "account_id": row.account_id,
                        "contract": row.contract,
                        "target": target,
                        "error": detail,
                    },
                    severity=RiskSeverity.CRITICAL,
                    instance_id=row.instance_id,
                )
            else:
                # 重新武装前先撤掉本保护单残留活动订单，否则新单会与
                # 旧单叠加成交。撤单确认不了则保持 EXECUTING + P0。
                cleared, why = await self._cancel_residual_protective_orders(session, row)
                if not cleared:
                    self._note_protective_rearm(row.id, success=False)
                    await self._persist_risk_event(
                        "PROTECTIVE_REARM_BLOCKED",
                        {
                            "protective_id": row.protective_id,
                            "account_id": row.account_id,
                            "contract": row.contract,
                            "target": target,
                            "reason": why,
                        },
                        severity=RiskSeverity.CRITICAL,
                        instance_id=row.instance_id,
                    )
                    self.logger.error(
                        "保护单 %s 撤单确认失败（%s），保持 EXECUTING 不 rearm",
                        row.protective_id,
                        why,
                    )
                    return
                # 撤单确认期间可能产生迟到成交，按本单投影重新计算剩余量。
                position_final = await self._protective_position(session, row)
                if position_final is None:
                    await self._persist_risk_event(
                        "PROTECTIVE_ORDER_UNVERIFIED",
                        {
                            "protective_id": row.protective_id,
                            "account_id": row.account_id,
                            "contract": row.contract,
                            "reason": "撤单确认后持仓查询不可信，保持 EXECUTING 不 rearm",
                        },
                        severity=RiskSeverity.CRITICAL,
                        instance_id=row.instance_id,
                    )
                    return
                total_after = position_final[0]
                try:
                    closed_final = await protective_closed_quantity(row.protective_id)
                except Exception as exc:  # noqa: BLE001 - 成交量查询失败必须置不可信并写风险事件，不能中断循环
                    await self._persist_risk_event(
                        "PROTECTIVE_ORDER_UNVERIFIED",
                        {
                            "protective_id": row.protective_id,
                            "account_id": row.account_id,
                            "contract": row.contract,
                            "reason": f"撤单后成交投影查询失败: {exc}",
                        },
                        severity=RiskSeverity.CRITICAL,
                        instance_id=row.instance_id,
                    )
                    return
                closed_delta_final = max(closed_final - closed_before, Decimal("0"))
                if closed_delta_final > target:
                    await self._persist_risk_event(
                        "PROTECTIVE_ORDER_OVERFILL",
                        {
                            "protective_id": row.protective_id,
                            "account_id": row.account_id,
                            "contract": row.contract,
                            "target": target,
                            "closed_delta": closed_delta_final,
                        },
                        severity=RiskSeverity.CRITICAL,
                        instance_id=row.instance_id,
                    )
                actual_filled = closed_delta_final if closed_delta_final < target else target
                actual_remaining = max(target - actual_filled, Decimal("0"))
                if closed_delta_final < filled:
                    await self._persist_risk_event(
                        "PROTECTIVE_ORDER_UNVERIFIED",
                        {
                            "protective_id": row.protective_id,
                            "account_id": row.account_id,
                            "contract": row.contract,
                            "result_filled": filled,
                            "closed_delta": closed_delta_final,
                            "reason": "撤单后成交投影仍不完整，保持 EXECUTING 不 rearm",
                        },
                        severity=RiskSeverity.CRITICAL,
                        instance_id=row.instance_id,
                    )
                    return
                if total_after <= 0 or actual_remaining > total_after:
                    actual_remaining = total_after
                if actual_remaining <= 0:
                    await mark_triggered_result(
                        row.id,
                        status="FILLED",
                        order_id=executed_order_ref,
                        error=detail or None,
                    )
                    self._note_protective_rearm(row.id, success=True)
                    return
                # 未成交/撤单未确认：保护单重新 ARMED，剩余仓位继续有保护；
                # 只有零进度才计入失败退避/最大重试，正常部分成交立即续保。
                if actual_filled <= 0:
                    attempts = self._note_protective_rearm(row.id, success=False)
                    if attempts > PROTECTIVE_REARM_MAX_ATTEMPTS:
                        await self._persist_risk_event(
                            "PROTECTIVE_REARM_EXHAUSTED",
                            {
                                "protective_id": row.protective_id,
                                "account_id": row.account_id,
                                "contract": row.contract,
                                "target": target,
                                "attempts": attempts,
                                "reason": detail or "连续 rearm 失败达到上限",
                            },
                            severity=RiskSeverity.CRITICAL,
                            instance_id=row.instance_id,
                        )
                        self.logger.error(
                            "保护单 %s 连续 %s 次 rearm 无进展，保持 EXECUTING 等待人工/重启恢复",
                            row.protective_id,
                            attempts,
                        )
                        return
                else:
                    self._note_protective_rearm(row.id, success=True)
                reason = detail if detail else "撤单未确认或执行结果未完成"
                if actual_filled > 0:
                    message = f"部分成交，剩余 {actual_remaining} 手继续保护"
                else:
                    message = f"未确认成交，剩余 {actual_remaining} 手继续保护"
                await rearm_protective(
                    row.id,
                    quantity=actual_remaining,
                    error=message + (f"；{reason}" if reason else ""),
                )
                await self._persist_risk_event(
                    "PROTECTIVE_ORDER_UNCONFIRMED",
                    {
                        "protective_id": row.protective_id,
                        "account_id": row.account_id,
                        "contract": row.contract,
                        "target": target,
                        "result_filled": filled,
                        "actual_filled": actual_filled,
                        "remaining": actual_remaining,
                        "position_confirmed": position_after is not None,
                        "error": reason,
                    },
                    severity=RiskSeverity.HIGH,
                    instance_id=row.instance_id,
                )
                self.logger.error(
                    "保护单 %s 成交未确认：执行结果 %s/%s，按本单投影复核 %s，剩余 %s 手重新 ARMED（%s）",
                    row.protective_id,
                    filled,
                    target,
                    actual_filled,
                    actual_remaining,
                    reason,
                )
            self.logger.warning(
                "保护单触发 %s account=%s %s %s qty=%s filled=%s target=%s",
                row.protective_id,
                row.account_id,
                row.contract,
                row.kind,
                row.quantity,
                actual_filled,
                target,
            )
        except Exception as exc:
            self.logger.exception("保护单执行失败 %s: %s", row.protective_id, exc)
            await self._handle_protective_execution_exception(
                session,
                row,
                exc,
                original=original,
                total_before=total_before,
                closed_before=closed_before,
            )

    async def _handle_protective_execution_exception(
        self,
        session: GatewaySession,
        row: Any,
        exc: Exception,
        *,
        original: Decimal,
        total_before: Decimal,
        closed_before: Decimal | None,
    ) -> None:
        """执行异常：确认不了本单成交时保持 TRIGGERED/EXECUTING + P0。

        只有成交投影可查时才按“本单已平量”计算剩余量；持仓差仍只做
        sanity check。无进度时按冷却/最大重试退避，避免每秒重复发单。
        """
        if closed_before is None:
            await self._persist_risk_event(
                "PROTECTIVE_ORDER_UNVERIFIED",
                {
                    "protective_id": row.protective_id,
                    "account_id": row.account_id,
                    "contract": row.contract,
                    "reason": f"执行异常且无法确认成交基数: {exc}",
                },
                severity=RiskSeverity.CRITICAL,
                instance_id=row.instance_id,
            )
            return
        try:
            closed_after = await protective_closed_quantity(row.protective_id)
        except Exception as query_exc:  # noqa: BLE001 - 查询失败不得猜成交量
            await self._persist_risk_event(
                "PROTECTIVE_ORDER_UNVERIFIED",
                {
                    "protective_id": row.protective_id,
                    "account_id": row.account_id,
                    "contract": row.contract,
                    "reason": f"执行异常后成交投影查询失败: {query_exc}",
                },
                severity=RiskSeverity.CRITICAL,
                instance_id=row.instance_id,
            )
            return
        actual_filled = max(closed_after - closed_before, Decimal("0"))
        after = await self._protective_position(session, row)
        if after is None:
            await self._persist_risk_event(
                "PROTECTIVE_ORDER_UNVERIFIED",
                {
                    "protective_id": row.protective_id,
                    "account_id": row.account_id,
                    "contract": row.contract,
                    "actual_filled": actual_filled,
                    "reason": f"执行异常后持仓查询不可信: {exc}",
                },
                severity=RiskSeverity.CRITICAL,
                instance_id=row.instance_id,
            )
            return
        total_after = after[0]
        if total_after <= 0:
            with contextlib.suppress(Exception):
                await mark_triggered_result(row.id, status="FILLED", error=f"执行异常后对账无持仓: {exc}")
            self._note_protective_rearm(row.id, success=True)
            return
        target_cap = original if original < total_before else total_before
        remaining = max(target_cap - actual_filled, Decimal("0"))
        if remaining > total_after:
            remaining = total_after
        if remaining <= 0:
            with contextlib.suppress(Exception):
                await mark_triggered_result(
                    row.id,
                    status="FILLED",
                    error=f"执行异常后本单已平量达到计划量: {exc}",
                )
            self._note_protective_rearm(row.id, success=True)
            return
        cleared, why = await self._cancel_residual_protective_orders(session, row)
        if not cleared:
            self._note_protective_rearm(row.id, success=False)
            await self._persist_risk_event(
                "PROTECTIVE_REARM_BLOCKED",
                {
                    "protective_id": row.protective_id,
                    "account_id": row.account_id,
                    "contract": row.contract,
                    "reason": why,
                },
                severity=RiskSeverity.CRITICAL,
                instance_id=row.instance_id,
            )
            return
        if actual_filled <= 0:
            attempts = self._note_protective_rearm(row.id, success=False)
            if attempts > PROTECTIVE_REARM_MAX_ATTEMPTS:
                await self._persist_risk_event(
                    "PROTECTIVE_REARM_EXHAUSTED",
                    {
                        "protective_id": row.protective_id,
                        "account_id": row.account_id,
                        "contract": row.contract,
                        "attempts": attempts,
                        "reason": str(exc),
                    },
                    severity=RiskSeverity.CRITICAL,
                    instance_id=row.instance_id,
                )
                return
        else:
            self._note_protective_rearm(row.id, success=True)
        with contextlib.suppress(Exception):
            await rearm_protective(
                row.id,
                quantity=remaining,
                error=f"执行异常，剩余 {remaining} 手继续保护: {exc}",
            )
        await self._persist_risk_event(
            "PROTECTIVE_ORDER_UNCONFIRMED",
            {
                "protective_id": row.protective_id,
                "account_id": row.account_id,
                "contract": row.contract,
                "actual_filled": actual_filled,
                "remaining": remaining,
                "error": str(exc),
            },
            severity=RiskSeverity.HIGH,
            instance_id=row.instance_id,
        )
