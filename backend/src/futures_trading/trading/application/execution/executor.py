"""执行器：把"目标数量"变成真实成交（方案②追单循环）。

背景（为什么需要这层）：
- 形态型策略只关心"到目标仓位"，不关心单点价格；
- 但限价单在盘口深度不足时只会部分成交（用户场景：要 10 手，对手盘仅 2 手），
  剩余量永远挂在队列里等不到；
- SHFE（上期所）不支持市价单（错误码 79「不被支持的报单类型」，
  夜盘联调 21:19 实锤），所以"市价"的正确实现是**对手价 + N tick 的限价单**。

解法：对手价 ± N tick 发限价单 → 未成交部分撤单 → 以更激进价格重发 →
循环直到全部成交 / 达到最大次数 / 触及滑点上限（宁可少开不多亏）。

分层原则：策略层只输出目标 delta（+10 手），执行层负责订单生命周期；
OrderPort 接口不变，执行器是它的上层使用者。
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Any
from uuid import uuid4

from futures_trading.common.instrument import Instrument
from futures_trading.common.order_contract import Direction, PriceType

from ....common.market_data_dto import Tick
from ....common.order_dto import OrderCommand
from ....common.types import ZERO, Price, Quantity
from ...domain.model.order import Order, OrderStatus
from ...domain.ports import OrderPort
from .executor_guard import GuardedExecutionMixin
from .trade_guard_policy import TradeGuardBlocked, TradeGuardPort

__all__ = ["ExecutionConfig", "ExecutionResult", "ExecutionService"]

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ExecutionConfig:
    """追单执行参数。"""

    tick_offset: int = 2  # 首轮相对对手价的偏移（tick 数）
    chase_step_ticks: int = 2  # 每轮追加的偏移（越追越激进）
    timeout_seconds: float = 3.0  # 单轮等待成交的时间
    poll_interval: float = 0.2  # 轮询订单状态间隔
    max_attempts: int = 4  # 最大轮次（含首轮）
    max_slippage_ticks: int = 12  # 累计滑点上限（相对首轮参考价）
    # 撤单是异步的，柜台可能已成交而回报未到。未等到终态/撤单确认
    # 时禁止直接重发（否则迟到成交叠加会让累计量超过 requested）。
    cancel_confirm_seconds: float = 2.0

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            raise ValueError("max_attempts 至少为 1")
        if self.tick_offset < 0 or self.chase_step_ticks < 0:
            raise ValueError("tick 偏移不能为负")
        if self.cancel_confirm_seconds < 0:
            raise ValueError("cancel_confirm_seconds 不能为负")


@dataclass(frozen=True)
class ExecutionResult:
    """执行结果。"""

    requested: Quantity
    filled: Quantity
    remaining: Quantity
    attempts: int
    avg_price: Price | None
    completed: bool
    # 只有柜台明确拒单（订单终态 REJECTED 且零成交）才允许调用方
    # 把保护单置 REJECTED；撤单未确认/超时/网络异常一律为 False。
    rejected: bool = False
    # 保护单追价中途被 Trade Guard 阻断：保留已提交轮次的 filled/attempts，
    # 并带出稳定错误（仅 execute_attempt 部分结果路径使用；首轮被阻断仍抛异常）。
    blocked_code: str | None = None
    blocked_message: str | None = None
    # 本次执行实际提交过的订单 ID（按提交顺序；多轮追价/分批各一笔），
    # 供调用方（保护单等）记录真实 orders.order_id 而不是业务 signal_id。
    order_ids: tuple[str, ...] = ()
    # 上述订单中已有成交的 ID（按提交顺序）；无成交时为空。
    filled_order_ids: tuple[str, ...] = ()

    @property
    def fill_ratio(self) -> Decimal:
        """成交比例（0~1）。"""
        if Decimal(self.requested) == ZERO:
            return ZERO
        return Decimal(self.filled) / Decimal(self.requested)


class ExecutionService(GuardedExecutionMixin):
    """追单执行器。

    tick_provider：``(contract, account_id) -> Tick | None``，返回该账号该合约
    的最新行情；无行情时返回 None（由调用方决定回落/拒绝）。LIVE 的 provider
    必须经 ``QuoteSnapshotReader`` 只取本账号 CTP 行情。
    """

    def __init__(
        self,
        order_port: OrderPort,
        tick_provider: Callable[[str, int | None], Tick | None],
        instruments: dict[str, Instrument],
        config: ExecutionConfig | None = None,
        *,
        overfill_sink: Callable[[dict[str, Any]], None] | None = None,
        cancel_marker: Callable[[str], Awaitable[None]] | None = None,
        trade_guard: TradeGuardPort | None = None,
    ) -> None:
        self.orders = order_port
        self.ticks = tick_provider
        self.instruments = instruments
        self.config = config or ExecutionConfig()
        # 超量兜底：订单/成交落库层（refresh_order_fill）会写 P0 风险事件，
        # 执行层额外提供可选回调（不引入 application → infrastructure 依赖）。
        self._overfill_sink = overfill_sink
        # INV-F10-24：执行器自身追价撤单必须留下可辨识标记，人工平仓 runner
        # 才能区分“执行器撤单可重试”与“用户/外部撤单不重报”。标记落库由
        # 装配层注入（trade_gateway），回测/单测默认不写任何 DB。
        self._cancel_marker = cancel_marker
        # Trade Guard（可选）：实盘会话注入；同步路径注入时 fail-closed。
        self._trade_guard = trade_guard
        # F-82：记录“已真正交给 OrderPort 提交”的幂等键。出口占位行只有在
        # 未提交柜台时才允许置 REJECTED；已提交但执行期异常的订单必须保持
        # PENDING 等投影/对账，绝不能误判为废单。有界防常驻进程内存增长。
        self._submitted_keys: set[str] = set()
        self._submitted_queue: deque[str] = deque(maxlen=5000)

    # ---- 价格计算 ----

    def _tick_size(self, symbol: str) -> Decimal:
        instrument = self.instruments.get(symbol)
        return Decimal(instrument.tick_size) if instrument is not None else Decimal("1")

    def _reference_price(self, direction: Direction, tick: Tick | None) -> Decimal | None:
        """参考价：买入取卖一（对手价），卖出取买一；缺失回落最新价。"""
        if tick is None:
            return None
        if direction is Direction.LONG:
            return Decimal(tick.ask_price) if tick.ask_price is not None else Decimal(tick.last_price)
        return Decimal(tick.bid_price) if tick.bid_price is not None else Decimal(tick.last_price)

    def _chase_price(self, direction: Direction, reference: Decimal, attempt: int, symbol: str) -> Decimal:
        """第 attempt 轮的限价：对手价 ± (offset + (attempt-1)*step) 个 tick。"""
        step = self.config.tick_offset + (attempt - 1) * self.config.chase_step_ticks
        delta = self._tick_size(symbol) * step
        # 买入向上追（更容易成交），卖出向下追
        return reference + delta if direction is Direction.LONG else reference - delta

    def _slippage_exceeded(self, direction: Direction, reference: Decimal, price: Decimal, symbol: str) -> bool:
        """滑点保护：相对参考价的偏移超过上限则停止追单。"""
        limit = self._tick_size(symbol) * self.config.max_slippage_ticks
        diff = price - reference if direction is Direction.LONG else reference - price
        return diff > limit

    @staticmethod
    def _is_resting_limit(command: OrderCommand) -> bool:
        """用户显式限价单 = 挂单意图，必须原价提交、不追价（P0）。

        只有 MARKET（以及未来 OPPONENT/LAST 语义）才需要翻译成对手价追单；
        旧实现对所有单都调用 ``_chase_price``，用户限价 2900 会被改成
        对手价 3011 并立即成交，无法构造挂单/部分成交。
        """
        return command.price_type is PriceType.LIMIT and command.limit_price is not None

    def _resting_result(self, command: OrderCommand, order: Order) -> ExecutionResult:
        """原价限价单的执行结果：不撤单，未成交部分继续挂在柜台。"""
        current = self.orders.query(order.order_id) or order
        filled = Decimal(current.filled_quantity)
        requested = Decimal(command.quantity)
        order_id = str(current.order_id)
        return ExecutionResult(
            requested=Quantity(requested),
            filled=Quantity(filled),
            remaining=Quantity(max(requested - filled, ZERO)),
            attempts=1,
            avg_price=Price(Decimal(current.avg_fill_price)) if current.avg_fill_price else None,
            completed=filled >= requested,
            rejected=self._round_rejected([order]),
            order_ids=(order_id,),
            filled_order_ids=(order_id,) if filled > ZERO else (),
        )

    def _submit_resting_limit_sync(self, command: OrderCommand) -> tuple[Order, ExecutionResult]:
        """LIMIT 原价提交一次并等待回报；未成交不撤单（保留挂单）。"""
        order = self.orders.submit(command)
        self._remember_submit(command)
        self._wait_fill_sync(order, self.config.timeout_seconds)
        return order, self._resting_result(command, order)

    async def _submit_resting_limit(self, command: OrderCommand, *, attempt_key: str | None = None) -> ExecutionResult:
        """异步入口的 LIMIT 原价提交（不追价、不撤单）；提交前过 guard。"""
        order = await self._async_submit(command, attempt_key=attempt_key)
        await self._wait_fill(order, self.config.timeout_seconds)
        return self._resting_result(command, order)

    # ---- 多轮订单汇总（P0）----

    def _round_filled(self, orders: list[Order]) -> Decimal:
        """汇总本次执行所有轮次的成交（以 OrderPort 最新视图为准）。

        每轮必须使用独立 order_id；否则后一轮 submit 会覆盖前一轮对象，
        query 永远看不到旧轮成交，执行器会重复追单/超量。
        """
        total = Decimal("0")
        for order in orders:
            current = self.orders.query(order.order_id) or order
            total += Decimal(current.filled_quantity)
        return total

    def _round_rejected(self, orders: list[Order]) -> bool:
        """所有轮次都被柜台明确拒单（且零成交）才返回 True。

        撤单未确认、超时、网络异常都不会把订单推进到 REJECTED，
        因此不会误判为“柜台拒单”而关闭保护单。
        """
        if not orders:
            return False
        for order in orders:
            current = self.orders.query(order.order_id) or order
            if current.status is not OrderStatus.REJECTED:
                return False
            if Decimal(current.filled_quantity) > ZERO:
                return False
        return True

    def _cancel_and_wait_sync(self, order: Order, *, execution_id: str = "", attempt: int = 0) -> bool:
        """撤单并等待终态/撤单确认；返回 False 表示不能安全重发。

        同步路径在事件循环外，无法 await 落库，因此不写
        ``order.cancel.executor`` 标记；实盘人工平仓/保护单均走异步入口。
        """
        current = self.orders.query(order.order_id) or order
        if current.is_final:
            logger.info(
                "无需撤单：订单已终态 execution_id=%s attempt=%d order_id=%s status=%s filled=%s",
                execution_id,
                attempt,
                order.order_id,
                current.status,
                current.filled_quantity,
            )
            return True
        logger.info(
            "撤单请求 execution_id=%s attempt=%d order_id=%s reason=%s status=%s filled=%s cancel_confirm_seconds=%s",
            execution_id,
            attempt,
            order.order_id,
            "unfilled_after_wait",
            current.status,
            current.filled_quantity,
            self.config.cancel_confirm_seconds,
        )
        try:
            self.orders.cancel(order.order_id)
        except Exception as exc:  # noqa: BLE001 - 撤单失败不得继续追单
            logger.warning(
                "撤单失败，停止追单 reason=cancel_error execution_id=%s attempt=%d order_id=%s error=%s",
                execution_id,
                attempt,
                order.order_id,
                exc,
            )
            return False
        deadline = time.monotonic() + self.config.cancel_confirm_seconds
        while True:
            current = self.orders.query(order.order_id) or order
            if current.is_final:
                logger.info(
                    "撤单确认 execution_id=%s attempt=%d order_id=%s status=%s filled=%s",
                    execution_id,
                    attempt,
                    order.order_id,
                    current.status,
                    current.filled_quantity,
                )
                return True
            if time.monotonic() >= deadline:
                break
            time.sleep(self.config.poll_interval)
        logger.warning(
            "撤单未确认，停止追单 reason=cancel_confirm_timeout execution_id=%s "
            "attempt=%d order_id=%s status=%s filled=%s wait_seconds=%s",
            execution_id,
            attempt,
            order.order_id,
            current.status,
            current.filled_quantity,
            self.config.cancel_confirm_seconds,
        )
        return False

    def _report_overfill(self, command: OrderCommand, requested: Decimal, filled: Decimal) -> None:
        logger.error(
            "执行超量：contract=%s requested=%s filled=%s（已上报 P0 风险事件）",
            command.contract,
            requested,
            filled,
        )
        if self._overfill_sink is not None:
            try:
                self._overfill_sink(
                    {
                        "contract": command.contract,
                        "symbol": command.symbol,
                        "instance_id": command.instance_id,
                        "signal_id": command.signal_id or "",
                        "account_id": str(command.account_id or ""),
                        "requested": str(requested),
                        "filled": str(filled),
                    }
                )
            except Exception:
                logger.exception("执行超量风险事件上报失败")

    # ---- OrderPort 协议（鸭子类型：策略层/运行时零改动）----

    def submit(self, command: OrderCommand) -> Order:
        """OrderPort 入口：同步追单执行（pipeline 无感，拿到的就是执行器）。

        SHFE 无市价单（错误码 79）——策略层的 MARKET 语义由这里翻译为
        "对手价 ± N tick 限价 + 未成交撤单重发"；用户显式 LIMIT 则原价
        提交一次、保留挂单，绝不追价（P0）。
        """
        self._reject_guarded_sync("报单")
        order, _result = self._execute_sync(command)
        return order

    def cancel(self, order_id: str) -> Order:
        """同步撤单；注入 guard 时 fail-closed（真实路径改走 cancel_guarded）。"""
        self._reject_guarded_sync("撤单")
        return self.orders.cancel(order_id)

    def query(self, order_id: str) -> Order | None:
        return self.orders.query(order_id)

    # ---- 同步执行（策略管线是同步的）----

    def execute_sync(self, command: OrderCommand) -> ExecutionResult:
        """同步版追单执行（与 execute 等价，供同步调用方用）。"""
        self._reject_guarded_sync("报单")
        _order, result = self._execute_sync(command)
        return result

    def _summarize_rounds(
        self,
        command: OrderCommand,
        round_orders: list[Order],
        requested: Decimal,
        attempts: int,
        execution_id: str,
    ) -> ExecutionResult:
        """汇总多轮追单的成交量/均价并记录结束日志（同步/异步共用）。"""
        filled_total = self._round_filled(round_orders)
        if filled_total > requested:
            self._report_overfill(command, requested, filled_total)
        remaining = max(requested - filled_total, ZERO)
        notional = Decimal("0")
        order_ids: list[str] = []
        filled_order_ids: list[str] = []
        for order in round_orders:
            current = self.orders.query(order.order_id) or order
            order_ids.append(str(current.order_id))
            filled = Decimal(current.filled_quantity)
            if filled > ZERO:
                filled_order_ids.append(str(current.order_id))
            if filled > ZERO and current.avg_fill_price is not None:
                notional += filled * Decimal(current.avg_fill_price)
        avg = notional / filled_total if filled_total > ZERO else None
        logger.info(
            "追价结束 execution_id=%s contract=%s requested=%s filled=%s "
            "remaining=%s attempts=%d completed=%s avg_price=%s",
            execution_id,
            command.contract,
            requested,
            filled_total,
            remaining,
            attempts,
            remaining <= ZERO,
            avg,
        )
        return ExecutionResult(
            requested=Quantity(requested),
            filled=Quantity(filled_total),
            remaining=Quantity(remaining),
            attempts=attempts,
            avg_price=Price(avg) if avg is not None else None,
            completed=remaining <= ZERO,
            rejected=self._round_rejected(round_orders),
            order_ids=tuple(order_ids),
            filled_order_ids=tuple(filled_order_ids),
        )

    def _execute_sync(self, command: OrderCommand) -> tuple[Order, ExecutionResult]:
        # LIMIT + 用户限价是明确的挂单意图，原价提交一次，绝不追价。
        if self._is_resting_limit(command):
            return self._submit_resting_limit_sync(command)
        tick = self.ticks(command.contract, command.account_id)
        reference = self._reference_price(command.direction, tick)
        if reference is None:
            order = self._submit_once_sync(command)
            current = self.orders.query(order.order_id) or order
            filled = Decimal(current.filled_quantity)
            order_id = str(current.order_id)
            result = ExecutionResult(
                requested=command.quantity,
                filled=Quantity(filled),
                remaining=Quantity(max(Decimal(command.quantity) - filled, ZERO)),
                attempts=1,
                avg_price=Price(Decimal(current.avg_fill_price)) if current.avg_fill_price else None,
                completed=current.is_final,
                rejected=self._round_rejected([order]),
                order_ids=(order_id,),
                filled_order_ids=(order_id,) if filled > ZERO else (),
            )
            return order, result

        requested = Decimal(command.quantity)
        attempts = 0
        round_orders: list[Order] = []
        execution_id = uuid4().hex[:12]

        for attempt in range(1, self.config.max_attempts + 1):
            remaining = requested - self._round_filled(round_orders)
            if remaining <= ZERO:
                break
            price = self._chase_price(command.direction, reference, attempt, command.symbol)
            if self._slippage_exceeded(command.direction, reference, price, command.symbol):
                break  # 滑点保护：宁可少开不多亏
            attempts = attempt
            round_command = replace(
                command,
                quantity=Quantity(remaining),
                # MARKET/对手价语义必须落成 LIMIT 追价单（SHFE/SimNow
                # 不支持市价单）；LIMIT 分支已在上面拦截。
                price_type=PriceType.LIMIT,
                limit_price=Price(price),
                # F-82：第一轮沿用原始幂等键，使出口占位行（trade_gateway
                # 按原 command 占位）与首笔柜台订单落在同一 order_id；后续
                # 轮次才换新 round_id，保持多轮追单各自独立（P0）。
                round_id=command.round_id if attempt == 1 else f"{execution_id}-{attempt}",
            )
            order = self.orders.submit(round_command)
            self._remember_submit(round_command)
            round_orders.append(order)
            logger.info(
                "追价提交 execution_id=%s attempt=%d resubmit=%s order_id=%s "
                "contract=%s direction=%s remaining=%s limit_price=%s "
                "price_type=LIMIT wait_seconds=%s cancel_confirm_seconds=%s",
                execution_id,
                attempt,
                attempt > 1,
                order.order_id,
                command.contract,
                command.direction,
                remaining,
                price,
                self.config.timeout_seconds,
                self.config.cancel_confirm_seconds,
            )
            self._wait_fill_sync(order, self.config.timeout_seconds)
            current = self.orders.query(order.order_id) or order
            logger.info(
                "追价轮次结果 execution_id=%s attempt=%d order_id=%s status=%s filled=%s remaining=%s",
                execution_id,
                attempt,
                order.order_id,
                current.status,
                current.filled_quantity,
                max(requested - self._round_filled(round_orders), ZERO),
            )
            # 未等到终态/撤单确认就不得进入下一轮重发。
            if not self._cancel_and_wait_sync(order, execution_id=execution_id, attempt=attempt):
                break

        result = self._summarize_rounds(command, round_orders, requested, attempts, execution_id)
        assert round_orders, "至少应提交一轮订单"
        return round_orders[-1], result

    def _submit_once_sync(self, command: OrderCommand) -> Order:
        """无行情回落：原样提交一次并等待成交。"""
        order = self.orders.submit(command)
        self._remember_submit(command)
        self._wait_fill_sync(order, self.config.timeout_seconds)
        return order

    def _wait_fill_sync(self, order: Order, timeout: float) -> Decimal:
        """轮询订单成交数量（OrderPort.query），直到全部成交/终态/超时。"""
        deadline = time.monotonic() + timeout
        last = Decimal(order.filled_quantity)
        while True:
            current = self.orders.query(order.order_id)
            if current is not None:
                last = Decimal(current.filled_quantity)
                if current.is_final:
                    return last
            if time.monotonic() >= deadline:
                return last
            time.sleep(self.config.poll_interval)

    # ---- 异步执行主循环（原有入口，回测/异步调用方用）----

    async def execute(self, command: OrderCommand, tick: Tick | None = None) -> ExecutionResult:
        """执行指令，返回成交结果（尽量把 requested 全部成交）。"""
        return await self._execute_async(command, tick=tick, attempt_key=None)

    async def execute_attempt(
        self, command: OrderCommand, tick: Tick | None = None, *, attempt_key: str
    ) -> ExecutionResult:
        """带显式 attempt_key 的异步执行（保护单重复触发用；其余走 execute）。

        每轮提交使用独立的 ``{attempt_key}:rN`` 键（首轮 ``:r1`` 仍幂等）；
        若中途轮次被 Trade Guard 阻断且此前已有提交，返回已提交轮次的部分
        ExecutionResult（带 blocked_code/blocked_message），不丢弃部分成交。
        """
        if not attempt_key:
            raise ValueError("attempt_key 不能为空")
        return await self._execute_async(command, tick=tick, attempt_key=attempt_key)

    @staticmethod
    def _round_attempt_key(attempt_key: str | None, attempt: int) -> str | None:
        """显式 attempt_key 按轮次派生（首轮 :r1 稳定幂等）；默认路径沿用幂等键。"""
        return f"{attempt_key}:r{attempt}" if attempt_key else None

    async def _execute_async(
        self,
        command: OrderCommand,
        *,
        tick: Tick | None,
        attempt_key: str | None,
    ) -> ExecutionResult:
        # LIMIT + 用户限价原价提交；只有 MARKET 语义才追价。
        first_attempt_key = self._round_attempt_key(attempt_key, 1)
        if self._is_resting_limit(command):
            return await self._submit_resting_limit(command, attempt_key=first_attempt_key)
        if tick is None:
            tick = self.ticks(command.contract, command.account_id)
        reference = self._reference_price(command.direction, tick)
        if reference is None:
            # 无行情：无法定价，直接按原指令提交一次（限价/市价由指令决定）
            return await self._submit_once(command, attempt_key=first_attempt_key)

        requested = Decimal(command.quantity)
        attempts = 0
        round_orders: list[Order] = []
        execution_id = uuid4().hex[:12]

        for attempt in range(1, self.config.max_attempts + 1):
            remaining = requested - self._round_filled(round_orders)
            if remaining <= ZERO:
                break
            price = self._chase_price(command.direction, reference, attempt, command.symbol)
            if self._slippage_exceeded(command.direction, reference, price, command.symbol):
                break  # 滑点保护：宁可少开不多亏
            attempts = attempt
            round_command = replace(
                command,
                quantity=Quantity(remaining),
                # SHFE/SimNow 不支持市价单；有行情参考价时一律翻译成限价追单。
                price_type=PriceType.LIMIT,
                limit_price=Price(price),
                # F-82：第一轮沿用原始幂等键，使出口占位行与首笔柜台订单
                # 落在同一 order_id；后续轮次才换新 round_id（多轮各自独立）。
                round_id=command.round_id if attempt == 1 else f"{execution_id}-{attempt}",
            )
            round_attempt_key = self._round_attempt_key(attempt_key, attempt)
            try:
                order = await self._async_submit(round_command, attempt_key=round_attempt_key)
            except TradeGuardBlocked as exc:
                # 保护单显式 attempt 路径：中途被阻断时保留已提交轮次的真实结果，
                # 避免调用方按 0 成交把剩余量重挂成全量。首轮被阻断仍向上抛出。
                if attempt_key is None or not round_orders:
                    raise
                partial = self._summarize_rounds(command, round_orders, requested, len(round_orders), execution_id)
                return replace(partial, blocked_code=exc.code, blocked_message=exc.message)
            round_orders.append(order)
            logger.info(
                "追价提交 execution_id=%s attempt=%d resubmit=%s order_id=%s "
                "contract=%s direction=%s remaining=%s limit_price=%s "
                "price_type=LIMIT wait_seconds=%s cancel_confirm_seconds=%s",
                execution_id,
                attempt,
                attempt > 1,
                order.order_id,
                command.contract,
                command.direction,
                remaining,
                price,
                self.config.timeout_seconds,
                self.config.cancel_confirm_seconds,
            )
            await self._wait_fill(order, self.config.timeout_seconds)
            current = self.orders.query(order.order_id) or order
            logger.info(
                "追价轮次结果 execution_id=%s attempt=%d order_id=%s status=%s filled=%s remaining=%s",
                execution_id,
                attempt,
                order.order_id,
                current.status,
                current.filled_quantity,
                max(requested - self._round_filled(round_orders), ZERO),
            )
            # 未成交/未终结则撤单，并等到终态/撤单确认后再重发；
            # 确认不了就停止（宁可少开，不让迟到成交叠加成超量）。
            if not await self._cancel_and_wait(
                order, execution_id=execution_id, attempt=attempt, account_id=command.account_id
            ):
                break

        return self._summarize_rounds(command, round_orders, requested, attempts, execution_id)

    async def _submit_once(self, command: OrderCommand, *, attempt_key: str | None = None) -> ExecutionResult:
        """无行情回落：原样提交一次并等待成交（提交前过 guard）。"""
        order = await self._async_submit(command, attempt_key=attempt_key)
        filled = await self._wait_fill(order, self.config.timeout_seconds)
        remaining = Decimal(command.quantity) - filled
        avg = Decimal(order.avg_fill_price) if (filled > ZERO and order.avg_fill_price) else None
        order_id = str(order.order_id)
        return ExecutionResult(
            requested=command.quantity,
            filled=Quantity(filled),
            remaining=Quantity(max(remaining, ZERO)),
            attempts=1,
            avg_price=Price(avg) if avg is not None else None,
            completed=remaining <= ZERO,
            rejected=self._round_rejected([order]),
            order_ids=(order_id,),
            filled_order_ids=(order_id,) if filled > ZERO else (),
        )

    async def _wait_fill(self, order: Order, timeout: float) -> Decimal:
        """轮询订单成交数量（OrderPort.query），直到全部成交/终态/超时。"""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        last = Decimal(order.filled_quantity)
        while True:
            current = self.orders.query(order.order_id)
            if current is not None:
                last = Decimal(current.filled_quantity)
                if current.is_final:
                    return last
            if loop.time() >= deadline:
                return last
            await asyncio.sleep(self.config.poll_interval)

    async def _mark_cancel(self, order_id: str) -> None:
        """落“执行器自身追价撤单”标记；失败只告警，不中断追单。

        标记是人工平仓 runner 的来源辨识依据（INV-F10-24）：缺失时 runner
        会把零成交 CANCELLED 按外部接管保守处理（转人工、不重报）。
        同步追单路径（``_cancel_and_wait_sync``）在事件循环外，无法 await
        落库；实盘人工平仓/保护单均走本异步入口。
        """
        if self._cancel_marker is None:
            return
        try:
            await self._cancel_marker(order_id)
        except Exception:
            logger.exception("执行器撤单标记写入失败 order_id=%s", order_id)

    async def _cancel_and_wait(
        self, order: Order, *, execution_id: str = "", attempt: int = 0, account_id: int | None = None
    ) -> bool:
        """撤单并等待终态/撤单确认；返回 False 表示不能安全重发。

        INV-F10-24：进入时订单已终态 CANCELLED 只可能是任务之外的外部撤单
        （执行器自身撤单一定发生在本次调用内），必须停止追价，避免把用户
        撤单当成“未成交可重试”。只有撤单请求发出后订单仍非终态，才确认
        是本次执行器撤销并写 ``order.cancel.executor``；投影滞后导致外部
        撤单先生效时不得误标。
        """
        current = self.orders.query(order.order_id) or order
        if current.is_final:
            if current.status is OrderStatus.CANCELLED:
                logger.warning(
                    "订单已由外部撤销，停止追单 reason=external_cancel "
                    "execution_id=%s attempt=%d order_id=%s filled=%s",
                    execution_id,
                    attempt,
                    order.order_id,
                    current.filled_quantity,
                )
                return False
            logger.info(
                "无需撤单：订单已终态 execution_id=%s attempt=%d order_id=%s status=%s filled=%s",
                execution_id,
                attempt,
                order.order_id,
                current.status,
                current.filled_quantity,
            )
            return True
        logger.info(
            "撤单请求 execution_id=%s attempt=%d order_id=%s reason=%s status=%s filled=%s cancel_confirm_seconds=%s",
            execution_id,
            attempt,
            order.order_id,
            "unfilled_after_wait",
            current.status,
            current.filled_quantity,
            self.config.cancel_confirm_seconds,
        )
        cancel_attempt_id: str | None = None
        if self._trade_guard is not None:
            try:
                cancel_attempt_id = await self._trade_guard.before_cancel(
                    order.order_id,
                    attempt_key=f"chase:{execution_id}:{order.order_id}:{attempt}",
                    account_id=account_id,
                    source="chase",
                    actor="execution_service",
                    reason="unfilled_after_wait",
                )
            except Exception:
                logger.exception("交易保护撤单前置钩子异常，继续撤单 order_id=%s", order.order_id)
        try:
            self.orders.cancel(order.order_id)
        except Exception as exc:  # noqa: BLE001 - 撤单失败不得继续追单
            await self._guard_mark(
                cancel_attempt_id, submitted=False, error=f"{type(exc).__name__}: {exc}", action="CANCEL"
            )
            logger.warning(
                "撤单失败，停止追单 reason=cancel_error execution_id=%s attempt=%d order_id=%s error=%s",
                execution_id,
                attempt,
                order.order_id,
                exc,
            )
            return False
        await self._guard_mark(cancel_attempt_id, submitted=True, action="CANCEL")
        # 投影滞后保护：外部撤单可能先于本次请求在本地投影生效，此时
        # ``cancel()`` 只是空转。请求后订单仍非终态才确认撤单由本次执行器
        # 发起并写标记；直接终态则不得写 ``order.cancel.executor``。
        after = self.orders.query(order.order_id) or order
        if after.is_final:
            if after.status is OrderStatus.CANCELLED:
                logger.warning(
                    "撤单请求前订单已被外部撤销，停止追单 reason=external_cancel "
                    "execution_id=%s attempt=%d order_id=%s filled=%s",
                    execution_id,
                    attempt,
                    order.order_id,
                    after.filled_quantity,
                )
                return False
            logger.info(
                "撤单请求后订单已终态，不写执行器撤单标记 execution_id=%s attempt=%d order_id=%s status=%s filled=%s",
                execution_id,
                attempt,
                order.order_id,
                after.status,
                after.filled_quantity,
            )
            return True
        await self._mark_cancel(order.order_id)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.config.cancel_confirm_seconds
        while True:
            current = self.orders.query(order.order_id) or order
            if current.is_final:
                logger.info(
                    "撤单确认 execution_id=%s attempt=%d order_id=%s status=%s filled=%s",
                    execution_id,
                    attempt,
                    order.order_id,
                    current.status,
                    current.filled_quantity,
                )
                return True
            if loop.time() >= deadline:
                break
            await asyncio.sleep(self.config.poll_interval)
        logger.warning(
            "撤单未确认，停止追单 reason=cancel_confirm_timeout execution_id=%s "
            "attempt=%d order_id=%s status=%s filled=%s wait_seconds=%s",
            execution_id,
            attempt,
            order.order_id,
            current.status,
            current.filled_quantity,
            self.config.cancel_confirm_seconds,
        )
        return False
