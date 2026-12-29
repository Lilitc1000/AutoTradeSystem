#!/usr/bin/env python3
"""用 TQ K 线修复最近一段 1m 的来源混用 / tick / 缺失，并重建派生周期。

背景：TDX/ExHq 回补与 TQ 实时流曾按到达顺序覆盖同一 ts，导致最近 1m/5m/30m
在同一天内交替出现 source=tq 与 source=tdx/legacy；同时 TQ 断线/迟到 final
留下的 tick 暂行行会让 repair_worker 反复 NEEDS_REBUILD。本脚本把指定的
交易日窗口重建为**纯 TQ 段**：

- 拉取 TQ KQ.m 1m（最多 10000 根；只取已收盘且落在 ``--start-day`` 起的交易日）；
- 合约/序列由 ``main_contract_history`` 映射到具体合约（不用 KQ.m 标签落盘）；
- 删除本地 1m 中该交易日起的旧行（tq/tdx/legacy/tick 都清掉），写入 TQ 权威行；
- 备份 1m 与派生周期后，以首根新 TQ bar 为 ``replace_start`` 调
  ``build_intervals.build_symbol`` 重建 3m/5m/15m/30m/60m/4h；
- 输出 manifest（每品种边界/条数/错误），失败品种 fail-closed 不改。

边界：只修最近窗口，不替代历史 TDX L8 数据修复；``--start-day`` 必须早于
TQ Kline 10000 根覆盖起点，否则该品种跳过并报 ``tq_window_short``。
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import sys
import time
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import build_intervals

from futures_trading.common.contract_key import contract_key
from futures_trading.common.errors import ValidationError
from futures_trading.common.instrument import is_contract_of
from futures_trading.common.instrument_registry import NO_SOURCE_SYMBOLS, get_instrument, known_symbols
from futures_trading.common.trading_calendar import trading_day_of
from futures_trading.processes.tq_bar_format import _to_beijing
from futures_trading.processes.tq_stream import _load_credentials
from futures_trading.trading.infrastructure.market_data.contract_chain import MainContractMap, load_contract_map
from futures_trading.trading.infrastructure.market_data.parquet_store import (
    BAR_COLUMNS,
    DATA_ROOT,
    load_bars_df,
)

logger = logging.getLogger("repair_tq_recent")

TQ_KLINE_MAX_LENGTH = 10_000
TQ_WAIT_TIMEOUT_SECONDS = 20.0
DERIVED_INTERVALS = ("3m", "5m", "15m", "30m", "60m", "4h")


def tq_symbol(symbol: str) -> str:
    """品种 → TQ 主力连续取数代码（只用于取数，不落盘）。"""
    return f"KQ.m@{get_instrument(symbol).exchange.value}.{symbol}"


def _contract_map() -> MainContractMap:
    """读取主映射；缺失/损坏时 fail-closed（不让 KQ.m 标签落盘）。"""
    return load_contract_map(DATA_ROOT / "main_contract_history.json")


def find_non_tq_symbols(symbols: list[str], start_day: date, data_root: Path = DATA_ROOT) -> list[str]:
    """扫描本地 1m：返回最近窗口（trading_day>=start_day）仍含非 tq 行的品种。

    供 maintenance/调度做低成本前置过滤：纯 TQ 品种不拉 TQ K 线；只有
    tick/tdx/legacy/缺 source 等残留才进入 repair。读取失败按无可修跳过。
    """
    out: list[str] = []
    for symbol in symbols:
        path = data_root / "bars" / "1m" / f"{symbol}.parquet"
        if not path.exists():
            continue
        try:
            df = pd.read_parquet(path, columns=["ts", "source"])
        except (OSError, ValueError, KeyError):
            continue
        if df.empty:
            continue
        ts = pd.to_datetime(df["ts"])
        eve = (ts.dt.hour >= 21).astype(int).astype(str)
        keys = ts.dt.strftime("%Y-%m-%d") + "|" + eve
        td_by: dict[str, date] = {}
        for key in pd.unique(keys):
            day_text, flag = str(key).split("|")
            try:
                td_by[str(key)] = trading_day_of(
                    datetime.fromisoformat(day_text) + timedelta(hours=21 if flag == "1" else 9)
                )
            except (TypeError, ValueError, RuntimeError):
                continue
        td = keys.map(td_by)
        sources = df["source"].where(df["source"].notna(), "legacy").astype(str).str.lower()
        window = td.map(lambda d: d is not None and d >= start_day)
        if bool((window & (sources != "tq")).any()):
            out.append(symbol)
    return out


def _ts_naive(series: pd.Series) -> pd.Series:
    """TQ ns 纪元 → 北京时间 naive Timestamp Series。"""
    stamps = series.map(_to_beijing)
    out = pd.to_datetime(stamps)
    if getattr(out.dt, "tz", None) is not None:
        out = out.dt.tz_localize(None)
    return out


def build_tq_window(
    frame: pd.DataFrame | None,
    symbol: str,
    contract_map: MainContractMap,
    *,
    start_day: date,
    now: datetime,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    """TQ 1m DataFrame → 从 start_day 起的纯 TQ 1m 行（DROP 未收盘末根/非法行）。

    Returns (frame, stats)；frame 为空表示无可用数据。contract 映射缺失的行
    fail-closed 丢弃并计入 ``missing_contract``；首根 trading day > start_day
    计入 ``window_short``，调用方应跳过该品种。
    """
    cols = list(BAR_COLUMNS)
    empty = pd.DataFrame(columns=cols)
    stats: dict[str, Any] = {
        "rows": 0,
        "dropped_forming": 0,
        "dropped_invalid": 0,
        "missing_contract": 0,
        "window_short": False,
        "earliest_td": None,
        "latest_ts": None,
    }
    if frame is None or frame.empty or "datetime" not in frame.columns:
        stats["window_short"] = True
        return empty, stats
    work = pd.DataFrame({"ts": _ts_naive(frame["datetime"])})
    work["_row"] = range(len(frame))
    min_td = trading_day_of(work["ts"].min().to_pydatetime()) if len(work) else None
    stats["earliest_td"] = min_td.isoformat() if min_td is not None else None
    if min_td is None or min_td > start_day:
        stats["window_short"] = True
        return empty, stats
    rows: list[dict[str, Any]] = []
    for i, ts in enumerate(work["ts"]):
        source_row = frame.iloc[i]
        if ts.to_pydatetime() + timedelta(minutes=1) > now:
            stats["dropped_forming"] += 1
            continue
        try:
            td = trading_day_of(ts.to_pydatetime())
        except (TypeError, ValueError, RuntimeError):  # TradingCalendarError 是 RuntimeError
            stats["dropped_invalid"] += 1
            continue
        if td < start_day:
            continue
        contract = contract_map.contract_for(symbol, ts.to_pydatetime())
        contract = contract_key(contract) if contract else ""
        if not contract or not is_contract_of(symbol, contract):
            stats["missing_contract"] += 1
            continue
        values: dict[str, float] = {}
        ok = True
        for field in ("open", "high", "low", "close", "volume"):
            raw = source_row.get(field)
            try:
                value = float(raw)
            except (TypeError, ValueError):
                ok = False
                break
            if not pd.notna(value) or value < 0 or (field != "volume" and value <= 0):
                ok = False
                break
            values[field] = value
        if not ok:
            stats["dropped_invalid"] += 1
            continue
        oi_raw = source_row.get("close_oi")
        try:
            oi = float(oi_raw) if oi_raw is not None and pd.notna(oi_raw) else 0.0
        except (TypeError, ValueError):
            oi = 0.0
        rows.append(
            {
                "symbol": symbol,
                "interval_minutes": 1,
                "ts": ts.to_pydatetime(),
                "open": values["open"],
                "high": values["high"],
                "low": values["low"],
                "close": values["close"],
                "volume": values["volume"],
                "open_interest": oi,
                "series": contract,
                "contract": contract,
                "source": "tq",
            }
        )
    if not rows:
        return empty, stats
    out = pd.DataFrame(rows, columns=cols).sort_values("ts").drop_duplicates("ts", keep="last").reset_index(drop=True)
    stats["rows"] = len(out)
    stats["first_ts"] = out["ts"].iloc[0].isoformat()
    stats["latest_ts"] = out["ts"].iloc[-1].isoformat()
    return out, stats


def merge_repaired_1m(existing: pd.DataFrame | None, fresh: pd.DataFrame, *, start_day: date) -> pd.DataFrame:
    """丢弃 existing 中 trading_day>=start_day 且 ts<=fresh 最新的行，拼入纯 TQ fresh。

    保留 fresh 最新 ts 之后的既有行：修复运行期间 tq_stream 可能已写入更新的
    实时 bar（尤其在夜盘），不能因脚本启动时的快照把它们删掉；只回退到 fresh
    覆盖到的边界。
    """
    cols = list(BAR_COLUMNS)
    if existing is None or existing.empty:
        return fresh.reindex(columns=cols).reset_index(drop=True)
    keep = existing.copy()
    keep["ts"] = pd.to_datetime(keep["ts"])
    fresh_max = pd.Timestamp(fresh["ts"].max()) if not fresh.empty else None

    def _keep(value: object) -> bool:
        ts = pd.Timestamp(value)
        if trading_day_of(ts.to_pydatetime()) < start_day:
            return True
        return fresh_max is not None and ts > fresh_max

    mask = keep["ts"].map(_keep)
    kept = keep.loc[mask.to_numpy()].copy()
    for col in cols:
        if col not in kept.columns:
            kept[col] = None
    combined = pd.concat([kept.reindex(columns=cols), fresh.reindex(columns=cols)], ignore_index=True)
    combined["ts"] = pd.to_datetime(combined["ts"])
    return combined.sort_values("ts").drop_duplicates("ts", keep="last").reset_index(drop=True)


def _atomic_write_parquet(frame: pd.DataFrame, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        frame.to_parquet(tmp, index=False)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _backup_files(symbol: str, backup_dir: Path) -> list[str]:
    """备份 1m 与派生文件；返回备份的相对路径列表。"""
    backed: list[str] = []
    for interval in ("1m", *DERIVED_INTERVALS):
        src = DATA_ROOT / "bars" / interval / f"{symbol}.parquet"
        if not src.exists():
            continue
        dst = backup_dir / interval / f"{symbol}.parquet"
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        backed.append(str(dst.relative_to(backup_dir)))
    return backed


def repair_symbol(
    symbol: str,
    tq_frame: pd.DataFrame,
    contract_map: MainContractMap,
    *,
    start_day: date,
    now: datetime,
    backup_dir: Path,
    dry_run: bool = False,
) -> dict[str, Any]:
    """修复单个品种 1m + 派生；返回 manifest record。"""
    fresh, stats = build_tq_window(tq_frame, symbol, contract_map, start_day=start_day, now=now)
    rec: dict[str, Any] = {"symbol": symbol, **stats, "status": "pending", "backup": []}
    if stats.get("window_short"):
        rec["status"] = "skip:tq_window_short"
        return rec
    if fresh.empty:
        rec["status"] = "skip:no_rows"
        return rec
    existing = load_bars_df(symbol, "1m")
    combined = merge_repaired_1m(existing, fresh, start_day=start_day)
    # 自检：窗口内所有行必须为 tq 且 source/contract/series 一致，且无 tick/tdx 混入。
    window = combined[combined["ts"].map(lambda value: trading_day_of(value.to_pydatetime()) >= start_day)]
    bad = window[(window["source"] != "tq") | (window["series"].astype(str) != window["contract"].astype(str))]
    if not bad.empty:
        rec["status"] = "fail:window_not_pure_tq"
        rec["bad_rows"] = int(len(bad))
        return rec
    rec.update({"rows_written": int(len(window)), "older_rows": int(len(combined) - len(window))})
    if dry_run:
        rec["status"] = "dry_run"
        return rec
    rec["backup"] = _backup_files(symbol, backup_dir)
    _atomic_write_parquet(combined, DATA_ROOT / "bars" / "1m" / f"{symbol}.parquet")
    first_ts = pd.Timestamp(fresh["ts"].iloc[0])
    written = int(build_intervals.build_symbol(symbol, replace_start=first_ts))
    rec["derived_written"] = written
    rec["repair_start"] = first_ts.isoformat()
    rec["status"] = "repaired"
    return rec


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="用 TQ 1m 修复最近窗口并重建派生周期")
    parser.add_argument("--start-day", required=True, help="起始交易日 YYYY-MM-DD（该交易日起全部改由 TQ 权威）")
    parser.add_argument("--symbols", default="", help="逗号分隔品种；默认全部（跳过 NO_SOURCE）")
    parser.add_argument(
        "--only-non-tq",
        action="store_true",
        help="仅修复本地最近窗口仍含非 TQ 行（tick/tdx/legacy/缺 source）的品种；纯 TQ 时不连 TQ",
    )
    parser.add_argument("--dry-run", action="store_true", help="只取数/校验，不写文件")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [repair_tq_recent] %(message)s")
    try:
        start_day = date.fromisoformat(args.start_day)
    except ValueError:
        logger.error("非法 --start-day=%r（需要 YYYY-MM-DD）", args.start_day)
        return 2
    if start_day < date(2026, 12, 10):
        logger.error(
            "拒绝修复：--start-day=%s 早于历史/TQ 切分点 2026-12-10；历史 TDX 段不得用 TQ 1m/主映射覆盖",
            start_day,
        )
        return 2
    symbols = [s for s in args.symbols.split(",") if s] or sorted(known_symbols())
    symbols = [s for s in symbols if s.upper() not in NO_SOURCE_SYMBOLS]
    if args.only_non_tq:
        selected = find_non_tq_symbols(symbols, start_day)
        if not selected:
            logger.info("最近窗口（trading_day>=%s）无非 TQ 行，跳过 TQ 回补", start_day)
            return 0
        logger.info("仅修复含非 TQ 行的品种：%s", ",".join(selected))
        symbols = selected
    user, password = _load_credentials()
    if not user or not password:
        logger.error("缺少 TQ 凭证（TQ_USER/TQ_PASS 或 .devcontainer/.env）")
        return 2
    now = datetime.now()
    if start_day > now.date():
        logger.error("start-day %s 晚于今天 %s", start_day, now.date())
        return 2
    backup_dir = DATA_ROOT / "backups" / f"tq-repair-{now:%Y%m%d-%H%M%S}"
    try:
        contract_map = _contract_map()
    except (OSError, ValueError, KeyError, RuntimeError, ValidationError) as exc:
        logger.error("读取主力映射失败，拒绝修复：%s", exc)
        return 2
    from tqsdk import TqApi, TqAuth
    from tqsdk.exceptions import TqTimeoutError

    api = TqApi(auth=TqAuth(user, password))
    records: list[dict[str, Any]] = []
    counts: Counter[str] = Counter()
    try:
        for symbol in symbols:
            try:
                frame = api.get_kline_serial(tq_symbol(symbol), 60, data_length=TQ_KLINE_MAX_LENGTH)
                # get_kline_serial 通常同步返回；仅当首帧仍为空/全 NaN 时才短等，
                # 不要无条件 wait 到 20s（86 品种会拖到半小时）。
                opens = pd.to_numeric(frame.get("open"), errors="coerce") if frame is not None and len(frame) else None
                if frame is None or len(frame) == 0 or opens is None or not bool(opens.notna().any()):
                    wait_update = getattr(api, "wait_update", None)
                    if callable(wait_update):
                        wait_update(deadline=time.time() + TQ_WAIT_TIMEOUT_SECONDS)
                rec = repair_symbol(
                    symbol,
                    frame,
                    contract_map,
                    start_day=start_day,
                    now=datetime.now(),
                    backup_dir=backup_dir,
                    dry_run=args.dry_run,
                )
            except (TqTimeoutError, OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
                rec = {"symbol": symbol, "status": "error", "error": f"{type(exc).__name__}:{str(exc)[:160]}"}
            records.append(rec)
            counts[rec["status"]] += 1
            logger.info("%s %s rows=%s", symbol, rec["status"], rec.get("rows_written", rec.get("rows", 0)))
    finally:
        api.close()
    manifest = {
        "generated_at": datetime.now().isoformat(),
        "start_day": start_day.isoformat(),
        "dry_run": args.dry_run,
        "counts": dict(counts),
        "records": records,
    }
    backup_dir.mkdir(parents=True, exist_ok=True)
    (backup_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    logger.info("完成：%s；manifest=%s", dict(counts), backup_dir / "manifest.json")
    return 0 if not any(key in ("error", "fail:window_not_pure_tq") for key in counts) else 1


if __name__ == "__main__":
    raise SystemExit(main())
