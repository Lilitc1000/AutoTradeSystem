"""严格窗口评估纯函数：窗口完整性、精确 Decimal 阈值、排序与 snapshot hash。

输入全部是 domain 数据（已由 application resolver 完成 IO/日历/目录加载），
因此本模块可完全离线单测；live/preview/backtest 未来共用同一实现。
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from ..strategy_contract import as_decimal
from .errors import UniverseError
from .hash import (
    catalog_digest,
    compute_snapshot_hash,
    decimal_str,
    item_input_digest,
    snapshot_input_digest,
)
from .models import (
    DECISION_EXCLUDED,
    DECISION_MEMBER,
    DECISION_NOT_CANDIDATE,
    REASON_DATA_READ_ERROR,
    REASON_DUPLICATE_DAY_BAR,
    REASON_GROUP_NOT_SELECTED,
    REASON_GROUP_UNKNOWN,
    REASON_INSUFFICIENT_HISTORY,
    REASON_INVALID_DAY_BAR,
    REASON_MEMBER,
    REASON_MISSING_DAY_BAR,
    REASON_NO_DAY_DATA,
    REASON_NO_INSTRUMENT_METADATA,
    REASON_NO_SOURCE,
    REASON_TEXT,
    REASON_THRESHOLD_NOT_MET,
    CatalogEntry,
    CatalogSnapshot,
    RawDayRow,
    SymbolBars,
    UniverseItem,
    UniverseResolution,
    empty_counts,
)
from .policy import (
    normalize_auto_universe,
    universe_policy_hash,
)

# resolution 的 policy_hash 用规范化 auto policy；snapshot hash 里的 catalog_digest
# 由 resolver 构建 CatalogSnapshot 时算好（见 application resolver）。


def evaluate_universe(
    policy: Mapping[str, Any],
    *,
    as_of: date,
    effective_trading_day: date,
    window_days: Sequence[date],
    catalog: CatalogSnapshot,
    symbol_bars: Mapping[str, SymbolBars],
    evaluated_at: datetime,
) -> UniverseResolution:
    """按设计 §3 评估全部注册品种；全局失败抛 ``UniverseError``。

    - 只有处于所选分组、非 NO_SOURCE 且元数据可用的品种才读数据/计分；
    - 每品种（含 not candidate）都产出一条 item；
    - ``evaluated_count == 0`` 是全局数据失败（503），不是合法零成员；
    - 成员只由阈值决定，无 top-N/排名门槛/最低人数。
    """
    normalized = normalize_auto_universe(dict(policy), path="/policy")
    count = int(normalized["window_trading_days"])
    days = list(window_days)
    if len(days) != count or days[-1] != as_of:
        raise ValueError("window_days 必须恰为 N 个交易日并以 as_of 结束")
    if any(days[index] >= days[index + 1] for index in range(len(days) - 1)):
        raise ValueError("window_days 必须严格升序（每个交易日恰出现一次）")
    selected = set(normalized["eligibility_groups"])
    window_set = set(days)
    window_start = days[0]
    window_end = days[-1]
    threshold_yuan = int(normalized["min_avg_turnover_yuan"]) * count
    threshold_decimal = Decimal(threshold_yuan)
    entries = [catalog.entries[symbol] for symbol in sorted(catalog.entries)]
    policy_hash = universe_policy_hash(normalized)

    items: list[UniverseItem] = []
    for entry in entries:
        item = _evaluate_entry(
            entry,
            selected=selected,
            window_days=days,
            window_set=window_set,
            catalog_digest_value=catalog.digest,
            threshold_decimal=threshold_decimal,
            bars=symbol_bars.get(entry.symbol),
        )
        items.append(item)

    members_raw = [
        {
            "symbol": item.symbol,
            "name": item.name,
            "group": item.eligibility_group,
            "group_label": item.group_label,
            "avg_turnover_yuan": decimal_str(item.avg_turnover_yuan),
            "total_turnover_yuan": decimal_str(item.total_turnover_yuan),
            "observed_days": item.observed_days,
            "window_start_day": window_start.isoformat(),
            "window_end_day": window_end.isoformat(),
        }
        for item in items
        if item.decision == DECISION_MEMBER and item.total_turnover_yuan is not None
    ]
    members_raw.sort(key=lambda item: (-Decimal(str(item["total_turnover_yuan"])), str(item["symbol"])))
    members = tuple(members_raw)

    exclusions = tuple(
        {
            "symbol": item.symbol,
            "name": item.name,
            "reason_code": item.reason_code,
            "reason_text": item.reason_detail,
            "missing_days": [day.isoformat() for day in item.missing_days],
        }
        for item in items
        if item.decision == DECISION_EXCLUDED
    )
    scores = tuple(
        {
            "symbol": item.symbol,
            "total_turnover_yuan": decimal_str(item.total_turnover_yuan),
            "observed_days": item.observed_days,
        }
        for item in items
        if item.evaluated and item.total_turnover_yuan is not None
    )

    counts = empty_counts()
    counts["registered"] = len(items)
    counts["in_selected_groups"] = sum(1 for item in items if item.decision != DECISION_NOT_CANDIDATE)
    counts["evaluated"] = sum(1 for item in items if item.evaluated)
    counts["members"] = len(members)
    counts["excluded"] = len(exclusions)

    if counts["evaluated"] == 0:
        raise UniverseError(
            "UNIVERSE_DATA_UNAVAILABLE",
            "没有候选品种完成完整窗口评估（evaluated_count=0）；不生成零成员快照",
            status_code=503,
            context={"counts": counts, "as_of_trading_day": as_of.isoformat()},
        )

    input_digest = snapshot_input_digest(
        catalog_digest_value=catalog.digest,
        items=[{"symbol": item.symbol, "input_digest": item.input_digest} for item in items],
    )
    snapshot_hash = compute_snapshot_hash(
        policy_hash=policy_hash,
        as_of=as_of,
        effective=effective_trading_day,
        catalog_digest_value=catalog.digest,
        input_digest=input_digest,
        members=members,
        exclusions=[{"symbol": item["symbol"], "code": item["reason_code"]} for item in exclusions],
        scores=scores,
    )
    return UniverseResolution(
        policy=normalized,
        policy_hash=policy_hash,
        as_of_trading_day=as_of,
        effective_trading_day=effective_trading_day,
        evaluated_at=evaluated_at,
        catalog_digest=catalog.digest,
        input_digest=input_digest,
        snapshot_hash=snapshot_hash,
        members=members,
        exclusions=exclusions,
        items=tuple(items),
        counts=counts,
        scores=scores,
        source="computed",
    )


def _evaluate_entry(
    entry: CatalogEntry,
    *,
    selected: set[str],
    window_days: list[date],
    window_set: set[date],
    catalog_digest_value: str,
    threshold_decimal: Decimal,
    bars: SymbolBars | None,
) -> UniverseItem:
    observed_days = 0
    total: Decimal | None = None
    avg: Decimal | None = None
    missing_days: list[date] = []
    window_bars: list[dict[str, str]] = []
    reason_code = REASON_MEMBER
    decision = DECISION_MEMBER

    if entry.group == "UNKNOWN":
        decision, reason_code = DECISION_NOT_CANDIDATE, REASON_GROUP_UNKNOWN
    elif entry.no_source:
        decision, reason_code = DECISION_NOT_CANDIDATE, REASON_NO_SOURCE
    elif entry.group not in selected:
        decision, reason_code = DECISION_NOT_CANDIDATE, REASON_GROUP_NOT_SELECTED
    elif entry.metadata_missing or entry.multiplier is None:
        decision, reason_code = DECISION_EXCLUDED, REASON_NO_INSTRUMENT_METADATA
    else:
        decision = DECISION_EXCLUDED
        outcome = _evaluate_candidate(
            entry,
            window_days=window_days,
            window_set=window_set,
            threshold_decimal=threshold_decimal,
            bars=bars,
        )
        reason_code = outcome["reason_code"]
        decision = outcome["decision"]
        total = outcome["total"]
        avg = outcome["avg"]
        observed_days = outcome["observed_days"]
        missing_days = outcome["missing_days"]
        window_bars = outcome["window_bars"]

    multiplier = entry.multiplier
    digest = item_input_digest(
        catalog_digest_value=catalog_digest_value,
        symbol=entry.symbol,
        window_start=window_days[0],
        window_end=window_days[-1],
        multiplier=multiplier,
        window_bars=window_bars,
    )
    return UniverseItem(
        symbol=entry.symbol,
        name=entry.name or entry.symbol,
        eligibility_group=entry.group,
        group_label=entry.group_label,
        decision=decision,
        reason_code=reason_code,
        reason_detail=REASON_TEXT.get(reason_code, reason_code),
        multiplier=multiplier,
        observed_days=observed_days,
        total_turnover_yuan=total,
        avg_turnover_yuan=avg,
        threshold_yuan=int(threshold_decimal),
        window_start=window_days[0],
        window_end=window_days[-1],
        window_bars=tuple(window_bars),
        input_digest=digest,
        missing_days=tuple(missing_days),
    )


def _evaluate_candidate(
    entry: CatalogEntry,
    *,
    window_days: list[date],
    window_set: set[date],
    threshold_decimal: Decimal,
    bars: SymbolBars | None,
) -> dict[str, Any]:
    count = len(window_days)
    empty: dict[str, Any] = {
        "decision": DECISION_EXCLUDED,
        "reason_code": REASON_NO_DAY_DATA,
        "total": None,
        "avg": None,
        "observed_days": 0,
        "missing_days": list(window_days),
        "window_bars": [],
    }
    multiplier_raw = entry.multiplier
    multiplier = Decimal(multiplier_raw) if multiplier_raw is not None else None
    multiplier_invalid = multiplier is None or not multiplier.is_finite() or multiplier <= 0
    if bars is None:
        return empty
    rows = [row for row in bars.rows if row.trading_day in window_set]
    window_bars: list[dict[str, str]] = []
    per_day: dict[date, list[RawDayRow]] = defaultdict(list)
    for row in rows:
        per_day[row.trading_day].append(row)
        window_bars.append(
            {
                "trading_day": row.trading_day.isoformat(),
                "close": _raw_text(row.close),
                "volume": _raw_text(row.volume),
            }
        )
    window_bars.sort(key=lambda item: item["trading_day"])
    days_present = set(per_day)
    missing_days = [day for day in window_days if day not in days_present]
    valid_days: set[date] = set()
    invalid = False
    valid_rows: list[tuple[date, Decimal, Decimal]] = []
    for day, day_rows in per_day.items():
        for row in day_rows:
            close = as_decimal(row.close)
            volume = as_decimal(row.volume)
            if close is None or not close.is_finite() or close <= 0:
                invalid = True
                continue
            if volume is None or not volume.is_finite() or volume < 0:
                invalid = True
                continue
            valid_days.add(day)
            valid_rows.append((day, close, volume))
    observed_days = len(valid_days)
    duplicate = any(len(day_rows) > 1 for day_rows in per_day.values())

    if bars.read_error:
        reason_code = REASON_DATA_READ_ERROR
        decision = DECISION_EXCLUDED
        missing_days = list(window_days) if not rows else missing_days
    elif not rows:
        reason_code = REASON_NO_DAY_DATA
        decision = DECISION_EXCLUDED
    elif duplicate:
        reason_code = REASON_DUPLICATE_DAY_BAR
        decision = DECISION_EXCLUDED
    elif invalid or multiplier_invalid:
        reason_code = REASON_INVALID_DAY_BAR
        decision = DECISION_EXCLUDED
    elif missing_days:
        decision = DECISION_EXCLUDED
        if _is_prefix_missing(missing_days, window_days):
            reason_code = REASON_INSUFFICIENT_HISTORY
        else:
            reason_code = REASON_MISSING_DAY_BAR
    else:
        assert multiplier is not None  # multiplier_invalid 已排除 None
        total = sum((close * volume * multiplier for _day, close, volume in valid_rows), Decimal("0"))
        if total >= threshold_decimal:
            reason_code = REASON_MEMBER
            decision = DECISION_MEMBER
        else:
            reason_code = REASON_THRESHOLD_NOT_MET
            decision = DECISION_EXCLUDED
        avg = total / Decimal(count)
        return {
            "decision": decision,
            "reason_code": reason_code,
            "total": total,
            "avg": avg,
            "observed_days": observed_days,
            "missing_days": missing_days,
            "window_bars": window_bars,
        }
    return {
        "decision": decision,
        "reason_code": reason_code,
        "total": None,
        "avg": None,
        "observed_days": observed_days,
        "missing_days": missing_days,
        "window_bars": window_bars,
    }


def _is_prefix_missing(missing_days: list[date], window_days: list[date]) -> bool:
    """缺失恰为窗口开头连续一段（数据开始晚于窗口）判定为历史不足。"""
    if not missing_days or len(missing_days) >= len(window_days):
        return False
    return missing_days == window_days[: len(missing_days)]


def _raw_text(value: object) -> str:
    """原始观察值 → JSON 安全的十进制字符串（非法值保留可读原值）。"""
    parsed = as_decimal(value)
    if parsed is not None and parsed.is_finite():
        return decimal_str(parsed) or "0"
    return "" if value is None else str(value)


# 供 resolver/测试直接构造目录摘要；避免重复实现。
def build_catalog_digest(entries: Sequence[CatalogEntry], metadata: Sequence[Mapping[str, Any]]) -> str:
    return catalog_digest(
        [
            {
                "symbol": entry.symbol,
                "name": entry.name,
                "exchange": entry.exchange,
                "group": entry.group,
                "no_source": entry.no_source,
                "metadata_missing": entry.metadata_missing,
                "multiplier": entry.multiplier,
            }
            for entry in entries
        ],
        metadata,
    )


__all__ = ["build_catalog_digest", "evaluate_universe"]
