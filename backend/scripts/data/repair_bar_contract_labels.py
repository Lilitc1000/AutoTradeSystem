#!/usr/bin/env python3
"""按主力合约映射修复 1m/派生 K 线的 ``contract`` 标签（默认 dry-run）。

背景（2026-12-11 标签滞后）：
- ``data/main_contract_history.json`` 是按交易日的权威主力映射，但盘后
  backfill/build 在换月首根之前仍可能把 bar 的 ``contract`` 写成旧合约或
  L8 连续码，导致 1m/3m/5m/15m/30m/60m/4h/day 的合约标签滞后于换月事件。
- 本脚本只按**交易日映射**改写 ``contract`` 列，**绝不改 series/source/
  OHLCV**；价格/量不做任何推断。映射缺失的行计 ``blocked`` 并原样保留
  （不猜），不因单日缺失回退到相邻交易日。

安全策略：
1. 默认 dry-run；窗口用 ``--days N``（默认 7）或 ``--start/--end`` 二选一；
   ``--symbols`` 默认全部 ``known_symbols()``，无映射与 NO_SOURCE 品种跳过；
2. ``--apply`` 写前把受影响文件备份到
   ``<data-root>/backups/contract-labels/<ts>/``，写 manifest（sha256、行数、
   每 symbol/day 的 changed/blocked、样本），临时文件 + ``os.replace`` 原子替换；
   写后重读文件核对 ``mismatch_after``（仍有不一致即退出码 3）；apply 后仍有
   映射缺失行（``blocked>0``）即退出码 4——不能用“mismatch=0”掩盖“没映射所以
   没校验”，maintenance 门禁据此 FAIL 并列出 blocked symbol/day；
3. ``--rollback <manifest>`` 复用共享 manifest 回滚（备份/目标 sha256 校验，
   任一失败整体中止，fail-closed）。

用法（容器内 /workspace/backend）：
    # 默认最近 7 天、全部已知品种，dry-run
    PYTHONPATH=src python3 scripts/data/repair_bar_contract_labels.py
    PYTHONPATH=src python3 scripts/data/repair_bar_contract_labels.py \\
        --start 2026-12-07 --end 2026-12-11 \\
        --symbols CF,al,c,SR,ao,CJ,SM,fb,sp
    # 确认影响面后再加 --apply；回滚：
    PYTHONPATH=src python3 scripts/data/repair_bar_contract_labels.py \\
        --rollback data/backups/contract-labels/<ts>/manifest.json

maintenance 每日在 build 之后调用 ``--days 7 --apply``；apply 后仍有
mismatch 或 blocked（当日映射缺失）时维护记 FAIL 并跳过 lifecycle/verify；
dry-run 只报告不失败，便于先确认影响面。

**历史段保护（2026-12-10 起才是 TQ mainmap 权威）**：历史 TDX 段
（<2026-12-10）的换月/合约标签来自 TDX L8/L9+1m，不能用 TQ mainmap 重写。
``--apply`` 且窗口起始早于 2026-12-10 时默认拒绝；仅人工应急可显式加
``--allow-pre-cutover``。maintenance 的最近 7 天窗口正常不会触及历史段。

@stability: oneoff（标签修复；build_intervals 入口修复后由 maintenance 门禁兜底）
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from datetime import date, datetime, time
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq

_BACKEND_DIR = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_BACKEND_DIR / "src"))
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from futures_trading.common.instrument_registry import (  # noqa: E402 - 注入 sys.path 后导入品种注册表，脚本入口先改路径再导入
    NO_SOURCE_SYMBOLS,
    known_symbols,
)
from futures_trading.common.trading_calendar import trading_day_of  # noqa: E402 - 注入 sys.path 后导入交易日历工具，脚本入口先改路径再导入
from futures_trading.trading.infrastructure.market_data.parquet_store import (  # noqa: E402 - 注入 sys.path 后导入 Parquet 存储常量，脚本入口先改路径再导入
    DATA_ROOT,
    normalize_contract_label,
)
from scripts.data.repair_bar_metadata import (  # noqa: E402 - 注入 sys.path 后复用 repair_bar_metadata 辅助函数，先改路径再导入
    _atomic_write_table,
    _compression,
    _write_json,
)
from scripts.repair.manifest_rollback import (  # noqa: E402 - 注入 sys.path 后导入清单回滚工具，脚本入口先改路径再导入
    rollback_manifest,
    sha256_file,
)
from scripts.repair.window_args import (  # noqa: E402 - 注入 sys.path 后导入窗口参数工具，脚本入口先改路径再导入
    add_window_args,
    resolve_intervals,
    resolve_window,
)

MANIFEST_NAME = "manifest.json"
DEFAULT_BACKUP_SUBDIR = Path("backups") / "contract-labels"
DEFAULT_INTERVALS = ("1m", "3m", "5m", "15m", "30m", "60m", "4h", "day", "min1")
DEFAULT_DAYS = 7
SAMPLE_LIMIT = 20
# 2026-12-10 起 TQ mainmap 才是权威；之前历史 TDX 段禁止用 TQ 映射覆盖。
TQ_HISTORY_CUTOVER = date(2026, 12, 10)


def _load_mapping(path: Path) -> dict[str, dict[str, str]]:
    """读取 main_contract_history：{symbol: {trading_day: contract}}。"""
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"{path} 不是 {{symbol: {{day: contract}}}}")
    mapping: dict[str, dict[str, str]] = {}
    for symbol, days in raw.items():
        if not isinstance(days, dict):
            continue
        mapping[str(symbol)] = {str(day): str(contract) for day, contract in days.items() if contract is not None}
    return mapping


class _TradingDayResolver:
    """按 (自然日, 是否 21:00 后) 缓存交易日，避免逐行反复读日历。"""

    def __init__(self) -> None:
        self._cache: dict[tuple[date, bool], date] = {}

    def __call__(self, moment: datetime) -> date:
        key = (moment.date(), moment.hour >= 21)
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        sample = datetime.combine(key[0], time(21, 0) if key[1] else time(9, 0))
        resolved: date = trading_day_of(sample)
        self._cache[key] = resolved
        return resolved


def _iter_files(root: Path, intervals: set[str], symbols: set[str]) -> list[Path]:
    bars_root = root / "bars"
    files: list[Path] = []
    for interval in sorted(intervals):
        interval_dir = bars_root / interval
        if not interval_dir.is_dir():
            continue
        for path in sorted(interval_dir.glob("*.parquet")):
            if path.stem in symbols:
                files.append(path)
    return files


def _repair_table(
    table: pa.Table,
    symbol: str,
    mapping: dict[str, dict[str, str]],
    start: date,
    end: date,
) -> tuple[pa.Table, int, int, dict[str, dict[str, int]], list[list[str]]]:
    """只改窗口内 ``contract`` 列；返回 (新表, changed, blocked, day_stats, 样本)。

    - 窗口按**交易日**闭区间 ``[start, end]`` 判定（夜盘归下一交易日）；
    - 同交易日映射缺失→该行 blocked（不改）；映射存在→统一写映射（小写规范）；
    - 其它列（series/source/OHLCV）原样保留。
    """
    day_stats: dict[str, dict[str, int]] = {}
    samples: list[list[str]] = []
    if "contract" not in table.column_names or "ts" not in table.column_names:
        return table, 0, 0, day_stats, samples

    resolver = _TradingDayResolver()
    ts_values = table.column("ts").to_pylist()
    contract_index = table.schema.get_field_index("contract")
    field = table.schema.field(contract_index)
    contract_values = table.column(contract_index).to_pylist()
    new_values = list(contract_values)
    changed = blocked = 0

    for row, moment in enumerate(ts_values):
        if moment is None:
            continue
        trading_day = resolver(moment)
        if trading_day < start or trading_day > end:
            continue
        day_key = trading_day.isoformat()
        stats = day_stats.setdefault(day_key, {"changed": 0, "blocked": 0})
        target = mapping.get(symbol, {}).get(day_key)
        if target is None:
            stats["blocked"] += 1
            blocked += 1
            continue
        new_label = normalize_contract_label(target)
        old_label = normalize_contract_label(contract_values[row])
        if old_label == new_label:
            continue
        new_values[row] = new_label
        stats["changed"] += 1
        changed += 1
        if len(samples) < SAMPLE_LIMIT:
            samples.append([str(moment), old_label, new_label, day_key])

    if changed == 0:
        return table, 0, blocked, day_stats, samples
    new_table = table.set_column(contract_index, field, pa.array(new_values, type=field.type))
    return new_table, changed, blocked, day_stats, samples


def _mismatch_rows(
    table: pa.Table,
    symbol: str,
    mapping: dict[str, dict[str, str]],
    start: date,
    end: date,
) -> int:
    """窗口内有映射但 contract 仍不等于映射值的行数（blocked 不计）。"""
    if "contract" not in table.column_names or "ts" not in table.column_names:
        return 0
    resolver = _TradingDayResolver()
    mismatched = 0
    for moment, value in zip(
        table.column("ts").to_pylist(),
        table.column("contract").to_pylist(),
        strict=True,
    ):
        if moment is None:
            continue
        trading_day = resolver(moment)
        if trading_day < start or trading_day > end:
            continue
        target = mapping.get(symbol, {}).get(trading_day.isoformat())
        if target is None:
            continue
        if normalize_contract_label(value) != normalize_contract_label(target):
            mismatched += 1
    return mismatched


def _scan_file(
    path: Path,
    mapping: dict[str, dict[str, str]],
    start: date,
    end: date,
) -> tuple[int, int, int, int, dict[str, dict[str, int]], list[list[str]]] | None:
    try:
        table = pq.read_table(path)
    except (OSError, pa.ArrowException) as exc:
        print(f"[跳过] 无法读取 {path}: {exc}", flush=True)
        return None
    repaired, changed, blocked, day_stats, samples = _repair_table(table, path.stem, mapping, start, end)
    mismatch_after = _mismatch_rows(repaired, path.stem, mapping, start, end)
    return table.num_rows, changed, blocked, mismatch_after, day_stats, samples


def _print_day_stats(symbol: str, day_stats: dict[str, dict[str, int]]) -> None:
    for day_key in sorted(day_stats):
        stats = day_stats[day_key]
        print(
            f"  {symbol} {day_key} changed={stats['changed']} blocked={stats['blocked']}",
            flush=True,
        )


def _blocked_details(
    report_files: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """汇总映射缺失（blocked）的 symbol/day/interval 明细。"""
    details: list[dict[str, Any]] = []
    for item in report_files:
        relpath = Path(str(item["relpath"]))
        symbol = relpath.stem
        interval = relpath.parent.name
        for day_key in sorted(item["day_stats"]):
            blocked = int(item["day_stats"][day_key]["blocked"])
            if blocked:
                details.append(
                    {
                        "symbol": symbol,
                        "interval": interval,
                        "day": day_key,
                        "blocked_rows": blocked,
                    }
                )
    return details


def _format_blocked(details: list[dict[str, Any]], limit: int = 8) -> str:
    """按 symbol/day 聚合，供日志一行列出（超出 limit 用“等”收口）。"""
    grouped: dict[tuple[str, str], int] = {}
    for item in details:
        key = (str(item["symbol"]), str(item["day"]))
        grouped[key] = grouped.get(key, 0) + int(item["blocked_rows"])
    labels = [f"{symbol}@{day}({rows}行)" for (symbol, day), rows in sorted(grouped.items())]
    if len(labels) > limit:
        return "，".join(labels[:limit]) + f" 等 {len(labels)} 项"
    return "，".join(labels)


def _print_blocked_error(
    details: list[dict[str, Any]],
    blocked_rows: int,
    *,
    manifest: Path | None,
) -> None:
    suffix = f"；manifest={manifest}" if manifest is not None else ""
    print(
        f"[错误] apply 后仍有 {blocked_rows} 行因当日主力映射缺失未修复（blocked），"
        f"不能当作已校验；symbol/day: {_format_blocked(details)}{suffix}",
        file=sys.stderr,
        flush=True,
    )


def _apply_file(
    path: Path,
    data_root: Path,
    backup_dir: Path,
    mapping: dict[str, dict[str, str]],
    start: date,
    end: date,
) -> dict[str, Any] | None:
    table = pq.read_table(path)
    repaired, changed, blocked, day_stats, samples = _repair_table(table, path.stem, mapping, start, end)
    if changed == 0:
        return None
    relpath = path.relative_to(data_root)
    backup_rel = Path("files") / relpath
    backup_path = backup_dir / backup_rel
    backup_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(path, backup_path)
    sha_before = sha256_file(backup_path)
    _atomic_write_table(repaired, path, _compression(path))
    # 写后重读，确认落盘结果而非只看内存表（写失败/部分写会在这里暴露）。
    written = pq.read_table(path)
    return {
        "relpath": str(relpath),
        "backup": str(backup_rel),
        "changed_rows": changed,
        "blocked_rows": blocked,
        "mismatch_after": _mismatch_rows(written, path.stem, mapping, start, end),
        "total_rows": table.num_rows,
        "sha256_before": sha_before,
        "sha256_after": sha256_file(path),
        "day_stats": day_stats,
        "samples": samples,
    }


def main(argv: list[str] | None = None, today: date | None = None) -> int:
    parser = argparse.ArgumentParser(description="按主力映射修复 K 线 contract 标签（只改 contract；默认 dry-run）")
    add_window_args(
        parser,
        default_days=DEFAULT_DAYS,
        intervals=DEFAULT_INTERVALS,
        backup_subdir=DEFAULT_BACKUP_SUBDIR,
    )
    parser.add_argument(
        "--symbols",
        default="",
        help="逗号分隔品种（默认全部 known_symbols；无映射/NO_SOURCE 跳过）",
    )
    parser.add_argument(
        "--data-root",
        default=str(DATA_ROOT),
        help="数据根目录（默认 backend/data）",
    )
    parser.add_argument(
        "--mapping",
        default="",
        help="主力映射 JSON（默认 <data-root>/main_contract_history.json）",
    )
    parser.add_argument(
        "--allow-pre-cutover",
        action="store_true",
        help="仅人工应急：允许 apply 改动 <2026-12-10 的历史 TDX 合约标签（正常维护不用）",
    )
    args = parser.parse_args(argv)

    if args.rollback is not None:
        if args.apply:
            parser.error("--rollback 不能与 --apply 同时使用")
        return rollback_manifest(args.rollback, dry_run=args.dry_run)
    if args.apply and args.dry_run:
        parser.error("--apply 与 --dry-run 互斥")

    start, end = resolve_window(args, parser, today, default_days=DEFAULT_DAYS)
    if args.apply and start < TQ_HISTORY_CUTOVER and not args.allow_pre_cutover:
        print(
            f"[拒绝] apply 窗口起始 {start} 早于历史/ TQ 切分点 {TQ_HISTORY_CUTOVER}："
            "历史 TDX 段不能用 TQ mainmap 覆盖；请把窗口移到 2026-12-10 起，"
            "确需人工应急请显式加 --allow-pre-cutover",
            flush=True,
        )
        return 2
    intervals = resolve_intervals(args, DEFAULT_INTERVALS)
    data_root = Path(args.data_root)
    mapping_path = Path(args.mapping) if args.mapping else data_root / "main_contract_history.json"
    if not mapping_path.exists():
        print(f"[错误] 缺少主力映射: {mapping_path}", flush=True)
        return 2
    try:
        mapping = _load_mapping(mapping_path)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(f"[错误] 主力映射不可读: {exc}", flush=True)
        return 2

    explicit_symbols = {item.strip() for item in args.symbols.split(",") if item.strip()}
    symbols = set(explicit_symbols) if explicit_symbols else set(known_symbols())
    skipped_no_source = sorted(symbol for symbol in symbols if symbol.upper() in NO_SOURCE_SYMBOLS)
    symbols -= set(skipped_no_source)
    skipped_no_mapping: list[str] = []
    if explicit_symbols:
        missing_symbols = sorted(symbols - set(mapping))
        if missing_symbols:
            print(
                f"[错误] 映射文件无这些品种（不猜测）: {','.join(missing_symbols)}",
                flush=True,
            )
            return 2
    else:
        skipped_no_mapping = sorted(symbol for symbol in symbols if symbol not in mapping)
        symbols -= set(skipped_no_mapping)
    if not symbols:
        print(
            f"[跳过] 无可处理品种（NO_SOURCE={len(skipped_no_source)} "
            f"无映射={len(skipped_no_mapping)}）；未写入任何文件",
            flush=True,
        )
        return 0

    files = _iter_files(data_root, intervals, symbols)
    if not files:
        print(f"[错误] 未找到 Parquet: {data_root / 'bars'}", flush=True)
        return 2

    report_files: list[dict[str, Any]] = []
    totals = {
        "files": 0,
        "changed_files": 0,
        "changed_rows": 0,
        "blocked_rows": 0,
        "mismatch_after": 0,
    }
    changes: list[tuple[Path, dict[str, Any]]] = []
    for path in files:
        scanned = _scan_file(path, mapping, start, end)
        if scanned is None:
            continue
        rows, changed, blocked, mismatch_after, day_stats, samples = scanned
        totals["files"] += 1
        totals["changed_rows"] += changed
        totals["blocked_rows"] += blocked
        totals["mismatch_after"] += mismatch_after
        if changed:
            totals["changed_files"] += 1
        report_files.append(
            {
                "relpath": str(path.relative_to(data_root)),
                "rows": rows,
                "changed_rows": changed,
                "blocked_rows": blocked,
                "mismatch_after": mismatch_after,
                "day_stats": day_stats,
                "samples": samples,
            }
        )
        if day_stats:
            print(
                f"[{path.parent.name}] {path.stem} changed={changed} blocked={blocked}",
                flush=True,
            )
            _print_day_stats(path.stem, day_stats)
        if changed:
            changes.append(
                (
                    path,
                    {
                        "changed_rows": changed,
                        "blocked_rows": blocked,
                        "day_stats": day_stats,
                        "samples": samples,
                    },
                )
            )

    print(
        f"[汇总] files={totals['files']} changed_files={totals['changed_files']} "
        f"changed_rows={totals['changed_rows']} blocked_rows={totals['blocked_rows']} "
        f"mismatch_after={totals['mismatch_after']} "
        f"skipped_no_mapping={len(skipped_no_mapping)} "
        f"skipped_no_source={len(skipped_no_source)}",
        flush=True,
    )
    blocked_details = _blocked_details(report_files)
    if blocked_details:
        # blocked = 当日映射缺失，行原样保留（不猜）；dry-run 只报告，
        # --apply 时必须 fail-closed（不能因 mismatch=0 当作已校验）。
        print(
            f"[警告] {totals['blocked_rows']} 行因当日主力映射缺失未修复（blocked）；"
            f"symbol/day: {_format_blocked(blocked_details)}",
            flush=True,
        )
    if skipped_no_mapping:
        print(f"[跳过] 无主力映射品种: {','.join(skipped_no_mapping)}", flush=True)
    if skipped_no_source:
        print(f"[跳过] NO_SOURCE 品种: {','.join(skipped_no_source)}", flush=True)
    report: dict[str, Any] = {
        "generated_at": datetime.now().isoformat(),
        "apply": bool(args.apply),
        "start": start.isoformat(),
        "end": end.isoformat(),
        "symbols": sorted(symbols),
        "intervals": sorted(intervals),
        "skipped_no_mapping": skipped_no_mapping,
        "skipped_no_source": skipped_no_source,
        "blocked": blocked_details,
        "summary": totals,
        "files": report_files,
    }

    if not args.apply:
        if args.report_json:
            _write_json(Path(args.report_json), report)
            print(
                f"[dry-run] 报告已写入 {args.report_json}；未写入任何 Parquet",
                flush=True,
            )
        else:
            print(
                "[dry-run] 未写入任何文件；确认影响面后加 --apply（写前自动备份 + manifest）",
                flush=True,
            )
        return 0

    if not changes:
        if totals["blocked_rows"]:
            _print_blocked_error(blocked_details, totals["blocked_rows"], manifest=None)
            return 4
        print("[完成] 没有需要修正的 contract 标签，未创建备份", flush=True)
        return 0
    backup_root = Path(args.backup_root) if args.backup_root else data_root / DEFAULT_BACKUP_SUBDIR
    timestamp = datetime.now().strftime("%Y%m%dT%H%M%S")
    backup_dir = backup_root / timestamp
    backup_dir.mkdir(parents=True, exist_ok=False)
    manifest_path = backup_dir / MANIFEST_NAME
    manifest_entries: list[dict[str, Any]] = []

    def _flush_manifest() -> None:
        payload: dict[str, Any] = {
            "data_root": str(data_root.resolve()),
            "report": report,
            "entries": manifest_entries,
            "generated_at": datetime.now().isoformat(),
        }
        _write_json(manifest_path, payload)

    apply_error: Exception | None = None
    for path, _stats in changes:
        try:
            entry = _apply_file(path, data_root, backup_dir, mapping, start, end)
        except Exception as exc:  # noqa: BLE001 - 已改文件必须先落 manifest
            apply_error = exc
            break
        if entry is None:
            continue
        manifest_entries.append(entry)
        print(
            f"[apply] {entry['relpath']} 更新 {entry['changed_rows']} 行 "
            f"(blocked {entry['blocked_rows']}, "
            f"mismatch_after={entry['mismatch_after']}, "
            f"sha {entry['sha256_before'][:12]}→{entry['sha256_after'][:12]})",
            flush=True,
        )
        try:
            _flush_manifest()
        except OSError as exc:
            apply_error = exc
            break
    applied_mismatch = sum(int(entry.get("mismatch_after", 0)) for entry in manifest_entries)
    totals["mismatch_after"] = applied_mismatch
    try:
        _flush_manifest()
    except OSError as exc:
        print(f"[错误] manifest 写入失败，回滚不可用: {exc}", flush=True)
        return 2
    report["manifest"] = str(manifest_path)
    if args.report_json:
        _write_json(Path(args.report_json), report)
    if apply_error is not None:
        print(
            f"[错误] apply 中途失败（已处理 {len(manifest_entries)} 个文件，"
            f"manifest 已保留，可用 --rollback 恢复）：{apply_error}",
            flush=True,
        )
        return 2
    if totals["blocked_rows"]:
        # 映射缺失的行没被“修好也没被校验”；报错退出让 maintenance fail-closed。
        _print_blocked_error(blocked_details, totals["blocked_rows"], manifest=manifest_path)
        return 4
    if applied_mismatch:
        print(
            f"[错误] apply 后仍有 {applied_mismatch} 行 contract 与主力映射不一致"
            f"（mismatch_after）——修复未收敛；manifest={manifest_path}",
            flush=True,
        )
        return 3
    print(
        f"[完成] 写入 {len(manifest_entries)} 个文件；mismatch_after=0；manifest={manifest_path}",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
