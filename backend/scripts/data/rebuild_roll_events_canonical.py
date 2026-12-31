"""@owner backend
@scope data
@stability stable
@since 2026-12-26
@doc backend/scripts/README.md

离线重建换月事实表（唯一、版本化，支持“历史 TDX 推断 + 近期 TQ 主映射”）：

- **历史段（maintenance 传 ``--preserve-before 2026-12-10`` 保留）**：TDX raw 数据 +
  TQ 具体合约日线指纹推断的 L8/L9 底层合约（default40 研究窗口
  `source=tdx_l8_inferred`）；不能用 TQ mainmap 重写历史 TDX 换月。历史段由既有
  canonical 原样保留，避免每日维护覆盖。
- **近期段（cutoff 之后）**：事实来源为 **TQ 主力连续映射**
  ``main_contract_history.json``（KQ.m 每个交易日对应的真实主力合约）：
  主映射在交易日 D 从旧合约切到新合约，即 D 交易日首根 bar 需要换月。
- 对每个有 1m 历史的品种，取 **第一根 1m bar 所属交易日** 到 **最后一根** 为
  覆盖区间；事件 ``ts`` 取该交易日**第一根 1m bar 的实际时间**（自动处理
  夜盘 21:00、日盘 09:00、CFFEX 09:30、以及节假日前夜无夜盘），
  ``old_price`` / ``new_price`` 取事件前一根 1m close / 事件首根 1m open。
- 近期段区间内每个主映射切换都生成事件（合约大小写沿用映射/交易所口径）；无法
  映射到 1m bar 的切换记审计不猜。窗口外旧事件不保留，避免残留旧 TQ/TDX
  口径混入唯一事实表。
- 写前备份 ``roll_events_validated.json`` + ``roll_events_meta.json``；
  meta 记录 version / 映射与 1m 覆盖 / 逐项审计 / 与 raw 1m 标签的差异统计。
- 默认 dry-run，``--apply`` 才写。

用法（容器内 backend 目录）：
    PYTHONPATH=src python3 scripts/data/rebuild_roll_events_canonical.py
    PYTHONPATH=src python3 scripts/data/rebuild_roll_events_canonical.py --apply
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
from bisect import bisect_left
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow.parquet as pq

from futures_trading.common.trading_calendar import trading_day_of

DATA_ROOT = Path(__file__).resolve().parents[2] / "data"
EVENT_FILE = "roll_events_validated.json"
META_FILE = "roll_events_meta.json"
MAPPING_FILE = "main_contract_history.json"
BACKUP_DIR = DATA_ROOT / "backups" / "roll"
HISTORY_CUTOVER = date(2026, 12, 10)


def _price(value: object) -> str:
    try:
        return str(Decimal(str(value)))
    except (InvalidOperation, ValueError):
        return ""


def _load_mapping() -> dict[str, dict[str, str]]:
    raw = json.loads((DATA_ROOT / MAPPING_FILE).read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise SystemExit(f"{MAPPING_FILE} 顶层不是 {{symbol: {{date: contract}}}}")
    out: dict[str, dict[str, str]] = {}
    for symbol, rows in raw.items():
        if isinstance(rows, dict):
            out[str(symbol)] = {str(day): str(contract) for day, contract in rows.items()}
    return out


def _load_1m(symbol: str) -> tuple[np.ndarray, list[Any], list[Any], list[Any]] | None:
    path = DATA_ROOT / "bars" / "1m" / f"{symbol}.parquet"
    if not path.exists():
        return None
    table = pq.read_table(path, columns=["ts", "open", "close", "contract"])
    return (
        np.asarray(table["ts"]),
        table["open"].to_pylist(),
        table["close"].to_pylist(),
        table["contract"].to_pylist(),
    )


def _build_symbol(
    symbol: str,
    rows: dict[str, str],
    start_day: date | None,
    end_day: date | None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    loaded = _load_1m(symbol)
    if loaded is None:
        return [], {"status": "missing_1m"}
    ts_values, opens, closes, labels = loaded
    if len(ts_values) == 0:
        return [], {"status": "empty_1m"}
    day_cache: dict[tuple[date, bool], date] = {}
    first_idx: dict[date, int] = {}

    def trading_day_at(index: int) -> date:
        moment = datetime.fromisoformat(str(ts_values[index])[:19])
        key = (moment.date(), moment.hour >= 21)
        if key not in day_cache:
            day_cache[key] = trading_day_of(moment)
        return day_cache[key]

    for index in range(len(ts_values)):
        td = trading_day_at(index)
        if td not in first_idx:
            first_idx[td] = index
    first_td = min(first_idx)
    last_td = max(first_idx)
    if start_day is not None:
        first_td = max(first_td, start_day)
    if end_day is not None:
        last_td = min(last_td, end_day)
    map_days = sorted(rows)
    before = [d for d in map_days if d < first_td.isoformat()]
    previous = rows[before[-1]] if before else None
    events: list[dict[str, Any]] = []
    no_bar: list[str] = []
    no_prev_bar: list[str] = []
    shifted_events: dict[str, str] = {}
    first_day_events: list[str] = []
    raw_label_matches = 0
    available_days = sorted(first_idx)
    for day_text in map_days:
        roll_day = date.fromisoformat(day_text)
        current = rows[day_text]
        if roll_day < first_td or roll_day > last_td:
            previous = current
            continue
        if previous is not None and current != previous:
            actual_day = roll_day
            index = first_idx.get(roll_day)
            if index is None:
                later = [d for d in available_days if d > roll_day]
                if not later:
                    no_bar.append(day_text)
                    previous = current
                    continue
                actual_day = later[0]
                index = first_idx[actual_day]
                shifted_events[day_text] = actual_day.isoformat()
            ts_text = str(ts_values[index])[:19]
            if index == 0:
                old_price = _price(opens[index])
                new_price = _price(opens[index])
                first_day_events.append(day_text)
            else:
                old_price = _price(closes[index - 1])
                new_price = _price(opens[index])
            if old_price and new_price:
                label = str(labels[index] or "").lower()
                if label == current.lower():
                    raw_label_matches += 1
                events.append(
                    {
                        "ts": ts_text,
                        "roll_date": actual_day.isoformat(),
                        "old_contract": previous,
                        "new_contract": current,
                        "old_price": old_price,
                        "new_price": new_price,
                        "source": "main_contract_schedule",
                        "verified": True,
                        "validation": "ok_main_contract_schedule",
                        "validation_note": "TQ KQ.m main mapping switch; first 1m bar of roll trading day",
                        "mapping_date": day_text,
                        "mapping_source": "main_contract_history",
                    }
                )
        previous = current
    return events, {
        "status": "ok",
        "first_1m_trading_day": first_td.isoformat(),
        "last_1m_trading_day": last_td.isoformat(),
        "first_1m_ts": str(ts_values[0])[:19],
        "last_1m_ts": str(ts_values[-1])[:19],
        "map_days_in_range": sum(1 for d in map_days if first_td <= date.fromisoformat(d) <= last_td),
        "events": len(events),
        "raw_1m_label_matches": raw_label_matches,
        "map_days_without_1m_bar_transition": no_bar,
        "transitions_shifted_to_next_1m_bar": shifted_events,
        "first_day_transitions_without_previous_close": first_day_events,
        "transitions_without_previous_bar": no_prev_bar,
    }


def _event_trading_day(event: dict[str, Any]) -> date:
    return trading_day_of(datetime.fromisoformat(str(event["ts"])[:19]))


def _merge_preserved_history(
    previous: dict[str, list[dict[str, Any]]],
    fresh: dict[str, list[dict[str, Any]]],
    cutoff: date,
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, int], dict[str, int]]:
    """保留历史 TDX 推断事件，仅用 mainmap 重建 cutoff 起的近期事件。"""
    merged: dict[str, list[dict[str, Any]]] = {}
    history_sources: dict[str, int] = {}
    recent_sources: dict[str, int] = {}
    for symbol in sorted(set(previous) | set(fresh)):
        old = [event for event in previous.get(symbol, []) if _event_trading_day(event) < cutoff]
        new = [event for event in fresh.get(symbol, []) if _event_trading_day(event) >= cutoff]
        merged[symbol] = sorted(old + new, key=lambda event: str(event["ts"]))
        for event in old:
            source = str(event.get("source", "?"))
            history_sources[source] = history_sources.get(source, 0) + 1
        for event in new:
            source = str(event.get("source", "?"))
            recent_sources[source] = recent_sources.get(source, 0) + 1
    return merged, history_sources, recent_sources


def _filter_recent_event_bar_mismatch(
    merged: dict[str, list[dict[str, Any]]],
    cutoff: date,
) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, str]]]:
    """近期事件必须满足事件当根 1m bar 的合约就是 new_contract（避免缺新合约价格）。"""
    dropped: list[dict[str, str]] = []
    for symbol, events in merged.items():
        loaded = _load_1m(symbol)
        if loaded is None:
            continue
        ts_values, _opens, _closes, labels = loaded
        tmap = {str(ts_values[index])[:19]: index for index in range(len(ts_values))}
        keep: list[dict[str, Any]] = []
        for event in events:
            if _event_trading_day(event) < cutoff:
                keep.append(event)
                continue
            index = tmap.get(str(event["ts"])[:19])
            raw_label = None if index is None else str(labels[index])
            if index is None or raw_label.lower() != str(event["new_contract"]).lower():
                dropped.append(
                    {
                        "symbol": symbol,
                        "ts": str(event["ts"]),
                        "new_contract": str(event["new_contract"]),
                        "bar_contract": "" if raw_label is None else raw_label,
                    }
                )
                continue
            keep.append(event)
        merged[symbol] = keep
    return merged, dropped


def _audit_preserved_history_against_1m(
    merged: dict[str, list[dict[str, Any]]],
    cutoff: date,
) -> dict[str, Any]:
    """历史段（<cutoff）保留事件必须与现有 TDX 1m 首根标签一致。

    2022-12-05 起有 1m 的历史事件：事件后最近一根 1m（3 天内）的 contract 必须
    等于 new_contract；无近邻 1m（预热/daily-only）计入 no_bar，不猜。与
    canonical 的 1m 实盘切换口径保持一致，避免历史事件被 TQ mainmap 或旧数据
    反向覆盖后静默漂移。
    """
    checked = matched = no_bar = 0
    mismatches: list[dict[str, str]] = []
    for symbol, events in merged.items():
        history = [event for event in events if _event_trading_day(event) < cutoff]
        if not history:
            continue
        loaded = _load_1m(symbol)
        if loaded is None:
            no_bar += len(history)
            continue
        ts_values, _opens, _closes, labels = loaded
        times = [str(value)[:19] for value in ts_values]
        for event in history:
            event_ts = str(event["ts"])[:19]
            index = bisect_left(times, event_ts)
            limit = (datetime.fromisoformat(event_ts) + timedelta(days=3)).isoformat(timespec="seconds")
            if index >= len(times) or times[index] > limit:
                no_bar += 1
                continue
            checked += 1
            raw = str(labels[index] or "")
            if raw.lower() == str(event["new_contract"]).lower():
                matched += 1
            else:
                mismatches.append(
                    {
                        "symbol": symbol,
                        "ts": event_ts,
                        "new_contract": str(event["new_contract"]),
                        "bar_ts": times[index],
                        "bar_contract": raw,
                    }
                )
    return {
        "checked": checked,
        "matched": matched,
        "no_bar": no_bar,
        "mismatches": mismatches,
    }


def build(start_day: date | None, end_day: date | None) -> tuple[dict[str, list[dict[str, Any]]], dict[str, Any]]:
    mapping = _load_mapping()
    symbols = sorted(set(mapping) | {path.stem for path in (DATA_ROOT / "bars" / "1m").glob("*.parquet")})
    merged: dict[str, list[dict[str, Any]]] = {}
    coverage: dict[str, dict[str, Any]] = {}
    for symbol in symbols:
        events, info = _build_symbol(symbol, mapping.get(symbol, {}), start_day, end_day)
        merged[symbol] = events
        coverage[symbol] = info
    # 事件由每个映射切换日的第一根 1m bar 直接构造；这里只校验时间/顺序结构。
    mismatches = 0
    for _symbol, events in merged.items():
        for event in events:
            if "T" not in str(event["ts"]) or not str(event["roll_date"]):
                mismatches += 1
        dates = [e["roll_date"] for e in events]
        if dates != sorted(dates):
            mismatches += 1
    ok_symbols = [s for s, info in coverage.items() if info["status"] == "ok"]
    events_in_range = sum(len(v) for v in merged.values())
    coverage_values = [coverage[s] for s in ok_symbols]
    meta = {
        "schema_version": 2,
        "version": "canonical-mainmap-20261226",
        "generated_at": datetime.now(UTC).astimezone().isoformat(),
        "event_file": EVENT_FILE,
        "mapping_file": MAPPING_FILE,
        "rule": (
            "roll trading day = day where TQ KQ.m main_contract_history changes; "
            "ts = first 1m bar timestamp of that trading day; "
            "old_price = previous 1m bar close; new_price = first 1m bar open"
        ),
        "coverage": {
            "start_trading_day_option": start_day.isoformat() if start_day else None,
            "end_trading_day_option": end_day.isoformat() if end_day else None,
            "symbols_total": len(symbols),
            "symbols_with_1m_history": len(ok_symbols),
            "first_trading_day": min((v["first_1m_trading_day"] for v in coverage_values), default=None),
            "last_trading_day": max((v["last_1m_trading_day"] for v in coverage_values), default=None),
            "events": events_in_range,
            "raw_1m_label_matches": sum(v["raw_1m_label_matches"] for v in coverage_values),
            "symbols": coverage,
        },
        "audit": {
            "events_ts_not_first_1m_bar": mismatches,
            "symbols_missing_1m": [s for s in symbols if coverage[s]["status"] == "missing_1m"],
            "transitions_without_previous_bar": {
                s: coverage[s]["transitions_without_previous_bar"]
                for s in ok_symbols
                if coverage[s]["transitions_without_previous_bar"]
            },
            "transitions_shifted_to_next_1m_bar": {
                s: coverage[s]["transitions_shifted_to_next_1m_bar"]
                for s in ok_symbols
                if coverage[s]["transitions_shifted_to_next_1m_bar"]
            },
            "first_day_transitions_without_previous_close": {
                s: coverage[s]["first_day_transitions_without_previous_close"]
                for s in ok_symbols
                if coverage[s]["first_day_transitions_without_previous_close"]
            },
            "map_days_without_1m_bar_transition": {
                s: coverage[s]["map_days_without_1m_bar_transition"]
                for s in ok_symbols
                if coverage[s]["map_days_without_1m_bar_transition"]
            },
        },
        "outside_coverage": "no events retained for dates outside each symbol's available 1m history",
        "legacy_inputs": {
            "roll_events.json": "maintenance TQ staging input; never read by resolver",
            "roll_events_validated.pre-b8.json": "historical archive",
        },
    }
    if mismatches:
        raise SystemExit(f"事件审计失败：events_ts_not_first_1m_bar={mismatches}")
    return merged, meta


def main() -> int:
    parser = argparse.ArgumentParser(description="离线重建唯一版本化换月事件事实表（历史 TDX 推断保留 + 近期 mainmap）")
    parser.add_argument("--start-day", default="", help="可选；默认每品种 1m 首交易日")
    parser.add_argument("--end-day", default="", help="可选；默认每品种 1m 末交易日")
    parser.add_argument("--apply", action="store_true", help="写入 validated + meta；默认只 dry-run 打印摘要")
    parser.add_argument(
        "--allow-prune",
        action="store_true",
        help="允许删除旧 canonical 中有事件、本次因映射/1m 缺失而不再生成的品种（默认 fail-closed）",
    )
    parser.add_argument(
        "--allow-full-history-rebuild",
        action="store_true",
        help="仅人工应急：允许 --apply 不带 --preserve-before，用 TQ mainmap 全量重写历史 TDX 事件（默认拒绝）",
    )
    parser.add_argument(
        "--preserve-before",
        default="",
        help="保留旧 canonical 该日期前的历史事件；仅用 mainmap 重建该日期起事件；留空全量",
    )
    args = parser.parse_args()
    start_day = date.fromisoformat(args.start_day) if args.start_day else None
    end_day = date.fromisoformat(args.end_day) if args.end_day else None
    merged, meta = build(start_day, end_day)
    # maintenance 每日重建的安全门：映射品种缺 1m、或旧 canonical 的品种本次无映射
    # 时拒绝写盘（旧 validated/meta 原样保留），避免全量重建把既有事件静默删掉。
    missing_1m = list(meta["audit"]["symbols_missing_1m"])
    if missing_1m:
        print(f"[拒绝写盘原因] 映射品种缺少 1m 历史：{missing_1m}")
    previous: dict[str, list[dict[str, Any]]] = {}
    previous_path = DATA_ROOT / EVENT_FILE
    if previous_path.exists():
        try:
            loaded = json.loads(previous_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                previous = loaded
        except (OSError, json.JSONDecodeError):
            previous = {}
    history_mismatches: list[dict[str, str]] = []
    if args.preserve_before:
        cutoff = date.fromisoformat(args.preserve_before)
        merged, history_sources, recent_sources = _merge_preserved_history(previous, merged, cutoff)
        merged, dropped_recent = _filter_recent_event_bar_mismatch(merged, cutoff)
        history_audit = _audit_preserved_history_against_1m(merged, cutoff)
        meta["audit"]["history_1m_audit"] = history_audit
        history_mismatches = history_audit["mismatches"]
        if dropped_recent:
            meta["audit"]["recent_events_dropped_bar_mismatch"] = dropped_recent
        recent_sources = {}
        for _symbol, _rows in merged.items():
            for _event in _rows:
                if _event_trading_day(_event) >= cutoff:
                    _source = str(_event.get("source", "?"))
                    recent_sources[_source] = recent_sources.get(_source, 0) + 1
        meta["version"] = "canonical-tdx-history-20261227b"
        meta["history_cutover"] = cutoff.isoformat()
        meta["rule"] = (
            "trading_day < history_cutover: preserved historical TDX-inferred events "
            "(TDX raw daily + TQ daily specific-contract fingerprint; in-window 2022-12-05..2025-12-31 "
            "accepted 1m-confirmed or daily-only TDX L8/L9 switches, non-default unresolved legacy tq_daily retained; "
            "pre-window warmup events 2022-06-10..2022-12-02 are TDX L8 daily-only fingerprint, no 1m available; "
            "events before warmup cutoff are excluded, and only TDX L8/L9 daily bars before 2022-12-05 are kept); "
            "trading_day >= history_cutover: TQ KQ.m main_contract_history switch; "
            "ts = first 1m bar of roll trading day; old_price = previous 1m close; "
            "new_price = first 1m open"
        )
        meta["history_sources"] = history_sources
        meta["recent_sources"] = recent_sources
        meta["coverage"]["events"] = sum(len(rows) for rows in merged.values())
        for symbol, cov in meta["coverage"].get("symbols", {}).items():
            if symbol in merged:
                cov["events"] = len(merged[symbol])
        meta["audit"]["history_events_preserved"] = sum(history_sources.values())
        meta["audit"]["recent_events_mainmap"] = sum(recent_sources.values())
    print(json.dumps({k: v for k, v in meta.items() if k not in {"coverage"}}, ensure_ascii=False, indent=2))
    print(
        "symbols:",
        meta["coverage"]["symbols_with_1m_history"],
        "events:",
        meta["coverage"]["events"],
        "first:",
        meta["coverage"]["first_trading_day"],
        "last:",
        meta["coverage"]["last_trading_day"],
    )
    pruned = sorted(s for s, rows in previous.items() if rows and s not in merged)
    if pruned and not args.allow_prune:
        print(f"[拒绝写盘原因] 旧 canonical 以下品种本次无映射/1m 事件（默认 fail-closed）：{pruned}")
    historical_events = sum(
        1 for rows in previous.values() for event in rows if _event_trading_day(event) < HISTORY_CUTOVER
    )
    if args.apply and not args.preserve_before and not args.allow_full_history_rebuild and historical_events:
        raise SystemExit(
            f"[拒绝写盘] 未提供 --preserve-before：旧 canonical 有 {historical_events} 条历史 TDX 事件，"
            "全量重建会用 TQ mainmap 覆盖历史；请用 --preserve-before 2026-12-10，"
            "确需全量重建请显式加 --allow-full-history-rebuild"
        )
    if history_mismatches:
        print(
            f"[拒绝写盘原因] 历史段保留事件与现有 TDX 1m 标签不一致 {len(history_mismatches)} 条："
            f"{history_mismatches[:5]}"
        )
    if args.apply and (missing_1m or (pruned and not args.allow_prune) or history_mismatches):
        raise SystemExit(
            "canonical 重建存在缺失品种/历史事件与1m不一致；保留旧 validated/meta（缺失品种确认清理请加 --allow-prune）"
        )
    if not args.apply:
        print("DRY-RUN：未写文件（加 --apply 才写入）")
        return 0
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_prefix = "canonical-tdx-history" if args.preserve_before else "canonical-mainmap"
    backup = BACKUP_DIR / f"{backup_prefix}-{stamp}"
    backup.mkdir(parents=True, exist_ok=True)
    for name in (EVENT_FILE, META_FILE):
        source = DATA_ROOT / name
        if source.exists():
            shutil.copy2(source, backup / name)
    event_tmp = DATA_ROOT / f".{EVENT_FILE}.tmp"
    meta_tmp = DATA_ROOT / f".{META_FILE}.tmp"
    event_tmp.write_text(json.dumps(merged, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    meta_tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(event_tmp, DATA_ROOT / EVENT_FILE)
    os.replace(meta_tmp, DATA_ROOT / META_FILE)
    print(f"已写入 {DATA_ROOT / EVENT_FILE} / {DATA_ROOT / META_FILE}；备份 {backup}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
