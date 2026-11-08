#!/usr/bin/env python3
"""补缺脚本：校验数据新鲜度 → 只拉缺的品种/周期（不重拿已最新的）。

替代每日全量重拉——实时落盘 + 增量合并已保证大部分数据正确，定时任务
只需查缺补漏，大幅减少 TQSDK 请求数（避开限流）。

用法：
    python3 scripts/data/backfill.py            # 自动检测缺口并补齐
    python3 scripts/data/backfill.py --dry-run  # 只列缺口，不拉取
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from futures_trading.common.instrument_registry import known_symbols  # noqa: E402

ROOT = Path("/workspace/backend/data/bars")
SECONDARY_ROOT = ROOT.parent / "bars_l7"

# ExHq 无行情的品种（稻谷麦类，市场几乎无成交，tqsdk 亦无）——缺口检测直接排除，
# 避免每天出现在"补缺失败"清单里
NO_SOURCE = {"JR", "LR", "PM", "RI", "WH"}

def _latest_trading_day() -> str:
    """最新交易日基准 = min(自然日推算, day 数据不超过未来的最大日期)。

    - 自然日推算：周末往前推到周五（TQSDK day 序列的占位 bar 是未来日期，
      不能用数据 max 当基准——会把全部品种误判为缺）
    - 与数据取 min：数据还没到（节假日/未拉）时不把未来日期误判为缺口
    """
    from datetime import datetime, timedelta

    natural = datetime.now().date()
    while natural.weekday() >= 5:
        natural -= timedelta(days=1)
    # 最新交易日从 1m 层取（tq_stream 实时写、覆盖当前交易日）——不能用 day 层
    # 自身 max（自我循环：日线缺"今天"时阈值也停在昨天，永远检不出缺口，
    # 2026-10-29 实证日线滞留 10-28）。夜盘 21:00+ 归属次一交易日（与
    # market.py 形成中日 K 同规则，周五跳周末）。
    files = sorted((ROOT / "1m").glob("*.parquet"), key=lambda p: p.stat().st_mtime, reverse=True)[:3]
    latest_ts = None
    for f in files:
        try:
            df = pd.read_parquet(f, columns=["ts"])
            if not df.empty:
                t = pd.to_datetime(df["ts"]).max()
                latest_ts = t if latest_ts is None or t > latest_ts else latest_ts
        except Exception:  # noqa: BLE001 单文件失败跳过
            continue
    if latest_ts is None:
        return str(natural)
    td = latest_ts.normalize() + pd.Timedelta(days=1 if latest_ts.hour >= 21 else 0)
    if td.weekday() == 5:  # 周五夜盘 → 周一
        td += pd.Timedelta(days=2)
    elif td.weekday() == 6:
        td += pd.Timedelta(days=1)
    return str(min(natural, td.date()))

def _fresh_thresholds() -> dict[str, str]:
    """每个周期的'最新'阈值（bar ts 是时段起点——大周期按起点语义）。"""
    d = _latest_trading_day()
    return {
        "1m": f"{d} 14:55",
        "3m": f"{d} 14:54",
        "5m": f"{d} 14:55",
        "15m": f"{d} 14:45",
        "30m": f"{d} 14:30",
        "60m": f"{d} 14:00",
        "4h": f"{d} 12:00",
        "day": f"{d} 00:00",
    }


def find_gaps() -> dict[str, list[str]]:
    """返回 {周期: [缺失品种...]}——仅检查 1m 和 day，其余周期由 build_intervals 本地生成。"""
    gaps: dict[str, list[str]] = {}
    # 仅检查 day 和 1m，其余周期由 1m 本地聚合生成
    for iv in ["day", "1m"]:
        thresh = _fresh_thresholds().get(iv)
        if thresh is None:
            continue
        t = pd.Timestamp(thresh)
        missing = []
        for sym in known_symbols():
            if sym.upper() in NO_SOURCE:
                continue  # ExHq/tqsdk 均无行情的稻谷麦类
            p = ROOT / iv / f"{sym}.parquet"
            if not p.exists():
                missing.append(sym)
                continue
            try:
                df = pd.read_parquet(p)
            except Exception:
                missing.append(sym)
                continue
            if df.empty or pd.to_datetime(df["ts"]).max() < t:
                missing.append(sym)
        if missing:
            gaps[iv] = missing
    return gaps


def find_secondary_gaps() -> list[str]:
    """次主连 L7 的 1m 鲜度检查（与 L8 分开，避免漏补）。"""
    threshold = pd.Timestamp(_fresh_thresholds()["1m"])
    missing: list[str] = []
    for symbol in known_symbols():
        if symbol.upper() in NO_SOURCE:
            continue
        path = SECONDARY_ROOT / "1m" / f"{symbol}.parquet"
        if not path.exists():
            missing.append(symbol)
            continue
        try:
            df = pd.read_parquet(path, columns=["ts"])
            if df.empty or pd.to_datetime(df["ts"]).max() < threshold:
                missing.append(symbol)
        except Exception:  # noqa: BLE001
            missing.append(symbol)
    return missing


def _majority_first(symbols: list[str]) -> list[str]:
    """按 day 最近 5 日持仓量均值降序（主力优先——额度紧张时先拿核心）。"""
    root = ROOT / "day"
    scored: list[tuple[str, float]] = []
    for s in symbols:
        oi = 0.0
        p = root / f"{s}.parquet"
        if p.exists():
            try:
                df = pd.read_parquet(p)
                if not df.empty and "open_interest" in df.columns:
                    recent = df.sort_values("ts").tail(5)
                    oi = float(recent["open_interest"].mean() or 0)
            except Exception:  # noqa: BLE001
                pass
        scored.append((s, oi))
    scored.sort(key=lambda x: x[1], reverse=True)
    return [s for s, _ in scored]


def main() -> int:
    parser = argparse.ArgumentParser(description="补缺：只拉未到最新的品种/周期")
    parser.add_argument("--dry-run", action="store_true", help="只列缺口，不拉取")
    parser.add_argument("--with-secondary", action="store_true", help="同时补次主连 L7")
    args = parser.parse_args()

    gaps = find_gaps()
    if args.with_secondary:
        secondary_missing = find_secondary_gaps()
        if secondary_missing:
            gaps["1m"] = sorted(set(gaps.get("1m", [])) | set(secondary_missing))
            print(f"[次主连] L7 1m 缺口 {len(secondary_missing)} 个")
    total_missing = sum(len(v) for v in gaps.values())
    print(f"[补缺] 检测到 {total_missing} 个品种/周期缺口：")
    for iv, syms in gaps.items():
        print(f"  {iv}: {len(syms)} 个 → {','.join(syms[:12])}{'...' if len(syms) > 12 else ''}")

    if total_missing == 0:
        print("[补缺] 无缺口，全部最新 ✅")
        return 0
    if args.dry_run:
        return 0

    # 仅补 day + 1m，其余周期由 build_intervals.py 从 1m 本地聚合生成
    failed_batches = 0
    written_total = 0
    missed_total = 0
    iv_order = [iv for iv in ["day", "1m"] if iv in gaps]
    # 1m 单交易日最多约 555 根（金银/原油夜盘 21:00–02:30），400 会丢最早夜盘（F-91）
    max_bars_map = {"day": 3, "1m": 700}
    for iv in iv_order:
        syms = _majority_first(gaps[iv])
        if not syms:
            continue
        # 分批 30（降速率峰值）
        for i in range(0, len(syms), 30):
            batch = syms[i : i + 30]
            cmd = [
                "python3",
                "scripts/data/fetch_exhq.py",  # 通达信扩展行情——匿名无配额（2026-10-27 起 tqsdk 退役）
                "--symbols",
                ",".join(batch),
                "--intervals",
                iv,
                "--max-bars",
                str(max_bars_map.get(iv, 500)),
                "--only-today",  # 仅拉取最新交易日
            ]
            if args.with_secondary:
                cmd.append("--with-secondary")
            print(f"[补缺] {iv}: {batch[0]}~{batch[-1]}（{len(batch)} 个）", flush=True)
            try:
                r = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    timeout=1800,
                    cwd=Path(__file__).resolve().parents[2],
                )
            except subprocess.TimeoutExpired:
                # 单批超时不能中止后续批次（F-81）：计入失败，最终 exit 非 0 让 maintenance 记 FAIL
                failed_batches += 1
                print("    [超时] 子进程 1800s 未返回，跳过本批次", flush=True)
                continue
            # 解析子进程的真实写入/未取到计数（"[完成] ExHq 写入 N 个组合，未取到 M 个"）
            # ——退出码 0 不代表取到数据（2026-10-29 ExHq 夜间无数据时 162/162 假成功教训）
            written = missed = 0
            m = re.search(r"写入 (\d+) 个组合，未取到 (\d+)", r.stdout or "")
            if m:
                written, missed = int(m.group(1)), int(m.group(2))
            written_total += written
            missed_total += missed
            print(f"    [批次] 写入 {written}，未取到 {missed}", flush=True)
            if r.returncode != 0:
                # 失败必须可见——今天静默失败排查耗时过久
                err = (r.stderr or "").strip().splitlines()[-3:]
                for line in err:
                    print(f"    [stderr] {line}", flush=True)
                print(f"    [子进程退出码] {r.returncode}", flush=True)
                failed_batches += 1
    print(
        f"[补缺] 完成：写入 {written_total}，未取到 {missed_total}"
        f"（共 {total_missing} 个组合）；未取到的由下次维护重试",
        flush=True,
    )
    if failed_batches:
        # 任一子进程失败都必须让 maintenance 记 FAIL——不能只看"写入数"掩盖退出码
        print(f"[补缺] 失败批次 {failed_batches} 个", flush=True)
        return 1
    if total_missing and written_total == 0 and missed_total >= 5:
        print("[补缺] ⚠ 全部未取到——数据源可能不可用（夜间停服/限流）", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
