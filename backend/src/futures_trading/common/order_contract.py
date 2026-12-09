"""订单契约：跨模块共享的方向/开平/价格类型枚举与幂等键函数（kernel）。

枚举语义、值字符串与 ``make_idempotency_key`` 的输入顺序/分隔符/截断长度
是跨模块稳定契约，不得随调用方变化。
"""

from __future__ import annotations

import hashlib
from enum import StrEnum


class Direction(StrEnum):
    """交易方向。"""

    LONG = "LONG"
    SHORT = "SHORT"

    @property
    def opposite(self) -> Direction:
        return Direction.SHORT if self is Direction.LONG else Direction.LONG


class Offset(StrEnum):
    """开平标志。

    SHFE（上期所）特殊：平仓必须区分**平今**（'3'）与**平昨**（'1'）——
    混用/只用其一会被柜台拒单（"持仓不足"）。日内策略的平仓主体是平今，
    故枚举显式区分，由持仓今昨构成决定拆分（signal_pipeline._emit_close）。
    """

    OPEN = "OPEN"
    CLOSE = "CLOSE"  # 通用平仓（非 SHFE 交易所/不区分今昔的简化路径）
    CLOSE_TODAY = "CLOSE_TODAY"  # SHFE 平今
    CLOSE_YESTERDAY = "CLOSE_YESTERDAY"  # SHFE 平昨


class PriceType(StrEnum):
    """委托类型。"""

    LIMIT = "LIMIT"  # 限价单
    MARKET = "MARKET"  # 市价单


def make_idempotency_key(
    instance_id: str,
    signal_id: str,
    direction: Direction,
    offset: Offset,
    contract: str,
    nonce: str | None = None,
) -> str:
    """生成幂等键：同一信号的同一意图只允许一个订单。

    nonce 用于追单等多轮执行：每轮必须拥有独立订单/幂等键，否则后续轮次
    会覆盖同一 order_id，旧轮成交无法被执行器查询到。
    """
    parts = [instance_id, signal_id, str(direction), str(offset), contract]
    if nonce:
        parts.append(str(nonce))
    raw = "|".join(parts)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
