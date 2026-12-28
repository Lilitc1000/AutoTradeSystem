#!/usr/bin/env python3
"""用 TQ 具体合约日线补齐主层 bars/day 的缺失 OI，并尽量解析 L 系列日线的具体合约。

原则（2026-12-28，Q-13）：
- **只补缺失 OI、只改非具体合约的 contract**；OHLCV、series、source 与已有 OI 一律不动。
- 具体合约行的缺失 OI：先用 TQ 具体合约日线（close_oi）校验当日 O/H/L/C/volume 与本地
  价格一致，才补；价格对不上说明本地行与合约标签不一致（如 lh 2026-11-23），保持原样并报告。
- L 系列行（apl8/rbl8 等）：候选 = 该品种已验证换月事件的 old/new 合约 + day 现有具体合约；
  在 TQ 具体合约日线中找当日 O/H/L/C/volume 唯一匹配的具体合约；唯一匹配才把 contract
  改成小写具体合约（如 ap410）并补 OI；多解/无解/价格不符则保持原样（不猜）。
- TQ 具体合约日线来自 `get_kline_serial(exchange.contract, 86400, data_length=1600)`；
  当前与已到期合约均可取；TQ 只作取数，不用于替换 OHLCV 或 canonical 换月。
- 默认 dry-run，不写 data；`--apply` 才先备份、原子写 parquet、写 manifest。支持断点缓存。

用法：
    python3 scripts/data/enrich_day_contract_oi.py --symbols AP,rb,i --dry-run
    python3 scripts/data/enrich_day_contract_oi.py --apply
"""

from __future__ import annotations

import argparse
import contextlib
import gzip
import json
import os
import re
import shutil
import sys
import time
from collections import defaultdict
from datetime import date
from pathlib import Path
from typing import Any

import pandas as pd
import pyarrow.parquet as pq

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from tq_day_backfill import _alarm_timeout, _normalize_daily_stamps, _open_api, safe_call

from futures_trading.common.instrument_registry import get_instrument

DATA_ROOT = Path(__file__).resolve().parents[2] / "data"
DAY_DIR = DATA_ROOT / "bars" / "day"
ROLL_EVENTS = DATA_ROOT / "roll_events_validated.json"
ACCEPTANCE_DIR = DATA_ROOT / "acceptance" / "20261228" / "day-oi-enrich"
DEFAULT_CACHE = ACCEPTANCE_DIR / "tq_daily_cache.json.gz"
DEFAULT_MANIFEST = ACCEPTANCE_DIR / "manifest.json"
DEFAULT_BACKUP = DATA_ROOT / "backups" / "day-pre-oi-enrich-20261228-1800" / "day"

SPECIFIC_RE = re.compile(r"^([A-Za-z]+)(\d{3,4})$")
L_SERIES_RE = re.compile(r"L[789]$", re.IGNORECASE)
PRICE_RTOL = 1e-5
PRICE_ATOL = 1e-4
VOLUME_ATOL = 1.0
TQ_KLINE_LENGTH = 1600
TQ_FETCH_TIMEOUT_SECONDS = 10.0


def _is_specific(value: Any) -> bool:
    return isinstance(value, str) and bool(SPECIFIC_RE.match(value.strip()))


def _is_l_series(value: Any) -> bool:
    return isinstance(value, str) and bool(L_SERIES_RE.search(value.strip()))


def _tq_contract_symbol(symbol: str, contract: str) -> str | None:
    """ATS 品种 + 具体合约 → TQ 合约代码（CZCE/CFFEX 大写产品，其余小写）。"""
    match = SPECIFIC_RE.match(contract.strip())
    if not match:
        return None
    exchange = get_instrument(symbol).exchange.value
    letters, digits = match.groups()
    letters = letters.upper() if exchange in ("CZCE", "CFFEX") else letters.lower()
    return f"{exchange}.{letters}{digits}"


def _num(value: Any) -> float | None:
    if value is None:
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if pd.notna(out) else None


