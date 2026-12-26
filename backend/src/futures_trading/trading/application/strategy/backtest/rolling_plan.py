"""滚动名单回测时间轴：按交易日历逐日调用共享 strict resolver（auto_turnover）。

B 批（回测）职责：

- 输入：规范化 auto policy + ``start_date..end_date``（自然日含起止）；
- 对区间内每个交易日 T，以 ``as_of = previous_trading_day(T)`` 调共享
  ``resolve_universe``（严格目录/严格 N 交易日窗口/日线），得到 T 生效名单；
- 合法零成员日照常生效（empty active，不 blocked）；全局数据失败日
  （``UniverseError``，如 ``evaluated_count==0``/目录/数据根不可用）保留上一份
  active/exit_only 并令 T ``entry_blocked=True``，记 degraded day；
- 日历缺失/无法确定交易日 → ``RollingBacktestError(UNIVERSE_CALENDAR_UNAVAILABLE)``；
- 区间内无任一成功评估 → ``RollingBacktestError(UNIVERSE_NO_EVALUABLE_DAY)``；
- 产出不可变 ``RollingTimeline``（含逐日完整成员/分数/排除原因/变更），
  ``timeline_hash`` 只覆盖数据/策略确定内容（不含 evaluated_at/当前时钟），
  同一数据重跑可复现；
- 按活跃并发上限估算常驻内存并对照预算（默认 1536MB），超预算显式
  ``ROLLING_BACKTEST_MEMORY_LIMIT``，不依赖 OOM。

非 PIT 提示：当前注册表/资格映射/合约乘数用于历史重建带幸存者/资格/乘数偏差；
v1 在报告/文档显式标注，不提供 PIT 版本化目录。
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from .....common import trading_calendar
from .....common.trading_calendar import TradingCalendarError
from ....domain.strategy_contract import sha256_hex
from ....domain.universe import (
    DECISION_NOT_CANDIDATE,
    REASON_NO_INSTRUMENT_METADATA,
    GateState,
    UniverseError,
    UniverseGate,
    UniverseResolution,
    build_trading_day_window,
    empty_counts,
    normalize_auto_universe,
    universe_policy_hash,
)
from ..universe import limit_member_dicts, resolve_universe

DEFAULT_MEMORY_BUDGET_MB = 1536
MEMORY_BUDGET_ENV = "ATS_ROLLING_BACKTEST_BUDGET_MB"
# 常驻估算参数：每根 bar 的 Python 对象/持有成本估算 + 固定运行时开销。
RESIDENT_BYTES_PER_BAR = 1024
RESIDENT_OVERHEAD_BYTES = 32 * 1024 * 1024
DEFAULT_CHUNK_DAYS = 5
TIMELINE_SCHEMA_VERSION = 1

ROLLING_ERROR_MEMORY = "ROLLING_BACKTEST_MEMORY_LIMIT"
ROLLING_ERROR_NO_EVALUABLE = "UNIVERSE_NO_EVALUABLE_DAY"
ROLLING_ERROR_CALENDAR = "UNIVERSE_CALENDAR_UNAVAILABLE"
ROLLING_ERROR_RANGE = "ROLLING_BACKTEST_RANGE_INVALID"
ROLLING_ERROR_POLICY = "UNIVERSE_POLICY_INVALID"

_DAY_SECONDS_PER_DAY = 1440

# 解析器签名与 application.strategy.universe.resolver.resolve_universe 一致。
Resolver = Callable[..., UniverseResolution]


class RollingBacktestError(Exception):
    """自动跟踪回测运行期稳定错误（code 进入 FAILED 文案与日志）。"""

    def __init__(self, code: str, message: str, *, context: Mapping[str, Any] | None = None) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.context = dict(context or {})

    def to_detail(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "context": dict(self.context)}


@dataclass(frozen=True)
class RollingTimelineDay:
    """某一个生效交易日的名单状态（artifact 逐日原文）。"""

    effective_trading_day: date
    as_of_trading_day: date
    status: str  # APPLIED / DEGRADED
    entry_blocked: bool
    degraded: bool
    reason: str | None
    reason_message: str | None
    active: tuple[str, ...]
    exit_only: tuple[str, ...]
    entered: tuple[str, ...]
    removed: tuple[str, ...]
    exit_only_reasons: Mapping[str, str]
    members: tuple[dict[str, Any], ...]
    scores: tuple[dict[str, Any], ...]
    exclusions: tuple[dict[str, Any], ...]
    counts: dict[str, int]
    snapshot_hash: str | None
    catalog_digest: str | None
    input_digest: str | None
    retained_from_as_of: date | None = None

    @property
    def zero_members(self) -> bool:
        return self.status == "APPLIED" and not self.active

    def to_dict(self) -> dict[str, Any]:
        return {
            "effective_trading_day": self.effective_trading_day.isoformat(),
            "as_of_trading_day": self.as_of_trading_day.isoformat(),
            "status": self.status,
            "entry_blocked": self.entry_blocked,
            "degraded": self.degraded,
            "reason": self.reason,
            "reason_message": self.reason_message,
            "active": list(self.active),
            "exit_only": list(self.exit_only),
            "entered": list(self.entered),
            "removed": list(self.removed),
            "exit_only_reasons": {str(key): str(value) for key, value in sorted(self.exit_only_reasons.items())},
            "members": [dict(item) for item in self.members],
            "scores": [dict(item) for item in self.scores],
            "exclusions": [dict(item) for item in self.exclusions],
            "counts": dict(self.counts),
            "snapshot_hash": self.snapshot_hash,
            "catalog_digest": self.catalog_digest,
            "input_digest": self.input_digest,
            "retained_from_as_of": self.retained_from_as_of.isoformat() if self.retained_from_as_of else None,
        }


@dataclass(frozen=True)
class RollingTimeline:
    """回测区间逐日名单时间轴（不可变）；同时提供 ``UniverseGate``。"""

    policy: dict[str, Any]
    policy_hash: str
    start_date: date
    end_date: date
    days: tuple[RollingTimelineDay, ...]
    gate: UniverseGate
    member_union: tuple[str, ...]
    candidate_union: tuple[str, ...]
    catalog_digests: tuple[str, ...]
    degraded_days: tuple[date, ...]
    zero_member_days: tuple[date, ...]
    blocked_windows: tuple[dict[str, Any], ...]
    adjustment_count: int
    evaluated_days: int
    member_limit: int | None = None
    timeline_hash: str = field(default="")

    @property
    def catalog_digest(self) -> str | None:
        """首个成功评估日的 catalog digest（时间轴 hash 覆盖任何变化）。"""
        for day in self.days:
            if day.catalog_digest:
                return day.catalog_digest
        return None

    def state_for_day(self, day: date) -> GateState:
        return self.gate.state_for_day(day)

    def day_for(self, effective_day: date) -> RollingTimelineDay | None:
        for day in self.days:
            if day.effective_trading_day == effective_day:
                return day
        return None

    def timeline_core(self) -> dict[str, Any]:
        """参与 ``timeline_hash`` 的确定性内容（不含时钟/运行期统计）。"""
        return {
            "schema_version": TIMELINE_SCHEMA_VERSION,
            "policy": dict(self.policy),
            "policy_hash": self.policy_hash,
            "start_date": self.start_date.isoformat(),
            "end_date": self.end_date.isoformat(),
            "days": [day.to_dict() for day in self.days],
        }

    def summary(self) -> dict[str, Any]:
        """报告 ``config.universe`` 摘要（不含逐日全量）。"""
        return {
            "mode": "auto_turnover",
            "policy_hash": self.policy_hash,
            "member_limit": self.member_limit,
            "catalog_digest": self.catalog_digest,
            "catalog_digests": list(self.catalog_digests),
            "timeline_hash": self.timeline_hash,
            "start_date": self.start_date.isoformat(),
            "end_date": self.end_date.isoformat(),
            "member_union": list(self.member_union),
            "member_union_count": len(self.member_union),
            "candidate_union": list(self.candidate_union),
            "candidate_union_count": len(self.candidate_union),
            "adjustment_count": self.adjustment_count,
            "blocked_windows": [dict(item) for item in self.blocked_windows],
            "degraded_days": [day.isoformat() for day in self.degraded_days],
            "zero_member_days": [day.isoformat() for day in self.zero_member_days],
            "evaluated_days": self.evaluated_days,
            "trading_day_count": len(self.days),
            "non_pit": True,
        }


def _calendar_call(func: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    try:
        return func(*args, **kwargs)
    except TradingCalendarError as exc:
        raise RollingBacktestError(
            ROLLING_ERROR_CALENDAR,
            f"交易日历不可用或无法确定交易日：{exc}",
        ) from exc


def trading_days_in_range(
    start_date: date,
    end_date: date,
    *,
    is_trading_day: Callable[[date], bool] = trading_calendar.is_trading_day,
) -> list[date]:
    """[start_date, end_date] 内全部交易日（升序）；日历异常抛稳定错误。"""
    if end_date < start_date:
        raise RollingBacktestError(ROLLING_ERROR_RANGE, "起始日期不能晚于结束日期")
    days: list[date] = []
    cursor = start_date
    while cursor <= end_date:
        if _calendar_call(is_trading_day, cursor):
            days.append(cursor)
        cursor += timedelta(days=1)
    return days


def _blocked_windows(days: Sequence[RollingTimelineDay]) -> list[dict[str, Any]]:
    windows: list[dict[str, Any]] = []
    current: list[RollingTimelineDay] = []
    for day in days:
        if day.entry_blocked:
            current.append(day)
            continue
        if current:
            windows.append(_window_row(current))
            current = []
    if current:
        windows.append(_window_row(current))
    return windows


def _window_row(rows: list[RollingTimelineDay]) -> dict[str, Any]:
    degraded = [row.effective_trading_day.isoformat() for row in rows if row.degraded]
    return {
        "start_date": rows[0].effective_trading_day.isoformat(),
        "end_date": rows[-1].effective_trading_day.isoformat(),
        "trading_day_count": len(rows),
        "degraded_days": degraded,
        "reason": rows[0].reason,
    }


def build_rolling_timeline(
    policy: object,
    start_date: date,
    end_date: date,
    *,
    resolve: Resolver = resolve_universe,
    data_root: Any = None,
    catalog: Any = None,
    bars_loader: Any = None,
    is_trading_day: Callable[[date], bool] = trading_calendar.is_trading_day,
    previous_trading_day: Callable[[date], date] = trading_calendar.previous_trading_day,
    member_limit: int | None = None,
) -> RollingTimeline:
    """逐交易日重建 auto 名单时间轴；全局失败日 degraded 并阻断次日开仓。

    ``resolve``/日历可注入便于离线合成测试；生产默认走共享 strict resolver。
    """
    try:
        normalized = normalize_auto_universe(dict(policy) if isinstance(policy, Mapping) else policy, path="/policy")
    except UniverseError as exc:
        raise RollingBacktestError(ROLLING_ERROR_POLICY, exc.message, context=exc.context) from exc
    if end_date < start_date:
        raise RollingBacktestError(ROLLING_ERROR_RANGE, "起始日期不能晚于结束日期")
    policy_hash = universe_policy_hash(normalized)
    window_count = int(normalized["window_trading_days"])

    trading_days = trading_days_in_range(start_date, end_date, is_trading_day=is_trading_day)
    if not trading_days:
        raise RollingBacktestError(ROLLING_ERROR_NO_EVALUABLE, "回测区间内没有交易日，无法生成自动跟踪名单")

    # 先校验全部所需日历（T 的前一交易日、窗口 N 个交易日、T 自身的 next 语义），
    # 任何日历缺口都直接 FAILED，不退化为“仅周末”或跳过评估日。
    as_of_by_day: dict[date, date] = {}
    for day in trading_days:
        as_of = _calendar_call(previous_trading_day, day)
        as_of_by_day[day] = as_of
        _calendar_call(build_trading_day_window, as_of, window_count, previous_trading_day)
        # resolver 还会计算 next_trading_day(as_of)；提前验证避免被当作数据失败吞掉。
        _calendar_call(trading_calendar.next_trading_day, as_of)

    days: list[RollingTimelineDay] = []
    states: dict[date, GateState] = {}
    previous_state: GateState | None = None
    last_success_as_of: date | None = None
    last_members: dict[str, dict[str, Any]] = {}
    last_scores: dict[str, dict[str, Any]] = {}
    last_counts: dict[str, int] = empty_counts()
    last_snapshot_hash: str | None = None
    last_catalog_digest: str | None = None
    last_input_digest: str | None = None
    candidate_union: set[str] = set()
    catalog_digests: set[str] = set()
    evaluated_days = 0

    for day in trading_days:
        as_of = as_of_by_day[day]
        resolution: UniverseResolution | None = None
        failure: UniverseError | None = None
        try:
            resolution = resolve(
                normalized,
                as_of,
                catalog=catalog,
                data_root=data_root,
                bars_loader=bars_loader,
            )
        except UniverseError as exc:
            failure = exc

        if resolution is not None:
            full_members = [dict(item) for item in resolution.members]
            member_payload = limit_member_dicts(full_members, member_limit)
            capped_symbols = {str(item.get("symbol")) for item in member_payload}
            scores_payload = (
                tuple(dict(item) for item in resolution.scores if str(item.get("symbol")) in capped_symbols)
                if member_limit is not None
                else tuple(dict(item) for item in resolution.scores)
            )
            counts_payload = dict(resolution.counts)
            if member_limit is not None:
                counts_payload["members"] = len(member_payload)
                counts_payload["qualified_members"] = len(full_members)
            members_sorted = tuple(sorted(capped_symbols))
            state = GateState.evaluated(previous_state, members_sorted, day)
            previous_state = state
            evaluated_days += 1
            last_success_as_of = as_of
            last_members = {str(item["symbol"]): dict(item) for item in member_payload}
            last_scores = {str(item["symbol"]): dict(item) for item in scores_payload}
            last_counts = dict(counts_payload)
            last_snapshot_hash = resolution.snapshot_hash
            last_catalog_digest = resolution.catalog_digest
            last_input_digest = resolution.input_digest
            if resolution.catalog_digest:
                catalog_digests.add(resolution.catalog_digest)
            for item in resolution.items:
                if item.decision == DECISION_NOT_CANDIDATE:
                    continue
                # 元数据缺失的 EXCLUDED（NO_INSTRUMENT_METADATA）不是可运行候选：
                # 纳入候选并集会让 IR/CODE runtime 构造 get_instrument 抛 KeyError
                # 使整任务 FAILED；直接从候选并集排除（报告/评分仍保留该 exclusions）。
                if str(getattr(item, "reason_code", "")) == REASON_NO_INSTRUMENT_METADATA:
                    continue
                candidate_union.add(str(item.symbol))
            prev_active = set(previous_state.active)  # already includes new; compute diff from prior day below
            del prev_active
            # 变更 = 上一生效日 active 与今日 active 的差异（用上一日 day 记录计算）。
            prior_active = set(days[-1].active) if days else set()
            active_set = set(members_sorted)
            entered = tuple(sorted(active_set - prior_active))
            removed = tuple(sorted(prior_active - active_set))
            days.append(
                RollingTimelineDay(
                    effective_trading_day=day,
                    as_of_trading_day=as_of,
                    status="APPLIED",
                    entry_blocked=False,
                    degraded=False,
                    reason=None,
                    reason_message=None,
                    active=members_sorted,
                    exit_only=tuple(sorted(state.exit_only)),
                    entered=entered,
                    removed=removed,
                    exit_only_reasons=dict(state.exit_only_reasons),
                    members=tuple(member_payload),
                    scores=scores_payload,
                    exclusions=tuple(dict(item) for item in resolution.exclusions),
                    counts=counts_payload,
                    snapshot_hash=resolution.snapshot_hash,
                    catalog_digest=resolution.catalog_digest,
                    input_digest=resolution.input_digest,
                    retained_from_as_of=None,
                )
            )
            continue

        # 全局失败日：保留上一份 active/exit_only，阻断全部新开仓。
        assert failure is not None
        state = GateState.blocked_from(previous_state, day, failure.code)
        previous_state = state
        active = tuple(sorted(state.active))
        retained_members = tuple(last_members[symbol] for symbol in active if symbol in last_members)
        retained_scores = tuple(last_scores[symbol] for symbol in active if symbol in last_scores)
        counts = dict(last_counts)
        counts["members"] = len(active)
        days.append(
            RollingTimelineDay(
                effective_trading_day=day,
                as_of_trading_day=as_of,
                status="DEGRADED",
                entry_blocked=True,
                degraded=True,
                reason=failure.code,
                reason_message=failure.message,
                active=active,
                exit_only=tuple(sorted(state.exit_only)),
                entered=(),
                removed=(),
                exit_only_reasons=dict(state.exit_only_reasons),
                members=retained_members,
                scores=retained_scores,
                exclusions=(),
                counts=counts,
                snapshot_hash=last_snapshot_hash if last_success_as_of is not None else None,
                catalog_digest=last_catalog_digest if last_success_as_of is not None else None,
                input_digest=last_input_digest if last_success_as_of is not None else None,
                retained_from_as_of=last_success_as_of,
            )
        )
        states[day] = state

    if evaluated_days == 0:
        degraded = [row.effective_trading_day.isoformat() for row in days if row.degraded]
        raise RollingBacktestError(
            ROLLING_ERROR_NO_EVALUABLE,
            "回测区间内没有任何成功评估日（全部 degraded），无法生成自动跟踪名单",
            context={"degraded_days": degraded, "start_date": start_date.isoformat(), "end_date": end_date.isoformat()},
        )

    # 用逐日状态重建 gate（与 days 完全同源；exit_only 原因随日保存）。
    gate = UniverseGate(
        {
            row.effective_trading_day: GateState(
                active=frozenset(row.active),
                exit_only=frozenset(row.exit_only),
                entry_blocked=row.entry_blocked,
                effective_trading_day=row.effective_trading_day,
                degraded=row.degraded,
                reason=row.reason,
                exit_only_reasons=dict(row.exit_only_reasons),
            )
            for row in days
        }
    )
    member_union = tuple(sorted({symbol for row in days for symbol in row.active}))
    adjustment_count = sum(1 for row in days if row.entered or row.removed)
    degraded_days = tuple(row.effective_trading_day for row in days if row.degraded)
    zero_member_days = tuple(row.effective_trading_day for row in days if row.zero_members)
    blocked_windows = tuple(_blocked_windows(days))
    timeline = RollingTimeline(
        policy=normalized,
        policy_hash=policy_hash,
        start_date=start_date,
        end_date=end_date,
        days=tuple(days),
        gate=gate,
        member_union=member_union,
        candidate_union=tuple(sorted(candidate_union)),
        catalog_digests=tuple(sorted(catalog_digests)),
        degraded_days=degraded_days,
        zero_member_days=zero_member_days,
        blocked_windows=blocked_windows,
        adjustment_count=adjustment_count,
        evaluated_days=evaluated_days,
        member_limit=member_limit,
    )
    timeline_hash = sha256_hex(timeline.timeline_core())
    return RollingTimeline(
        policy=timeline.policy,
        policy_hash=timeline.policy_hash,
        start_date=timeline.start_date,
        end_date=timeline.end_date,
        days=timeline.days,
        gate=timeline.gate,
        member_union=timeline.member_union,
        candidate_union=timeline.candidate_union,
        catalog_digests=timeline.catalog_digests,
        degraded_days=timeline.degraded_days,
        zero_member_days=timeline.zero_member_days,
        blocked_windows=timeline.blocked_windows,
        adjustment_count=timeline.adjustment_count,
        evaluated_days=timeline.evaluated_days,
        member_limit=timeline.member_limit,
        timeline_hash=timeline_hash,
    )


def memory_budget_mb() -> float:
    """预算（MB）：``ATS_ROLLING_BACKTEST_BUDGET_MB``，默认 1536。"""
    raw = os.environ.get(MEMORY_BUDGET_ENV, "").strip()
    if not raw:
        return float(DEFAULT_MEMORY_BUDGET_MB)
    try:
        value = float(raw)
    except ValueError as exc:
        raise RollingBacktestError(
            ROLLING_ERROR_MEMORY,
            f"{MEMORY_BUDGET_ENV} 非法：{raw!r}（需为数字 MB）",
        ) from exc
    if value <= 0:
        raise RollingBacktestError(ROLLING_ERROR_MEMORY, f"{MEMORY_BUDGET_ENV} 必须为正数（MB）")
    return value


def _interval_minutes_for_budget(interval: str) -> int:
    if interval == "day":
        return _DAY_SECONDS_PER_DAY
    if interval.endswith("h"):
        try:
            return int(interval[:-1]) * 60
        except ValueError:
            return 60
    try:
        return int(interval.removesuffix("m"))
    except ValueError:
        return 60


def bars_per_day(interval: str) -> int:
    """估算每交易日 bar 数（1m=345/15m=23；day=1）；保守按 360 分钟交易时长。"""
    minutes = _interval_minutes_for_budget(interval)
    if minutes >= _DAY_SECONDS_PER_DAY:
        return 1
    return max(1, 360 // max(1, minutes))


def estimate_rolling_memory_mb(
    timeline: RollingTimeline,
    intervals: Iterable[str],
    *,
    warmup_bars: int = 0,
    chunk_days: int = DEFAULT_CHUNK_DAYS,
) -> float:
    """以“峰值并发品种数 × 各周期常驻窗口 bar 估算”测常驻内存（MB）。

    未激活候选不加载分钟行情，因此估算只与时间轴峰值并发（active+exit_only）
    有关，不随候选总数线性增长。
    """
    intervals_unique = tuple(dict.fromkeys(str(interval) for interval in intervals))
    peak = 0
    for day in timeline.days:
        peak = max(peak, len(day.active) + len(day.exit_only))
    per_symbol_bars = sum(
        int(warmup_bars) + bars_per_day(interval) * max(1, int(chunk_days)) for interval in intervals_unique
    )
    estimated_bytes = RESIDENT_OVERHEAD_BYTES + peak * per_symbol_bars * RESIDENT_BYTES_PER_BAR
    return estimated_bytes / (1024 * 1024)


def check_rolling_memory_budget(
    timeline: RollingTimeline,
    intervals: Iterable[str],
    *,
    warmup_bars: int = 0,
    budget_mb: float | None = None,
    chunk_days: int = DEFAULT_CHUNK_DAYS,
) -> dict[str, Any]:
    """超预算抛 ``ROLLING_BACKTEST_MEMORY_LIMIT``；否则返回可写入报告的估算事实。"""
    budget = memory_budget_mb() if budget_mb is None else float(budget_mb)
    estimated = estimate_rolling_memory_mb(timeline, intervals, warmup_bars=warmup_bars, chunk_days=chunk_days)
    peak = max((len(day.active) + len(day.exit_only) for day in timeline.days), default=0)
    facts = {
        "estimated_peak_mb": round(estimated, 3),
        "budget_mb": round(budget, 3),
        "peak_concurrent_symbols": peak,
        "chunk_days": int(chunk_days),
        "warmup_bars": int(warmup_bars),
        "intervals": list(dict.fromkeys(str(interval) for interval in intervals)),
    }
    if estimated > budget:
        raise RollingBacktestError(
            ROLLING_ERROR_MEMORY,
            f"自动跟踪回测常驻内存估算 {estimated:.1f}MB 超过预算 {budget:.1f}MB"
            f"（峰值并发品种 {peak}）；请缩小回测区间/降低并发或显式调整 {MEMORY_BUDGET_ENV}",
            context=facts,
        )
    return facts


__all__ = [
    "DEFAULT_CHUNK_DAYS",
    "DEFAULT_MEMORY_BUDGET_MB",
    "MEMORY_BUDGET_ENV",
    "RESIDENT_BYTES_PER_BAR",
    "RESIDENT_OVERHEAD_BYTES",
    "ROLLING_ERROR_CALENDAR",
    "ROLLING_ERROR_MEMORY",
    "ROLLING_ERROR_NO_EVALUABLE",
    "ROLLING_ERROR_POLICY",
    "ROLLING_ERROR_RANGE",
    "RollingBacktestError",
    "RollingTimeline",
    "RollingTimelineDay",
    "bars_per_day",
    "build_rolling_timeline",
    "check_rolling_memory_budget",
    "estimate_rolling_memory_mb",
    "memory_budget_mb",
    "trading_days_in_range",
]
