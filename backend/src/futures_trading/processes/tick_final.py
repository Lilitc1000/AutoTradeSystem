"""收盘末根 tick final 状态机与落盘编排（tq_stream 的 tick 兜底核心）。

从 tq_stream 抽出，避免行情主循环继续膨胀。本模块负责：

- ``_session_segment_end`` / ``_is_session_last_bar``：判断 bar 是否恰好结束于
  精确 session 段末（收盘末根才允许 tick 兜底补 final）；
- ``TickFinalState``：段末候选去重、TQ final 优先、覆盖不足/无成交/空 contract
  只上报一次 data_gap（不写盘、不发伪 final）；
- ``_should_persist_tick_derived``：tick provisional 派生桶落盘开关
  （``ATS_PERSIST_BARS`` + 调用方显式允许 tick）；
- ``_emit_tick_final``：覆盖足 + 有成交 + contract 非空时，1m 与派生桶以
  ``source=tick`` **先落盘再发布**；``persist=False`` 两处都不写；
- ``LateBarLogReporter``：迟到 1m 日志汇总（seed 与 tick 路径共用）。

tq_stream 只保留 run 内闭包接线（契约注入、publish/aggregator/persist 等）。
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from futures_trading.common.market_data_dto import Bar
from futures_trading.trading.infrastructure.market_data.bar_aggregation import (
    AGG_INTERVALS,
    MultiIntervalAggregator,
    bucket_final_at,
    trading_segments,
)
from futures_trading.trading.infrastructure.market_data.bar_aggregator import (
    TickCoverage,
)

# 日志名沿用 "tq_stream"：既有巡检/测试按该 logger 过滤（不得改渠道）。
logger = logging.getLogger("tq_stream")


def _session_segment_end(symbol: str, moment: datetime) -> datetime | None:
    """moment 所在精确 session 段的结束时刻；非交易时刻返回 None。

    以 `bar_aggregation.trading_segments` 的精确 session 表为准：
    09:01 → 10:15（小节休息）、11:29 → 11:30（午休）、14:59 → 15:00、
    T 的 15:14 → 15:15、夜盘 22:59 → 23:00 / 00:59 → 01:00 / 02:29 → 02:30。
    不能用 `bucket_final_at(moment, 1)`：对普通 1m 它总等于 moment+1，无法
    区分“段内普通分钟”与“段的最后一分钟”。
    """
    for lo, hi in trading_segments(symbol, moment, moment + timedelta(days=1)):
        if lo == moment:
            return hi
    return None


def _is_session_last_bar(symbol: str, bar_ts: datetime, minutes: int = 1) -> bool:
    """bar [ts, ts+minutes) 是否恰好结束于一个 session 段结束时刻。

    用于收盘末根 final 兜底：只有段末那根才允许在“等不到下一根”时补发
    final；断线/停更的中间根保持非 final（宁可该根不决策）。
    """
    if minutes <= 0:
        return False
    closed_at = bar_ts + timedelta(minutes=minutes)
    if minutes == 1:
        end = _session_segment_end(symbol, bar_ts)
        return end is not None and end == closed_at
    final_at = bucket_final_at(symbol, bar_ts, minutes)
    return final_at is not None and final_at == closed_at


def _final_values(bar: Bar) -> tuple[Decimal, ...]:
    """final 去重比较口径：OHLCV + 持仓（不含 contract——tick 聚合无合约）。"""
    return (
        Decimal(bar.open),
        Decimal(bar.high),
        Decimal(bar.low),
        Decimal(bar.close),
        Decimal(bar.volume),
        Decimal(bar.open_interest),
    )


class TickFinalState:
    """收盘末根 tick final 的进程内去重/审计状态（只在同步主循环里用）。

    规则：
    - 同 (symbol, ts) TQ final 优先：TQ 已 final 到该 ts（或更晚）时不再发
      tick final；
    - tick flush 只补当段最后一分钟的 1m（`_is_session_last_bar`），无成交
      品种的旧桶不会被误发；
    - **覆盖不足不 flush**：由调用方用 `BarAggregator.tick_coverage()` 判定
      至少 ``MIN_TICK_COVERAGE`` 个实时 tick；不足只上报一次 data_gap，
      TQ final 后到同 ts 时清除标记（不静默、也不发伪 final）；
    - **无成交不写**：末根 volume 为 0（报价跳动但无成交）时同样不写盘、
      不发伪 final，只上报一次 data_gap，等 TQ final 或回补；
    - 同一 ts 的 tick final 幂等（每个 symbol 只记最后一次已发 ts）；
    - TQ 后到：tick 兜底块为 provisional；即使值相同也要由调用方重算大周期，
      清掉 provisional；值不同时额外返回旧 tick bar 供审计。
    """

    def __init__(self) -> None:
        self._flushed: dict[str, datetime] = {}
        self._tq_last: dict[str, datetime] = {}
        self._tick_bars: dict[tuple[str, datetime], Bar] = {}
        # symbol → 最近一次覆盖不足的桶（同一 ts 只上报一次）
        self._insufficient: dict[str, datetime] = {}
        # symbol → 最近一次 contract 为空的桶（同一 ts 只上报一次）
        self._missing_contract: dict[str, datetime] = {}
        # symbol → 最近一次无成交（volume=0）的桶（同一 ts 只上报一次）
        self._no_trade: dict[str, datetime] = {}

    def should_emit(self, bar: Bar) -> bool:
        """该 tick 1m 是否可发 final（TQ 未到 + 段末 + 未发过）。"""
        if not _is_session_last_bar(bar.symbol, bar.ts, bar.interval_minutes):
            return False
        tq_last = self._tq_last.get(bar.symbol)
        if tq_last is not None and tq_last >= bar.ts:
            return False
        return self._flushed.get(bar.symbol) != bar.ts

    def mark_emitted(self, bar: Bar) -> None:
        """登记已发的 tick final，并清理两天前的对比记录防内存增长。"""
        self._flushed[bar.symbol] = bar.ts
        self._tick_bars[(bar.symbol, bar.ts)] = bar
        self._insufficient.pop(bar.symbol, None)
        self._missing_contract.pop(bar.symbol, None)
        self._no_trade.pop(bar.symbol, None)
        cutoff = bar.ts - timedelta(days=2)
        for key in [key for key in self._tick_bars if key[1] < cutoff]:
            del self._tick_bars[key]

    def should_report_insufficient(self, bar: Bar) -> bool:
        """覆盖不足的 data_gap 是否尚未上报（同一 symbol+ts 只报一次）。"""
        return self._insufficient.get(bar.symbol) != bar.ts

    def mark_insufficient(self, bar: Bar) -> None:
        """登记覆盖不足的桶，避免每次循环重复发布 data_gap。"""
        self._insufficient[bar.symbol] = bar.ts

    def should_report_missing_contract(self, bar: Bar) -> bool:
        """contract 为空的 data_gap 是否尚未上报（同一 ts 只报一次）。

        INV-T-01：contract 为空时不生成 tick 末根（不写盘、不发伪 final），
        但必须可观测；TQ final 到达后 normal final 接管，不依赖该标记。
        """
        return self._missing_contract.get(bar.symbol) != bar.ts

    def mark_missing_contract(self, bar: Bar) -> None:
        """登记 contract 为空的桶，避免每次循环重复发布 data_gap。"""
        self._missing_contract[bar.symbol] = bar.ts

    def should_report_no_trade(self, bar: Bar) -> bool:
        """无成交（volume=0）的 data_gap 是否尚未上报（同一 ts 只报一次）。

        INV-T-01：无成交末根不写盘、不发伪 final，但必须可观测；后续真实
        成交 tick 仍可重新进入 ``should_emit``（本标记不参与 final 幂等）。
        """
        return self._no_trade.get(bar.symbol) != bar.ts

    def mark_no_trade(self, bar: Bar) -> None:
        """登记无成交的桶，避免每次循环重复发布 data_gap。"""
        self._no_trade[bar.symbol] = bar.ts

    def take_insufficient(self, symbol: str, ts: datetime) -> bool:
        """TQ final 到达同 ts：取走覆盖不足标记（调用方清除 data_gap）。"""
        if self._insufficient.get(symbol) == ts:
            self._insufficient.pop(symbol, None)
            return True
        return False

    def take_gap_marker(self, symbol: str, ts: datetime) -> bool:
        """TQ final 到达同 ts：取走覆盖不足/无成交/空 contract 中的匹配标记。

        只清除与 ``symbol + ts`` 匹配的标记并返回 True（调用方据此清除
        1m data_gap）；无关 ts/品种的标记保留，避免误清其他缺口。
        """
        found = False
        for registry in (self._insufficient, self._no_trade, self._missing_contract):
            if registry.get(symbol) == ts:
                registry.pop(symbol, None)
                found = True
        return found

    def note_tq_final(self, bar: Bar) -> Bar | None:
        """登记 TQ final；若覆盖了值不同的 tick final，返回旧 tick bar。"""
        current = self._tq_last.get(bar.symbol)
        if current is None or bar.ts > current:
            self._tq_last[bar.symbol] = bar.ts
        self._missing_contract.pop(bar.symbol, None)
        self._no_trade.pop(bar.symbol, None)
        prior = self._tick_bars.pop((bar.symbol, bar.ts), None)
        if prior is not None and _final_values(prior) != _final_values(bar):
            return prior
        return None


class LateBarLogReporter:
    """迟到 1m 日志聚合：同 symbol + 自然日每进程只打一次 INFO。

    一条迟到 1m 会同时落入多个已 final 的派生桶（3m/5m/…/4h），逐桶
    WARNING 会在开盘/重连补历史时刷屏。本类把一批 ``(interval, ts)`` 按
    ``ts.date()`` 汇总：INFO 只报一次根数/影响周期/最新时间；同一
    symbol+日期的后续记录降为 DEBUG，仍保留完整 interval 明细。
    空列表不产生任何日志；``dirty`` 只影响文案，seed 路径不写 dirty。
    """

    def __init__(self) -> None:
        self._announced: set[tuple[str, date]] = set()

    def report(
        self,
        symbol: str,
        source: str,
        late: Sequence[tuple[str, datetime]],
        *,
        dirty: bool = True,
    ) -> None:
        """记录一批迟到桶；``source`` 只用于 DEBUG 明细标注调用路径。

        ``dirty=False`` 用于启动 seed 的历史迟到：seed 已补写水位之后的
        final，这类迟到只记日志、不进入 repair，文案如实标注。
        """
        if not late:
            return
        grouped: dict[date, list[tuple[str, datetime]]] = {}
        for interval, ts in late:
            grouped.setdefault(ts.date(), []).append((interval, ts))
        for day, entries in sorted(grouped.items()):
            detail = ", ".join(f"{interval}@{ts.isoformat()}" for interval, ts in entries)
            key = (symbol, day)
            if key in self._announced:
                logger.debug(
                    "迟到明细 %s %s（%s）：%s",
                    symbol,
                    day.isoformat(),
                    source,
                    detail,
                )
                continue
            self._announced.add(key)
            # bar.ts 是迟到 1m 时间戳，同一根会在多个派生周期各登记一次；
            # 按 1m 去重计数才是“迟到 1m 根数”，不是周期条目数。
            timestamps = sorted({ts for _interval, ts in entries})
            affected = {interval for interval, _ts in entries}
            ordered = [name for name in AGG_INTERVALS if name in affected]
            ordered += sorted(affected.difference(ordered))
            logger.info(
                "%s %s：迟到 1m %d 根，影响 %s，最新 %s，%s",
                symbol,
                day.isoformat(),
                len(timestamps),
                "/".join(ordered),
                timestamps[-1].strftime("%H:%M"),
                "已写 dirty" if dirty else "仅记日志（seed 已补写 final）",
            )
            logger.debug(
                "迟到明细 %s %s（%s）：%s",
                symbol,
                day.isoformat(),
                source,
                detail,
            )


def _should_persist_tick_derived(bar: Bar, *, persist: bool, persist_provisional_tick: bool) -> bool:
    """tick 末根驱动的派生桶是否应落盘（source=tick，且受全局限流开关约束）。

    只有 ``persist=True``（ATS_PERSIST_BARS）且调用方显式允许 tick provisional
    （``persist_provisional_tick=True``）时才写；TQ/CTP 的 provisional、day
    partial 一律不写。
    """
    return persist and persist_provisional_tick and bar.final is True and bar.provisional and not bar.partial


def _emit_tick_final(
    bar: Bar,
    pending: dict[tuple[str, str, str], list[Bar]],
    coverage: TickCoverage | None,
    now: datetime,
    *,
    state: TickFinalState | None,
    contract_for: Callable[[str], str],
    persist: bool,
    persist_bar: Callable[[Bar, str], int],
    publish: Callable[[str, dict[str, Any]], None],
    mark_data_gap: Callable[..., None],
    ensure_aggregator: Callable[[str], MultiIntervalAggregator],
    publish_aggregated: Callable[..., None],
    record_late_bars: Callable[..., None],
    late_reporter: LateBarLogReporter,
    mark_derived_dirty: Callable[..., None],
    last_final_dt: dict[str, datetime],
    payload_from_bar: Callable[[Bar, str], dict[str, Any]],
    tq_window: int,
) -> None:
    """tick 汇总的 1m provisional final：覆盖足 + 有成交 + contract 非空 + 段末。

    INV-T-01：覆盖不足（启动单 tick / 稀疏品种）、无成交（volume=0）、
    contract 为空时一律不写盘、不发伪 final，只上报一次 ``md.data_gap``，
    保持等待 TQ final 或回补。

    tick 末根（2026-12-11）：满足全部条件时，1m 与分钟派生桶以
    ``source=tick`` **先落盘再发布**，重启后仍可见；读端映射 provisional，
    策略/回测默认过滤。TQ final 后到同 ts 覆盖 tick（即使值相同）并写
    dirty 重建派生。``persist=False`` 时 1m 与派生桶都不落盘。
    """
    if state is None or not state.should_emit(bar):
        return
    if coverage is None or not coverage.is_valid():
        if state.should_report_insufficient(bar):
            state.mark_insufficient(bar)
            mark_data_gap(
                {
                    "symbol": bar.symbol,
                    "interval": "1m",
                    "gap_start": bar.ts.isoformat(),
                    "gap_end": (bar.ts + timedelta(minutes=1)).isoformat(),
                    "missing_minutes": 1,
                    "tq_window": tq_window,
                    "needs_backfill": False,
                    "ticks": getattr(coverage, "ticks", 0),
                    "seeded": bool(getattr(coverage, "seeded", False)),
                },
                source="tick_insufficient",
            )
        return
    if Decimal(bar.volume) <= 0:
        # 无成交不写：两个报价变化但成交量未增加时，末根 volume=0 不是
        # 真实成交 K 线；只上报一次 data_gap，后续真实成交 tick 仍可重试。
        if state.should_report_no_trade(bar):
            state.mark_no_trade(bar)
            mark_data_gap(
                {
                    "symbol": bar.symbol,
                    "interval": "1m",
                    "gap_start": bar.ts.isoformat(),
                    "gap_end": (bar.ts + timedelta(minutes=1)).isoformat(),
                    "missing_minutes": 1,
                    "tq_window": tq_window,
                    "needs_backfill": False,
                    "volume": str(bar.volume),
                },
                source="tick_no_trade",
            )
        return
    symbol = bar.symbol
    contract = contract_for(symbol)
    if not contract.strip():
        # INV-T-01：contract 空无法标识真实合约 → 不写盘、不发伪 final；
        # 保持等待并上报一次 data_gap（TQ final 到达后由正常路径接管）。
        if state.should_report_missing_contract(bar):
            state.mark_missing_contract(bar)
            mark_data_gap(
                {
                    "symbol": symbol,
                    "interval": "1m",
                    "gap_start": bar.ts.isoformat(),
                    "gap_end": (bar.ts + timedelta(minutes=1)).isoformat(),
                    "missing_minutes": 1,
                    "tq_window": tq_window,
                    "needs_backfill": False,
                },
                source="tick_no_contract",
            )
        return
    state.mark_emitted(bar)
    # 暂定终态：策略运行时忽略；session 末根 1m 先落盘（source=tick）
    # 再发布，重启后 REST 仍可见；TQ final 后到同 ts 覆盖并驱动大周期重算。
    # contract 必须注入：派生桶从 1m 传播 contract，空 contract 会让落盘
    # 的 series/contract 为空并在换月末根回退旧合约。
    provisional_bar = replace(bar, final=True, provisional=True, contract=contract)
    if persist:
        persist_bar(provisional_bar, "1m")
    publish(f"md.bar.{symbol}", payload_from_bar(provisional_bar, contract))
    last_final_dt[symbol] = bar.ts
    aggregator = ensure_aggregator(symbol)
    publish_aggregated(
        symbol,
        contract,
        aggregator.on_final(provisional_bar, now=now),
        pending,
        now=now,
        persist_provisional_tick=persist,
    )
    for gap_info in aggregator.pop_gaps():
        mark_data_gap(
            {
                "symbol": gap_info.symbol,
                "interval": gap_info.interval,
                "gap_start": gap_info.bucket_ts.isoformat(),
                "gap_end": gap_info.bucket_end.isoformat(),
                "missing_minutes": gap_info.missing_minutes,
                "late_final": gap_info.late,
                "tq_window": tq_window,
                "needs_backfill": False,
            },
            source="tick_final",
        )
    record_late_bars(
        symbol,
        "tick_final",
        aggregator.pop_late_bars(),
        mark_dirty=mark_derived_dirty,
        reporter=late_reporter,
    )
