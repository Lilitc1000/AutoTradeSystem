"""B8-C2：OrderIntent → trade_gateway 执行适配（纯函数，可单测）。

本模块不连接 Redis/DB：

- ``build_order_payload`` 把已经完成执行前校验的 ``LiveIntent`` 转成
  ``trade.order`` 协议；``signal_id`` 固定为 **intent_id**（23 字符，兼容
  ``orders.signal_id VARCHAR(32)``），使 ``trade.order.status`` 回执能精确
  回写 intent（幂等键同源，重复发布被 trade_gateway 抑制）。
- **平仓方向必须反转**：``LiveIntent.direction`` 是持仓方向（LONG/SHORT），
  而报单方向是成交方向。LONG 持仓平仓报 SHORT、SHORT 持仓平仓报 LONG，
  与回测 ``strategy_ir_runtime._apply_close`` / ``signal_pipeline`` 一致。
- **SHFE 平今/平昨必须先拆分**：``split_close_plans_for_intent`` 用柜台
  持仓快照的今昨构成生成 ``CLOSE_TODAY``/``CLOSE_YESTERDAY`` 计划；拿不到
  快照（或可平量不足）时返回空计划，调用方必须取消 intent，绝不下发固定
  ``CLOSE``（会被柜台按“持仓不足”拒单或误平昨仓）。
- ``parse_order_status`` 只解析与 intent 回写有关的字段；ERROR 带 order_id
  时只能标记该订单腿终态（多腿由 runtime 按 ``_OrderLegs`` 收敛），无
  order_id 时不得按 intent 累计/终结；FILLED/PARTIAL 按累计成交量回写
  （不是本笔量）。
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from .....common.instrument_registry import get_instrument
from .....common.order_dto import OrderCommand
from .....common.types import Price, Quantity
from ....domain.model.instrument import SHFE_LIKE_EXCHANGES
from ....domain.model.order import Offset, PriceType
from ....domain.model.signal import Direction
from ....infrastructure.messaging.bus_order_port import command_to_payload
from ...execution import DerivedPosition, split_close_plans
from .strategy_live_runtime import LiveIntent

STATUS_ERROR = "ERROR"
STATUS_FILLED = "FILLED"
STATUS_PARTIAL = "PARTIAL"
STATUS_CANCELLED = "CANCELLED"
STATUS_REJECTED = "REJECTED"


@dataclass(frozen=True)
class LiveExecutionAck:
    """``trade.order.status`` 中与 intent 回写相关的字段。"""

    signal_id: str
    status: str
    filled: Decimal = Decimal("0")
    error_code: str | None = None
    message: str | None = None
    order_id: str | None = None
    account_id: int | None = None
    instance_id: str | None = None

    @property
    def is_reject(self) -> bool:
        """柜台报错回执（C2：只能按 order_id 标记单腿，不能直接终结 intent）。"""
        return self.status == STATUS_ERROR

    @property
    def complete(self) -> bool:
        return self.status == STATUS_FILLED


@dataclass(frozen=True)
class CloseOrderPlan:
    """SHFE 平仓拆单的一条报单腿。"""

    offset: Offset
    quantity: Decimal


def order_direction(intent: LiveIntent) -> Direction:
    """intent 的持仓方向 → 实际报单方向（CLOSE 反向，与回测/CTP 一致）。"""
    holding = str(intent.direction).upper()
    if intent.action == "OPEN":
        return Direction.LONG if holding == "LONG" else Direction.SHORT
    return Direction.SHORT if holding == "LONG" else Direction.LONG


def build_order_payload(
    intent: LiveIntent,
    *,
    account_id: int | None,
    limit_price: Decimal,
    offset: Offset | None = None,
    quantity: Decimal | None = None,
) -> dict[str, object]:
    """``LiveIntent`` → ``trade.order`` payload（执行 bar 开盘限价）。

    - OPEN → ``Offset.OPEN`` 且方向 = 持仓方向；CLOSE → 方向恒为持仓反向；
    - SHFE 平仓由调用方传入拆好的 ``offset``（``CLOSE_TODAY``/
      ``CLOSE_YESTERDAY``）与对应腿数量；未拆分时默认 ``CLOSE``，调用方
      仍应在 SHFE 品种上先走 ``split_close_plans_for_intent``；
    - ``signal_id=intent.intent_id``（≤32），用于回执精确匹配；不能直接用
      64 字符的 ``intent_key``，否则 orders.signal_id 溢出；
    - 限价 = 执行 bar open，不回退到信号 bar 收盘价。
    """
    order_offset = offset or (
        Offset.OPEN if intent.action == "OPEN" else Offset.CLOSE
    )
    order_quantity = Quantity(
        Decimal(quantity) if quantity is not None else Decimal(intent.quantity)
    )
    command = OrderCommand(
        instance_id=intent.instance_id,
        contract=intent.contract,
        symbol=intent.symbol,
        direction=order_direction(intent),
        offset=order_offset,
        quantity=order_quantity,
        price_type=PriceType.LIMIT,
        limit_price=Price(limit_price),
        signal_id=intent.intent_id,
        account_id=account_id if account_id is not None else intent.account_id,
        # B8-C3：CODE ``ctx.open`` 的绝对止损/止盈必须随报单到 trade_gateway，
        # 成交回报再由 FillWriter 建保护单；不能在下单链路静默丢弃。
        stop_loss_price=(
            Price(intent.stop_loss_price)
            if intent.stop_loss_price is not None
            else None
        ),
        take_profit_price=(
            Price(intent.take_profit_price)
            if intent.take_profit_price is not None
            else None
        ),
    )
    return command_to_payload(command)


def is_shfe_like_contract(symbol: str, contract: str) -> bool:
    """品种是否区分平今/平昨（SHFE/INE）；元数据缺失按 fail-closed 视为 True。

    元数据缺失时不能假设“通用 CLOSE 可以平昨”，否则 SHFE 平今持仓会被
    柜台拒单；调用方拿不到可信判断应走取消路径（返回 True 后仍需今昨快照）。
    """
    try:
        instrument = get_instrument(symbol, contract)
    except KeyError:
        return True
    return instrument.exchange in SHFE_LIKE_EXCHANGES


def split_close_plans_for_intent(
    intent: LiveIntent,
    positions: list[DerivedPosition],
    *,
    is_shfe: bool,
) -> list[CloseOrderPlan]:
    """按柜台今昨构成生成平仓报单计划；不可平/明细不足返回空列表。

    ``intent.direction`` 是持仓方向，``split_close_plans`` 需要的是报单
    （平仓）方向，因此这里先反转。SHFE 返回 ``CLOSE_YESTERDAY`` 在前、
    ``CLOSE_TODAY`` 在后（先平昨，与人工平仓一致）；非 SHFE 只返回一条
    ``CLOSE``。数量超过柜台可平总量时返回空，禁止“按本地账本盲平”。
    """
    close_direction = (
        "SHORT" if str(intent.direction).upper() == "LONG" else "LONG"
    )
    plans = split_close_plans(
        intent.contract,
        close_direction,
        Decimal(intent.quantity),
        positions,
        is_shfe,
    )
    return [CloseOrderPlan(offset=offset, quantity=lots) for offset, lots in plans]


def order_id_for_payload(payload: dict[str, object]) -> str | None:
    """由已发布 payload 推导柜台 order_id（``{instance_id}-{idempotency_key}``）。

    trade_gateway/CTP 的订单身份就是这两段拼接（adapters.submit）；策略侧
    在发布后登记该映射，才能用 ``trade.fill.order_id`` 精确回写 intent。
    """
    instance_id = str(payload.get("instance_id") or "")
    key = str(payload.get("idempotency_key") or "")
    if not instance_id or not key:
        return None
    return f"{instance_id}-{key}"


def parse_order_status(payload: dict[str, object]) -> LiveExecutionAck | None:
    """解析 ``trade.order.status``；缺少 signal_id/status 的回执忽略。"""
    signal_id = str(payload.get("signal_id") or "").strip()
    status = str(payload.get("status") or "").strip().upper()
    if not status:
        return None
    if not signal_id and not payload.get("order_id"):
        return None
    filled = _decimal(payload.get("filled")) or _decimal(
        payload.get("filled_quantity")
    )
    error_code = str(payload.get("error_code") or "").strip() or None
    message = str(payload.get("msg") or "").strip() or None
    if status == STATUS_ERROR and error_code is None:
        error_code = message or "ORDER_ERROR"
    account_id = payload.get("account_id")
    return LiveExecutionAck(
        signal_id=signal_id,
        status=status,
        filled=filled or Decimal("0"),
        error_code=error_code,
        message=message,
        order_id=str(payload.get("order_id") or "").strip() or None,
        account_id=account_id if isinstance(account_id, int) else None,
        instance_id=str(payload.get("instance_id") or "").strip() or None,
    )


def _decimal(value: object) -> Decimal | None:
    if value in (None, ""):
        return None
    try:
        return Decimal(str(value))
    except ArithmeticError:
        return None


__all__ = [
    "CloseOrderPlan",
    "LiveExecutionAck",
    "STATUS_CANCELLED",
    "STATUS_ERROR",
    "STATUS_FILLED",
    "STATUS_PARTIAL",
    "STATUS_REJECTED",
    "build_order_payload",
    "is_shfe_like_contract",
    "order_direction",
    "order_id_for_payload",
    "parse_order_status",
    "split_close_plans_for_intent",
]
