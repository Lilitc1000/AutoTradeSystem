"""strategy_live_runtime 的实盘后复权维护器（G-01-E3-A1）。"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from decimal import Decimal

from .....common.trading_calendar import trading_day_of
from ...roll import RollEvent


class LiveRollAdjuster:
    """实盘指标窗口的后复权维护器（路 A Q3③/Q4，INV-ADJ-2/3/4）。

    - 因子不持久化（Q4）：``roll_events_validated.json`` 是唯一事实源，
      seed 历史按事件全量重算（等价于从头 adjust），之后在换月交易日的
      首根 bar 到达时对已注册窗口做**增量平移**（差分 += gap / ratio ×
      factor），空仓照做；roll_executor / 换月门控不参与触发。
    - 事件交易日在这里统一换算（与 engine day_first / roll.adjust_bars
      同源 ``trading_day_of``）；日历不可用由调用方 fail-closed（不平移 +
      WARNING，禁止静默用原始价装作已复权）。
    - ``mark_seeded`` 之后，``td <= seed 交易日`` 的事件已由 seed 精确复权
      吸收（per-bar 精确）；``td > seed 交易日`` 的事件延迟到触发时对整个
      窗口平移（seed 段 + live 段同时 +gap，序列保持连续）。
    """

    def __init__(
        self,
        symbol: str,
        events: Sequence[RollEvent],
        *,
        mode: str = "ratio",
    ) -> None:
        self.symbol = symbol
        self.mode = mode
        # events 按事件 ts 升序；trading_day_of 对 ts 单调非减， timelines 有序。
        self._timelines: list[tuple[date, RollEvent]] = [
            (trading_day_of(event.ts), event) for event in events
        ]
        self._applied = 0

    def mark_seeded(self, newest_trading_day: date | None) -> None:
        """登记 seed 窗口已吸收的事件数（td <= seed 最新交易日）。"""
        if newest_trading_day is None:
            self._applied = 0
            return
        self._applied = sum(
            1 for td, _ in self._timelines if td <= newest_trading_day
        )

    def on_bar_trading_day(
        self, bar_trading_day: date
    ) -> list[tuple[RollEvent, dict[str, Decimal]]]:
        """按 bar 交易日推进事件游标，返回本根 bar 注册前需平移窗口的事件。

        返回 ``(event, kwargs)``：difference 模式 ``kwargs={"offset": gap}``，
        ratio 模式 ``kwargs={"factor": new/old}``，供
        ``runtime.shift_symbol_history`` 直接展开调用。
        """
        pending: list[tuple[RollEvent, dict[str, Decimal]]] = []
        while (
            self._applied < len(self._timelines)
            and self._timelines[self._applied][0] <= bar_trading_day
        ):
            event = self._timelines[self._applied][1]
            if self.mode == "ratio":
                factor = (
                    event.new_price / event.old_price
                    if event.old_price != 0
                    else Decimal("1")
                )
                pending.append((event, {"factor": factor}))
            else:
                pending.append((event, {"offset": event.gap}))
            self._applied += 1
        return pending
