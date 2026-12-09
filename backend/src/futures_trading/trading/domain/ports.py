"""域端口：以域实体为契约的报单/账户接口。

``OrderPort`` / ``AccountPort`` 直接使用域实体 ``Order`` / ``Position``，
按依赖倒置由 domain 定义、infrastructure 实现、组合根装配。跨模块且不依赖
域实体的 ``MarketDataPort`` / ``ClockPort`` 仍留在 ``common.ports``（kernel）。
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol, runtime_checkable

from ...common.order_dto import OrderCommand
from ...common.types import Money
from .model.order import Order
from .model.position import Position


@runtime_checkable
class OrderPort(Protocol):
    """报单端口。"""

    def submit(self, command: OrderCommand) -> Order:
        """提交指令，返回 PENDING 状态的订单。"""
        ...

    def cancel(self, order_id: str) -> Order:
        """撤销订单。"""
        ...

    def query(self, order_id: str) -> Order | None:
        """查询订单；不存在返回 None。"""
        ...


@runtime_checkable
class AccountPort(Protocol):
    """账户端口。"""

    def balance(self) -> Money:
        """客户权益（CTP Balance）；可用资金单独用 available/账户快照。"""
        ...

    def positions(self) -> Sequence[Position]:
        """当前持仓。"""
        ...