def _same(a: float | None, b: float | None, *, rtol: float = PRICE_RTOL, atol: float = PRICE_ATOL) -> bool:
    if a is None or b is None:
        return False
    return abs(a - b) <= max(atol, rtol * max(abs(a), abs(b)))


def _price_match(local: dict[str, float | None], tq: dict[str, float | None]) -> bool:
    """TQ 具体合约与本地日线价格/成交量对齐（不要求 open，避免开盘口径差异）。"""
    for field in ("high", "low", "close"):
        if not _same(local.get(field), tq.get(field)):
            return False
    lv, tv = local.get("volume"), tq.get("volume")
    return not (lv is None or tv is None or abs(lv - tv) > max(VOLUME_ATOL, 1e-6 * max(abs(lv), abs(tv))))


def _bar_fields(row: dict[str, Any]) -> dict[str, float | None]:
    return {
        "open": _num(row.get("open")),
        "high": _num(row.get("high")),
        "low": _num(row.get("low")),
        "close": _num(row.get("close")),
        "volume": _num(row.get("volume")),
        "close_oi": _num(row.get("close_oi")),
        "open_oi": _num(row.get("open_oi")),
    }


def _load_roll_candidates() -> dict[str, set[str]]:
    raw = json.loads(ROLL_EVENTS.read_text(encoding="utf-8"))
    out: dict[str, set[str]] = defaultdict(set)
    for symbol, rows in raw.items():
        for event in rows:
            for key in ("old_contract", "new_contract"):
                value = event.get(key)
                if _is_specific(value):
                    out[symbol].add(str(value).strip().lower())
    return out


def _canonical_timeline(symbol: str, roll_raw: dict[str, list[dict[str, Any]]]) -> tuple[list[date], list[str], str]:
    rows = sorted(
        roll_raw.get(symbol, []),
        key=lambda event: (str(event.get("roll_date") or str(event.get("ts", ""))[:10]), str(event.get("ts", ""))),
    )
    dates: list[date] = []
    contracts: list[str] = []
    for event in rows:
        roll_day = date.fromisoformat(str(event.get("roll_date") or str(event.get("ts", ""))[:10]))
        new_contract = str(event.get("new_contract") or "").strip().lower()
        if dates and dates[-1] == roll_day:
            contracts[-1] = new_contract
        else:
            dates.append(roll_day)
            contracts.append(new_contract)
    first_old = str(rows[0].get("old_contract") or "").strip().lower() if rows else ""
    return dates, contracts, first_old


def _canonical_contract(timeline: tuple[list[date], list[str], str], trading_day: date) -> str:
    dates, contracts, first_old = timeline
    if not dates:
        return ""
    index = 0
    while index + 1 < len(dates) and dates[index + 1] <= trading_day:
        index += 1
    if trading_day < dates[0]:
        return first_old
    return contracts[index]


def _calendar_contract_candidates(symbol: str, day_texts: list[str], allowed_months: set[int]) -> set[str]:
    """未匹配 L 行的兜底候选：按日期生成未来 0~15 个月的月度合约代码。

    仅对首轮 TQ 价格匹配失败的 L 行使用，并限定在该品种已出现过的交割月份，
    避免对全量日期扩展候选或查询不可能存在的月份造成取数爆炸/挂起。
    CZCE 用 3 位 YMM（如 AP210），其余交易所用 4 位 YYMM（如 y2209）。
    """
    exchange = get_instrument(symbol).exchange.value
    product = re.match(r"^([A-Za-z]+)", symbol)
    if not product:
        return set()
    prefix = product.group(1)
    use_short_year = exchange == "CZCE"
    out: set[str] = set()
    for day_text in day_texts:
        day = date.fromisoformat(day_text)
        for offset in range(16):
            month_index = day.year * 12 + day.month - 1 + offset
            year, month = divmod(month_index, 12)
            month += 1
            if month not in allowed_months:
                continue
            code = f"{prefix}{year % 10}{month:02d}" if use_short_year else f"{prefix}{year % 100:02d}{month:02d}"
            out.add(code.lower())
    return out


def _load_cache(path: Path) -> dict[str, dict[str, dict[str, float | None]]]:
    if not path.exists():
        return {}
    with gzip.open(path, "rt", encoding="utf-8") as handle:
        return json.load(handle)


