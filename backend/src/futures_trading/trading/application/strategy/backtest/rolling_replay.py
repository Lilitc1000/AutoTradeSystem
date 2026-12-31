"""滚动回测惰性重放：按 (symbol, interval) 分块加载 + 最小堆合并事件流。

设计 §5 数据与内存：

- 不装配“全候选 × 全区间”的 bars/events；只为时间轴上**曾经 active 或
  exit-only** 的品种建立惰性流，未激活候选的分钟行情从不读取；
- 每个流按 ``chunk_days`` 自然日分块调用 loader（默认 5 天），常驻仅当前块 +
  一根堆顶 bar；总常驻与“峰值并发品种 × 窗口”成正比（预算估算见
  ``rolling_plan.estimate_rolling_memory_mb``）；
- 品种首次进入 active 的生效日 T：先加载 T 首段（前交易日 21:00）之前的
  warmup 窗口，过滤 ``trading_day_of(bar.ts) < T`` 后取最后 N 根，交给
  ``on_warmup`` 只做指标预热（不产生信号/订单/状态机事件）；随后事件流从
  T 的首段开始，含夜盘（周五 21:00 归周一）；
- 事件严格按 ``close_ts = bar.ts + interval`` 升序；同一时刻由调用方先撮合
  执行 bar 再触发信号；trading_day 变化时先进入新交易日（建立当日新纳入
  品种的流）再产出事件，不提前读取未来；
- exit-only 品种的流由调用方在“清仓且无活动/未知订单”后调用
  ``stop_symbol`` 停止，不再为其读取/产出后续 bar。
"""

from __future__ import annotations

import heapq
from collections import deque
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any

from .....common import trading_calendar
from .....common.market_data_dto import Bar
from .....common.trading_calendar import trading_day_of
from .rolling_plan import DEFAULT_CHUNK_DAYS, RollingTimeline, RollingTimelineDay, bars_per_day

BarLoader = Callable[[str, str, datetime, datetime], Sequence[Bar]]
WarmupCallback = Callable[[str, str, tuple[Bar, ...]], int | None]
ReactivateCallback = Callable[[str], None]
PreviousTradingDay = Callable[[date], date]

# 预热回看缓冲（自然日）：覆盖周末/节假日，按最后 N 根截断。
_DAY_WARMUP_BUFFER_DAYS = 30
_MINUTE_WARMUP_BUFFER_DAYS = 30


def lookback_days(interval: str, warmup_bars: int) -> int:
    """为 N 根 warmup 估算自然日回看窗口（含周末/假期缓冲）。"""
    if warmup_bars <= 0:
        return 0
    if interval == "day":
        return warmup_bars * 2 + _DAY_WARMUP_BUFFER_DAYS
    per_day = bars_per_day(interval)
    return (warmup_bars + per_day - 1) // per_day + _MINUTE_WARMUP_BUFFER_DAYS


def first_session_start(
    day: date, previous_trading_day: PreviousTradingDay = trading_calendar.previous_trading_day
) -> datetime:
    """生效日 ``day`` 的首段起点：前一交易日 21:00（夜盘归下一交易日）。"""
    return datetime.combine(previous_trading_day(day), time(21, 0))


def range_end_exclusive(end_date: date) -> datetime:
    """回测区间右端点（不含）：下一交易日首段起点（含夜盘归属边界）。

    事件严格限定 ``trading_day_of(bar.ts) <= end_date``。期货夜盘从上一交易日
    21:00 开始且归属下一交易日：若简单取 ``end_date + 1 天 00:00``，会把
    ``end_date``（如周五）21:00 起归属下一交易日的夜盘 bar 读入并被午夜截断。
    正确右端点是下一交易日首段起点，等价于 <= end_date 的最后一个交易日
    21:00（通常为 ``end_date`` 当日 21:00；end_date 为周末/节假日时为其前一
    交易日 21:00）。用 is_trading_day/previous_trading_day 计算，避免为跨年
    末日额外查询下一年日历覆盖。
    """
    last_session_day = (
        end_date if trading_calendar.is_trading_day(end_date) else trading_calendar.previous_trading_day(end_date)
    )
    return datetime.combine(last_session_day, time(21, 0))


