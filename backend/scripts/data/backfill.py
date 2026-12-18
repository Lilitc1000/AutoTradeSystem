#!/usr/bin/env python3
"""补缺脚本：校验数据新鲜度 → 只拉缺的品种/周期（不重拿已最新的）。

替代每日全量重拉——实时落盘 + 增量合并已保证大部分数据正确，定时任务
只需查缺补漏，大幅减少 TQSDK 请求数（避开限流）。

用法：
    python3 scripts/data/backfill.py                    # 自动检测缺口并补齐
    python3 scripts/data/backfill.py --dry-run          # 只列缺口，不拉取
    python3 scripts/data/backfill.py --target-day 2026-11-06  # 显式指定目标交易日
    python3 scripts/data/backfill.py --allow-stale-target     # 节假日/临时停更显式授权

F-90：自动推算的目标日若低于日历最近已完成交易日（本地 1m 停更），默认 fail-closed
（exit 1，不进入补缺、不打印“无缺口”）；只有显式 `--allow-stale-target` 或
`BACKFILL_ALLOW_STALE_TARGET=1` 才允许继续，且必须打印醒目告警。
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import fetch_exhq  # 交易日归属唯一真相源（_trading_day_of）
import tq_day_backfill

from futures_trading.common.instrument_registry import (
    NO_SOURCE_SYMBOLS as NO_SOURCE,
)
from futures_trading.common.instrument_registry import (
    known_symbols,
)
from futures_trading.common.trading_calendar import (
    TradingCalendarError,
    is_trading_day,
    latest_completed_trading_day,
)

ROOT = Path("/workspace/backend/data/bars")
SECONDARY_ROOT = ROOT.parent / "bars_l7"

# 显式覆盖本地 1m 停更/节假日场景的环境开关（默认不启用，必须醒目告警）
STALE_TARGET_ENV = "BACKFILL_ALLOW_STALE_TARGET"


def _env_flag(name: str) -> bool:
    """解析布尔环境开关（1/true/yes/on 视为启用）。"""
    return os.getenv(name, "").strip().lower() in {"1", "true", "yes", "on"}


def _latest_1m_ts() -> pd.Timestamp | None:
    """全部 1m 文件中的最大 ts（tq_stream 实时写、覆盖当前交易日）。

    不能只按 mtime 取最近 3 个文件：16:30 时实时写盘顺序、历史遗留文件或
    容器内复制都可能让 mtime 与数据新旧不一致，导致取到旧文件、目标日回退，
    进而把“今日未补”误判成最新（F-90 假成功）。以文件内部 ts 的最大值为准，
    必须扫描全部 `data/bars/1m/*.parquet`。
    """
    latest_ts: pd.Timestamp | None = None
    for f in (ROOT / "1m").glob("*.parquet"):
        try:
            df = pd.read_parquet(f, columns=["ts"])
        except Exception:  # noqa: BLE001 - 单个 parquet 读取失败跳过，继续扫描其它文件
            continue
        if df.empty:
            continue
        t = pd.to_datetime(df["ts"], errors="coerce").max()
        if pd.isna(t):
            continue
        ts = pd.Timestamp(t)
        latest_ts = ts if latest_ts is None or ts > latest_ts else latest_ts
    return latest_ts


def _calendar_trading_day(now: datetime | None = None) -> str:
    """日历口径的最近已完成交易日（周末/法定节假日均由交易日历判定）。

    `_latest_trading_day` 若因本地 1m 停更回退到更早日期，main 用本函数作为
    fail-closed 基准（数据源临时停更才允许显式 override）。
    """
    return str(latest_completed_trading_day(now))


def _latest_trading_day(now: datetime | None = None) -> str:
    """最新**已完成**交易日（显式传给 fetch_exhq --target-day）。

    - 自然日基准：交易日历最近已完成交易日（凌晨/周末/节假日自动回退）。
    - 与 1m 数据推算取 min：数据还没到（停更/未拉）时不把未来日期误判为缺口。
      1m 最新 ts 若在 21:00 后归属下一交易日；凌晨归属上一交易日（周五夜盘
      跨零点）；日盘归属当天。
    - 不用 day 层自身 max（自我循环：日线缺"今天"时阈值也停在昨天）。
    - 绝不让返回值 > 自然日今天：周末/凌晨推算出的次一交易日不能当目标日（F-90）。
    - 返回值可能低于 `_calendar_trading_day`（本地 1m 停更）——main 必须据此
      fail-closed，不能把回退后的目标日当成“已最新”（F-90 假成功）。
    """
    moment = now or datetime.now()
    natural = pd.Timestamp(latest_completed_trading_day(moment))

    latest_ts = _latest_1m_ts()
    if latest_ts is None:
        return str(natural.date())
    # 交易日归属统一用 fetch_exhq._trading_day_of（夜盘 21:00+ 归下一交易日、
    # 凌晨归其自然交易日/下一交易日），避免与缺口检测口径分叉。
    data_day = fetch_exhq._trading_day_of(latest_ts)  # noqa: SLF001 - 复用 fetch_exhq 交易日口径
    return str(min(natural, data_day).date())


def _fresh_thresholds(target_day: str | None = None) -> dict[str, str]:
    """每个周期的'最新'阈值（bar ts 是时段起点——大周期按起点语义）。"""
    d = target_day or _latest_trading_day()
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


def _covers_target(ts: pd.Series, interval: str, target: pd.Timestamp) -> bool:
    """目标日是否有数据——不能只看 max。

    未来占位日（day=11-09）会把 max 抬高，让 11-06 的真实缺口被误判为"已最新"
    （F-90）。day 要求目标自然日存在；1m 按 `fetch_exhq._trading_day_of` 归属
    交易日（与 find_secondary_gaps 同一口径），且只认**日盘** bar 覆盖到 14:55——
    目标日当晚 21:00+ 夜盘属下一交易日，不能抬高 max；跨零点凌晨 bar 虽属同一
    交易日，也不是日盘收盘，不参与覆盖判断。
    """
    ts = pd.to_datetime(pd.Series(ts)).dropna()
    if interval == "day":
        return bool((ts.dt.normalize() == target).any())
    # 目标日窗口最早只可能来自前一交易日晚上（跨周末最多 3 个自然日），先按自然日
    # 剪掉长历史再逐行判交易日归属，避免对整份 1m 历史做 Python map。
    recent = ts[ts.dt.normalize() >= target - pd.Timedelta(days=4)]
    trading_day = recent.map(fetch_exhq._trading_day_of)  # noqa: SLF001 - 复用 fetch_exhq 交易日口径
    day_bars = recent[(trading_day == target) & (recent.dt.hour >= 8) & (recent.dt.hour < 21)]
    return not day_bars.empty and bool(day_bars.max() >= target + pd.Timedelta(hours=14, minutes=55))


def _missing_symbols(interval: str, target: pd.Timestamp) -> list[str]:
    """某周期在目标交易日缺失的品种列表（文件不存在/读取失败/覆盖不足）。"""
    missing: list[str] = []
    for sym in known_symbols():
        if sym.upper() in NO_SOURCE:
            continue  # ExHq/tqsdk 均无行情的稻谷麦类
        p = ROOT / interval / f"{sym}.parquet"
        if not p.exists():
            missing.append(sym)
            continue
        try:
            df = pd.read_parquet(p)
        except Exception:  # noqa: BLE001 - 单个 parquet 读取失败按缺失处理，继续检查下个品种
            missing.append(sym)
            continue
        if df.empty or not _covers_target(df["ts"], interval, target):
            missing.append(sym)
    return missing


def find_gaps(target_day: str | None = None) -> dict[str, list[str]]:
    """返回 {周期: [缺失品种...]}——仅检查 1m 和 day，其余周期由 build_intervals 本地生成。"""
    gaps: dict[str, list[str]] = {}
    thresholds = _fresh_thresholds(target_day)
    # 仅检查 day 和 1m，其余周期由 1m 本地聚合生成
    for iv in ["day", "1m"]:
        thresh = thresholds.get(iv)
        if thresh is None:
            continue
        missing = _missing_symbols(iv, pd.Timestamp(thresh).normalize())
        if missing:
            gaps[iv] = missing
    return gaps


def find_day_gaps(target_day: str | None = None) -> list[str]:
    """仅查目标交易日 day 缺口（ExHq 后 TQ 定向回退使用，避免重扫 1m 大文件）。"""
    target = pd.Timestamp(_fresh_thresholds(target_day)["day"]).normalize()
    return _missing_symbols("day", target)


def run_tq_day_fallback(
    target_day: str,
    *,
    symbols: list[str] | None = None,
    **kwargs: Any,
) -> dict[str, int]:
    """ExHq 批量完成后对仍缺目标日 day 的品种走有界 TQ 定向补拉。

    失败/超限只记 deferred 日志，不改变 ExHq 失败语义、不阻断 backfill 退出；
    残留缺口由 verify_data 报告（不假绿）。
    """

    def _run() -> dict[str, int]:
        missing = list(symbols) if symbols is not None else find_day_gaps(target_day)
        if not missing:
            return {}
        print(f"[TQ day] 目标日 {target_day} 仍缺 day {len(missing)} 个 → TQ 定向补拉（有界）", flush=True)
        counts = tq_day_backfill.run(missing, pd.Timestamp(target_day).date(), **kwargs)
        print(f"[TQ day] 完成：{counts}", flush=True)
        return counts

    ok, payload = tq_day_backfill.safe_call(_run)
    if ok:
        return payload
    print(f"[TQ day] 回退异常（deferred，待下次维护）：{type(payload).__name__}", flush=True)
    return {"deferred": len(symbols) if symbols is not None else 1, "error": 1}


def _run_tq_day_fallback_only(target_day: str | None) -> int:
    """CLI 子命令：仅复查仍缺目标日 day 的品种并做有界 TQ 回退（不跑 ExHq）。"""
    if not target_day:
        print("[错误] --tq-day-fallback-only 需要 --target-day", flush=True)
        return 2
    try:
        requested = pd.Timestamp(target_day).date()
    except (ValueError, TypeError):
        print(f"[错误] 非法目标交易日 {target_day!r}（应为 YYYY-MM-DD）", flush=True)
        return 2
    today = datetime.now().date()
    if requested > today:
        print(f"[错误] 目标交易日 {requested} 晚于今天 {today}，拒绝补缺", flush=True)
        return 1
    try:
        if not is_trading_day(requested):
            print(f"[错误] {requested} 不是交易日，拒绝补缺", flush=True)
            return 2
    except TradingCalendarError as exc:
        print(f"[错误] 交易日历不可用：{exc}", flush=True)
        return 1
    target_text = str(requested)
    print(f"[TQ day] 仅回退模式 目标交易日 {target_text}", flush=True)
    counts = run_tq_day_fallback(target_text)
    if counts.get("error") or int(counts.get("deferred", 0)) > 0:
        print(f"[TQ day] 仅回退模式未全部完成（deferred/error）：{counts}", flush=True)
        return 1
    return 0


def _trading_day_ts(symbol: str, root: Path, target: pd.Timestamp) -> set[pd.Timestamp] | None:
    """读取 symbol 的 1m 时间戳中归属 target 交易日的集合。

    文件缺失/读取失败返回 None（不可判定）；文件存在但无 bar 返回空集合。
    """
    path = root / "1m" / f"{symbol}.parquet"
    if not path.exists():
        return None
    try:
        df = pd.read_parquet(path, columns=["ts"])
    except Exception:  # noqa: BLE001 - 单个 parquet 读取失败返回不可判定，由调用方决定
        return None
    if df.empty:
        return set()
    ts = pd.to_datetime(df["ts"])
    return {t for t in ts if fetch_exhq._trading_day_of(t) == target}  # noqa: SLF001 - 复用 fetch_exhq 交易日口径


def find_secondary_gaps(target_day: str | None = None) -> list[str]:
    """次主连 L7 的 1m 完整性检查（与 L8 分开，避免漏补）。

    以 L8 同一交易日的 1m ts 集合为基准：只有 L8 存在而 L7 缺失才报缺口。
    交易日归属统一用 `fetch_exhq._trading_day_of`（21:00 后归下一工作日、周末凌晨
    归周一），因此 target=11-06 不要求 11-07 凌晨（它属于 11-09），而 target=11-09
    才把 11-07 凌晨纳入（F-91 修正）。

    L7 文件缺失/读取失败直接报；L8 无基准（文件缺失或该交易日无 bar）不报，避免
    "合法无夜盘/源本无数据"误报。
    """
    target = pd.Timestamp(_fresh_thresholds(target_day)["1m"]).normalize()
    missing: list[str] = []
    for symbol in known_symbols():
        if symbol.upper() in NO_SOURCE:
            continue
        l7_ts = _trading_day_ts(symbol, SECONDARY_ROOT, target)
        if l7_ts is None:
            missing.append(symbol)
            continue
        l8_ts = _trading_day_ts(symbol, ROOT, target)
        if not l8_ts:
            continue  # 无基准：主层缺失或该交易日无 bar，不据此判 L7 缺口
        if l8_ts - l7_ts:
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
            except Exception:  # noqa: BLE001 - 读取持仓量失败按 0 计分，不影响主力选择
                pass
        scored.append((s, oi))
    scored.sort(key=lambda x: x[1], reverse=True)
    return [s for s, _ in scored]


def main() -> int:
    parser = argparse.ArgumentParser(description="补缺：只拉未到最新的品种/周期")
    parser.add_argument("--dry-run", action="store_true", help="只列缺口，不拉取")
    parser.add_argument("--with-secondary", action="store_true", help="同时补次主连 L7")
    parser.add_argument(
        "--target-day",
        default=None,
        help="显式目标交易日（YYYY-MM-DD）；缺省按本地日历与最新 1m 推算",
    )
    parser.add_argument(
        "--allow-stale-target",
        action="store_true",
        help=(
            "允许自动推算目标日低于日历最近完成日（仅限数据源临时停更/本地落盘延迟；"
            f"等价环境变量 {STALE_TARGET_ENV}=1；会打印醒目告警）"
        ),
    )
    parser.add_argument(
        "--tq-day-fallback-only",
        action="store_true",
        help="仅对仍缺目标交易日 day 的品种执行有界 TQ 定向回退后退出（maintenance roll_map 刷新后调用）",
    )
    args = parser.parse_args()
    if args.tq_day_fallback_only:
        return _run_tq_day_fallback_only(args.target_day)

    override_note = ""
    moment = datetime.now()
    today = moment.date()
    try:
        if args.target_day:
            try:
                requested = pd.Timestamp(args.target_day).date()
            except (ValueError, TypeError):
                print(f"[错误] 非法目标交易日 {args.target_day!r}（应为 YYYY-MM-DD）", flush=True)
                return 2
            if requested > today:
                # 先判未来（不依赖日历覆盖范围），保持原有未来日期 guard
                print(f"[错误] 目标交易日 {requested} 晚于今天 {today}，拒绝补缺", flush=True)
                return 1
            if not is_trading_day(requested):
                print(
                    f"[错误] {requested} 不是交易日（周末/法定节假日），拒绝补缺",
                    flush=True,
                )
                return 2
            target_day = str(requested)
        else:
            target_day = _latest_trading_day(moment)
            expected_day = _calendar_trading_day(moment)
            if target_day < expected_day:
                # 本地 1m 停更一天 → 目标日回退；默认 fail-closed，不能对旧日期报“无缺口”（F-90）
                if not (args.allow_stale_target or _env_flag(STALE_TARGET_ENV)):
                    print(
                        f"[错误] 本地 1m 推算的目标交易日 {target_day} 低于日历最近已完成交易日 "
                        f"{expected_day}，疑似数据停更；默认拒绝补缺（fail-closed）。"
                        "如为数据源临时停更或本地落盘延迟，显式使用 --allow-stale-target 或"
                        f" {STALE_TARGET_ENV}=1 覆盖（节假日已由交易日历识别，无需覆盖）。",
                        flush=True,
                    )
                    return 1
                override_note = f"⚠ 目标交易日已按显式授权回退（{target_day} < 日历 {expected_day}）"
                print(
                    f"[补缺] {override_note}，已按显式授权继续"
                    "（仅限数据源临时停更/本地落盘延迟，需人工确认数据完整性）",
                    flush=True,
                )
        if pd.Timestamp(target_day).date() > today:
            # 目标日绝不能落到未来（占位日/凌晨误推会写未来日期，F-90）
            print(f"[错误] 目标交易日 {target_day} 晚于今天 {today}，拒绝补缺", flush=True)
            return 1
    except TradingCalendarError as exc:
        # 无缓存且刷新失败/日期越界 → fail-closed，绝不退化成仅周末判断
        print(f"[错误] 交易日历不可用：{exc}", flush=True)
        return 1
    print(f"[补缺] 目标交易日 {target_day}", flush=True)

    gaps = find_gaps(target_day)
    if args.with_secondary:
        secondary_missing = find_secondary_gaps(target_day)
        if secondary_missing:
            gaps["1m"] = sorted(set(gaps.get("1m", [])) | set(secondary_missing))
            print(f"[次主连] L7 1m 缺口 {len(secondary_missing)} 个")
    total_missing = sum(len(v) for v in gaps.values())
    print(f"[补缺] 检测到 {total_missing} 个品种/周期缺口：")
    for iv, syms in gaps.items():
        print(f"  {iv}: {len(syms)} 个 → {','.join(syms[:12])}{'...' if len(syms) > 12 else ''}")

    if total_missing == 0:
        suffix = f"；{override_note}" if override_note else ""
        # 回退目标日时不能只说“全部最新”——maintenance 只落最后几行日志（F-90）
        print(f"[补缺] 目标交易日 {target_day} 无缺口 ✅{suffix}", flush=True)
        return 0
    if args.dry_run:
        if override_note:
            print(f"[补缺] dry-run 结束：{override_note}", flush=True)
        return 0

    # 仅补 day + 1m，其余周期由 build_intervals.py 从 1m 本地聚合生成
    failed_batches = 0
    written_total = 0
    missed_total = 0
    iv_order = [iv for iv in ["day", "1m"] if iv in gaps]
    # 1m 单交易日最多约 555 根（金银/原油夜盘 21:00–02:30）；ExHq 按自然时间连续
    # 返回，target 日之后还可能带出次一交易日夜盘早段约 330 根，故分页取数至少要
    # 覆盖 555+330=885 根，700 会在分页阶段截掉 target 日开盘段（F-92）。取 1200
    # 留余量；day 仍只取 3 根（目标日模式由 fetch_exhq 提升到其日线下限）。
    max_bars_map = {"day": 3, "1m": 1200}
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
                "--only-today",  # 仅拉取目标交易日
                "--target-day",
                target_day,  # 显式目标日：day 不得用源 max（F-90）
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
    # ExHq 批量完成后，对仍缺目标交易日 day 的品种做有界 TQ 定向回退（不写 1m）。
    run_tq_day_fallback(target_day)
    print(
        f"[补缺] 完成：写入 {written_total}，未取到 {missed_total}"
        f"（共 {total_missing} 个组合）；未取到的由下次维护重试" + (f"；{override_note}" if override_note else ""),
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
