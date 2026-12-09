"""内核端口定义：跨模块、不依赖域实体的契约（kernel 端口）。

- MarketDataPort：行情来源（回测：历史重放；实盘：CTP 行情）
- ClockPort：时钟（回测：虚拟时钟，防未来函数；实盘：系统时钟）

以域实体 ``Order`` / ``Position`` 为契约的 ``OrderPort`` / ``AccountPort``
已移至 ``trading.domain.ports``（端口由 domain 定义、infra 实现，符合依赖倒置）。
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Protocol, runtime_checkable

from .market_data_dto import Bar


@runtime_checkable
class MarketDataPort(Protocol):
    """行情端口。"""

    def subscribe(self, symbols: Sequence[str]) -> None:
        """订阅品种行情。"""
        ...

    def latest_bar(self, symbol: str, interval_minutes: int) -> Bar | None:
        """取最近一根 K 线；无数据返回 None。"""
        ...


@runtime_checkable
class ClockPort(Protocol):
    """时钟端口。"""

    def now(self) -> datetime:
        """当前时间。"""
        ...
