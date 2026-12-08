"""BacktestMarketData：多品种时间轴重放（MarketDataPort 实现）。

时间语义（与 PROJECT.md §4.4/§7 对齐）：
- Bar.ts 是 **起点**，bar 的信息区间是 [ts, ts+interval)；
- 收盘价/信号发生在 ts+interval，引擎按这个“收盘事件时间”推进；
- 每次推进只返回 **当前收盘时刻的新 bar**，不再把某品种上一根旧 bar
  重复喂给策略或撮合器。

这样解决两个历史问题：
1. 多品种错峰日历时，旧 bar 被重复 append 到策略历史；
2. 某品种当天没有新 bar 时，旧 bar 被当成可成交行情使用。
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta

from ....common.errors import ValidationError
from ....common.market_data_dto import Bar


class BacktestMarketData:
    """历史行情重放器（单品种单周期；多周期由上层策略运行时扩展）。"""

    def __init__(self, bars_by_symbol: dict[str, list[Bar]]) -> None:
        """
        bars_by_symbol: symbol -> 按时间升序的 bar 列表。
        """
        if not bars_by_symbol:
            raise ValidationError("回测行情不能为空")

        self._bars: dict[str, list[Bar]] = {}
        self._close_times: dict[str, list[datetime]] = {}
        self._events: dict[datetime, dict[str, Bar]] = defaultdict(dict)

        for symbol, bars in bars_by_symbol.items():
            if not bars:
                continue
            ordered = sorted(bars, key=lambda bar: bar.ts)
            intervals = {bar.interval_minutes for bar in ordered}
            if len(intervals) != 1:
                raise ValidationError(
                    f"品种 {symbol} 混合了多个周期 {sorted(intervals)}；"
                    "M4-0 暂未开放同一品种多周期回测"
                )
            close_times: list[datetime] = []
            seen: set[datetime] = set()
            for bar in ordered:
                close_ts = bar.ts + timedelta(minutes=bar.interval_minutes)
                if close_ts in seen:
                    raise ValidationError(
                        f"品种 {symbol} 存在重复收盘时间 {close_ts.isoformat()}"
                    )
                seen.add(close_ts)
                close_times.append(close_ts)
                self._events[close_ts][symbol] = bar
            self._bars[symbol] = ordered
            self._close_times[symbol] = close_times

        if not self._events:
            raise ValidationError("回测行情时间轴为空")

        self._timeline = sorted(self._events)
        self._index: dict[str, int] = {symbol: -1 for symbol in self._bars}
        self._cursor = 0
        self._current_ts = self._timeline[0]
        self._current_bars: dict[str, Bar] = dict(self._events[self._current_ts])
        self._catch_up()

    # ---- MarketDataPort ----

    def subscribe(self, symbols: list[str]) -> None:
        missing = [s for s in symbols if s not in self._bars]
        if missing:
            raise ValidationError(f"品种无历史数据：{missing}")

    def latest_bar(self, symbol: str, interval_minutes: int) -> Bar | None:
        """返回当前时刻之前（含）该品种最新一根已完成 bar。"""
        if symbol not in self._bars:
            raise ValidationError(f"未订阅品种 {symbol}")
        idx = self._index[symbol]
        if idx < 0:
            return None
        if interval_minutes <= 0:
            return self._bars[symbol][idx]
        for i in range(idx, -1, -1):
            bar = self._bars[symbol][i]
            if bar.interval_minutes == interval_minutes:
                return bar
        return None

    # ---- 重放控制（引擎用）----

    @property
    def timeline(self) -> list[datetime]:
        """全部 bar 收盘时间（升序、去重）。"""
        return self._timeline

    @property
    def symbols(self) -> list[str]:
        return list(self._bars)

    @property
    def total_bars(self) -> int:
        """行情中的 bar 总数（进度分母；不是事件数）。"""
        return sum(len(bars) for bars in self._bars.values())

    @property
    def current_ts(self) -> datetime:
        """当前收盘事件时间。"""
        return self._current_ts

    def at_beginning(self) -> datetime:
        self._cursor = 0
        self._current_ts = self._timeline[0]
        self._current_bars = dict(self._events[self._current_ts])
        for symbol in self._bars:
            self._index[symbol] = -1
        self._catch_up()
        return self._current_ts

    def advance(self) -> datetime | None:
        """推进到下一个收盘时刻；到末尾返回 None。"""
        self._cursor += 1
        if self._cursor >= len(self._timeline):
            return None
        self._current_ts = self._timeline[self._cursor]
        self._current_bars = dict(self._events[self._current_ts])
        self._catch_up()
        return self._current_ts

    def bars_at_current(self) -> dict[str, Bar]:
        """当前收盘时刻**新完成**的 bar（可能只包含部分品种）。"""
        return dict(self._current_bars)

    # ---- 内部 ----

    def _catch_up(self) -> None:
        """把各品种索引推进到“收盘时间 <= 当前事件时间”的最后一根。"""
        for symbol, bars in self._bars.items():
            idx = self._index[symbol]
            close_times = self._close_times[symbol]
            while idx + 1 < len(bars) and close_times[idx + 1] <= self._current_ts:
                idx += 1
            self._index[symbol] = idx


__all__ = ["BacktestMarketData"]
