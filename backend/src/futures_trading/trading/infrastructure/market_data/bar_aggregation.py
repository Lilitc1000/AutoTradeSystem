"""1m → 全部页面周期（3m/5m/15m/30m/60m/4h/day）本地聚合（tq_stream 只订阅 quote + 1m）。

背景（2026-11-16 TQ 订阅改造）：
- tq_stream 不再向 TQSDK 订阅多周期 K 线（86 品种 × 多周期 = 数百次
  `get_kline_serial`，启动/重连受 TQ 限流拖到 11–28 分钟）；只订阅 86 个
  quote + 86 个 1m 序列，其余周期由本模块从 1m 聚合。
- 1m final 仍以 TQ K 线为准；本模块只消费 **1m final** 生成大周期 final，
  绝不从 forming 提前定稿。大周期 forming 可随 1m forming 更新（仅展示）。
- 周期边界按自然时钟左对齐（与 TQ/通达信一致：15m 09:00/09:15…、60m
  09:00/10:00…，夜盘跨零点各自自然分段），但**是否结束**必须按交易时段
  判定：10:15 小节休息不是 60m 桶结束（10:30–11:00 仍属同一 60m 桶），
  11:30 午休/15:00 收盘/夜盘 23:00/01:00/02:30 才是该桶当天最后交易段。
- **day 例外**：按交易日归属（夜盘 21:00+ 与跨零点延续归下一交易日，
  周五夜盘归下周一），不得自然午夜切；day bar 的 ts 是交易日午夜，
  聚合窗口 = 前一交易日 21:00（若无夜盘则为当日日盘首根）到当日日盘收盘。
  交易日判定统一走 ``common.trading_calendar``（周末 + 法定节假日）。
- 换月：桶内 1m 的 contract 可能切换，大周期 contract 取桶内最后一根
  非空 1m 的 contract；volume 求和、OI 取末值，与 `build_intervals.py`
  的 OHLCV 口径一致。
- 来源传播（2026-11-16 review 修复）：桶内任一 1m 是 tick 兜底的
  ``provisional`` 时，聚合出的大周期也标记 ``provisional=True``——策略/下游
  不得据此决策；TQ final 后到覆盖同 ts 后由 `override_final` 重算为非 provisional。
- day 完整性守卫：启动晚于夜盘首根（或数据缺口）时 day 桶首根缺失，
  open 会失真——盘中仍发布 ``partial`` forming（``final=False,
  partial=True``，只展示、不落盘、不驱动策略），让页面日线实时跳动；
  但 day **final** 仍要求首根完整且到收盘时刻，缺失首根一律不发布/不落盘，
  由 backfill 的完整日线补齐，不完整 day 不会写入 day Parquet 冒充正式日 K。
- 非 day 分钟桶完整性守卫（2026-11-17 review）：3m/5m/15m/30m/60m/4h
  桶内缺任一应有 1m（含缺首根）时不产出 final、不发布/落盘，只登记
  data_gap 并推进水位；实时路径与启动 seed 同口径（官方分钟 K 由
  build/backfill 提供，缺根聚合值不得覆盖或驱动策略）。

`MultiIntervalAggregator` 是进程内状态机：每个品种一个实例，`seed()` 用
启动时 TQ 1m 序列建立上下文并补写水位之后的大周期 final；`on_final()`
处理实时 1m final；`on_forming()` 只产展示用 forming。大周期 final 一旦
产出即推进水位，同一桶的迟到 1m 不会二次 final（幂等），只登记 gap。
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from ....common.market_data_dto import Bar
from ....common.trading_calendar import (
    TradingCalendarError,
    is_trading_day,
    next_trading_day,
    previous_trading_day,
    trading_day_of,
)
from ....common.types import Price, Quantity
from ..trading_sessions import static_sessions

logger = logging.getLogger(__name__)

# 全部页面周期都由 1m 本地聚合（session/交易日边界与 build_intervals 同口径）。
# 顺序即 forming/final 的发布顺序：分钟级 → 4h → day。
AGG_INTERVALS: dict[str, int] = {
    "3m": 3,
    "5m": 5,
    "15m": 15,
    "30m": 30,
    "60m": 60,
    "4h": 240,
    "day": 1440,
}
_DAY_MINUTES = 1440
# 夜盘 session 起点（商品/夜盘 20:55）；用于区分 day 的夜盘段与日盘段
_NIGHT_SESSION_START = time(20, 55)
# 放弃（首根缺失）的 day 桶上限：只保留最近若干交易日，防进程长期运行内存增长
_MAX_ABANDONED_DAY_BUCKETS = 128
# 保留最近 N 个已 final 桶的 1m，供 TQ 定稿后到覆盖时重算大周期 final
_KEEP_RECENT_FINALIZED = 2
# 迟到 final 宽限：桶结束超过该时长才处理到的 final 视为迟到（取 2 个同周期
# 与 5 分钟的较小值，长周期不放大宽限）。进程停顿/重连后重放历史 1m 时不得
# 再用不完整的实时桶覆盖 backfill/build 已写的官方 day/分钟 K。
_LATE_FINAL_GRACE = timedelta(minutes=5)
# seed 已消费 1m ts 的保留上限（有序 dict 兼作集合）：只用于识别实时回放，
# 超过后丢弃最早，避免长期运行无界增长。
_MAX_SEEDED_1M = 5000
# 集合竞价起点（商品日盘 08:55 / 夜盘 20:55 / CFFEX 09:25）之后 5 分钟才有
# 首根 1m K 线；午后 13:00 是直接开盘，不能统一 +5。
_AUCTION_STARTS = {time(8, 55), time(20, 55), time(9, 25)}
_AUCTION_MINUTES = 5


@dataclass(frozen=True)
class GapInfo:
    """某大周期桶内缺失 1m 的观测结果（数据层标记，不在此决定是否评估）。"""

    symbol: str
    interval: str
    bucket_ts: datetime
    # 桶的真实结束时刻（session 收盘，可早于 bucket_ts + 周期）：data_gap.gap_end
    bucket_end: datetime
    missing_minutes: int
    # True = 桶结束超过宽限才处理到的迟到 final：本进程未发布/未落盘该桶，
    # 数据以 backfill/build 已写的官方 K 为准（上游据此不采用实时末根）。
    # False 且 missing_minutes>0 = 实时缺根桶：同样未发布/未落盘。
    late: bool = False


def interval_name(minutes: int) -> str:
    """interval_minutes → Parquet/总线周期名（240→4h、1440→day，其余 Nm）。"""
    if minutes == _DAY_MINUTES:
        return "day"
    if minutes >= 120 and minutes % 60 == 0:
        return f"{minutes // 60}h"
    return f"{minutes}m"


def trading_day_start(ts: datetime) -> datetime:
    """自然时间 → 所属交易日午夜（夜盘 21:00+ 与凌晨延续归下一交易日）。

    交易日归属统一复用 ``common.trading_calendar.trading_day_of``（周末 +
    法定节假日），不在本模块重复实现；日历不可用时抛 ``TradingCalendarError``
    ——调用方必须 skip（fail-closed），不得退化成“仅周末”判断。
    """
    return datetime.combine(trading_day_of(ts), time.min)


def _night_belongs_to(previous: date, day: date) -> bool:
    """前一交易日 ``previous`` 当晚的夜盘是否归属交易日 ``day``。

    夜盘归属一律用 ``next_trading_day(previous) == day`` 表达：周一的前一夜盘
    在周五、节后首日的前一交易日可能相隔多天，**不能**用 ``previous == day - 1``
    这种自然日相邻近似（旧实现即因此把周一窗口错判成无夜盘）。

    仅靠 ``next_trading_day`` 不够：长假前最后交易日当晚按交易所规则不开夜盘
    （如 2026-09-30 晚无夜盘，节后首日 10-08 的窗口必须从 10-08 09:00 起）。
    因此还要求 previous 与 day 之间只有周末——出现任何工作日休市（法定节假日）
    即视为无夜盘。
    """
    if next_trading_day(previous) != day:
        return False
    cursor = previous + timedelta(days=1)
    while cursor < day:
        if cursor.weekday() < 5:  # 工作日却不是交易日 → 法定节假日
            return False
        cursor += timedelta(days=1)
    return True


def day_window(
    symbol: str, trade_day: datetime
) -> tuple[datetime, datetime] | None:
    """交易日 ``trade_day`` 的 day 聚合窗口 [start, end)（夜盘归次一交易日）。

    - ``trade_day`` 必须是交易日午夜；否则返回 None（无 session 正确 skip）；
    - start：品种有夜盘且前一交易日夜盘归属本交易日（``_night_belongs_to``，
      周一 = 周五 21:00）→ 前一交易日 21:00（集合竞价 20:55 +5 分钟）；
      无夜盘品种 / 长假前最后交易日当晚无夜盘 → 当日日盘首根（商品 09:00、
      CFFEX 09:30）；
    - end：当日日盘收盘（商品 15:00、国债 15:15）；
    - 未知品种无静态 session → None（fail-closed，不生成大周期）。
    """
    if trade_day.time() != time.min or trade_day.second or trade_day.microsecond:
        return None
    day = trade_day.date()
    if not is_trading_day(day):
        return None
    sessions = static_sessions(symbol)
    if not sessions:
        return None
    # 夜盘段以 20:55 起（部分品种 end<start 跨午夜、部分 end=23:00 同日）；
    # 不能只看 end>start，否则 23:00 收盘的夜盘会被误当“日盘收盘”。
    night_sessions = [session for session in sessions if session.start >= _NIGHT_SESSION_START]
    day_sessions = [session for session in sessions if session.start < _NIGHT_SESSION_START]
    if not day_sessions:
        return None
    end = max(datetime.combine(day, session.end) for session in day_sessions)
    start = _ceil_session_start(
        datetime.combine(day, min(session.start for session in day_sessions))
    )
    previous = previous_trading_day(day)
    if night_sessions and _night_belongs_to(previous, day):
        start = _ceil_session_start(datetime.combine(previous, night_sessions[0].start))
    return start, end


def day_final_at(symbol: str, trade_day: datetime) -> datetime | None:
    """交易日 day 桶的定稿时刻（当日日盘收盘）；非交易日/未知品种返回 None。"""
    window = day_window(symbol, trade_day)
    return window[1] if window is not None else None


def bucket_start(ts: datetime, minutes: int) -> datetime:
    """自然时钟向下取整到周期起点（naive 北京本地时间）。

    day（1440）例外：按**交易日**归属返回交易日午夜（夜盘归下一交易日），
    不做自然午夜切；日历不可用时抛 ``TradingCalendarError``。
    """
    if minutes <= 0:
        raise ValueError("minutes 必须为正")
    if minutes == _DAY_MINUTES:
        return trading_day_start(ts)
    midnight = ts.replace(hour=0, minute=0, second=0, microsecond=0)
    elapsed = int((ts - midnight).total_seconds() // 60)
    return midnight + timedelta(minutes=elapsed - elapsed % minutes)


def trading_segments(
    symbol: str, start: datetime, end: datetime
) -> list[tuple[datetime, datetime]]:
    """返回 [start, end) 内与精确 session 重叠的连续交易段（升序）。"""
    segments: list[tuple[datetime, datetime]] = []
    day = (start - timedelta(days=1)).date()
    last_day = end.date()
    while day <= last_day:
        # 周六/周日不作为 session 起点；周五夜盘跨到周六凌晨的部分由周五 anchor 覆盖
        if day.weekday() >= 5:
            day += timedelta(days=1)
            continue
        for session in static_sessions(symbol):
            seg_start = datetime.combine(day, session.start)
            seg_end = datetime.combine(day, session.end)
            if session.end <= session.start:  # 夜盘跨午夜（如 21:00–01:00）
                seg_end += timedelta(days=1)
            lo = max(seg_start, start)
            hi = min(seg_end, end)
            if lo < hi:
                segments.append((lo, hi))
        day += timedelta(days=1)
    return sorted(segments)


def bucket_final_at(symbol: str, start: datetime, minutes: int) -> datetime | None:
    """桶 [start, start+minutes) 最后一个交易段的结束时刻；无交易返回 None。

    例（商品）：
    - 60m 10:00 桶 → 11:00（跨 10:15 小节休息后仍有 10:30–11:00 交易）
    - 60m 11:00 桶 → 11:30（午休后 13:30 已超出本桶）
    - 15m 10:00 桶 → 10:15（小节休息恰好是 15m 桶右边界）
    - 5m 14:55 桶 → 15:00（日盘收盘）
    - ag 60m 02:00 桶 → 02:30（夜盘收盘早于自然桶右边界 03:00）
    - day 2026-11-10 桶 → 2026-11-10 15:00（含前夜盘，收盘为当日日盘结束）
    """
    if minutes == _DAY_MINUTES:
        return day_final_at(symbol, start)
    end = start + timedelta(minutes=minutes)
    segments = trading_segments(symbol, start, end)
    if not segments:
        return None
    return segments[-1][1]


def _ceil_session_start(value: datetime) -> datetime:
    """集合竞价起点 → 首根 1m 时间（08:55→09:00、20:55→21:00、09:25→09:30）。

    只对已知的集合竞价起点生效；13:00 等直接开盘的 session 原样返回。
    """
    if value.time() in _AUCTION_STARTS:
        return value + timedelta(minutes=_AUCTION_MINUTES)
    return value.replace(second=0, microsecond=0)


def next_interval_open(
    symbol: str,
    after: datetime,
    interval_minutes: int,
    *,
    inclusive: bool = False,
) -> datetime | None:
    """``after`` 之后最近的 ``interval_minutes`` 周期 bar 开盘（精确 session）。

    只给 live 运行时预测「下一根执行周期开盘」使用；真实执行仍以收到 final
    bar 为准，不在预测时刻提前下单。按 session 起点对齐周期网格（含集合竞价
    08:55→09:00 / 20:55→21:00 / 09:25→09:30），跨午夜与午休不产生假开盘。

    ``inclusive=True`` 时 ``after`` 本身若是合法开盘即返回它：信号周期与执行
    周期相同时（1m→1m），信号 bar 收盘时刻 ``bar.ts+1m`` 就是紧邻下一根执行
    bar 的开盘，严格 ``>`` 会跳到再下一根（C5 P0）。

    节假日没有 final bar：预测时刻不会到达，intent 由后续 bar 水位取消
    （``EXECUTION_BAR_MISSING``），不在此做交易日历 IO。未知品种/非法周期返回
    ``None``（fail-closed）；``after`` 必须是 naive 北京本地时间。
    """
    if interval_minutes <= 0:
        return None
    if after.tzinfo is not None:
        raise ValueError("next_interval_open 要求 naive 北京本地时间")
    sessions = static_sessions(symbol)
    if not sessions:
        return None
    first_day = (after - timedelta(days=1)).date()
    for offset in range(9):
        day = first_day + timedelta(days=offset)
        # 周六/周日不作为 session 起点；周五夜盘跨周六凌晨的部分由周五覆盖。
        if day.weekday() >= 5:
            continue
        best: datetime | None = None
        for session in sessions:
            seg_start = datetime.combine(day, session.start)
            seg_end = datetime.combine(day, session.end)
            if session.end <= session.start:  # 夜盘跨午夜
                seg_end += timedelta(days=1)
            cursor = _ceil_session_start(seg_start)
            while cursor < seg_end:
                if cursor > after or (inclusive and cursor == after):
                    # 同一自然日的 session 在 tuple 中夜盘在前、日盘在后；
                    # 必须取当日最小候选，不能直接返回夜盘。
                    if best is None or cursor < best:
                        best = cursor
                    break
                cursor += timedelta(minutes=interval_minutes)
        if best is not None:
            return best
    return None


def expected_minutes(symbol: str, start: datetime, end: datetime) -> set[datetime]:
    """[start, end) 内应有的 1m bar 起点集合（按 session 精确裁剪）。

    直接枚举**完整 session**再与 [start, end) 求交，不能先裁剪再取整：
    裁剪后的 09:01 不是集合竞价起点，误套 5 分钟网格会丢掉 09:01–09:04。
    """
    expected: set[datetime] = set()
    day = (start - timedelta(days=1)).date()
    last_day = end.date()
    while day <= last_day:
        # 周六/周日不作为 session 起点；周五夜盘跨到周六凌晨的部分由周五 anchor 覆盖
        if day.weekday() >= 5:
            day += timedelta(days=1)
            continue
        for session in static_sessions(symbol):
            seg_start = datetime.combine(day, session.start)
            seg_end = datetime.combine(day, session.end)
            if session.end <= session.start:  # 夜盘跨午夜
                seg_end += timedelta(days=1)
            cursor = _ceil_session_start(seg_start)
            while cursor < seg_end:
                if start <= cursor < end:
                    expected.add(cursor)
                cursor += timedelta(minutes=1)
        day += timedelta(days=1)
    return expected


def missing_minutes(
    bars: Iterable[Bar], symbol: str, start: datetime, minutes: int
) -> int:
    """桶内缺失的应有 1m 根数（0 表示完整；启动截断导致的头部缺失也计入）。"""
    actual = {bar.ts for bar in bars}
    expected = expected_minutes(symbol, start, start + timedelta(minutes=minutes))
    return len(expected - actual)


def _bar_values(bar: Bar) -> tuple[Decimal, ...]:
    """比较用 OHLCV/OI 元组（不含 contract——tick 聚合无合约字段）。"""
    return (
        Decimal(bar.open),
        Decimal(bar.high),
        Decimal(bar.low),
        Decimal(bar.close),
        Decimal(bar.volume),
        Decimal(bar.open_interest),
    )


def aggregate_bucket(
    bars: Sequence[Bar],
    minutes: int,
    *,
    final: bool,
    bucket_ts: datetime | None = None,
) -> Bar | None:
    """把同一自然桶内的 1m bar 聚合成大周期 bar。

    前置条件：`bars` 均属于同一个桶；调用方负责分桶。空序列返回 None。
    ``bucket_ts`` 显式指定桶起点（day 桶跨自然日，由调用方按交易日传入，
    避免从首根 21:00 反推日历时重复计算/异常）。
    """
    if not bars:
        return None
    ordered = sorted(bars, key=lambda bar: bar.ts)
    first, last = ordered[0], ordered[-1]
    volume = sum((Decimal(bar.volume) for bar in ordered), Decimal("0"))
    contract = ""
    for bar in reversed(ordered):
        if bar.contract:
            contract = bar.contract
            break
    return Bar(
        symbol=first.symbol,
        interval_minutes=minutes,
        ts=bucket_ts if bucket_ts is not None else bucket_start(first.ts, minutes),
        open=Price(first.open),
        high=Price(max(Decimal(bar.high) for bar in ordered)),
        low=Price(min(Decimal(bar.low) for bar in ordered)),
        close=Price(last.close),
        volume=Quantity(volume),
        open_interest=Quantity(last.open_interest),
        contract=contract,
        final=final,
        # 任一 1m 未获 TQ 定稿 → 大周期同样只是暂定终态
        provisional=any(bar.provisional for bar in ordered),
    )


class MultiIntervalAggregator:
    """单品种的 1m → 3m/5m/15m/30m/60m/4h/day 聚合状态机。

    线程模型：只在 tq_stream 的同步主循环里调用，无锁。
    - `restore_watermarks` 在大周期 Parquet 最新 ts 之上继续，防止重启重复
      final（幂等）；水位之前的桶不接收迟到 1m。
    - `seed` 用 TQ 启动序列（最多 200 根完成 1m）补写水位之后、已结束的桶；
      返回值只用于补盘，不发布给上层（上层的 final 只能由实时 1m final 驱动）。
    - `on_final` 返回本次可发布/落盘的大周期 final，按 ts 升序。
    - `on_forming` 返回内容变化的大周期 forming（不落盘）。
    - `override_final` 在 TQ 定稿后到、覆盖同 ts 的 tick 末根时重算最近
      已 final 桶的大周期 final（同 ts 覆盖落盘，由调用方审计 1m 差异）。
    - day 桶跨自然日且必须有首根（夜盘 21:00 / 日盘 09:00/09:30）才定稿：
      启动截断/缺口导致首根缺失时 final 跳过并标记（不落盘），但 forming
      仍以 ``partial=True`` 发布供页面实时跳动。
    """

    def __init__(
        self, symbol: str, intervals: dict[str, int] | None = None
    ) -> None:
        self.symbol = symbol
        self.intervals = dict(intervals or AGG_INTERVALS)
        # key=(interval, bucket_ts) → {1m ts: Bar}
        self._buckets: dict[tuple[str, datetime], dict[datetime, Bar]] = {}
        # interval → 最后一个已 final 的桶起点（幂等水位）
        self._finalized: dict[str, datetime] = {}
        # 上一次发布的 forming 签名（同桶同内容不重复发布）
        self._forming_sig: dict[tuple[str, datetime], tuple[object, ...]] = {}
        # 已 final 桶的 gap 与迟到 1m（由 tq_stream 取走做数据层标记）
        self._pending_gaps: list[GapInfo] = []
        self._late_bars: list[tuple[str, datetime]] = []
        # seed 已消费的 1m ts（有序 dict 兼作集合）：实时路径回放同一 1m 时
        # 桶已由 seed 定稿，不得再判 late/写 dirty（夜盘启动 54 个伪脏修复）。
        self._seeded_1m: dict[datetime, None] = {}
        # interval → 最近已 final 的 [(桶起点, {1m ts: Bar})]，供 TQ 后到覆盖重算
        self._recent_finalized: dict[str, list[tuple[datetime, dict[datetime, Bar]]]] = {}
        # 首根缺失被放弃的 day 桶（保序，限制长度）；同交易日不再重复尝试/告警
        self._abandoned: dict[tuple[str, datetime], None] = {}
        # 已以 forming 形式见过 day 窗口首根的桶（首根 1m final 可能尚未到达；
        # 用于避免 forming 已从首根开始跳动却被误标 partial）
        self._forming_first_seen: dict[tuple[str, datetime], None] = {}
        # 交易日历不可用只告警一次（fail-closed skip day，不拖垮分钟周期）
        self._calendar_warned = False

    def restore_watermarks(self, watermarks: dict[str, datetime]) -> None:
        """用大周期 Parquet 最新 ts 恢复幂等水位。"""
        for name, ts in watermarks.items():
            if name not in self.intervals:
                continue
            try:
                self._finalized[name] = bucket_start(ts, self.intervals[name])
            except TradingCalendarError as exc:
                self._warn_calendar(exc)

    def _warn_calendar(self, exc: Exception) -> None:
        if self._calendar_warned:
            return
        self._calendar_warned = True
        logger.warning(
            "%s: 交易日历不可用，跳过 day 聚合（fail-closed）：%s", self.symbol, exc
        )

    def _day_window_for(self, start: datetime) -> tuple[datetime, datetime] | None:
        """day 桶窗口；日历不可用/无 session 返回 None（调用方 skip）。"""
        try:
            return day_window(self.symbol, start)
        except TradingCalendarError as exc:
            self._warn_calendar(exc)
            return None

    def _abandon_day(self, name: str, start: datetime) -> None:
        self._abandoned[(name, start)] = None
        while len(self._abandoned) > _MAX_ABANDONED_DAY_BUCKETS:
            self._abandoned.pop(next(iter(self._abandoned)))

    def _forget_bucket(self, name: str, start: datetime) -> None:
        self._buckets.pop((name, start), None)
        self._forming_sig.pop((name, start), None)
        self._forming_first_seen.pop((name, start), None)

    def _ingest_final(
        self, bar: Bar, *, from_seed: bool = False, record_late: bool = True
    ) -> None:
        """把 1m final 放入所属大周期桶（已 final 桶只登记迟到，不重开）。

        ``from_seed=True`` 是启动 seed 自己的处理；seed 首次消费的 1m 若落入
        已 final 桶仍登记为迟到（由调用方写 seed dirty），但同一 ts 被重复
        seed（重连/重复订阅）时 ``record_late=False``，不重复写 dirty。
        实时路径回放 **seed 已消费过** 的同一 1m（TQ 200 根窗口 + 1m 水位
        回退一根）时桶已由 seed 定稿，不是真正的新迟到，不再登记——否则
        夜盘启动会为每个派生周期重复写 ``late_1m``。真正未 seed 过的迟到
        1m 仍照旧登记。
        """
        for name, minutes in self.intervals.items():
            try:
                start = bucket_start(bar.ts, minutes)
            except TradingCalendarError as exc:
                self._warn_calendar(exc)
                continue
            finalized = self._finalized.get(name)
            if finalized is not None and start <= finalized:
                if record_late and (from_seed or bar.ts not in self._seeded_1m):
                    self._late_bars.append((name, bar.ts))
                continue
            if (name, start) in self._abandoned:
                continue
            if minutes == _DAY_MINUTES:
                window = self._day_window_for(start)
                if window is None or not (window[0] <= bar.ts < window[1]):
                    # 非本交易日窗口的 1m（如假周五夜盘/脏数据）不得混入 day 桶
                    continue
            elif bucket_final_at(self.symbol, start, minutes) is None:
                continue
            self._buckets.setdefault((name, start), {})[bar.ts] = bar

    def _bucket_missing(
        self,
        start: datetime,
        bars: Sequence[Bar],
        window: tuple[datetime, datetime] | None,
        minutes: int,
    ) -> int:
        """桶内缺失的 1m 根数（day 按交易日窗口而不是自然日 24h 计算）。"""
        if minutes != _DAY_MINUTES:
            return missing_minutes(bars, self.symbol, start, minutes)
        if window is None:
            return 0
        expected = expected_minutes(self.symbol, window[0], window[1])
        return len(expected - {bar.ts for bar in bars})

    def _drain(
        self,
        current_end: datetime,
        *,
        now: datetime | None = None,
    ) -> list[Bar]:
        """把已经到达最后交易段结束时刻的桶定稿，返回大周期 final。

        ``now`` 是实际处理时刻（实时路径传墙钟）：桶结束距今超过
        ``_LATE_FINAL_GRACE`` 时只登记 data_gap 并推进水位，不发布/不落盘——
        避免进程停顿后重放历史 1m，用不完整的实时桶覆盖 backfill/build
        已写的官方 K。

        （review P0）：全部非 day 分钟桶（3m/5m/15m/30m/60m/4h）只要桶内
        缺任一应有 1m（缺首根或缺中间），一律不 final、不发布/落盘，只登记
        data_gap 并推进水位——实时路径与启动 seed 同口径；否则缺根桶的
        open/high/low 会失真并覆盖官方分钟 K、驱动策略决策。day 仍由首根
        守卫 + 迟到宽限处理（官方日 K 由 backfill 写入）。
        """
        rows: list[Bar] = []
        for (name, start), bucket in sorted(
            self._buckets.items(), key=lambda item: item[0][1]
        ):
            minutes = self.intervals[name]
            window: tuple[datetime, datetime] | None = None
            final_at: datetime | None
            if minutes == _DAY_MINUTES:
                window = self._day_window_for(start)
                if window is None:
                    self._forget_bucket(name, start)
                    continue
                final_at = window[1]
            else:
                final_at = bucket_final_at(self.symbol, start, minutes)
            if final_at is None or current_end < final_at:
                continue
            if window is not None and window[0] not in bucket:
                # 启动晚于会话起点：day open 已失真，宁可缺席也不落错误日 K
                logger.warning(
                    "跳过不完整日 K %s %s：缺首根 %s（启动晚于会话起点或数据缺口）",
                    self.symbol,
                    start.date().isoformat(),
                    window[0].isoformat(),
                )
                self._abandon_day(name, start)
                self._forget_bucket(name, start)
                continue
            bars = list(bucket.values())
            late = now is not None and now - final_at > _LATE_FINAL_GRACE
            # day 正常 final 不需要逐分钟缺口口径（首根守卫已挡 open 失真）；
            # 只有迟到 day 需要缺数给 data_gap，避免每次日 K final 枚举全天。
            gap = (
                self._bucket_missing(start, bars, window, minutes)
                if minutes != _DAY_MINUTES or late
                else 0
            )
            if late:
                # 迟到 final：只 data_gap，绝不发布/落盘覆盖官方 day/分钟 K
                self._pending_gaps.append(
                    GapInfo(self.symbol, name, start, final_at, gap, late=True)
                )
                self._finalized[name] = start
                self._forget_bucket(name, start)
                continue
            if minutes != _DAY_MINUTES and gap:
                # 缺根桶（缺首根/缺中间任一根）与 seed 同口径——不 final、
                # 不发布/落盘（官方 K 由 build/backfill 提供），只登记 data_gap
                # 并推进水位，防止后续迟到 1m 重开同桶再 final 一次。
                logger.debug(
                    "跳过不完整桶 %s %s %s：缺 %d 根 1m（不发布/不落盘）",
                    self.symbol,
                    name,
                    start.isoformat(),
                    gap,
                )
                self._pending_gaps.append(
                    GapInfo(self.symbol, name, start, final_at, gap)
                )
                self._finalized[name] = start
                self._forget_bucket(name, start)
                continue
            aggregated = aggregate_bucket(
                bars, minutes, final=True, bucket_ts=start
            )
            if aggregated is not None:
                rows.append(aggregated)
            self._remember_finalized(name, start, bucket)
            self._finalized[name] = start
            self._forget_bucket(name, start)
        return rows

    def _remember_finalized(
        self, name: str, start: datetime, bucket: dict[datetime, Bar]
    ) -> None:
        """保留最近已 final 桶的 1m 快照（供 TQ 后到定稿覆盖时重算）。"""
        recent = self._recent_finalized.setdefault(name, [])
        recent.append((start, dict(bucket)))
        if len(recent) > _KEEP_RECENT_FINALIZED:
            del recent[0]

    def override_final(self, bar: Bar) -> list[Bar]:
        """TQ 定稿覆盖同 ts 的 tick 末根后，重算受影响的大周期 final。

        仅处理最近已 final 的桶：把 1m 替换/补入后重新聚合，返回需要发布
        并覆盖落盘的大周期 final（同 ts；批内后值生效，磁盘已有行由
        append_bars(skip_existing=True) 保留）。无变化或桶已不在保留窗口内
        返回空列表。调用方负责审计 1m 差异。
        """
        rows: list[Bar] = []
        for name, minutes in self.intervals.items():
            try:
                start = bucket_start(bar.ts, minutes)
            except TradingCalendarError as exc:
                self._warn_calendar(exc)
                continue
            retained = next(
                (
                    bars
                    for bucket_ts, bars in self._recent_finalized.get(name, [])
                    if bucket_ts == start
                ),
                None,
            )
            if retained is None:
                continue
            previous = retained.get(bar.ts)
            if (
                previous is not None
                and _bar_values(previous) == _bar_values(bar)
                and previous.provisional == bar.provisional
            ):
                # 同值且同来源才幂等；同值的 TQ final 仍要覆盖 tick prov（清 provisional）
                continue
            retained[bar.ts] = bar
            aggregated = aggregate_bucket(
                list(retained.values()), minutes, final=True, bucket_ts=start
            )
            if aggregated is None:
                continue
            rows.append(aggregated)
            # 已按 TQ 覆盖重算，不再把该 1m 当“不重写”的迟到根
            self._late_bars = [
                (interval, ts)
                for interval, ts in self._late_bars
                if not (interval == name and ts == bar.ts)
            ]
        return rows

    def seed(self, bars: Sequence[Bar]) -> list[Bar]:
        """启动时喂 TQ 1m 完成序列，返回需要补写的大周期 final（不发布）。

        seed 序列只有 200 根，桶头部必然截断：不完整的 3m–4h 桶不产出 final
        （与实时同口径，缺根桶只登记 gap 并推进水位），避免把缺首根/缺分钟的
        聚合值落盘。
        """
        rows: list[Bar] = []
        for bar in sorted(bars, key=lambda item: item.ts):
            # seed 只接受 TQ 定稿 1m：tick 兜底的 provisional 不得作为启动历史
            if bar.final is False or bar.provisional:
                continue
            # 记录 seed 已消费的 1m ts：实时路径可能回放同一根（水位回退/TQ
            # 200 根窗口），不得把它当新迟到重复写 dirty；重复 seed 同一 ts
            # 也不再重复登记 seed dirty。
            already_seeded = bar.ts in self._seeded_1m
            self._seeded_1m[bar.ts] = None
            while len(self._seeded_1m) > _MAX_SEEDED_1M:
                self._seeded_1m.pop(next(iter(self._seeded_1m)))
            self._ingest_final(
                bar, from_seed=True, record_late=not already_seeded
            )
            rows.extend(self._drain(bar.ts + timedelta(minutes=1)))
        return rows

    def on_final(self, bar: Bar, *, now: datetime | None = None) -> list[Bar]:
        """实时 1m final → 返回可发布的大周期 final（1m final 之后才调用）。

        ``now`` 传实际处理时刻（墙钟）：桶结束超过宽限才处理到时只登记
        data_gap，不返回 final（避免重放历史 1m 覆盖官方 K）。
        """
        self._ingest_final(bar)
        return self._drain(bar.ts + timedelta(minutes=1), now=now)

    def on_forming(self, bar: Bar) -> list[Bar]:
        """实时 1m forming → 返回内容变化的大周期 forming（不落盘）。

        day 桶缺窗口首根时仍返回 forming，但显式 ``partial=True``：
        仅供页面实时跳动，不得落盘或驱动策略；final 仍要求首根完整。
        """
        if bar.final is True:
            return []
        rows: list[Bar] = []
        for name, minutes in self.intervals.items():
            try:
                start = bucket_start(bar.ts, minutes)
            except TradingCalendarError as exc:
                self._warn_calendar(exc)
                continue
            finalized = self._finalized.get(name)
            if finalized is not None and start <= finalized:
                continue
            if (name, start) in self._abandoned:
                continue
            key = (name, start)
            bucket = self._buckets.get((name, start), {})
            partial = False
            if minutes == _DAY_MINUTES:
                window = self._day_window_for(start)
                if window is None or not (window[0] <= bar.ts < window[1]):
                    continue
                # day 桶跨自然日：启动晚于夜盘/日盘首根时桶首根缺失，open 已
                # 失真。盘中仍发布 partial forming（final=False, partial=True）
                # 供页面日线实时跳动——只展示，不落盘、不驱动策略；day final
                # 仍由 `_drain` 的首根守卫拒绝，等完整日线/收盘/backfill。
                if bar.ts == window[0]:
                    # 首根 1m 可能先以 forming 到达（其 final 稍后到），记录后
                    # 后续 forming 不得再被误标 partial。
                    self._forming_first_seen[key] = None
                partial = window[0] not in bucket and key not in self._forming_first_seen
            elif bucket_final_at(self.symbol, start, minutes) is None:
                continue
            if bucket and bar.ts <= max(bucket):
                # 同分钟已有 1m final / forming 早于已定稿 1m：不得用旧值覆盖
                continue
            merged = [*bucket.values(), bar]
            aggregated = aggregate_bucket(
                merged, minutes, final=False, bucket_ts=start
            )
            if aggregated is None:
                continue
            if partial:
                aggregated = replace(aggregated, partial=True)
            signature = (
                aggregated.ts,
                aggregated.open,
                aggregated.high,
                aggregated.low,
                aggregated.close,
                aggregated.volume,
                aggregated.open_interest,
            )
            if self._forming_sig.get(key) == signature:
                continue
            self._forming_sig[key] = signature
            rows.append(aggregated)
        return rows

    def pop_gaps(self) -> list[GapInfo]:
        """取走本次聚合发现的 1m 缺口（数据层标记，由调用方落 Redis）。"""
        gaps, self._pending_gaps = self._pending_gaps, []
        return gaps

    def pop_late_bars(self) -> list[tuple[str, datetime]]:
        """取走已 final 桶的迟到 1m（用于观测；不重写 final）。"""
        late, self._late_bars = self._late_bars, []
        return late

    def pending_buckets(self) -> list[tuple[str, datetime]]:
        """当前未定稿的大周期桶（调试/观测用）。"""
        return sorted(self._buckets, key=lambda item: item[1])


__all__ = [
    "AGG_INTERVALS",
    "GapInfo",
    "MultiIntervalAggregator",
    "aggregate_bucket",
    "bucket_final_at",
    "bucket_start",
    "day_final_at",
    "day_window",
    "expected_minutes",
    "interval_name",
    "missing_minutes",
    "next_interval_open",
    "trading_day_start",
    "trading_segments",
]
