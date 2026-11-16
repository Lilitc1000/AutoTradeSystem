#!/usr/bin/env python3
"""离线对账 v2：1m → 5m/15m/60m（session bucket）三段差异分类。

背景（2026-11-16 TQ 订阅改造）：tq_stream 只订阅 quote + 1m，5m/15m/60m 改由
`bar_aggregation` 从 1m 本地聚合。本脚本**只读**，不写生产数据，用
`bucket_start` / `bucket_final_at` / `aggregate_bucket` 重新派生大周期，按数据
来源分三段对账：

1. TDX 历史区：本地 1m 中 TDX 行（open_interest 为空）派生 vs 现有大周期
   的 TDX 段。TDX 1m 原始戳是 bar **结束**时刻（END），`import_tdx.py` 导入时
   已统一减 1 分钟归一为 START；若输入是未归一的 TDX 帧，用
   `--tdx-end-stamps` 显式归一。TDX 大周期不直接使用，只用 TDX 1m 派生。
2. TQ 覆盖区：
   - 默认：本地 TQ 1m（open_interest 非空）派生 vs 本地大周期 TQ 段；
   - `--compare-tq`：再用 TQ 在线 1m 派生 vs TQ 在线大周期（权威源，单序列
     200 根上限，只覆盖最近约一个交易日）。
3. 重叠区：TQ 与 TDX 都覆盖的区间，用 TQ 大周期作参考（TQ 优先），差异只归
   `source_difference`，不判聚合失败。

差异分类（输出计数 + 例子，不再只 PASS/FAIL）：
- `missing_1m`：桶内 1m 缺口（按 session 精确期望分钟）；单列，不判 FAIL
- `zero_volume`：零成交桶；单列，不判 FAIL
- `contract_roll`：换月桶/相邻 ±1 根的桶；单列，不判 FAIL
- `session_boundary`：1m 或现有大周期落在非交易桶（自然 floor 幽灵桶）
- `current_day`：当前日期/未 final 桶，默认排除，不参与比较
- `source_difference`：TQ/TDX 数据源差异（重叠区），TQ 优先，不判 FAIL
- `aggregation_mismatch`：同源聚合失败（唯一默认 FAIL 类别）

TQ 不可得时 TQ 在线区/重叠区标 BLOCKED，不判代码失败。

用法（容器内 / backend 目录）：
    python3 scripts/data/reconcile_intervals.py --symbols rb,ag,AP --days 30 --dry-run
    python3 scripts/data/reconcile_intervals.py --symbols rb --days 30 --compare-tq
    python3 scripts/data/reconcile_intervals.py --days 0 --output-dir /tmp/reconcile

默认报告写入 `data/acceptance/20261116/reconcile-v2/`（JSON + Markdown，不含
任何凭据）；`--dry-run` 只打印摘要、不落盘。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from futures_trading.common.instrument_registry import get_instrument, known_symbols  # noqa: E402
from futures_trading.trading.application.dtos import Bar  # noqa: E402
from futures_trading.trading.infrastructure.bar_aggregation import (  # noqa: E402
    aggregate_bucket,
    bucket_final_at,
    bucket_start,
    missing_minutes,
)
from futures_trading.trading.infrastructure.parquet_store import (  # noqa: E402
    DATA_ROOT,
    df_to_bars,
    load_bars_df,
)

# 支持对账的周期（与 tq_stream 本地聚合口径一致）
INTERVALS: dict[str, int] = {"5m": 5, "15m": 15, "60m": 60}
PRICE_COLUMNS = ("open", "high", "low", "close")
# 需求约定的差异分类；aggregation_mismatch 是"同源聚合失败"的唯一 FAIL 类别
CATEGORIES = (
    "missing_1m",
    "zero_volume",
    "contract_roll",
    "session_boundary",
    "current_day",
    "source_difference",
    "aggregation_mismatch",
)
# 可单列/过滤的非 FAIL 类别
FILTERABLE_CATEGORIES = ("missing_1m", "contract_roll", "zero_volume")
ZONES = ("tdx_history", "tq_local", "tq_online", "overlap")
DEFAULT_OUTPUT_DIR = DATA_ROOT / "acceptance" / "20261116" / "reconcile-v2"


@dataclass
class BucketFact:
    """单个已结束大周期桶的 1m 事实（差异归因依据）。"""

    ts: datetime
    row: dict[str, Any]
    missing_1m: int
    contracts: tuple[str, ...]
    oi_present: bool


@dataclass
class ExistingRows:
    """现有大周期 Parquet 归一化结果（按 ts 索引 + 被排除行记录）。"""

    rows: dict[datetime, dict[str, Any]]
    # (source, category, example)；source = tdx/tq
    dropped: list[tuple[str, str, dict[str, Any]]]


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------


def _iso(value: datetime) -> str:
    return value.isoformat(timespec="seconds")


def _safe_float(value: object) -> float | None:
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    return float(value)  # type: ignore[arg-type]


def _sanitize(text: str) -> str:
    """错误文本清洗：绝不把 TQ 凭证写进报告。"""
    cleaned = text
    for name in ("TQ_USER", "TQ_PASS"):
        value = os.getenv(name)
        if value:
            cleaned = cleaned.replace(value, "<redacted>")
    return cleaned[:300]


def _json_row(row: dict[str, Any] | None) -> dict[str, Any] | None:
    """报告用行：datetime 转 ISO，保证 JSON 可序列化。"""
    if row is None:
        return None
    out = dict(row)
    ts = out.get("ts")
    if isinstance(ts, datetime):
        out["ts"] = _iso(ts)
    if out.get("source") == "":
        out.pop("source", None)
    return out


def _record(
    examples: dict[str, list[dict[str, Any]]],
    category: str,
    item: dict[str, Any],
    limit: int,
) -> None:
    bucket = examples.setdefault(category, [])
    if len(bucket) < limit:
        bucket.append(item)


def _normalize_ts(frame: pd.DataFrame) -> pd.DataFrame:
    """ts 统一到整分钟、升序、同 ts 保留后到值（离线只读）。"""
    work = frame.copy()
    work["ts"] = pd.to_datetime(work["ts"]).dt.floor("min")
    return (
        work.sort_values("ts")
        .drop_duplicates(subset=["ts"], keep="last")
        .reset_index(drop=True)
    )


def _row_from_values(ts: datetime, values: dict[str, Any]) -> dict[str, Any]:
    row: dict[str, Any] = {"ts": ts, "source": values.get("source", "")}
    for column in (*PRICE_COLUMNS, "volume", "open_interest"):
        row[column] = _safe_float(values.get(column))
    row["contract"] = str(values.get("contract") or "")
    return row


def _frame_to_bars(frame: pd.DataFrame, symbol: str) -> list[Bar]:
    if frame.empty:
        return []
    return cast(list[Bar], df_to_bars(frame, symbol=symbol, interval_minutes=1))


def _valid_rows(frame: pd.DataFrame, symbol: str, minutes: int) -> dict[datetime, dict[str, Any]]:
    """现有大周期 → {ts: row}；非交易桶/不齐行由调用方按 dropped 统计。"""
    rows: dict[datetime, dict[str, Any]] = {}
    for raw in frame.itertuples(index=False):
        ts = pd.Timestamp(raw.ts).to_pydatetime()
        if bucket_start(ts, minutes) != ts:
            continue
        if bucket_final_at(symbol, ts, minutes) is None:
            continue
        rows[ts] = _row_from_values(
            ts,
            {
                "open": raw.open,
                "high": raw.high,
                "low": raw.low,
                "close": raw.close,
                "volume": raw.volume,
                "open_interest": raw.open_interest,
                "contract": getattr(raw, "contract", ""),
            },
        )
    return rows


def _is_current(
    start: datetime,
    final_at: datetime,
    cutoff: datetime,
    *,
    include_current_day: bool = False,
) -> bool:
    """当前日期或尚未 final 的桶：默认排除，单独计数。

    `include_current_day` 只放开"当天但已 final"的桶（TQ 200 根窗口验收用），
    未 final 桶永远排除。
    """
    if final_at > cutoff:
        return True
    return not include_current_day and start.date() == cutoff.date()


# ---------------------------------------------------------------------------
# 数据源分段与归一
# ---------------------------------------------------------------------------


def split_sources(frame: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    """按 open_interest 是否为空区分 TDX（空）与 TQ（非空）行。

    TDX 分钟格式本身没有持仓量字段（`import_tdx.py` 写 None）；tqsdk 行必带
    close_oi（NaN 也按 0 落盘）。历史修复若补过 OI，本判据会失效——报告
    `sources_1m` 会暴露该异常，不静默猜测。
    """
    oi = pd.to_numeric(frame["open_interest"], errors="coerce")
    tq = frame[oi.notna()].copy()
    tdx = frame[oi.isna()].copy()
    return tdx, tq


def normalize_tdx_end_to_start(frame: pd.DataFrame, *, end_stamps: bool) -> pd.DataFrame:
    """TDX 1m END→START 归一。

    `import_tdx.py` 已在落盘前减 1 分钟（本地 Parquet 是 tqsdk START 约定），
    默认不再重复减；`--tdx-end-stamps` 用于直接喂入 TDX 原始导出帧的场景。
    """
    if frame.empty or not end_stamps:
        return frame
    work = frame.copy()
    work["ts"] = pd.to_datetime(work["ts"]) - pd.Timedelta(minutes=1)
    return _normalize_ts(work)


def _source_info(frame: pd.DataFrame) -> dict[str, Any]:
    if frame.empty:
        return {"rows": 0, "start": None, "end": None}
    return {
        "rows": int(len(frame)),
        "start": _iso(pd.Timestamp(frame["ts"].min()).to_pydatetime()),
        "end": _iso(pd.Timestamp(frame["ts"].max()).to_pydatetime()),
    }


# ---------------------------------------------------------------------------
# session bucket 派生
# ---------------------------------------------------------------------------


def derive_buckets(
    bars: list[Bar],
    symbol: str,
    minutes: int,
    *,
    cutoff: datetime,
    oi_timestamps: set[datetime],
    include_current_day: bool = False,
) -> tuple[dict[datetime, BucketFact], Counter, dict[str, list[dict[str, Any]]], int]:
    """1m Bar → 已结束的 session 大周期桶。

    - 分桶用 `bucket_start`（自然左对齐），桶是否结束/是否存在用
      `bucket_final_at`（10:15 小休息不是 60m 桶结束）；
    - 聚合用 `aggregate_bucket`（volume 求和、OI 取末值、contract 取末根）；
    - 当前日期/未 final 桶归 `current_day`，不参与比较；
    - 1m 落在非交易桶（历史脏数据 END 未归一/幽灵分钟）归 `session_boundary`。
    """
    grouped: dict[datetime, list[Bar]] = {}
    counts: Counter = Counter()
    examples: dict[str, list[dict[str, Any]]] = {}

    for bar in bars:
        start = bucket_start(bar.ts, minutes)
        if bucket_final_at(symbol, start, minutes) is None:
            counts["session_boundary"] += 1
            _record(
                examples,
                "session_boundary",
                {"ts": _iso(bar.ts), "detail": "1m 落在非交易桶"},
                1,
            )
            continue
        grouped.setdefault(start, []).append(bar)

    facts: dict[datetime, BucketFact] = {}
    for start, rows in grouped.items():
        final_at = bucket_final_at(symbol, start, minutes)
        if final_at is None:  # 上面已过滤，仅为类型收敛
            continue
        if _is_current(
            start, final_at, cutoff, include_current_day=include_current_day
        ):
            counts["current_day"] += 1
            continue
        aggregated = aggregate_bucket(rows, minutes, final=True)
        if aggregated is None:
            continue
        facts[start] = BucketFact(
            ts=start,
            row=_row_from_values(
                start,
                {
                    "open": aggregated.open,
                    "high": aggregated.high,
                    "low": aggregated.low,
                    "close": aggregated.close,
                    "volume": aggregated.volume,
                    "open_interest": aggregated.open_interest,
                    "contract": aggregated.contract,
                },
            ),
            missing_1m=missing_minutes(rows, symbol, start, minutes),
            contracts=tuple(sorted({bar.contract for bar in rows if bar.contract})),
            oi_present=any(bar.ts in oi_timestamps for bar in rows),
        )
    return facts, counts, examples, len(grouped)


def load_existing(
    symbol: str,
    interval: str,
    minutes: int,
    *,
    cutoff: datetime,
    include_current_day: bool = False,
) -> ExistingRows | None:
    """读取并归一化现有大周期 Parquet（只读；来源按 OI 是否为空标记）。"""
    frame = load_bars_df(symbol, interval)
    if frame is None or frame.empty:
        return None
    frame = _normalize_ts(frame)
    rows: dict[datetime, dict[str, Any]] = {}
    dropped: list[tuple[str, str, dict[str, Any]]] = []
    for raw in frame.itertuples(index=False):
        ts = pd.Timestamp(raw.ts).to_pydatetime()
        oi = _safe_float(raw.open_interest)
        source = "tq" if oi is not None else "tdx"
        final_at = bucket_final_at(symbol, bucket_start(ts, minutes), minutes)
        if bucket_start(ts, minutes) != ts or final_at is None:
            dropped.append(
                (
                    source,
                    "session_boundary",
                    {"ts": _iso(ts), "detail": "现有大周期 ts 不在 session 桶起点"},
                )
            )
            continue
        if _is_current(ts, final_at, cutoff, include_current_day=include_current_day):
            dropped.append((source, "current_day", {"ts": _iso(ts)}))
            continue
        row = _row_from_values(
            ts,
            {
                "open": raw.open,
                "high": raw.high,
                "low": raw.low,
                "close": raw.close,
                "volume": raw.volume,
                "open_interest": raw.open_interest,
                "contract": getattr(raw, "contract", ""),
            },
        )
        row["source"] = source
        rows[ts] = row
    return ExistingRows(rows=rows, dropped=dropped)


# ---------------------------------------------------------------------------
# 比较与分类
# ---------------------------------------------------------------------------


def _diff_columns(
    primary: dict[str, Any],
    secondary: dict[str, Any],
    *,
    tolerance: float,
    oi_compare: bool,
) -> list[str]:
    """返回不一致列（OI 只在双方都有观测值时比较）。"""
    columns: list[str] = []
    for column in (*PRICE_COLUMNS, "volume"):
        left = primary.get(column)
        right = secondary.get(column)
        if left is None or right is None:
            continue
        if abs(float(left) - float(right)) > tolerance:
            columns.append(column)
    if oi_compare:
        left_oi = primary.get("open_interest")
        right_oi = secondary.get("open_interest")
        if (
            left_oi is not None
            and right_oi is not None
            and abs(float(left_oi) - float(right_oi)) > tolerance
        ):
            columns.append("open_interest")
    return columns


def _has_roll(
    fact: BucketFact | None,
    primary: dict[datetime, dict[str, Any]],
    period: timedelta,
) -> bool:
    """换月桶：桶内 contract 变化，或相邻 ±1 根 contract 不同。"""
    if fact is None:
        return False
    if len(fact.contracts) > 1:
        return True
    own = set(fact.contracts)
    for neighbor in (fact.ts - period, fact.ts + period):
        other = primary.get(neighbor)
        if other is None:
            continue
        contract = str(other.get("contract") or "")
        if own and contract and contract not in own:
            return True
    return False


def _attribute_missing_side(
    *,
    fact: BucketFact | None,
    primary: dict[datetime, dict[str, Any]],
    period: timedelta,
    default_category: str,
    side: str,
) -> str:
    """只有一侧存在的桶归因：缺 1m / 换月 ±1 根 / 其他聚合差异。

    `secondary_only`（现有大周期有、1m 派生没有）且两侧都在同一时间范围内，
    说明 1m 整桶缺失，归 `missing_1m`；这不能算聚合失败。
    """
    if default_category == "source_difference":
        return default_category
    if side == "secondary_only":
        return "missing_1m"
    if fact is not None and fact.missing_1m > 0:
        return "missing_1m"
    if _has_roll(fact, primary, period):
        return "contract_roll"
    return default_category


def compare_maps(
    primary: dict[datetime, dict[str, Any]],
    secondary: dict[datetime, dict[str, Any]],
    *,
    minutes: int,
    facts: dict[datetime, BucketFact] | None,
    default_category: str,
    tolerance: float,
    example_limit: int,
    drop: set[str],
) -> dict[str, Any]:
    """按 ts 交集比较两套大周期；差异逐桶分类并保留例子。

    `default_category`：同源区 = `aggregation_mismatch`（FAIL），重叠区 =
    `source_difference`（不 FAIL）。`facts` 仅派生侧有；重叠区用 TQ 大周期作
    primary、本地 TDX 作 secondary，故不传 facts。
    """
    period = timedelta(minutes=minutes)
    counts: Counter = Counter()
    mismatch_columns: Counter = Counter()
    examples: dict[str, list[dict[str, Any]]] = {}
    only_primary = 0
    only_secondary = 0
    common = 0
    oi_compare = default_category != "source_difference"

    for ts in sorted(set(primary) | set(secondary)):
        left = primary.get(ts)
        right = secondary.get(ts)
        fact = facts.get(ts) if facts is not None else None
        if left is not None and right is None:
            only_primary += 1
            category = _attribute_missing_side(
                fact=fact,
                primary=primary,
                period=period,
                default_category=default_category,
                side="primary_only",
            )
            counts[category] += 1
            _record(
                examples,
                category,
                {"ts": _iso(ts), "side": "primary_only", "derived": _json_row(left), "existing": None},
                example_limit,
            )
            continue
        if right is not None and left is None:
            only_secondary += 1
            category = _attribute_missing_side(
                fact=fact,
                primary=primary,
                period=period,
                default_category=default_category,
                side="secondary_only",
            )
            counts[category] += 1
            _record(
                examples,
                category,
                {"ts": _iso(ts), "side": "secondary_only", "derived": None, "existing": _json_row(right)},
                example_limit,
            )
            continue
        assert left is not None and right is not None
        if fact is not None and fact.missing_1m > 0:
            counts["missing_1m"] += 1
            _record(
                examples,
                "missing_1m",
                {
                    "ts": _iso(ts),
                    "missing_minutes": fact.missing_1m,
                    "derived": _json_row(left),
                    "existing": _json_row(right),
                },
                example_limit,
            )
            continue
        columns = _diff_columns(
            left,
            right,
            tolerance=tolerance,
            oi_compare=oi_compare and (fact.oi_present if fact is not None else True),
        )
        if not columns:
            common += 1
            continue
        # 差异归因优先级：零成交 → 换月 → 数据源 → 聚合失败
        if (left.get("volume") == 0) or (right.get("volume") == 0):
            category = "zero_volume"
        elif _has_roll(fact, primary, period):
            category = "contract_roll"
        else:
            category = default_category
        counts[category] += 1
        for column in columns:
            mismatch_columns[column] += 1
        _record(
            examples,
            category,
            {
                "ts": _iso(ts),
                "columns": columns,
                "derived": _json_row(left),
                "existing": _json_row(right),
            },
            example_limit,
        )

    status = _status(counts, default_category=default_category, drop=drop)
    return {
        "status": status,
        "derived_rows": len(primary),
        "existing_rows": len(secondary),
        "common_rows": common,
        "only_primary": only_primary,
        "only_secondary": only_secondary,
        "categories": {category: int(counts.get(category, 0)) for category in CATEGORIES},
        "mismatch_columns": dict(mismatch_columns),
        "examples": examples,
    }


def _status(counts: Counter, *, default_category: str, drop: set[str]) -> str:
    """FAIL 只看同源聚合失败；其余类别默认单列（可 --drop）。"""
    if default_category == "aggregation_mismatch" and counts.get("aggregation_mismatch"):
        return "FAIL"
    warn_categories = (
        "missing_1m",
        "zero_volume",
        "contract_roll",
        "session_boundary",
        "source_difference",
        "aggregation_mismatch",
    )
    if any(counts.get(category) for category in warn_categories if category not in drop):
        return "WARN"
    return "PASS"


def _empty_result(status: str, note: str) -> dict[str, Any]:
    return {
        "status": status,
        "note": note,
        "derived_rows": 0,
        "existing_rows": 0,
        "common_rows": 0,
        "categories": {category: 0 for category in CATEGORIES},
        "mismatch_columns": {},
        "examples": {},
    }


# ---------------------------------------------------------------------------
# TQ 在线数据
# ---------------------------------------------------------------------------

_TQ_API: Any | None = None
_TQ_FATAL: str | None = None


def _tq_api() -> Any:
    """复用同一个 TqApi（每品种新建会重复登录/触发限流）。失败即全局 BLOCKED。"""
    global _TQ_API, _TQ_FATAL
    if _TQ_FATAL is not None:
        raise RuntimeError(_TQ_FATAL)
    if _TQ_API is not None:
        return _TQ_API
    user = os.getenv("TQ_USER", "")
    password = os.getenv("TQ_PASS", "")
    if not user or not password:
        _TQ_FATAL = "缺少 TQ_USER/TQ_PASS，TQ 在线区不可用"
        raise RuntimeError(_TQ_FATAL)
    try:
        from tqsdk import TqApi, TqAuth

        _TQ_API = TqApi(auth=TqAuth(user, password))
    except Exception as exc:  # noqa: BLE001 - 外部行情不可得按 BLOCKED 处理
        _TQ_FATAL = f"TQ 登录失败: {_sanitize(str(exc))}"
        raise RuntimeError(_TQ_FATAL) from exc
    return _TQ_API


def close_tq_api() -> None:
    global _TQ_API
    if _TQ_API is not None:
        try:
            _TQ_API.close()
        except Exception as exc:  # noqa: BLE001 - 关闭失败不能拖垮报告输出
            print(f"[WARN] 关闭 TQ 连接失败: {_sanitize(str(exc))}", flush=True)
        _TQ_API = None


def _tq_frame_to_df(klines: Any, minutes: int) -> pd.DataFrame:
    """TQ kline DataFrame → 本地列结构（去 forming、UTC 纳秒 → 北京 naive）。"""
    if klines is None or len(klines) <= 1:
        return pd.DataFrame(
            columns=["ts", *PRICE_COLUMNS, "volume", "open_interest", "contract"]
        )
    raw = klines.iloc[:-1]  # 最后一根是 forming，不参与 final 对账
    values = raw["datetime"]
    if getattr(values.dtype, "kind", "") == "f":
        # 部分 tqsdk 版本 datetime 是 float64 纳秒纪元，ulp≈256ns，先 round
        values = values.round(-9)
    ts = (
        pd.to_datetime(values.astype("int64"), unit="ns", utc=True)
        .dt.tz_convert("Asia/Shanghai")
        .dt.tz_localize(None)
        .dt.floor("min")
    )
    frame = pd.DataFrame(
        {
            "ts": ts.to_numpy(),
            "open": pd.to_numeric(raw["open"], errors="coerce"),
            "high": pd.to_numeric(raw["high"], errors="coerce"),
            "low": pd.to_numeric(raw["low"], errors="coerce"),
            "close": pd.to_numeric(raw["close"], errors="coerce"),
            "volume": pd.to_numeric(raw["volume"], errors="coerce"),
            "open_interest": pd.to_numeric(raw["close_oi"], errors="coerce"),
            "contract": "",
        }
    )
    frame["interval_minutes"] = minutes
    return _normalize_ts(frame)


def _load_tq(symbol: str, minutes: int, limit: int) -> pd.DataFrame:
    instrument = get_instrument(symbol)
    api = _tq_api()
    klines = api.get_kline_serial(
        f"KQ.m@{instrument.exchange.value}.{symbol}",
        minutes * 60,
        data_length=limit,
    )
    return _tq_frame_to_df(klines, minutes)


def _tq_zone_result(
    symbol: str,
    minutes: int,
    *,
    args: argparse.Namespace,
    cutoff: datetime,
) -> tuple[dict[str, Any], pd.DataFrame | None]:
    """TQ 在线区：TQ 1m 派生 vs TQ 大周期（同源权威校验）。

    返回结果与 TQ 大周期帧（重叠区复用，避免同一序列重复请求触发限流）。
    """
    try:
        ones = _load_tq(symbol, 1, args.tq_1m_limit)
        big = _load_tq(symbol, minutes, args.tq_limit)
    except Exception as exc:  # noqa: BLE001 - 单品种/单周期 TQ 不可得不中断全量
        return _empty_result("BLOCKED", f"TQ 在线数据不可得: {_sanitize(str(exc))}"), None
    if ones.empty or big.empty:
        return _empty_result("SKIP", "TQ 1m 或大周期序列为空"), big

    bars = _frame_to_bars(ones, symbol)
    oi_timestamps = {
        pd.Timestamp(ts).to_pydatetime()
        for ts in ones.loc[pd.to_numeric(ones["open_interest"], errors="coerce").notna(), "ts"]
    }
    facts, _counts, _examples, _ = derive_buckets(
        bars,
        symbol,
        minutes,
        cutoff=cutoff,
        oi_timestamps=oi_timestamps,
        include_current_day=args.include_current_day,
    )
    if facts:
        # TQ 1m 序列是窗口尾部（200 根），首桶通常被截断；这不是数据缺口，
        # 直接从比较集剔除，避免把序列窗口误报成 missing_1m。
        first = min(facts)
        if facts[first].missing_1m > 0:
            del facts[first]
    if not facts:
        return _empty_result("SKIP", "TQ 1m 无已结束桶（序列截断/均为 forming）"), big
    big_rows = _valid_rows(big, symbol, minutes)
    first, last = min(facts), max(facts)
    big_rows = {ts: row for ts, row in big_rows.items() if first <= ts <= last}
    result = compare_maps(
        {ts: fact.row for ts, fact in facts.items()},
        big_rows,
        minutes=minutes,
        facts=facts,
        default_category="aggregation_mismatch",
        tolerance=args.tolerance,
        example_limit=args.examples,
        drop=set(args.drop),
    )
    result["note"] = (
        f"TQ 1m {len(ones)} 根（{_iso(pd.Timestamp(ones['ts'].min()).to_pydatetime())}"
        f"..{_iso(pd.Timestamp(ones['ts'].max()).to_pydatetime())}）"
    )
    return result, big


# ---------------------------------------------------------------------------
# 单品种分析
# ---------------------------------------------------------------------------


def _merge_derive_counts(
    result: dict[str, Any],
    counts: Counter,
    examples: dict[str, list[dict[str, Any]]],
    *,
    example_limit: int,
) -> None:
    for category, value in counts.items():
        result["categories"][category] = result["categories"].get(category, 0) + int(value)
    for category, items in examples.items():
        existing = result["examples"].setdefault(category, [])
        for item in items[: max(0, example_limit - len(existing))]:
            existing.append(item)


def _zone_for_dropped(
    dropped: list[tuple[str, str, dict[str, Any]]],
    source: str,
) -> tuple[Counter, dict[str, list[dict[str, Any]]]]:
    counts: Counter = Counter()
    examples: dict[str, list[dict[str, Any]]] = {}
    for item_source, category, item in dropped:
        if item_source != source:
            continue
        counts[category] += 1
        _record(examples, category, item, 3)
    return counts, examples


def analyze_symbol(symbol: str, args: argparse.Namespace) -> dict[str, Any] | None:
    """单品种：TDX 历史区 / TQ 本地区 / TQ 在线区 / 重叠区。"""
    frame = load_bars_df(symbol, "1m")
    if frame is None or frame.empty:
        return None
    frame = _normalize_ts(frame)
    range_start = _range_start(args.days, args.start, frame)
    frame = frame[(frame["ts"] >= range_start) & (frame["ts"] <= args.end_dt)]
    if frame.empty:
        return None

    tdx_frame, tq_frame = split_sources(frame)
    tdx_frame = normalize_tdx_end_to_start(tdx_frame, end_stamps=args.tdx_end_stamps)
    tq_frame = _normalize_ts(tq_frame)

    tdx_info = _source_info(tdx_frame)
    tq_info = _source_info(tq_frame)
    oi_timestamps = {
        pd.Timestamp(ts).to_pydatetime()
        for ts in tq_frame["ts"].tolist()
    }

    bars_tdx = _frame_to_bars(tdx_frame, symbol)
    bars_tq = _frame_to_bars(tq_frame, symbol)

    report: dict[str, Any] = {
        "sources_1m": {"tdx": tdx_info, "tq": tq_info, "tdx_end_normalized": args.tdx_end_stamps},
        "zones": {},
    }
    online: dict[str, dict[str, Any]] = {}
    tq_big_frames: dict[str, pd.DataFrame] = {}
    if args.compare_tq:
        for interval, minutes in args.interval_minutes.items():
            result, big = _tq_zone_result(
                symbol,
                minutes,
                args=args,
                cutoff=args.end_dt,
            )
            online[interval] = result
            if big is not None:
                tq_big_frames[interval] = big

    for interval, minutes in args.interval_minutes.items():
        tdx_rows = load_existing(
            symbol,
            interval,
            minutes,
            cutoff=args.end_dt,
            include_current_day=args.include_current_day,
        )

        # --- TDX 历史区 -------------------------------------------------
        tdx_counts: Counter = Counter()
        tdx_examples: dict[str, list[dict[str, Any]]] = {}
        if bars_tdx:
            facts, derive_counts, derive_examples, _ = derive_buckets(
                bars_tdx,
                symbol,
                minutes,
                cutoff=args.end_dt,
                oi_timestamps=oi_timestamps,
                include_current_day=args.include_current_day,
            )
            tdx_counts.update(derive_counts)
            for category, items in derive_examples.items():
                for item in items:
                    _record(tdx_examples, category, item, args.examples)
        else:
            facts = {}
        tdx_secondary: dict[datetime, dict[str, Any]] = {}
        if tdx_rows is not None and tdx_info["rows"]:
            tdx_secondary = {
                ts: row
                for ts, row in tdx_rows.rows.items()
                if row["source"] == "tdx" and ts <= pd.Timestamp(tdx_info["end"]).to_pydatetime()
            }
            if tdx_info["start"]:
                # 1m 首根可能落在桶中间（CFFEX 09:30 属 09:00 桶），下界必须回退到桶起点
                lower = bucket_start(
                    pd.Timestamp(tdx_info["start"]).to_pydatetime(), minutes
                )
                tdx_secondary = {ts: row for ts, row in tdx_secondary.items() if ts >= lower}
            dropped_counts, dropped_examples = _zone_for_dropped(tdx_rows.dropped, "tdx")
            tdx_counts.update(dropped_counts)
            for category, items in dropped_examples.items():
                for item in items:
                    _record(tdx_examples, category, item, args.examples)
        if not bars_tdx or not facts:
            tdx_result = _empty_result("SKIP", "无 TDX 1m 数据")
        elif not tdx_secondary:
            tdx_result = _empty_result("SKIP", "无现有大周期 TDX 段")
        else:
            tdx_result = compare_maps(
                {ts: fact.row for ts, fact in facts.items()},
                tdx_secondary,
                minutes=minutes,
                facts=facts,
                default_category="aggregation_mismatch",
                tolerance=args.tolerance,
                example_limit=args.examples,
                drop=set(args.drop),
            )
            _merge_derive_counts(
                tdx_result, tdx_counts, tdx_examples, example_limit=args.examples
            )

        # --- TQ 本地区 ---------------------------------------------------
        tq_counts: Counter = Counter()
        tq_examples: dict[str, list[dict[str, Any]]] = {}
        if bars_tq:
            tq_facts, derive_counts, derive_examples, _ = derive_buckets(
                bars_tq,
                symbol,
                minutes,
                cutoff=args.end_dt,
                oi_timestamps=oi_timestamps,
                include_current_day=args.include_current_day,
            )
            tq_counts.update(derive_counts)
            for category, items in derive_examples.items():
                for item in items:
                    _record(tq_examples, category, item, args.examples)
        else:
            tq_facts = {}
        tq_secondary: dict[datetime, dict[str, Any]] = {}
        if tdx_rows is not None and tq_info["rows"]:
            tq_secondary = {
                ts: row for ts, row in tdx_rows.rows.items() if row["source"] == "tq"
            }
            if tq_info["start"]:
                lower = bucket_start(
                    pd.Timestamp(tq_info["start"]).to_pydatetime(), minutes
                )
                tq_secondary = {ts: row for ts, row in tq_secondary.items() if ts >= lower}
            if tq_info["end"]:
                upper = pd.Timestamp(tq_info["end"]).to_pydatetime()
                tq_secondary = {ts: row for ts, row in tq_secondary.items() if ts <= upper}
            dropped_counts, dropped_examples = _zone_for_dropped(tdx_rows.dropped, "tq")
            tq_counts.update(dropped_counts)
            for category, items in dropped_examples.items():
                for item in items:
                    _record(tq_examples, category, item, args.examples)
        if not bars_tq or not tq_facts:
            tq_result = _empty_result("SKIP", "无 TQ 1m 数据")
        elif not tq_secondary:
            tq_result = _empty_result("SKIP", "无现有大周期 TQ 段")
        else:
            tq_result = compare_maps(
                {ts: fact.row for ts, fact in tq_facts.items()},
                tq_secondary,
                minutes=minutes,
                facts=tq_facts,
                default_category="aggregation_mismatch",
                tolerance=args.tolerance,
                example_limit=args.examples,
                drop=set(args.drop),
            )
            _merge_derive_counts(
                tq_result, tq_counts, tq_examples, example_limit=args.examples
            )

        report["zones"].setdefault("tdx_history", {})[interval] = tdx_result
        report["zones"].setdefault("tq_local", {})[interval] = tq_result

        # --- TQ 在线区 ---------------------------------------------------
        if args.compare_tq:
            report["zones"].setdefault("tq_online", {})[interval] = online[interval]
        else:
            report["zones"].setdefault("tq_online", {})[interval] = _empty_result(
                "SKIP", "未指定 --compare-tq"
            )

        # --- 重叠区（TQ 优先，只统计 source_difference）-------------------
        overlap_result = _overlap_result(
            symbol,
            interval,
            minutes,
            args=args,
            tdx_rows=tdx_rows,
            tdx_info=tdx_info,
            online=online,
            tq_big=tq_big_frames.get(interval),
        )
        report["zones"].setdefault("overlap", {})[interval] = overlap_result

    return report


def _overlap_result(
    symbol: str,
    interval: str,
    minutes: int,
    *,
    args: argparse.Namespace,
    tdx_rows: ExistingRows | None,
    tdx_info: dict[str, Any],
    online: dict[str, dict[str, Any]],
    tq_big: pd.DataFrame | None,
) -> dict[str, Any]:
    """重叠区：TQ 大周期作 reference，本地 TDX 段作 candidate，只算来源差异。"""
    if not args.compare_tq:
        return _empty_result("SKIP", "未指定 --compare-tq")
    tq_result = online.get(interval, {})
    if tq_result.get("status") == "BLOCKED":
        return _empty_result("BLOCKED", tq_result.get("note", "TQ 不可得"))
    if tdx_rows is None or not tdx_info["rows"]:
        return _empty_result("SKIP", "无 TDX 历史大周期")
    if tq_big is None or tq_big.empty:
        return _empty_result("SKIP", "TQ 大周期序列为空")
    tq_rows = _valid_rows(tq_big, symbol, minutes)
    tdx_start = bucket_start(pd.Timestamp(tdx_info["start"]).to_pydatetime(), minutes)
    tdx_end = pd.Timestamp(tdx_info["end"]).to_pydatetime()
    local_rows = {
        ts: row
        for ts, row in tdx_rows.rows.items()
        if row["source"] == "tdx" and tdx_start <= ts <= tdx_end
    }
    if not local_rows or not tq_rows:
        return _empty_result("SKIP", "重叠区为空（TQ 序列 200 根未覆盖 TDX 历史段）")
    lower = max(min(local_rows), min(tq_rows))
    upper = min(max(local_rows), max(tq_rows))
    primary = {ts: row for ts, row in tq_rows.items() if lower <= ts <= upper}
    secondary = {ts: row for ts, row in local_rows.items() if lower <= ts <= upper}
    if not primary or not secondary:
        return _empty_result("SKIP", "重叠区为空（TQ 序列与 TDX 段无交集）")

    result = compare_maps(
        primary,
        secondary,
        minutes=minutes,
        facts=None,
        default_category="source_difference",
        tolerance=args.tolerance,
        example_limit=args.examples,
        drop=set(args.drop),
    )
    result["note"] = (
        f"重叠区 {_iso(lower)}..{_iso(upper)}；TQ 为 reference，"
        "差异只归 source_difference，不判聚合失败"
    )
    return result


# ---------------------------------------------------------------------------
# 报告
# ---------------------------------------------------------------------------


def _range_start(days: int, start: str, frame: pd.DataFrame) -> datetime:
    if start:
        return datetime.fromisoformat(start)
    if days <= 0:
        return cast(datetime, pd.Timestamp(frame["ts"].min()).to_pydatetime())
    return datetime.now() - timedelta(days=days)


def build_report(args: argparse.Namespace, symbols: list[str]) -> dict[str, Any]:
    report: dict[str, Any] = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "mode": {
            "dry_run": args.dry_run,
            "compare_tq": args.compare_tq,
            "tdx_end_stamps": args.tdx_end_stamps,
            "include_current_day": args.include_current_day,
            "days": args.days,
            "start": args.start or None,
            "end": args.end_dt.isoformat(timespec="seconds"),
            "intervals": list(args.interval_minutes),
            "drop": sorted(args.drop),
        },
        "method": {
            "bucket": "bar_aggregation.bucket_start / bucket_final_at / aggregate_bucket",
            "source_split": "1m open_interest 非空=TQ，空=TDX（TDX 格式无持仓量字段）",
            "tdx_time": "TDX 原始 END 戳由 import_tdx 减 1 分钟归一；--tdx-end-stamps 用于未归一输入",
            "current_day": "当前日期或 final_at > end 的桶排除，只计数",
            "fail_rule": (
                "仅同源 aggregation_mismatch 判 FAIL；missing_1m/zero_volume/"
                "contract_roll/session_boundary/source_difference 单列"
            ),
        },
        "symbols": {},
        "summary": {
            "symbols_requested": len(symbols),
            "symbols_processed": 0,
            "symbols_skipped": [],
            "status": {"PASS": 0, "WARN": 0, "FAIL": 0, "BLOCKED": 0, "SKIP": 0},
            "categories": {category: 0 for category in CATEGORIES},
            "zones": {
                zone: {
                    "status": {"PASS": 0, "WARN": 0, "FAIL": 0, "BLOCKED": 0, "SKIP": 0},
                    "categories": {category: 0 for category in CATEGORIES},
                }
                for zone in ZONES
            },
        },
    }
    summary = report["summary"]
    for symbol in symbols:
        symbol_report = analyze_symbol(symbol, args)
        if symbol_report is None:
            summary["symbols_skipped"].append(symbol)
            continue
        summary["symbols_processed"] += 1
        report["symbols"][symbol] = symbol_report
        for zone, intervals in symbol_report["zones"].items():
            for result in intervals.values():
                status = result["status"]
                summary["status"][status] = summary["status"].get(status, 0) + 1
                summary["zones"][zone]["status"][status] += 1
                for category, value in result.get("categories", {}).items():
                    summary["categories"][category] += int(value)
                    summary["zones"][zone]["categories"][category] += int(value)
    return report


def _summary_line(report: dict[str, Any]) -> str:
    summary = report["summary"]
    return json.dumps(
        {
            "status": summary["status"],
            "categories": summary["categories"],
            "symbols_processed": summary["symbols_processed"],
            "symbols_skipped": len(summary["symbols_skipped"]),
        },
        ensure_ascii=False,
    )


def render_markdown(report: dict[str, Any]) -> str:
    summary = report["summary"]
    mode = report["mode"]
    lines: list[str] = [
        "# 1m → 5m/15m/60m 对账报告（reconcile-v2）",
        "",
        f"- 生成时间：{report['generated_at']}",
        f"- 回看：days={mode['days']}，start={mode['start']}，end={mode['end']}",
        f"- --compare-tq：{mode['compare_tq']}；--tdx-end-stamps：{mode['tdx_end_stamps']}；"
        f"--include-current-day：{mode['include_current_day']}",
        f"- 过滤类别：{', '.join(mode['drop']) or '（无，分类单列）'}",
        "",
        "## 结论",
        "",
        "| 状态 | 数量 |",
        "|---|---|",
    ]
    for status, value in summary["status"].items():
        lines.append(f"| {status} | {value} |")
    lines.extend(
        [
            f"| 品种处理/跳过 | {summary['symbols_processed']} / {len(summary['symbols_skipped'])} |",
            "",
            "## 差异分类",
            "",
            "| 分类 | 计数 | 是否 FAIL |",
            "|---|---|---|",
        ]
    )
    fail_flags = {
        "missing_1m": "否（WARN，可 --drop）",
        "zero_volume": "否（WARN，可 --drop）",
        "contract_roll": "否（WARN，可 --drop）",
        "session_boundary": "否（WARN）",
        "current_day": "否（默认排除）",
        "source_difference": "否（重叠区 TQ 优先）",
        "aggregation_mismatch": "是（同源聚合失败）",
    }
    for category in CATEGORIES:
        lines.append(f"| {category} | {summary['categories'][category]} | {fail_flags[category]} |")
    lines.extend(["", "## 分区状态", "", "| 区域 | PASS | WARN | FAIL | BLOCKED | SKIP |", "|---|---|---|---|---|---|"])
    for zone, data in summary["zones"].items():
        status = data["status"]
        lines.append(
            f"| {zone} | {status['PASS']} | {status['WARN']} | {status['FAIL']} | "
            f"{status['BLOCKED']} | {status['SKIP']} |"
        )

    lines.extend(["", "## 明细（非 PASS）", ""])
    detail_header = "| 品种 | 周期 | 区域 | 状态 | 分类计数 | 首个例子 |"
    lines.extend([detail_header, "|---|---|---|---|---|---|"])
    rows = 0
    for symbol, symbol_report in report["symbols"].items():
        for zone, intervals in symbol_report["zones"].items():
            for interval, result in intervals.items():
                if result["status"] == "PASS":
                    continue
                counts = {
                    category: value
                    for category, value in result.get("categories", {}).items()
                    if value
                }
                example = ""
                for category in CATEGORIES:
                    items = result.get("examples", {}).get(category) or []
                    if items:
                        example = f"{category}: {json.dumps(items[0], ensure_ascii=False)[:220]}"
                        break
                note = result.get("note", "")
                if not example and note:
                    example = note[:220]
                lines.append(
                    f"| {symbol} | {interval} | {zone} | {result['status']} | "
                    f"{json.dumps(counts, ensure_ascii=False)} | {example} |"
                )
                rows += 1
    if rows == 0:
        lines.append("| — | — | — | PASS | — | — |")

    lines.extend(
        [
            "",
            "## 方法与排除规则",
            "",
            "- 分桶：`bucket_start` 自然左对齐；桶是否存在/结束用 `bucket_final_at`"
            "（10:15 小休息不是 60m 桶结束，11:30/15:00/夜盘收盘才结束）。",
            "- 聚合：`aggregate_bucket`（volume 求和、OI 取末值、contract 取桶内末根）。",
            "- TDX 1m：原始 END 戳导入时已减 1 分钟归一到 tqsdk START；"
            "`--tdx-end-stamps` 仅用于未归一输入，避免重复减 1 分钟。",
            "- TDX 大周期不直接使用：只由归一化 TDX 1m 派生后与现有大周期 TDX 段比较。",
            "- 当前日期/未 final 桶：`final_at > end` 或 `ts.date() == end.date()` 一律归 "
            "`current_day` 并排除，避免把 forming 桶当缺失。",
            "- 缺 1m、换月 ±1 根、零成交：默认单列（WARN），不判 FAIL；`--drop` 可把这些"
            "类别从状态判定（WARN）中过滤，计数仍保留。",
            "- 重叠区：TQ 与 TDX 都覆盖的区间以 TQ 为 reference，差异只归 "
            "`source_difference`，不判聚合失败。",
            "",
            "## 限制",
            "",
            "- TQ 单序列上限 200 根：TQ 在线 1m 约覆盖最近一个交易日，重叠区主要靠 60m "
            "大周期覆盖 TDX 历史段；5m/15m 序列窗口短，重叠区常为 SKIP。",
            "- TQ 不可得（凭证缺失/登录失败/限流）时 TQ 在线区与重叠区标 BLOCKED，"
            "不判代码失败。",
            "- 来源判定依赖 1m `open_interest` 是否为空（TDX 格式无持仓量字段）。",
            "- 本报告只含行情统计，不含任何 TQ/CTP 凭据。",
            "",
        ]
    )
    return "\n".join(lines)


def write_reports(report: dict[str, Any], args: argparse.Namespace) -> tuple[Path, Path]:
    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    suffix = f"-{args.tag}" if args.tag else ""
    json_path = output_dir / f"reconcile-{stamp}{suffix}.json"
    md_path = output_dir / f"reconcile-{stamp}{suffix}.md"
    json_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    md_path.write_text(render_markdown(report), encoding="utf-8")
    return json_path, md_path


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="1m 派生 5m/15m/60m 三段式离线对账（只读，不写生产数据）"
    )
    parser.add_argument("--symbols", default="", help="逗号分隔品种（默认全部注册品种）")
    parser.add_argument(
        "--intervals", default="5m,15m,60m", help="对账周期（仅支持 5m,15m,60m）"
    )
    parser.add_argument("--days", type=int, default=30, help="回看天数（0=该品种 1m 全历史）")
    parser.add_argument("--start", default="", help="开始时间 ISO（覆盖 --days）")
    parser.add_argument("--end", default="", help="结束时间 ISO（默认当前时间）")
    parser.add_argument("--tolerance", type=float, default=1e-3, help="OHLCV/OI 容差")
    parser.add_argument("--examples", type=int, default=3, help="每类差异最多保留例子数")
    parser.add_argument("--compare-tq", action="store_true", help="额外用 TQ 在线 1m/大周期校验")
    parser.add_argument("--tq-limit", type=int, default=200, help="TQ 大周期每序列根数（上限 200）")
    parser.add_argument("--tq-1m-limit", type=int, default=200, help="TQ 1m 每序列根数（上限 200）")
    parser.add_argument(
        "--tdx-end-stamps",
        action="store_true",
        help="输入 TDX 1m 仍是 END 戳时先减 1 分钟归一（本地 Parquet 默认已归一）",
    )
    parser.add_argument(
        "--include-current-day",
        action="store_true",
        help="当天已 final 桶也参与比较（未 final 桶仍排除；用于 TQ 200 根窗口验收）",
    )
    parser.add_argument(
        "--drop",
        default="",
        help="逗号分隔的非 FAIL 类别过滤（missing_1m,contract_roll,zero_volume）",
    )
    parser.add_argument(
        "--output-dir",
        default=str(DEFAULT_OUTPUT_DIR),
        help="报告输出目录（默认 backend/data/acceptance/20261116/reconcile-v2）",
    )
    parser.add_argument("--tag", default="", help="报告文件名后缀")
    parser.add_argument("--dry-run", action="store_true", help="只打印摘要，不写任何文件")
    args = parser.parse_args(argv)

    wanted_intervals = [item.strip() for item in args.intervals.split(",") if item.strip()]
    unknown = [item for item in wanted_intervals if item not in INTERVALS]
    if unknown:
        parser.error(f"不支持的周期: {','.join(unknown)}（仅支持 5m,15m,60m）")
    args.interval_minutes = {name: INTERVALS[name] for name in wanted_intervals}

    drops = {item.strip() for item in args.drop.split(",") if item.strip()}
    invalid_drops = drops - set(FILTERABLE_CATEGORIES)
    if invalid_drops:
        parser.error(f"--drop 仅支持 {','.join(FILTERABLE_CATEGORIES)}")
    args.drop = drops
    args.end_dt = datetime.fromisoformat(args.end) if args.end else datetime.now()
    if args.tq_limit > 200 or args.tq_1m_limit > 200:
        parser.error("TQ 单序列上限为 200 根")
    return args


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    symbols = [item.strip() for item in args.symbols.split(",") if item.strip()]
    if not symbols:
        symbols = known_symbols()
    try:
        report = build_report(args, symbols)
    finally:
        if args.compare_tq:
            close_tq_api()
    print(_summary_line(report), flush=True)
    if args.dry_run:
        print("[dry-run] 未写入任何文件", flush=True)
    else:
        json_path, md_path = write_reports(report, args)
        print(f"报告已写入 {json_path}", flush=True)
        print(f"报告已写入 {md_path}", flush=True)
    return 1 if report["summary"]["status"].get("FAIL") else 0


if __name__ == "__main__":
    sys.exit(main())