class LazyBarIterator:
    """按 (symbol, interval) 分块惰性读取 [start, end) 内的原始 bar。"""

    __slots__ = ("symbol", "interval", "chunk_days", "_loader", "_cursor", "_end", "_buffer", "_exhausted", "_last_ts")

    def __init__(
        self,
        symbol: str,
        interval: str,
        loader: BarLoader,
        *,
        start: datetime,
        end: datetime,
        chunk_days: int = DEFAULT_CHUNK_DAYS,
    ) -> None:
        self.symbol = symbol
        self.interval = interval
        self.chunk_days = max(1, int(chunk_days))
        self._loader = loader
        self._cursor = start
        self._end = end
        self._buffer: deque[Bar] = deque()
        self._exhausted = start >= end
        self._last_ts: datetime | None = None

    @property
    def exhausted(self) -> bool:
        return self._exhausted and not self._buffer

    def _fill(self) -> None:
        if self._exhausted:
            return
        start_cursor = self._cursor
        chunk_end = min(start_cursor + timedelta(days=self.chunk_days), self._end)
        self._cursor = chunk_end
        if chunk_end >= self._end:
            self._exhausted = True
        loaded = self._loader(self.symbol, self.interval, start_cursor, chunk_end) or []
        rows = sorted(
            (bar for bar in loaded if start_cursor <= bar.ts < chunk_end and bar.symbol == self.symbol),
            key=lambda item: item.ts,
        )
        if self._last_ts is not None:
            rows = [bar for bar in rows if bar.ts > self._last_ts]
        self._buffer.extend(rows)

    def peek(self) -> Bar | None:
        while not self._buffer:
            if self._exhausted:
                return None
            self._fill()
        return self._buffer[0]

    def pop(self) -> Bar | None:
        bar = self.peek()
        if bar is None:
            return None
        self._buffer.popleft()
        self._last_ts = bar.ts
        return bar


@dataclass
class _Stream:
    """单个 (symbol, interval) 惰性流状态（仅活跃/仅平仓品种持有）。"""

    stream_id: int
    symbol: str
    interval: str
    minutes: int
    iterator: LazyBarIterator
    stopped: bool = False
    bars_read: int = 0


@dataclass(frozen=True)
class ReplayGroup:
    """同一 ``close_ts`` 的全部原始 bar（按流创建顺序稳定排序）。"""

    close_ts: datetime
    items: tuple[tuple[str, str, Bar], ...]


