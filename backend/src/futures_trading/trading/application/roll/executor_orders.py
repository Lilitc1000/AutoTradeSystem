"""``RollExecutor`` 的下单/成交同步 mixin（async + DB）。

从 ``executor`` 原样搬出方法体：``_submit`` 是唯一下单出口（注入
``deps.submit``），``signal_id`` 由 ``order_signal_id`` 派生且 ≤32 字符；
重启按订单投影收敛腿进度、开新均价按全轮加权，顺序与幂等语义不变。
mixin 不定义 ``__init__`` / ``super()``；依赖属性与跨 mixin 方法在
``_ExecutorBase`` 类级声明。
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from decimal import Decimal

from sqlalchemy import select, update

from futures_trading.common.order_contract import Direction, Offset, PriceType
from futures_trading.common.risk_severity import RiskSeverity

from ....common.order_dto import OrderCommand
from ....common.types import ZERO, Quantity
from ...domain.roll_policy import (
    ROLL_LEG_GROUP_STRATEGY,
    ROLL_LEG_TYPE_CLOSE_OLD,
    ROLL_LEG_TYPE_OPEN_NEW,
)
from ...infrastructure.persistence.models import (
    Order,
    RollLeg,
    RollPlan,
    StrategyPositionOwnership,
)
from ..execution import (
    ExecutionResult,
)
from .executor_repository import (
    _find_order_by_command,
    _load_legs,
    _load_orders_by_signal,
    _order_id_of,
    _result_from_order,
)
from .executor_types import (
    ORDER_TERMINAL_STATUSES,
    RISK_PARTIAL_STUCK,
    RollOrderBlocked,
    _as_local,
    _ExecutorBase,
    order_signal_id,
)

logger = logging.getLogger(__name__)


class OrdersMixin(_ExecutorBase):
    def _order_command(
        self,
        plan: RollPlan,
        leg: RollLeg,
        *,
        instance_id: str,
        direction: Direction,
        offset: Offset,
        quantity: Quantity,
    ) -> OrderCommand:
        return OrderCommand(
            instance_id=instance_id,
            contract=leg.contract,
            symbol=plan.symbol,
            direction=direction,
            offset=offset,
            quantity=quantity,
            price_type=PriceType.MARKET,
            signal_id=order_signal_id(plan.plan_id, leg, offset),
            account_id=int(plan.account_id),
            # 外层重试必须换 round_id，否则幂等键与上一轮相同会被出口丢弃。
            round_id=f"rollr{int(plan.attempts) + 1}",
        )

    async def _submit(
        self, command: OrderCommand, plan: RollPlan, leg: RollLeg
    ) -> tuple[ExecutionResult | None, str | None, bool]:
        """提交并返回 ``(result, error, retryable)``。

        提交异常时先按幂等键/订单投影确认是否已落单：已落单/在途一律不换
        key 重下（P0）；未落单才按失败计数重试。
        """
        try:
            result = await self.deps.submit(command)
        except RollOrderBlocked as exc:
            logger.warning(
                "换月订单被门控拦截 plan=%s leg=%s reason=%s retryable=%s",
                plan.plan_id,
                leg.id,
                exc.reason,
                exc.retryable,
            )
            return None, f"BLOCKED:{exc.reason}", exc.retryable
        except Exception as exc:  # noqa: BLE001 - 必须确认是否已落单后再决定重试
            logger.warning("换月订单提交失败 plan=%s leg=%s: %s", plan.plan_id, leg.id, exc)
            existing = await _find_order_by_command(self._db(), command)
            if existing is not None:
                status = str(existing.status)
                if status not in ORDER_TERMINAL_STATUSES:
                    return None, "ORDER_IN_FLIGHT", True
                if Decimal(existing.filled_quantity) <= ZERO:
                    # 占位行已 REJECTED/CANCELLED 且 0 成交：明确计一次失败，
                    # 下一轮 attempts+1 → 新 round_id，不会被幂等占位永久卡死。
                    return None, "TERMINAL_ZERO_FILL", False
                return _result_from_order(existing), None, False
            return None, f"SUBMIT_ERROR:{type(exc).__name__}", False
        if result.rejected and Decimal(result.filled) <= ZERO:
            return None, "REJECTED", False
        return result, None, False

    async def _remember_leg_order(self, leg: RollLeg, command: OrderCommand, error: str) -> None:
        """记录本次订单号，确保下一轮按订单投影判断在途/已成交而不重下。"""
        order_id = _order_id_of(command)
        if leg.order_id == order_id:
            return
        await self._update_leg(leg.id, order_id=order_id, status="SUBMITTED", error=error)
        leg.order_id = order_id
        leg.status = "SUBMITTED"

    async def _sync_plan_filled(self, plan: RollPlan) -> None:
        legs = await _load_legs(self._db(), plan.plan_id)
        close_filled = sum(
            (Decimal(leg.filled_qty) for leg in legs if leg.leg_type == ROLL_LEG_TYPE_CLOSE_OLD),
            ZERO,
        )
        open_filled = sum(
            (Decimal(leg.filled_qty) for leg in legs if leg.leg_type == ROLL_LEG_TYPE_OPEN_NEW),
            ZERO,
        )
        await self._update_plan(plan.plan_id, close_filled=close_filled, open_filled=open_filled)
        plan.close_filled = close_filled
        plan.open_filled = open_filled
        # INV-ROLL-11：平旧成交只累加 closed_for_roll_qty，不递减 remaining。
        strategy_close = sum(
            (
                Decimal(leg.filled_qty)
                for leg in legs
                if leg.leg_type == ROLL_LEG_TYPE_CLOSE_OLD and leg.leg_group == ROLL_LEG_GROUP_STRATEGY
            ),
            ZERO,
        )
        if Decimal(plan.strategy_qty) > ZERO and strategy_close > ZERO:
            async with self._db().session() as session:
                await session.execute(
                    update(StrategyPositionOwnership)
                    .where(
                        StrategyPositionOwnership.account_id == plan.account_id,
                        StrategyPositionOwnership.symbol == plan.symbol,
                        StrategyPositionOwnership.released_at.is_(None),
                        StrategyPositionOwnership.rolling_plan_id == plan.plan_id,
                    )
                    .values(closed_for_roll_qty=strategy_close)
                )

    async def _group_fill_avg(self, plan: RollPlan, legs: Sequence[RollLeg], leg_group: str) -> Decimal | None:
        """该归属组开新腿的实际成交均价（价差迁移基准）。

        均价必须按**所有轮次**成交加权：先看本轮内存累计成交额（跨多次
        ``execute`` 调用），重启后按该腿 signal 前缀聚合订单成交；都无法
        覆盖累计成交量时返回 None（转人工，不伪造）。
        """
        total = ZERO
        notional = ZERO
        for leg in legs:
            if leg.leg_type != ROLL_LEG_TYPE_OPEN_NEW or leg.leg_group != leg_group:
                continue
            filled = Decimal(leg.filled_qty)
            if filled <= ZERO:
                continue
            avg = await self._leg_weighted_avg(plan, leg)
            if avg is None:
                return None
            total += filled
            notional += filled * avg
        if total <= ZERO:
            return None
        return notional / total

    async def _leg_weighted_avg(self, plan: RollPlan, leg: RollLeg) -> Decimal | None:
        """单腿全轮加权均价：内存累计成交额优先，其次订单投影聚合。"""
        filled = Decimal(leg.filled_qty)
        if filled <= ZERO:
            return None
        leg_id = int(leg.id)
        mem_qty = self._fill_qty.get(leg_id, ZERO)
        if mem_qty >= filled and mem_qty > ZERO:
            return self._fill_notional[leg_id] / mem_qty
        orders = await _load_orders_by_signal(self._db(), int(plan.account_id), [order_signal_id(plan.plan_id, leg)])
        priced = [order for order in orders if order.avg_fill_price is not None]
        db_qty = sum((Decimal(order.filled_quantity) for order in priced), ZERO)
        if db_qty >= filled and db_qty > ZERO:
            notional = sum(
                (
                    Decimal(order.filled_quantity)
                    * (Decimal(order.avg_fill_price) if order.avg_fill_price is not None else ZERO)
                    for order in priced
                ),
                ZERO,
            )
            return notional / db_qty
        return None

    def _price_validator(self, plan: RollPlan) -> Callable[[Decimal], bool] | None:
        """交易所价格范围校验器（可选注入；缺省只做 tick/相对均价校验）。"""
        validator = self.deps.price_validator
        if validator is None:
            return None

        def _check(price: Decimal) -> bool:
            result = validator(int(plan.account_id), plan.symbol, plan.new_contract, price)
            # None 已由 rebuild 前的可用性探针拦截；这里出现只说明报价在迁移
            # 期间消失：按不合法处理（恢复旧单转人工），不静默放行。
            return result is True

        return _check

    async def _strategy_instance(self, plan: RollPlan) -> str | None:
        """策略组订单的 ``instance_id``（来自活动 ownership；不新造实例）。"""
        if plan.plan_id in self._instance_ids:
            return self._instance_ids[plan.plan_id]
        async with self._db().session() as session:
            row = (
                await session.execute(
                    select(StrategyPositionOwnership)
                    .where(
                        StrategyPositionOwnership.account_id == plan.account_id,
                        StrategyPositionOwnership.symbol == plan.symbol,
                        StrategyPositionOwnership.released_at.is_(None),
                    )
                    .order_by((StrategyPositionOwnership.rolling_plan_id == plan.plan_id).desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
        instance = str(row.instance_id) if row is not None else None
        self._instance_ids[plan.plan_id] = instance
        return instance

    # ------------------------------------------------------------ DB/事件辅助

    async def _reconcile_legs(self, plan: RollPlan, legs: list[RollLeg]) -> bool:
        """重启/重入恢复：按已挂订单的累计成交量追平腿进度（只增不减）。

        订单仍在途时保留腿订单号，handler 提交前会等它收敛，避免重复下单；
        已对账完成仍长时间无终态 → 不猜测，转 ``MANUAL_REQUIRED``。
        返回 True 表示本轮已转人工。
        """
        prefixes = {
            int(leg.id): order_signal_id(plan.plan_id, leg)
            for leg in legs
            if leg.leg_type in (ROLL_LEG_TYPE_CLOSE_OLD, ROLL_LEG_TYPE_OPEN_NEW)
        }
        if not prefixes:
            return False
        rows = await _load_orders_by_signal(self._db(), int(plan.account_id), sorted(set(prefixes.values())))
        by_prefix: dict[str, list[Order]] = {prefix: [] for prefix in prefixes.values()}
        for row in rows:
            signal = str(row.signal_id or "")
            for prefix in by_prefix:
                if signal.startswith(prefix):
                    by_prefix[prefix].append(row)
                    break
        now = self.deps.now()
        account = self.deps.accounts.get(int(plan.account_id))
        can_judge_stuck = account is not None and account.resync_complete
        for leg in legs:
            leg_prefix = prefixes.get(int(leg.id))
            if leg_prefix is None:
                continue
            orders = by_prefix.get(leg_prefix, [])
            if not orders:
                continue
            self._leg_order_status[int(leg.id)] = [str(order.status) for order in orders]
            # 多轮追单（不同 round_id）共享 signal 前缀：累计全部轮次成交，
            # 避免只读首轮 order_id 导致后轮成交漏记、剩余高估超量。
            filled = sum((Decimal(order.filled_quantity) for order in orders), ZERO)
            if filled > Decimal(leg.quantity):
                await self._overfill(plan, leg, filled)
                return True
            if filled > Decimal(leg.filled_qty):
                status = "FILLED" if filled >= Decimal(leg.quantity) else "SUBMITTED"
                await self._update_leg(leg.id, filled_qty=filled, status=status)
                leg.filled_qty = filled
                leg.status = status
            if can_judge_stuck:
                active = [order for order in orders if str(order.status) not in ORDER_TERMINAL_STATUSES]
                for order in active:
                    if (
                        order.updated_at is not None
                        and (now - _as_local(order.updated_at)).total_seconds() > self.deps.order_stuck_seconds
                    ):
                        await self._mark_manual(
                            plan,
                            f"ORDER_STUCK:{order.order_id}",
                            risk_rule=RISK_PARTIAL_STUCK,
                            severity=RiskSeverity.HIGH,
                        )
                        return True
        return False

    def _leg_order_active(self, leg: RollLeg) -> bool:
        statuses = self._leg_order_status.get(int(leg.id), [])
        return any(status not in ORDER_TERMINAL_STATUSES for status in statuses)