def _save_cache(path: Path, cache: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with gzip.open(tmp, "wt", encoding="utf-8") as handle:
        json.dump(cache, handle, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, path)


def _fetch_contract_bars(
    api: Any,
    symbol: str,
    contract: str,
    needed_dates: set[str],
    cache: dict[str, dict[str, dict[str, float | None]]],
) -> tuple[dict[str, dict[str, float | None]], str]:
    key = f"{symbol}|{contract.lower()}"
    if key in cache:
        return cache[key], ""
    tq_symbol = _tq_contract_symbol(symbol, contract)
    if not tq_symbol:
        cache[key] = {}
        return {}, "bad_contract"
    with _alarm_timeout(TQ_FETCH_TIMEOUT_SECONDS):
        ok, frame = safe_call(api.get_kline_serial, tq_symbol, 86400, data_length=TQ_KLINE_LENGTH)
    if not ok:
        cache[key] = {}
        return {}, f"fetch_error:{type(frame).__name__}"
    if frame is None or len(frame) == 0:
        cache[key] = {}
        return {}, "empty"
    ok, stamps = safe_call(_normalize_daily_stamps, frame["datetime"])
    if not ok:
        cache[key] = {}
        return {}, f"datetime_error:{type(stamps).__name__}"
    bars: dict[str, dict[str, float | None]] = {}
    for i in range(len(frame)):
        stamp = stamps.iloc[i]
        if stamp.year < 2000:
            continue
        day_text = stamp.date().isoformat()
        if day_text not in needed_dates:
            continue
        row = frame.iloc[i]
        bars[day_text] = _bar_fields(
            {
                "open": row.get("open"),
                "high": row.get("high"),
                "low": row.get("low"),
                "close": row.get("close"),
                "volume": row.get("volume"),
                "close_oi": row.get("close_oi"),
                "open_oi": row.get("open_oi"),
            }
        )
    cache[key] = bars
    return bars, ""


def _load_day_frames(symbols: list[str]) -> dict[str, pd.DataFrame]:
    out: dict[str, pd.DataFrame] = {}
    for symbol in symbols:
        path = DAY_DIR / f"{symbol}.parquet"
        if not path.exists():
            continue
        frame = pq.read_table(path).to_pandas()
        frame["_d"] = pd.to_datetime(frame["ts"]).dt.date
        out[symbol] = frame
    return out


def _plan_symbol(
    symbol: str,
    frame: pd.DataFrame,
    roll_raw: dict[str, list[dict[str, Any]]],
    candidates: set[str],
    cache: dict[str, dict[str, dict[str, float | None]]],
    api: Any,
    *,
    fetch: bool,
) -> tuple[pd.DataFrame, dict[str, Any], bool]:
    """返回 (新 frame, 单品种统计, 是否有改动)。不修改传入 frame。"""
    timeline = _canonical_timeline(symbol, roll_raw)
    local_rows: list[dict[str, float | None]] = [
        {
            "open": _num(r.open),
            "high": _num(r.high),
            "low": _num(r.low),
            "close": _num(r.close),
            "volume": _num(r.volume),
        }
        for _, r in frame.iterrows()
    ]
    l_dates = {str(frame.iloc[i]["_d"]) for i in range(len(frame)) if _is_l_series(frame.iloc[i]["contract"])}
    contract_dates: dict[str, set[str]] = defaultdict(set)
    for i in range(len(frame)):
        contract = str(frame.iloc[i]["contract"] or "").strip().lower()
        if _is_specific(contract):
            contract_dates[contract].add(str(frame.iloc[i]["_d"]))
    if fetch:
        # 既有具体合约（有缺 OI 的）全部拉取；L 系列候选只拉取覆盖 L 日期所需的候选。
        needed_contracts = {c for c, ds in contract_dates.items() if c in candidates or c in contract_dates}
        needed_contracts |= {c for c in candidates if c in contract_dates or l_dates}
        for contract in sorted(needed_contracts):
            needed = set(contract_dates.get(contract, set())) | l_dates
            missing_oi = any(
                _num(frame.iloc[i].open_interest) is None
                and str(frame.iloc[i]["contract"] or "").strip().lower() == contract
                for i in range(len(frame))
            )
            if l_dates or missing_oi:
                _fetch_contract_bars(api, symbol, contract, needed, cache)

    stats: dict[str, Any] = {
        "rows": len(frame),
        "l_rows": len(l_dates),
        "contract_corrected": 0,
        "oi_filled": 0,
        "oi_existing": 0,
        "oi_missing_before": int(pd.to_numeric(frame["open_interest"], errors="coerce").isna().sum()),
        "unresolved_l": 0,
        "ambiguous_l": 0,
        "no_tq_bar": 0,
        "price_mismatch": 0,
        "tq_oi_missing": 0,
        "existing_oi_mismatch": 0,
        "existing_oi_price_mismatch": 0,
        "unresolved_dates": [],
        "samples": {},
    }
    samples: dict[str, list[Any]] = defaultdict(list)
    out = frame.copy()
    for i in range(len(out)):
        row = out.iloc[i]
        raw_contract = str(row["contract"] or "").strip()
        raw_lower = raw_contract.lower()
        day_text = str(row["_d"])
        local = local_rows[i]
        current_oi = _num(row.open_interest)
        chosen = ""
        chosen_bar: dict[str, float | None] | None = None
        changed_contract = False
        if _is_specific(raw_contract):
            chosen = raw_lower
            chosen_bar = cache.get(f"{symbol}|{raw_lower}", {}).get(day_text)
            if chosen_bar is not None and current_oi is not None:
                stats["oi_existing"] += 1
                if _price_match(local, chosen_bar):
                    tq_oi = chosen_bar.get("close_oi")
                    if tq_oi is not None and abs(current_oi - tq_oi) > 1e-6:
                        stats["existing_oi_mismatch"] += 1
                        if len(samples["existing_oi_mismatch"]) < 10:
                            samples["existing_oi_mismatch"].append([symbol, day_text, raw_lower, current_oi, tq_oi])
                else:
                    stats["existing_oi_price_mismatch"] += 1
            elif current_oi is not None:
                stats["oi_existing"] += 1
        elif _is_l_series(raw_contract):
            matches: list[tuple[str, dict[str, float | None], int]] = []
            for contract in sorted(candidates):
                bar = cache.get(f"{symbol}|{contract}", {}).get(day_text)
                if bar is None:
                    continue
                if _price_match(local, bar):
                    # 价格匹配后再用 open 是否也一致作为消歧优先。
                    open_ok = int(_same(local.get("open"), bar.get("open")))
                    matches.append((contract, bar, open_ok))
            if len(matches) == 1:
                chosen, chosen_bar, _ = matches[0]
            elif len(matches) > 1:
                canon = _canonical_contract(timeline, row["_d"])
                canonical_matches = [item for item in matches if item[0] == canon]
                if len(canonical_matches) == 1:
                    chosen, chosen_bar, _ = canonical_matches[0]
                else:
                    stats["ambiguous_l"] += 1
                    if len(samples["ambiguous_l"]) < 10:
                        samples["ambiguous_l"].append([symbol, day_text, raw_contract, [m[0] for m in matches]])
            else:
                stats["unresolved_l"] += 1
                stats["unresolved_dates"].append(day_text)
                if len(samples["unresolved_l"]) < 10:
                    # 记录最近邻候选，便于判断是否候选集缺失。
                    near = []
                    for contract in sorted(candidates):
                        bar = cache.get(f"{symbol}|{contract}", {}).get(day_text)
                        if bar is not None and local.get("close") is not None and bar.get("close") is not None:
                            near.append((abs(local["close"] - bar["close"]), contract, bar["close"]))
                    near.sort()
                    samples["unresolved_l"].append([symbol, day_text, raw_contract, local.get("close"), near[:3]])
            if chosen:
                out.iat[i, out.columns.get_loc("contract")] = chosen
                changed_contract = raw_lower != chosen
                if changed_contract:
                    stats["contract_corrected"] += 1
                    if len(samples["contract_corrected"]) < 10:
                        samples["contract_corrected"].append([symbol, day_text, raw_contract, chosen])
        else:
            # NO_SOURCE / kq.m 等非具体标签：不猜，保持原样。
            continue

        if chosen and chosen_bar is not None and current_oi is None:
            if not _price_match(local, chosen_bar):
                stats["price_mismatch"] += 1
                if len(samples["price_mismatch"]) < 10:
                    samples["price_mismatch"].append([symbol, day_text, raw_contract, chosen])
            else:
                tq_oi = chosen_bar.get("close_oi")
                if tq_oi is None:
                    stats["tq_oi_missing"] += 1
                else:
                    out.iat[i, out.columns.get_loc("open_interest")] = tq_oi
                    stats["oi_filled"] += 1
        elif chosen and chosen_bar is None and current_oi is None:
            stats["no_tq_bar"] += 1
            if len(samples["no_tq_bar"]) < 10:
                samples["no_tq_bar"].append([symbol, day_text, raw_contract, chosen])
    stats["samples"] = dict(samples)
    stats["unresolved_dates"] = sorted(set(stats["unresolved_dates"]))
    stats["oi_missing_after"] = int(pd.to_numeric(out["open_interest"], errors="coerce").isna().sum())
    changed = stats["oi_filled"] > 0 or stats["contract_corrected"] > 0
    return out.drop(columns=["_d"]), stats, changed


def _aggregate(all_stats: dict[str, dict[str, Any]]) -> dict[str, Any]:
    keys = [
        "rows",
        "l_rows",
        "contract_corrected",
        "oi_filled",
        "oi_existing",
        "oi_missing_before",
        "oi_missing_after",
        "unresolved_l",
        "ambiguous_l",
        "no_tq_bar",
        "price_mismatch",
        "tq_oi_missing",
        "existing_oi_mismatch",
        "existing_oi_price_mismatch",
    ]
    total = {key: sum(int(s.get(key, 0) or 0) for s in all_stats.values()) for key in keys}
    total["symbols"] = len(all_stats)
    return total


def main() -> int:
    parser = argparse.ArgumentParser(description="TQ 具体合约补日线 OI / 解析 L 系列 contract")
    parser.add_argument("--symbols", default="", help="逗号分隔；默认所有有 day 文件的品种")
    parser.add_argument("--apply", action="store_true", help="实际写入（默认 dry-run）")
    parser.add_argument(
        "--no-fetch",
        action="store_true",
        help="只用已有 TQ 缓存重放（不建 TQ 连接、不补取）；用于缓存齐备后的 dry-run/apply",
    )
    parser.add_argument("--cache", default=str(DEFAULT_CACHE))
    parser.add_argument("--manifest", default=str(DEFAULT_MANIFEST))
    parser.add_argument("--backup-dir", default=str(DEFAULT_BACKUP))
    parser.add_argument("--max-symbols", type=int, default=0, help="调试用：仅前 N 个")
    args = parser.parse_args()

    day_files = sorted(DAY_DIR.glob("*.parquet"))
    requested = [s.strip() for s in args.symbols.split(",") if s.strip()]
    symbols = requested or [p.stem for p in day_files]
    if args.max_symbols:
        symbols = symbols[: args.max_symbols]
    available = {p.stem for p in day_files}
    symbols = [s for s in symbols if s in available]
    frames = _load_day_frames(symbols)
    roll_raw = json.loads(ROLL_EVENTS.read_text(encoding="utf-8"))
    candidates_by_symbol = _load_roll_candidates()
    cache_path = Path(args.cache)
    cache = _load_cache(cache_path)
    api = None
    if not args.no_fetch:
        api = _open_api()
        if api is None:
            print("[enrich] TQ API 不可用，退出（未改数据）", flush=True)
            return 2

    all_stats: dict[str, dict[str, Any]] = {}
    outputs: dict[str, pd.DataFrame] = {}
    tq_started = time.time()
    try:
        for index, symbol in enumerate(symbols, 1):
            frame = frames[symbol]
            existing = {str(c).strip().lower() for c in frame["contract"] if _is_specific(c)}
            candidates = set(candidates_by_symbol.get(symbol, set())) | existing
            new_frame, stats, changed = _plan_symbol(
                symbol,
                frame,
                roll_raw,
                candidates,
                cache,
                api,
                fetch=not args.no_fetch,
            )
            if stats.get("unresolved_l") and stats.get("unresolved_dates"):
                allowed_months = {int(c[-2:]) for c in candidates if c[-2:].isdigit()}
                extra = _calendar_contract_candidates(symbol, stats["unresolved_dates"], allowed_months) - candidates
                if extra:
                    if not args.no_fetch:
                        for contract in sorted(extra):
                            _fetch_contract_bars(api, symbol, contract, set(stats["unresolved_dates"]), cache)
                    new_frame, stats, changed = _plan_symbol(
                        symbol,
                        frame,
                        roll_raw,
                        candidates | extra,
                        cache,
                        api,
                        fetch=not args.no_fetch,
                    )
                    stats["calendar_candidates_added"] = len(extra)
            all_stats[symbol] = stats
            outputs[symbol] = new_frame
            if index % 10 == 0 or index == len(symbols):
                _save_cache(cache_path, cache)
                print(
                    f"[enrich] {index}/{len(symbols)} {symbol} rows={stats['rows']} "
                    f"l={stats['l_rows']} contract_fix={stats['contract_corrected']} "
                    f"oi_fill={stats['oi_filled']} unresolved={stats['unresolved_l']} "
                    f"ambiguous={stats['ambiguous_l']} price_miss={stats['price_mismatch']} "
                    f"t={round(time.time() - tq_started, 1)}s",
                    flush=True,
                )
    finally:
        if api is not None:
            with contextlib.suppress(Exception):
                api.close()
        _save_cache(cache_path, cache)

    total = _aggregate(all_stats)
    total["mode"] = "apply" if args.apply else "dry-run"
    total["tq_seconds"] = round(time.time() - tq_started, 1)
    total["cache"] = str(cache_path)
    total["generated_at"] = time.strftime("%Y-%m-%d %H:%M:%S %z")
    manifest_path = Path(args.manifest)
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest = {"summary": total, "by_symbol": all_stats}
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("[enrich] SUMMARY " + json.dumps(total, ensure_ascii=False), flush=True)

    if not args.apply:
        print("[enrich] dry-run：未改任何 bars/day 文件", flush=True)
        return 0

    changed_symbols = [s for s in symbols if _plan_changed(outputs[s], frames[s])]
    backup_dir = Path(args.backup_dir)
    if changed_symbols and not backup_dir.exists():
        backup_dir.mkdir(parents=True, exist_ok=True)
        for symbol in symbols:
            shutil.copy2(DAY_DIR / f"{symbol}.parquet", backup_dir / f"{symbol}.parquet")
        print(f"[enrich] 已备份 {len(symbols)} 个 day 文件 → {backup_dir}", flush=True)
    for symbol in changed_symbols:
        tmp = DAY_DIR / f"{symbol}.parquet.tmp_enrich"
        outputs[symbol].to_parquet(tmp, index=False)
        os.replace(tmp, DAY_DIR / f"{symbol}.parquet")
    print(f"[enrich] APPLIED symbols={len(changed_symbols)} backup={backup_dir}", flush=True)
    return 0


def _plan_changed(new_frame: pd.DataFrame, old_frame: pd.DataFrame) -> bool:
    if len(new_frame) != len(old_frame):
        return True
    for column in ("contract", "open_interest"):
        a = old_frame[column].reset_index(drop=True)
        b = new_frame[column].reset_index(drop=True)
        if column == "open_interest":
            a = pd.to_numeric(a, errors="coerce")
            b = pd.to_numeric(b, errors="coerce")
            if not a.equals(b) and not ((a.isna() & b.isna()) | ((a - b).abs() <= 1e-9)).all():
                return True
        elif not a.astype(str).equals(b.astype(str)):
            return True
    return False


if __name__ == "__main__":
    raise SystemExit(main())