class RollingReplaySource:
    """按时间轴惰性产出 ``ReplayGroup``；warmup 在首次激活时回调。"""

    def __init__(
        self,
        timeline: RollingTimeline,
        *,
        intervals: Sequence[str],
        load_bars: BarLoader,
        on_warmup: WarmupCallback | None = None,
        on_reactivate: ReactivateCallback | None = None,
        warmup_bars: int = 0,
        warmup_intervals: Sequence[str] | None = None,
        chunk_days: int = DEFAULT_CHUNK_DAYS,
        previous_trading_day: PreviousTradingDay = trading_calendar.previous_trading_day,
        first_session: Callable[[date], datetime] | None = None,
    ) -> None:
        self.timeline = timeline
        self.intervals = tuple(dict.fromkeys(str(interval) for interval in intervals))
        self.load_bars = load_bars
        self.on_warmup = on_warmup
        self.on_reactivate = on_reactivate
        self.warmup_bars = max(0, int(warmup_bars))
        self.warmup_intervals = (
            None if warmup_intervals is None else frozenset(str(interval) for interval in warmup_intervals)
        )
        self.chunk_days = max(1, int(chunk_days))
        self._previous_trading_day = previous_trading_day
        self._first_session = first_session or (lambda day: first_session_start(day, previous_trading_day))
        self._range_end = range_end_exclusive(timeline.end_date)
        self._streams: dict[int, _Stream] = {}
        self._next_stream_id = 0
        self._heap: list[tuple[datetime, int, str, str, Bar]] = []
        self._day_cursor = 0
        self._days: tuple[RollingTimelineDay, ...] = timeline.days
        # 观测：预热期望/实际（报告记录）。
        self.warmup_records: list[dict[str, Any]] = []
        self.streamed_symbols: set[str] = set()
        self.load_calls: int = 0

    # ---- 供外部观测/释放 ----
    @property
    def active_stream_symbols(self) -> set[str]:
        return {stream.symbol for stream in self._streams.values() if not stream.stopped}

    def stop_symbol(self, symbol: str) -> int:
        """停止某品种全部流（exit-only 清仓且无活动/未知订单后）；返回停止流数。"""
        stopped = 0
        for stream in self._streams.values():
            if stream.symbol == symbol and not stream.stopped:
                stream.stopped = True
                stopped += 1
        return stopped

    def _load(self, symbol: str, interval: str, start: datetime, end: datetime) -> list[Bar]:
        self.load_calls += 1
        loaded = self.load_bars(symbol, interval, start, end) or []
        return list(loaded)

    # ---- 内部 ----
    def _warmup_bars_for(self, symbol: str, interval: str, day: date, first_dt: datetime) -> tuple[Bar, ...]:
        if self.warmup_bars <= 0:
            return ()
        lookback = lookback_days(interval, self.warmup_bars)
        if lookback <= 0:
            return ()
        load_start = first_dt - timedelta(days=lookback)
        loaded = self._load(symbol, interval, load_start, first_dt)
        before = [bar for bar in loaded if bar.symbol == symbol and bar.ts < first_dt and trading_day_of(bar.ts) < day]
        before.sort(key=lambda item: item.ts)
        return tuple(before[-self.warmup_bars :])

    def _create_streams(self, symbol: str, day: date, *, reactivated: bool = False) -> None:
        first_dt = self._first_session(day)
        self.streamed_symbols.add(symbol)
        if reactivated and self.on_reactivate is not None:
            # 曾在 exit-only 清仓后停止读流，本次重新纳入 active：先清掉该品种
            # 旧缓存（IR closed/series、CODE 指标状态），避免断档历史污染新决策。
            self.on_reactivate(symbol)
        for interval in self.intervals:
            minutes = 1 if interval == "day" else _interval_to_minutes(interval)
            wants_warmup = self.warmup_intervals is None or interval in self.warmup_intervals
            warmup = self._warmup_bars_for(symbol, interval, day, first_dt) if wants_warmup else ()
            actual = len(warmup)
            if self.on_warmup is not None and warmup:
                result = self.on_warmup(symbol, interval, warmup)
                # 回调可返回实际登记根数（映射/过滤后）；未返回则沿用原始 warmup 根数。
                if isinstance(result, int):
                    actual = result
            if self.warmup_bars > 0 and wants_warmup:
                self.warmup_records.append(
                    {
                        "symbol": symbol,
                        "timeframe": interval,
                        "activation_day": day.isoformat(),
                        "expected": self.warmup_bars,
                        "actual": actual,
                    }
                )
            iterator = LazyBarIterator(
                symbol,
                interval,
                self.load_bars,
                start=first_dt,
                end=self._range_end,
                chunk_days=self.chunk_days,
            )
            stream = _Stream(
                stream_id=self._next_stream_id,
                symbol=symbol,
                interval=interval,
                minutes=minutes,
                iterator=iterator,
            )
            self._next_stream_id += 1
            self._streams[stream.stream_id] = stream
            self._push_next(stream)

    def _push_next(self, stream: _Stream) -> None:
        if stream.stopped:
            return
        bar = stream.iterator.pop()
        if bar is None:
            return
        stream.bars_read += 1
        close_ts = bar.ts + timedelta(minutes=bar.interval_minutes)
        heapq.heappush(self._heap, (close_ts, stream.stream_id, stream.symbol, stream.interval, bar))

    def _enter_day(self, row: RollingTimelineDay) -> None:
        for symbol in row.active:
            if any(stream.symbol == symbol and not stream.stopped for stream in self._streams.values()):
                continue
            # 首次进入 active，或 exit-only 释放后重新纳入：新建流并重新预热。
            reactivated = any(stream.symbol == symbol and stream.stopped for stream in self._streams.values())
            self._create_streams(symbol, row.effective_trading_day, reactivated=reactivated)

    def _enter_days_through(self, target_day: date) -> bool:
        entered = False
        while self._day_cursor < len(self._days) and self._days[self._day_cursor].effective_trading_day <= target_day:
            self._enter_day(self._days[self._day_cursor])
            self._day_cursor += 1
            entered = True
        return entered

    def _discard_stopped(self) -> None:
        while self._heap:
            _close_ts, stream_id, _symbol, _interval, _bar = self._heap[0]
            stream = self._streams.get(stream_id)
            if stream is None or stream.stopped:
                heapq.heappop(self._heap)
                continue
            break

    def iter_groups(self) -> Iterator[ReplayGroup]:
        """惰性产出 close_ts 分组；未激活候选永不读分钟行情。"""
        while True:
            if not self._heap:
                if self._day_cursor >= len(self._days):
                    break
                # 进入下一个时间轴日（可能无 active -> 无流，继续）。
                self._enter_day(self._days[self._day_cursor])
                self._day_cursor += 1
                continue
            self._discard_stopped()
            if not self._heap:
                continue
            _close_ts, _stream_id, _symbol, _interval, bar = self._heap[0]
            min_day = trading_day_of(bar.ts)
            if self._enter_days_through(min_day):
                # 新流可能带来更早的 close_ts；重新取堆顶再判断。
                continue
            self._discard_stopped()
            if not self._heap:
                continue
            close_ts = self._heap[0][0]
            items: list[tuple[str, str, Bar]] = []
            while self._heap and self._heap[0][0] == close_ts:
                _ts, stream_id, symbol, interval, current = heapq.heappop(self._heap)
                stream = self._streams.get(stream_id)
                if stream is None or stream.stopped:
                    continue
                items.append((symbol, interval, current))
                self._push_next(stream)
            if items:
                yield ReplayGroup(close_ts=close_ts, items=tuple(items))


def _interval_to_minutes(interval: str) -> int:
    if interval == "day":
        return 1440
    if interval.endswith("h"):
        return int(interval[:-1]) * 60
    return int(interval.removesuffix("m"))


__all__ = [
    "BarLoader",
    "LazyBarIterator",
    "ReactivateCallback",
    "ReplayGroup",
    "RollingReplaySource",
    "WarmupCallback",
    "first_session_start",
    "lookback_days",
    "range_end_exclusive",
]
