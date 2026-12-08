"""LIVE 策略 bar 选源（CTP-C，2026-11-22）。

边界（``docs/features/system-trading.md``「CTP bar / 策略选源 / 保护单回退」、``docs/features/inventory.md`` §8.8）：

- 输入只有两个**源频道**的 final 候选：``md.bar.ctp.{symbol}``（md_gateway，
  带 ``account_id``）与 ``md.bar.tq.{symbol}``（tq_stream）；本模块不做 IO，
  只按 ``(symbol, timeframe, bar_ts)`` 做纯选源；
- **CTP 优先**：本账号 CTP final 到达即选中 ``ctp``；CTP 未到时 TQ final
  必须等该 bar 收盘后 ``LIVE_CTP_BAR_GRACE_SECONDS``（默认 5s）宽限，
  宽限内仍无 CTP 才回退 TQ 并标 ``tq_fallback``；
- **同一根 bar 不二次决策**：已决策的 ``(symbol, timeframe, bar_ts)`` 不再
  接受新候选；迟到的 CTP 只返回 :class:`LateSourceDrop`（父进程写
  ``BAR_LATE_SOURCE_DROPPED``），不重评、不改已落库 intent；
- **账号隔离**：CTP 候选必须带绑定账号 ``account_id``，其它账号的 bar 一律
  不消费（不产生决策，也不跨账号拼接字段）；
- ``partial`` / ``provisional`` / ``final != True`` 不参与选源（调用方前置门禁
  同样过滤）；时间戳必须是 naive 北京时间，带时区偏移的候选 fail-closed 拒绝；
- SIM 不经过本模块：SIM 只消费 TQ 源频道，TQ 是主源而非回退。

线程模型：与 strategy_core 的单实例 bar 消费协程同线程，无锁；``offer`` /
``poll`` 均可注入 ``now`` 单测。
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timedelta

from .....common.market_data_dto import Bar

# 选源结果（写入 LiveIntent.bar_source / strategy_order_intents.bar_source）
BAR_SOURCE_CTP = "ctp"
BAR_SOURCE_TQ = "tq"
BAR_SOURCE_TQ_FALLBACK = "tq_fallback"
LIVE_BAR_SOURCES: tuple[str, ...] = (
    BAR_SOURCE_CTP,
    BAR_SOURCE_TQ,
    BAR_SOURCE_TQ_FALLBACK,
)
# CTP final 宽限：从桶真实收盘时刻起算（与 canonical 仲裁同口径）；
# 设计 §16 待确认参数，此处给正式默认值 5s。
LIVE_CTP_BAR_GRACE_SECONDS = 5.0
# 已决策/待宽限 key 的保留上限：远大于一次重连重放窗口，防内存无限增长
_MAX_TRACKED_BARS = 4096


@dataclass(frozen=True)
class BarSelection:
    """一次选源决策：bar 与它被标注的来源。"""

    bar: Bar
    source: str
    account_id: int | None = None

    @property
    def is_fallback(self) -> bool:
        return self.source == BAR_SOURCE_TQ_FALLBACK


@dataclass(frozen=True)
class LateSourceDrop:
    """已决策 bar 的迟到 CTP 源：只观测，不重评。"""

    bar: Bar
    source: str
    selected_source: str


@dataclass(frozen=True)
class PendingGrace:
    """TQ final 已挂起，等待该时刻后再判定是否回退。"""

    due_at: datetime


@dataclass
class _PendingTq:
    bar: Bar
    due_at: datetime


class LiveBarSelector:
    """按实例绑定账号选 LIVE bar 来源的纯逻辑状态机。"""

    def __init__(
        self,
        *,
        account_id: int | None,
        grace_seconds: float | None = None,
        started_at: datetime | None = None,
    ) -> None:
        self._account_id = (
            int(account_id)
            if isinstance(account_id, int) and not isinstance(account_id, bool)
            else None
        )
        grace = (
            LIVE_CTP_BAR_GRACE_SECONDS if grace_seconds is None else grace_seconds
        )
        self._grace = timedelta(seconds=max(0.0, float(grace)))
        self.started_at = started_at or datetime.now()
        # (symbol, timeframe, bar_ts) → 已决策来源；OrderedDict 提供 LRU 上限
        self._decided: OrderedDict[tuple[str, str, datetime], str] = OrderedDict()
        self._pending: OrderedDict[
            tuple[str, str, datetime], _PendingTq
        ] = OrderedDict()
        # (symbol, timeframe) → 最近一次选中 final 的收盘时刻（无 bar 暂停判据）
        self._last_final_close: dict[tuple[str, str], datetime] = {}

    # ---- 只读观测 ----
    @property
    def account_id(self) -> int | None:
        return self._account_id

    @property
    def grace(self) -> timedelta:
        return self._grace

    @property
    def pending_count(self) -> int:
        return len(self._pending)

    def last_final_close(self, symbol: str, timeframe: str) -> datetime | None:
        """最近一次选中 final 的收盘时刻；None 表示启动后尚无可决策 bar。"""
        return self._last_final_close.get((str(symbol), str(timeframe)))

    # ---- 输入 ----
    def offer(
        self,
        *,
        bar: Bar,
        timeframe: str,
        source: str,
        account_id: int | None,
        now: datetime | None = None,
    ) -> BarSelection | LateSourceDrop | PendingGrace | None:
        """提交一个 final 候选；返回立即决策/迟到/待宽限，或 None（忽略）。

        - CTP：账号不匹配/未知 → 忽略；同 ts 已决策 → 迟到只观测；
        - TQ：同 ts 已决策 → 忽略（重复/迟到）；收盘+宽限已过 → 立即回退；
          否则挂起并返回 :class:`PendingGrace` 供调用方安排定时 poll。
        """
        if not _valid_bar(bar):
            return None
        moment = _local(now) if now is not None else datetime.now()
        key = (bar.symbol, timeframe, bar.ts)
        decided = self._decided.get(key)
        if source == BAR_SOURCE_CTP:
            if self._account_id is None or account_id is None:
                return None
            if isinstance(account_id, bool) or int(account_id) != self._account_id:
                # 跨账号 CTP bar 不进入本实例候选（P0：账号隔离）
                return None
            if decided is not None:
                if decided == BAR_SOURCE_CTP:
                    return None
                return LateSourceDrop(
                    bar=bar, source=BAR_SOURCE_CTP, selected_source=decided
                )
            self._pending.pop(key, None)
            return self._decide(key, bar, BAR_SOURCE_CTP, account_id)
        if source != BAR_SOURCE_TQ:
            return None
        if decided is not None or key in self._pending:
            return None
        due_at = bar.ts + timedelta(minutes=bar.interval_minutes) + self._grace
        if self._grace <= timedelta(0) or moment >= due_at:
            return self._decide(key, bar, BAR_SOURCE_TQ_FALLBACK, None)
        self._pending[key] = _PendingTq(bar=bar, due_at=due_at)
        while len(self._pending) > _MAX_TRACKED_BARS:
            self._pending.popitem(last=False)
        return PendingGrace(due_at=due_at)

    def poll(self, now: datetime | None = None) -> list[BarSelection]:
        """宽限到期的 TQ 候选 → ``tq_fallback``（无 CTP 时）。"""
        moment = _local(now) if now is not None else datetime.now()
        due_keys = [key for key, item in self._pending.items() if item.due_at <= moment]
        selections: list[BarSelection] = []
        for key in due_keys:
            pending = self._pending.pop(key)
            if key in self._decided:
                continue
            selections.append(
                self._decide(key, pending.bar, BAR_SOURCE_TQ_FALLBACK, None)
            )
        return selections

    # ---- 内部 ----
    def _decide(
        self,
        key: tuple[str, str, datetime],
        bar: Bar,
        source: str,
        account_id: int | None,
    ) -> BarSelection:
        self._decided[key] = source
        while len(self._decided) > _MAX_TRACKED_BARS:
            self._decided.popitem(last=False)
        close_ts = bar.ts + timedelta(minutes=bar.interval_minutes)
        self._last_final_close[(bar.symbol, key[1])] = close_ts
        return BarSelection(bar=bar, source=source, account_id=account_id)


def _valid_bar(bar: Bar) -> bool:
    """只接受 final 且非 partial/provisional 的 naive 北京时间 bar。"""
    if bar.final is not True or bar.provisional or bar.partial:
        return False
    return bar.ts.tzinfo is None


def _local(value: datetime) -> datetime:
    """外部 ``now`` 必须是 naive 北京时间；带时区偏移 fail-closed。"""
    if value.tzinfo is not None:
        raise ValueError("bar 选源要求 naive 北京时间，禁止带时区 now")
    return value


__all__ = [
    "BAR_SOURCE_CTP",
    "BAR_SOURCE_TQ",
    "BAR_SOURCE_TQ_FALLBACK",
    "LIVE_BAR_SOURCES",
    "LIVE_CTP_BAR_GRACE_SECONDS",
    "BarSelection",
    "LateSourceDrop",
    "LiveBarSelector",
    "PendingGrace",
]
