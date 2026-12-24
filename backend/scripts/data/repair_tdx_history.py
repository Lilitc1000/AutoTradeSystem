#!/usr/bin/env python3
"""历史 TDX L8 段修复：TDX 换月事件写回 + 换月首根极值清洗。

两层（可独立执行）：

1. ``--events``：把 TDX L8 日线指纹推断出的候选换月事件（``--events`` JSON，
   按品种分组，含 ts/roll_date/old_contract/new_contract/old_price/new_price/
   ts_source/first_bar_contract 等字段）写回 ``roll_events_validated.json``：
   - 只替换候选覆盖到的品种的 ``roll_date`` ∈ [start_day, end_day] 事件；
   - 其余品种/区间（非 default 品种、2024-10-25 后、2026）原样保留；
   - source=tdx_l8_inferred，verified=true，validation 以 ok 开头：
       * L8 1m 首根 open 与新合约日线 open 一致 → ok_tdx_l8_1m_first_bar
       * 无 L8 1m 覆盖/仅 L7 1m → ok_tdx_daily_only（注明不是分钟验证）
   - 写前备份 roll_events_validated.json；事件按品种 ts 排序。

2. ``--first-bars``：在 [start_day, end_day] 内，按日线 high/low 清洗
   ``bars/{1m,3m,5m,15m,30m,60m,4h}`` 每个交易日**首根**的异常极值。规则：
   - 1m：首根 high 高于日线 high（容差 max(0.02, 1e-5*high)）→ high 改为
     max(open, close)；首根 low 低于日线 low → low 改为 min(open, close)；
   - 派生周期：若同为异常（首根 high/low 越界），用清洗后的 1m 首桶重新
     计算该首根 high/low；其他字段不变；
   - 仅修改受影响品种的受影响日；备份原文件并输出逐条审计。
   这是对 TDX L8 换月首根混入旧合约 tick 的保守修复：丢失的旧/新合约
   真实影线无法从免费数据恢复，宁可去掉假极值，不伪造。

默认 dry-run；``--apply`` 才写。所有写入用临时文件 + os.replace。
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shutil
import sys
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from futures_trading.common.errors import ValidationError
from futures_trading.common.trading_calendar import trading_day_of
from futures_trading.trading.application.roll.book import RollBook
from futures_trading.trading.infrastructure.market_data.parquet_store import (
    BAR_COLUMNS,
    DATA_ROOT,
    normalize_contract_label,
)

logger = logging.getLogger("repair_tdx_history")

EVENT_FILE = "roll_events_validated.json"
INTERVAL_MINUTES = {"1m": 1, "3m": 3, "5m": 5, "15m": 15, "30m": 30, "60m": 60, "4h": 240}
DERIVED = ("3m", "5m", "15m", "30m", "60m", "4h")


def _ordered(frame: pd.DataFrame) -> pd.DataFrame:
    """BAR_COLUMNS 在前，额外列按原顺序在后。"""
    cols = [c for c in BAR_COLUMNS if c in frame.columns] + [c for c in frame.columns if c not in BAR_COLUMNS]
    return frame.reindex(columns=cols)


def _tol(price: float) -> float:
    return max(0.02, abs(price) * 1e-5)


def _atomic_write_json(obj: object, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _atomic_write_parquet(frame: pd.DataFrame, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        frame.to_parquet(tmp, index=False)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _backup(paths: list[Path], backup_dir: Path) -> list[str]:
    out: list[str] = []
    for src in paths:
        if not src.exists():
            continue
        rel = src.relative_to(DATA_ROOT)
        dst = backup_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        out.append(str(rel))
    return out


def _td(ts: datetime) -> date:
    return trading_day_of(ts)


def _event_obj(rec: dict[str, Any]) -> dict[str, Any]:
    """候选记录 → RollEvent JSON（只写已知字段 + note/extra 追溯）。"""
    first_contract = str(rec.get("first_bar_contract") or "").lower()
    ts_source = str(rec.get("ts_source") or "")
    if (
        ts_source == "tdx_1m_first_bar"
        and rec.get("first_open_matches_new")
        and ("l8" in first_contract or "l9" in first_contract)
    ):
        validation = "ok_tdx_l8_1m_first_bar"
        note = "TDX L8 daily underlying + 1m first bar open == new contract open"
    elif (
        ts_source == "tdx_1m_first_bar"
        and rec.get("first_open_matches_new")
        and first_contract
        and first_contract == str(rec.get("new_contract") or "").lower()
    ):
        validation = "ok_tdx_contract_1m_first_bar"
        note = "1m first-bar series == new concrete contract and open == new TQ open"
    elif ts_source == "tdx_1m_first_bar" and first_contract and "l7" in first_contract:
        validation = "ok_tdx_daily_only"
        note = "TDX L8 daily underlying; 1m is L7 not L8, no L8 minute validation"
    else:
        validation = "ok_tdx_daily_only"
        note = "TDX L8 daily underlying; no TDX L8 1m coverage (timestamp fallback)"
    return {
        "ts": str(rec["ts"]),
        "old_contract": str(rec["old_contract"]),
        "new_contract": str(rec["new_contract"]),
        "old_price": str(rec["old_price"]),
        "new_price": str(rec["new_price"]),
        "source": "tdx_l8_inferred",
        "verified": True,
        "validation": validation,
        "validation_note": note,
        "roll_date": str(rec.get("roll_date") or ""),
        "tdx_extra": bool(rec.get("is_extra", False)),
    }


def rewrite_events(
    candidate_path: Path,
    *,
    start_day: date,
    end_day: date,
    apply: bool,
    backup_dir: Path,
    data_root: Path = DATA_ROOT,
) -> dict[str, Any]:
    """替换候选品种在 [start_day,end_day] 的换月事件；返回审计结果。"""
    raw = json.loads(candidate_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("candidate JSON 必须是 {symbol: [event...]}")
    target = data_root / EVENT_FILE
    existing_raw = json.loads(target.read_text(encoding="utf-8")) if target.exists() else {}
    if not isinstance(existing_raw, dict):
        raise ValueError(f"{target} 不是 {{symbol: [event...]}}")
    existing: dict[str, list[dict[str, Any]]] = {
        str(sym): [dict(row) for row in rows if isinstance(row, dict)]
        for sym, rows in existing_raw.items()
        if isinstance(rows, list)
    }
    counts: Counter[str] = Counter()
    replaced_by_symbol: dict[str, dict[str, int]] = {}
    for sym, recs in raw.items():
        if not isinstance(recs, list):
            continue
        sym = str(sym)
        old_rows = existing.get(sym, [])
        kept_old: list[dict[str, Any]] = []
        for row in old_rows:
            try:
                rd = _td(datetime.fromisoformat(str(row["ts"])))
            except (KeyError, TypeError, ValueError, RuntimeError):
                kept_old.append(row)
                continue
            if start_day <= rd <= end_day:
                counts["removed_old"] += 1
            else:
                kept_old.append(row)
        new_rows: list[dict[str, Any]] = []
        for rec in recs:
            if not isinstance(rec, dict):
                continue
            rd = date.fromisoformat(str(rec["roll_date"]))
            if not (start_day <= rd <= end_day):
                continue
            if rec.get("old_price") is None or rec.get("new_price") is None:
                raise ValueError(f"{sym} {rec.get('roll_date')} 缺 old/new price")
            obj = _event_obj(rec)
            new_rows.append(obj)
            counts["inserted"] += 1
            counts[str(obj["validation"])] += 1
            if obj["tdx_extra"]:
                counts["tdx_extra"] += 1
        merged = sorted(kept_old + new_rows, key=lambda row: str(row.get("ts", "")))
        existing[sym] = merged
        replaced_by_symbol[sym] = {"old": len(old_rows), "kept_old": len(kept_old), "new": len(new_rows)}
    events_total = sum(len(rows) for rows in existing.values())
    audit = {
        "candidate_path": str(candidate_path),
        "start_day": start_day.isoformat(),
        "end_day": end_day.isoformat(),
        "apply": apply,
        "counts": dict(counts),
        "events_total_after": events_total,
        "replaced_by_symbol": replaced_by_symbol,
    }
    # 结构校验：写前解析全部事件；重复 ts 报错。
    for sym, rows in existing.items():
        seen: set[str] = set()
        for row in rows:
            for field in ("ts", "old_contract", "new_contract", "old_price", "new_price"):
                if field not in row:
                    raise ValueError(f"{sym} 事件缺 {field}: {row}")
            key = str(row["ts"])
            if key in seen:
                raise ValueError(f"{sym} 重复换月 ts={key}")
            seen.add(key)
    if apply:
        if target.exists():
            audit["backup"] = _backup([target], backup_dir)
        _atomic_write_json(existing, target)
        # 通过生产 RollBook 解析器复验（fail-closed）。
        book = RollBook.load_default(data_root)
        audit["roll_book_symbols"] = sum(1 for sym in existing if book.events(sym))
        audit["roll_book_events"] = sum(len(book.events(sym)) for sym in existing)
    return audit


def _day_ranges(day_frame: pd.DataFrame) -> dict[date, tuple[float, float]]:
    out: dict[date, tuple[float, float]] = {}
    for ts, high, low in zip(day_frame["ts"], day_frame["high"], day_frame["low"], strict=True):
        if pd.isna(high) or pd.isna(low):
            continue
        out[pd.Timestamp(ts).date()] = (float(high), float(low))
    return out


def _first_bar_index(ts_series: pd.Series, start_day: date, end_day: date) -> dict[date, int]:
    """每个 trading day 的第一根 bar 的 DataFrame 索引（按 ts 排序）。"""
    first: dict[date, int] = {}
    for idx in ts_series.index:
        ts = pd.Timestamp(ts_series.loc[idx]).to_pydatetime()
        td = trading_day_of(ts)
        if start_day <= td <= end_day and td not in first:
            first[td] = int(idx)
    return first


def clean_first_bars(
    symbols: list[str] | None,
    *,
    start_day: date,
    end_day: date,
    apply: bool,
    backup_dir: Path,
    data_root: Path = DATA_ROOT,
) -> dict[str, Any]:
    """清洗首根极值；只处理实际异常日/受影响品种；返回逐条审计。"""
    import numpy as np

    if symbols is None:
        symbols = sorted(p.stem for p in (data_root / "bars" / "1m").glob("*.parquet"))
    changes_1m: list[dict[str, Any]] = []
    changes_derived: list[dict[str, Any]] = []
    skipped_unrepairable: list[dict[str, Any]] = []
    missing_daily = 0
    skipped_no_1m = 0
    for sym in symbols:
        p1 = data_root / "bars" / "1m" / f"{sym}.parquet"
        pd_path = data_root / "bars" / "day" / f"{sym}.parquet"
        if not p1.exists() or not pd_path.exists():
            skipped_no_1m += 1
            continue
        day = pd.read_parquet(pd_path)
        ranges = _day_ranges(day)
        m1 = pd.read_parquet(p1)
        if m1.empty:
            continue
        m1["ts"] = pd.to_datetime(m1["ts"])
        m1 = m1.sort_values("ts").reset_index(drop=True)
        # 仅扫描 [start_day,end_day] 的 first bar：用 trading_day_of 缓存映射。
        cache: dict[tuple[date, bool], date] = {}

        def _td_fast(ts: pd.Timestamp, _cache: dict[tuple[date, bool], date] = cache) -> date:
            key = (ts.date(), ts.hour >= 21)
            if key not in _cache:
                _cache[key] = trading_day_of(ts.to_pydatetime())
            return _cache[key]

        tds = m1["ts"].map(_td_fast)
        in_scope = (tds >= start_day) & (tds <= end_day)
        first_pos: dict[date, int] = {}
        for pos in np.where(in_scope.to_numpy())[0]:
            td = tds.iat[int(pos)]
            if td not in first_pos:
                first_pos[td] = int(pos)
        repaired_1m_ts: dict[date, dict[str, float]] = {}
        sym_changes: list[dict[str, Any]] = []
        for td in sorted(first_pos):
            if td not in ranges:
                missing_daily += 1
                continue
            day_high, day_low = ranges[td]
            pos = first_pos[td]
            row = m1.iloc[pos]
            high, low = float(row["high"]), float(row["low"])
            open_, close = float(row["open"]), float(row["close"])
            tol_h = max(0.02, abs(day_high) * 1e-5)
            tol_l = max(0.02, abs(day_low) * 1e-5)
            bad_h = high > day_high + tol_h
            bad_l = low < day_low - tol_l
            if not (bad_h or bad_l):
                continue
            new_high = max(open_, close) if bad_h else high
            new_low = min(open_, close) if bad_l else low
            # 若 open/close 本身已在日线范围外，说明不是单纯首根影线污染（整根
            # 可能来自旧合约），clamp high/low 也无法还原：不猜，列入 skipped。
            if (
                open_ < day_low - tol_l
                or open_ > day_high + tol_h
                or close < day_low - tol_l
                or close > day_high + tol_h
                or new_high > day_high + tol_h
                or new_low < day_low - tol_l
            ):
                skipped_unrepairable.append(
                    {
                        "symbol": sym,
                        "trading_day": td.isoformat(),
                        "ts": row["ts"].isoformat(),
                        "before_high": high,
                        "before_low": low,
                        "day_high": day_high,
                        "day_low": day_low,
                        "open": open_,
                        "close": close,
                        "reason": "open_close_outside_daily_range",
                    }
                )
                continue
            change = {
                "symbol": sym,
                "trading_day": td.isoformat(),
                "ts": row["ts"].isoformat(),
                "interval": "1m",
                "before_high": high,
                "before_low": low,
                "day_high": day_high,
                "day_low": day_low,
                "after_high": new_high,
                "after_low": new_low,
                "open": open_,
                "close": close,
            }
            changes_1m.append(change)
            sym_changes.append(change)
            m1.iat[pos, m1.columns.get_loc("high")] = new_high
            m1.iat[pos, m1.columns.get_loc("low")] = new_low
            # 首根 1m 之后同一 trading day 的其他 1m（用于派生首桶聚合）。
            repaired_1m_ts[td] = {"start": str(row["ts"])}
        if not sym_changes:
            continue
        backup_paths = [p1, *(data_root / "bars" / iv / f"{sym}.parquet" for iv in DERIVED)]
        backup_paths = [path for path in backup_paths if path.exists()]
        if apply:
            _backup(backup_paths, backup_dir)
        # 写 1m（保持列序）。
        m1 = _ordered(m1)
        if apply:
            _atomic_write_parquet(m1, p1)
        # 派生：只处理与首根 1m 同 trading day 的首桶；用修复后的 1m 聚合重算 high/low。
        for interval in DERIVED:
            pdir = data_root / "bars" / interval / f"{sym}.parquet"
            if not pdir.exists():
                continue
            minutes = INTERVAL_MINUTES[interval]
            df = pd.read_parquet(pdir)
            if df.empty:
                continue
            df["ts"] = pd.to_datetime(df["ts"])
            df = df.sort_values("ts").reset_index(drop=True)
            changed = False
            for td, info in repaired_1m_ts.items():
                day_high, day_low = ranges[td]
                first_1m = pd.Timestamp(info["start"])
                bucket = first_1m.floor(f"{minutes}min")
                # 1m 首桶：只取同一 trading day 的 1m（避免跨日混入；首桶都在开盘段）。
                bucket_mask = (m1["ts"] >= bucket) & (m1["ts"] < bucket + pd.Timedelta(minutes=minutes))
                rows_1m = m1.loc[bucket_mask]
                if rows_1m.empty:
                    continue
                row_positions = np.where(df["ts"].to_numpy() == np.datetime64(bucket))[0]
                if len(row_positions) != 1:
                    continue
                pos_d = int(row_positions[0])
                row_d = df.iloc[pos_d]
                before_h, before_l = float(row_d["high"]), float(row_d["low"])
                outside = before_h > day_high + _tol(day_high) or before_l < day_low - _tol(day_low)
                if not outside:
                    continue
                # 用修复后的 1m 首桶聚合 high/low；若该桶无 1m 则保持原值不动（宁可漏修不造假）。
                new_h = float(rows_1m["high"].max())
                new_l = float(rows_1m["low"].min())
                if abs(new_h - before_h) > 1e-9 or abs(new_l - before_l) > 1e-9:
                    change = {
                        "symbol": sym,
                        "trading_day": td.isoformat(),
                        "ts": bucket.isoformat(),
                        "interval": interval,
                        "before_high": before_h,
                        "before_low": before_l,
                        "after_high": new_h,
                        "after_low": new_l,
                        "open": float(row_d["open"]),
                        "close": float(row_d["close"]),
                    }
                    changes_derived.append(change)
                    df.iat[pos_d, df.columns.get_loc("high")] = new_h
                    df.iat[pos_d, df.columns.get_loc("low")] = new_l
                    changed = True
            if changed and apply:
                _atomic_write_parquet(_ordered(df), pdir)
    return {
        "start_day": start_day.isoformat(),
        "end_day": end_day.isoformat(),
        "apply": apply,
        "changes_1m": changes_1m,
        "changes_derived": changes_derived,
        "skipped_unrepairable": skipped_unrepairable,
        "counts": {
            "day_first_1m_changed": len(changes_1m),
            "derived_bars_changed": len(changes_derived),
            "symbols_changed": len({row["symbol"] for row in changes_1m}),
            "skipped_unrepairable_days": len(skipped_unrepairable),
            "missing_daily": missing_daily,
            "skipped_no_1m": skipped_no_1m,
        },
    }


LABEL_INTERVALS = ("1m", "3m", "5m", "15m", "30m", "60m", "4h")


def repair_contract_labels(
    inference_path: Path,
    *,
    start_day: date,
    end_day: date,
    apply: bool,
    backup_dir: Path,
    data_root: Path = DATA_ROOT,
) -> dict[str, Any]:
    """把 TDX L8 推断的逐交易日底层合约写回 bars 的 ``contract`` 列。

    ``series`` 保持真实价格来源（``*l8`` 或 legacy 具体合约），不动 OHLCV/source；
    只把被 TQ 主力映射错误重写的 ``contract`` 校正为 TDX 日线指纹推断的当日
    底层合约（与 day 列及 TDX 换月事件 old/new 一致），用于恢复换月/raw5m 口径。
    逐日映射来自 TDX 日线推断（``results[symbol]["labels"]``）；推断缺失的交易日
    保持原值不改，绝不猜。
    """
    raw = json.loads(inference_path.read_text(encoding="utf-8"))
    results = raw.get("results", raw)
    if not isinstance(results, dict):
        raise ValueError("inference JSON 必须含 results 映射")
    changes: list[dict[str, Any]] = []
    by_interval: Counter[str] = Counter()
    by_symbol: Counter[str] = Counter()
    files_changed = 0
    fallback_days: list[str] = []
    concrete_re = re.compile(r"^[a-z]+\d{3,4}$")
    for sym, info in results.items():
        if not isinstance(info, dict):
            continue
        labels = {str(k): str(v) for k, v in (info.get("labels") or {}).items() if v}
        # 推断缺失日（如 SH 2025-08-20/21：TDX L8 日线当日 OHLC 与 TQ 具体合约日线
        # 不一致导致无匹配）用已修复的 day 文件 contract 回填；day.contract 是该日
        # 实际底层合约，不新建/不猜，仅在确实缺失且为具体月份合约时采用。
        day_path = data_root / "bars" / "day" / f"{sym}.parquet"
        if day_path.exists():
            day_df = pd.read_parquet(day_path, columns=["ts", "contract"])
            for ts_value, c_value in zip(day_df["ts"], day_df["contract"], strict=True):
                if c_value is None or (isinstance(c_value, float) and pd.isna(c_value)):
                    continue
                ds = str(pd.Timestamp(ts_value).date())
                c_norm = normalize_contract_label(str(c_value))
                if ds not in labels and concrete_re.match(c_norm):
                    labels[ds] = c_norm
                    fallback_days.append(f"{sym}:{ds}={c_norm}")
        if not labels:
            continue
        for interval in LABEL_INTERVALS:
            path = data_root / "bars" / interval / f"{sym}.parquet"
            if not path.exists():
                continue
            df = pd.read_parquet(path)
            if df.empty or "ts" not in df.columns or "contract" not in df.columns:
                continue
            ts = pd.to_datetime(df["ts"])
            eve = (ts.dt.hour >= 21).astype(int).astype(str)
            keys = ts.dt.strftime("%Y-%m-%d") + "|" + eve
            td_by_key: dict[str, date] = {}
            for key in pd.unique(keys):
                day_text, flag = str(key).split("|")
                probe = datetime.fromisoformat(day_text) + timedelta(hours=21 if flag == "1" else 9)
                td_by_key[str(key)] = trading_day_of(probe)
            td = keys.map(td_by_key)
            targets = td.map(lambda d, _labels=labels: _labels.get(d.isoformat()) if d is not None else None)
            target_norm = targets.map(lambda c: normalize_contract_label(str(c)) if c else None)
            in_window = td.map(lambda d: d is not None and start_day <= d <= end_day)
            old_norm = df["contract"].astype("string").fillna("").str.strip().str.lower()
            filled_target = target_norm.fillna("")
            mask = (
                in_window.to_numpy()
                & target_norm.notna().to_numpy()
                & (old_norm != filled_target).to_numpy()
            )
            if not mask.any():
                continue
            n = int(mask.sum())
            sample = df.loc[mask, ["ts", "contract"]].copy()
            sample["target"] = target_norm[mask].to_numpy()
            for row in sample.head(3).itertuples(index=False):
                changes.append(
                    {
                        "symbol": sym,
                        "interval": interval,
                        "ts": str(row.ts),
                        "old_contract": str(row.contract),
                        "new_contract": str(row.target),
                    }
                )
            by_interval[interval] += n
            by_symbol[sym] += n
            files_changed += 1
            if apply:
                _backup([path], backup_dir)
                out = df.copy()
                out.loc[mask, "contract"] = target_norm[mask].to_numpy()
                _atomic_write_parquet(_ordered(out), path)
    return {
        "inference_path": str(inference_path),
        "start_day": start_day.isoformat(),
        "end_day": end_day.isoformat(),
        "apply": apply,
        "rows_changed": int(sum(by_interval.values())),
        "files_changed": files_changed,
        "by_interval": dict(by_interval),
        "by_symbol": dict(by_symbol),
        "fallback_days": fallback_days,
        "sample_changes": changes[:60],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="TDX 历史换月事件写回 + 首根极值清洗 + 标签校正")
    parser.add_argument("--start-day", required=True, help="起始交易日 YYYY-MM-DD")
    parser.add_argument("--end-day", required=True, help="结束交易日 YYYY-MM-DD")
    parser.add_argument("--events", default="", help="TDX 候选事件 JSON（按品种分组）；空则跳过事件写回")
    parser.add_argument("--first-bars", action="store_true", help="执行换月首根极值清洗")
    parser.add_argument("--labels", action="store_true", help="按 TDX 日线推断逐交易日校正 bars.contract 标签")
    parser.add_argument("--inference", default="", help="TDX 推断 JSON（--labels 必需，含 results[sym].labels）")
    parser.add_argument("--symbols", default="", help="首根清洗品种列表；默认全部有 1m/day 的品种")
    parser.add_argument("--skip-events", action="store_true", help="不写事件（仅干跑时也可用）")
    parser.add_argument("--apply", action="store_true", help="真正写盘；默认 dry-run")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [repair_tdx_history] %(message)s")
    start_day = date.fromisoformat(args.start_day)
    end_day = date.fromisoformat(args.end_day)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_dir = DATA_ROOT / "backups" / f"tdx-history-{stamp}"
    report: dict[str, Any] = {"generated_at": datetime.now().isoformat(), "apply": args.apply}
    rc = 0
    if args.events and not args.skip_events:
        try:
            report["events"] = rewrite_events(
                Path(args.events),
                start_day=start_day,
                end_day=end_day,
                apply=args.apply,
                backup_dir=backup_dir,
            )
            logger.info("events: %s", report["events"]["counts"])
        except (OSError, ValueError, KeyError, TypeError, RuntimeError, ValidationError) as exc:
            logger.error("事件写回失败：%s", exc)
            report["events_error"] = f"{type(exc).__name__}: {exc}"
            rc = 1
    if args.first_bars:
        symbols = [s for s in args.symbols.split(",") if s] if args.symbols else None
        try:
            report["first_bars"] = clean_first_bars(
                symbols,
                start_day=start_day,
                end_day=end_day,
                apply=args.apply,
                backup_dir=backup_dir,
            )
            logger.info("first_bars: %s", report["first_bars"]["counts"])
        except (OSError, ValueError, KeyError, TypeError, RuntimeError, ValidationError) as exc:
            logger.error("首根清洗失败：%s", exc)
            report["first_bars_error"] = f"{type(exc).__name__}: {exc}"
            rc = 1
    if args.labels:
        if not args.inference:
            logger.error("--labels 需要 --inference 推断 JSON")
            rc = 1
        else:
            try:
                report["labels"] = repair_contract_labels(
                    Path(args.inference),
                    start_day=start_day,
                    end_day=end_day,
                    apply=args.apply,
                    backup_dir=backup_dir,
                )
                logger.info(
                    "labels: rows=%s files=%s by_interval=%s",
                    report["labels"]["rows_changed"],
                    report["labels"]["files_changed"],
                    report["labels"]["by_interval"],
                )
            except (OSError, ValueError, KeyError, TypeError, RuntimeError, ValidationError) as exc:
                logger.error("标签校正失败：%s", exc)
                report["labels_error"] = f"{type(exc).__name__}: {exc}"
                rc = 1
    if args.apply:
        backup_dir.mkdir(parents=True, exist_ok=True)
    report_path = backup_dir / "audit.json" if args.apply else Path("/tmp/tdx_history_audit.json")
    _atomic_write_json(report, report_path)
    logger.info("审计输出：%s", report_path)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
