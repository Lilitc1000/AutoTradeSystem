"""下单指令值对象：OrderCommand（跨模块共享契约）。

原 ``trading.application.dtos`` 中的 OrderCommand 原样下沉 kernel（G-08-B0）：
字段、默认值、幂等键计算保持不变，依赖 domain 的枚举/键函数作为类型契约。
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from ..trading.domain.model.order import Offset, PriceType, make_idempotency_key
from ..trading.domain.model.signal import Direction
from .types import Price, Quantity


@dataclass(frozen=True)
class OrderCommand:
    """通过风控终检后的可执行指令（带幂等键）。"""

    instance_id: str
    contract: str
    symbol: str
    direction: Direction
    offset: Offset
    quantity: Quantity
    price_type: PriceType
    limit_price: Price | None = None
    signal_id: str | None = None
    account_id: int | None = None
    stop_loss_price: Price | None = None
    take_profit_price: Price | None = None
    trailing_mode: str = "NONE"
    trail_distance: Decimal | None = None
    # 追单轮次标识：ExecutionService 每轮生成唯一值，使多轮订单拥有独立
    # order_id/幂等键（P0-2：同 key 会让后一轮覆盖前一轮的订单对象）。
    round_id: str | None = None
    # CTP-D（设计 §8.2）：保护单触发所用行情来源（ctp/tq_fallback）。普通
    # 开仓/平仓保持 None；tq_fallback 必须同时 reduce_only=True。
    quote_source: str | None = None
    # 显式只减仓标记：TQ 回退触发时为 True，禁止任何非减仓动作。
    reduce_only: bool = False

    @property
    def idempotency_key(self) -> str:
        signal_id = self.signal_id or ""
        return make_idempotency_key(
            self.instance_id, signal_id, self.direction, self.offset, self.contract, self.round_id
        )
