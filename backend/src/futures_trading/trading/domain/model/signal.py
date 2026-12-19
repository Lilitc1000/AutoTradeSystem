"""Signal 值对象：策略产出的交易意图。

Signal 只是意图，不保证成交；能否成交由组合预检、仓位计算与
风控终检依次裁决（设计文档 P3：策略与组合分层）。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from ....common.order_contract import Direction
from ....common.types import ONE


@dataclass(frozen=True)
class Signal:
    """一条交易意图。"""

    instance_id: str  # 产出信号的策略实例
    symbol: str  # 品种（非具体合约）
    direction: Direction
    ts: datetime
    strength: Decimal = ONE  # 信号强度（0~1），预留
    reason: str = ""  # 人类可读的产生原因（审计用）
    # CODE 回测：策略显式 lots=正整数 时透传固定手数；None 表示沿用
    # SignalPipeline 的 ATR/风险预算手数。与实盘 _resolve_open_quantity 的
    # FIXED/RISK 两态一致（实盘固定手数不按风险预算重算）。
    lots: int | None = None
    stop_loss: Decimal | None = None
    take_profit: Decimal | None = None
    trailing_mode: str = "NONE"
    trail_distance: Decimal | None = None
    # CODE 回测：ctx.close(lots=正整数) 的部分平仓手数；None=全平。
    close_lots: int | None = None

    @property
    def signal_id(self) -> str:
        """确定性 ID：同一实例同一原因的信号只算一个。"""
        raw = f"{self.instance_id}|{self.symbol}|{self.direction.value}|{self.ts.isoformat()}|{self.reason}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
