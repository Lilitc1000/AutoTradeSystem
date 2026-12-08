"""风控/保护单域 kernel 端口（G-08-G）。

risk_protection 位于目标层序的低层，禁止 import execution / settlement 的
application 实现（U-11～U-13）。本模块定义唯一可依赖的只读端口与 DTO：

- ``PositionReadPort``：本地成交投影的持仓只读视图；execution 实现复用既有
  ``project_trades`` / ``project_account_trades``，risk 不复制投影规则。
- ``CostProfileReadPort`` / ``CostProfileSnapshot``：按交易日解析品种成本配置；
  settlement 实现复用既有版本解析与 ``row_to_profile`` 校验，risk 不再
  select ORM、不再 import ``cost_profile_service``。

端口由组合根注入（``trading/composition/risk_adapters.py``），未注入时
risk 侧抛 ``RuntimeError``（装配错误，不是业务数据缺失）。
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any, Protocol, runtime_checkable

from ..trading.domain.service.cost_model import CostProfile


@dataclass(frozen=True)
class PositionSnapshot:
    """本地成交投影出的单个方向持仓（只读视图）。

    与 ``execution.projections.DerivedPosition`` 的消费字段一致：
    ``symbol`` / ``avg_price`` 可能为空，由 risk 侧按原口径 fail-closed。
    """

    instance_id: str
    contract: str
    symbol: str
    direction: str
    quantity: Decimal
    avg_price: Decimal | None


@runtime_checkable
class PositionReadPort(Protocol):
    """本地成交 → 持仓只读视图（实例级 / 账号级两种既有口径）。"""

    async def instance_positions(
        self,
        session: Any,
        instance_id: str,
        *,
        account_id: int | None = None,
    ) -> Sequence[PositionSnapshot]:
        """按 ``Order.instance_id``（可选 ``Order.account_id``）投影实例持仓。"""
        ...

    async def account_positions(
        self, session: Any, account_id: int
    ) -> Sequence[PositionSnapshot]:
        """按 ``Order.account_id`` 投影账号持仓（保持 R-10 出口既有查询语义）。"""
        ...

    async def account_positions_coalesced(
        self, session: Any, account_id: int
    ) -> Sequence[PositionSnapshot]:
        """按 ``coalesce(Trade.account_id, Order.account_id)`` 做账号级投影。

        保护单查询用它取账号维度持仓均价；跨实例合并长短腿，语义与
        ``project_account_trades`` 一致。
        """
        ...


@dataclass(frozen=True)
class CostProfileSnapshot:
    """某品种在某交易日生效的成本配置快照（已通过 domain 契约校验）。"""

    profile: CostProfile


class CostProfileUnavailable(Exception):
    """成本配置缺失/非法（fail-closed）；消息沿用迁移前 risk 侧文案。"""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


@runtime_checkable
class CostProfileReadPort(Protocol):
    """按交易日解析品种成本配置（缺任一即 fail-closed）。"""

    async def effective_profiles(
        self,
        session: Any,
        symbols: Collection[str],
        trade_date: date,
    ) -> Sequence[CostProfileSnapshot]:
        """返回 ``symbols`` 在 ``trade_date`` 的当日版本。

        无版本或坏行必须抛 ``CostProfileUnavailable``，不得回退默认/近似值。
        """
        ...


__all__ = [
    "CostProfileReadPort",
    "CostProfileSnapshot",
    "CostProfileUnavailable",
    "PositionReadPort",
    "PositionSnapshot",
]
