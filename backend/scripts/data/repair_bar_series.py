#!/usr/bin/env python3
"""按来源证据补 K 线 ``series``（实际价格来源序列；默认 dry-run）。

背景（2026-12-12 series 缺失）：
- ``series`` 是 bar 的价格实际来源序列（如 ``apl8`` / ``KQ.m@...`` / ``ap705``），
  ``contract`` 是真实身份；历史 ``series`` 不能从 ``contract`` 反推。
- 实时写入端（``bars_to_df``）已按 ``series=contract`` 落盘，但旧文件/部分
  派生桶仍可能 ``series`` 为空/空串/NaN，导致换月/血缘判断缺一环。

修复口径（只补有证据的行）：
- 只处理**窗口内** ``series`` 为空/空串/NaN 的行；非空 ``series`` 一律不动；
- 仅当 ``source ∈ {ctp,tq,tdx,tick}`` 且 ``contract`` 非空时，才填
  ``series=contract``（写入端同口径，小写规范）；
- ``legacy``/未知来源、无 ``contract`` 的行**跳过不猜**（历史无证据），
  计入 ``blocked``；``NO_SOURCE`` 品种整体跳过；
- 不改 OHLCV/contract/source，不写窗口外行。

安全策略：
1. 默认 dry-run；窗口用 ``--days N``（默认 7）或 ``--start/--end``（交易日，
   夜盘归下一交易日）；``--symbols`` 默认全部 ``known_symbols()``；
2. ``--apply`` 写前备份到 ``<data-root>/backups/bar-series/<ts>/``，写 manifest
   （sha256、行数、每 symbol/day 统计、样本），临时文件 + ``os.replace`` 原子替换；
   写后重读核对 ``mismatch_after``：窗口内仍有“来源已知 + contract 非空 + series 空”
   的行即退出码 3（维护门禁据此 FAIL）；
3. apply 后仍有 ``legacy``/无 contract 的空 series（``blocked``）**不算失败**——
   那是无证据历史，不能伪造；dry-run 只报告；
4. ``--rollback <manifest>`` 复用共享 manifest 回滚（备份/目标 sha256 校验，
   任一失败整体中止，fail-closed）。

用法（容器内 /workspace/backend）：
    PYTHONPATH=src python3 scripts/data/repair_bar_series.py
    PYTHONPATH=src python3 scripts/data/repair_bar_series.py \\
        --start 2026-12-08 --end 2026-12-12 --symbols rb,AP,CF
    # 确认影响面后再加 --apply；回滚：
    PYTHONPATH=src python3 scripts/data/repair_bar_series.py \\
        --rollback data/backups/bar-series/<ts>/manifest.json

maintenance 每日在 contract_labels 之后、integrity 之前调用 ``--days 7 --apply``；
非零退出即 ``series=FAIL`` 并跳过 lifecycle/verify。

@stability: stable（maintenance 每日门禁调用；未来写入端已保证 series=contract）
"""

from __future__ import annotations

import argparse
import shutil
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq

_BACKEND_DIR = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_BACKEND_DIR / "src"))
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from futures_trading.common.instrument_registry import (  # noqa: E402
    NO_SOURCE_SYMBOLS,
    known_symbols,
)
from futures_trading.trading.infrastructure.market_data.parquet_store import (  # noqa: E402
    DATA_ROOT,
    normalize_bar_source,
    normalize_contract_label,
)
from scripts.data.repair_bar_contract_labels import (  # noqa: E402
    _iter_files,
    _TradingDayResolver,
)
from scripts.data.repair_bar_metadata import (  # noqa: E402
    _atomic_write_table,
    _compression,
    _is_missing,
    _write_json,
)
from scripts.repair.manifest_rollback import (  # noqa: E402
    rollback_manifest,
    sha256_file,
)
from scripts.repair.window_args import (  # noqa: E402
    add_window_args,
    resolve_intervals,
    resolve_window,
)

MANIFEST_NAME = "manifest.json"
DEFAULT_BACKUP_SUBDIR = Path("backups") / "bar-series"
DEFAULT_INTERVALS = ("1m", "3m", "5m", "15m", "30m", "60m", "4h", "day", "min1")
DEFAULT_DAYS = 7
SAMPLE_LIMIT = 20
# 只有这些来源能证明“价格来自 contract 对应序列”；legacy/未知来源不猜历史。
SERIES_EVIDENCE_SOURCES = frozenset({"ctp", "tq", "tdx", "tick"})


def _blank_label(value: object) -> bool:
    """series 是否缺失：None/NaN/空串（含纯空白）都算；非字符串按有值。"""
    return _is_missing(value)


def _column_values(table: pa.Table, name: str, default: object) -> list[object]:
    """取列值；缺列时返回等长默认值列表（不伪造列）。"""
    index = table.schema.get_field_index(name)
    if index < 0:
        return [default] * table.num_rows
    return list(table.column(index).to_pylist())


def _row_is_fixable(source: object, contract: object) -> bool:
    """来源已知且 contract 非空（None/NaN/空白都算空）→ 可安全填 series=contract。"""
    return (
        normalize_bar_source(source) in SERIES_EVIDENCE_SOURCES
        and not _blank_label(contract)
        and bool(normalize_contract_label(contract))
    )


def _repair_table(
    table: pa.Table,
    start: date,
    end: date,
) -> tuple[pa.Table, int, int, int, dict[str, dict[str, int]], list[list[str]]]:
    """只补窗口内空 series；返回 (新表, filled, blocked_legacy, blocked_no_contract, day_stats, 样本)。"""
    day_stats: dict[str, dict[str, int]] = {}
    samples: list[list[str]] = []
    if "ts" not in table.column_names:
        return table, 0, 0, 0, day_stats, samples

    resolver = _TradingDayResolver()
    ts_values = table.column("ts").to_pylist()
    source_values = _column_values(table, "source", None)
    contract_values = _column_values(table, "contract", None)
    series_index = table.schema.get_field_index("series")
    series_values = (
        _column_values(table, "series", None)
        if series_index >= 0
        else [None] * table.num_rows
    )
    new_values: list[str | None] = [
        None if _blank_label(value) else str(value) for value in series_values
    ]
    filled = blocked_legacy = blocked_no_contract = 0

    for row, moment in enumerate(ts_values):
        if moment is None or not _blank_label(series_values[row]):
            continue
        trading_day = resolver(moment)
        if trading_day < start or trading_day > end:
            continue
        day_key = trading_day.isoformat()
        stats = day_stats.setdefault(
            day_key,
            {"filled": 0, "blocked_legacy": 0, "blocked_no_contract": 0},
        )
        source_value = source_values[row]
        contract_value = contract_values[row]
        if normalize_bar_source(source_value) not in SERIES_EVIDENCE_SOURCES:
            # legacy/未知来源：历史无证据，绝不猜。
            stats["blocked_legacy"] += 1
            blocked_legacy += 1
            continue
        label = (
            "" if _blank_label(contract_value)
            else normalize_contract_label(contract_value)
        )
        if not label:
            # 来源已知但无 contract：无法证明价格序列，跳过（不写连续码）。
            stats["blocked_no_contract"] += 1
            blocked_no_contract += 1
            continue
        new_values[row] = label
        stats["filled"] += 1
        filled += 1
        if len(samples) < SAMPLE_LIMIT:
            samples.append(
                [str(moment), str(source_value), label, day_key]
            )

    if filled == 0:
        return table, 0, blocked_legacy, blocked_no_contract, day_stats, samples
    field = pa.field("series", pa.string(), nullable=True)
    values = pa.array(new_values, type=pa.string())
    if series_index >= 0:
        new_table = table.set_column(series_index, field, values)
    else:
        # 旧文件缺 series 列：只新增空列并在窗口内填证据；窗口外保持 null。
        new_table = table.append_column(field, values)
    return new_table, filled, blocked_legacy, blocked_no_contract, day_stats, samples


def _mismatch_rows(table: pa.Table, start: date, end: date) -> int:
    """窗口内“来源已知 + contract 非空 + series 仍空”的行数（应恒为 0）。"""
    if "ts" not in table.column_names:
        return 0
    resolver = _TradingDayResolver()
    source_values = _column_values(table, "source", None)
    contract_values = _column_values(table, "contract", None)
    series_values = _column_values(table, "series", None)
    mismatched = 0
    for row, moment in enumerate(table.column("ts").to_pylist()):
        if moment is None or not _blank_label(series_values[row]):
            continue
        trading_day = resolver(moment)
        if trading_day < start or trading_day > end:
            continue
        if _row_is_fixable(source_values[row], contract_values[row]):
            mismatched += 1
    return mismatched


def _scan_file(
    path: Path, start: date, end: date
) -> tuple[int, int, int, int, int, dict[str, dict[str, int]], list[list[str]]] | None:
    try:
        table = pq.read_table(path)
    except (OSError, pa.ArrowException) as exc:
        print(f"[跳过] 无法读取 {path}: {exc}", flush=True)
        return None
    repaired, filled, blocked_legacy, blocked_no_contract, day_stats, samples = (
        _repair_table(table, start, end)
    )
    return (
        table.num_rows,
        filled,
        blocked_legacy,
        blocked_no_contract,
        _mismatch_rows(repaired, start, end),
        day_stats,
        samples,
    )


def _print_day_stats(symbol: str, day_stats: dict[str, dict[str, int]]) -> None:
    for day_key in sorted(day_stats):
        stats = day_stats[day_key]
        print(
            f"  {symbol} {day_key} filled={stats['filled']} "
            f"blocked_legacy={stats['blocked_legacy']} "
            f"blocked_no_contract={stats['blocked_no_contract']}",
            flush=True,
        )


def _blocked_details(report_files: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """汇总无证据空 series 的 symbol/interval/day/原因（不失败，仅报告）。"""
    legacy: list[dict[str, Any]] = []
    no_contract: list[dict[str, Any]] = []
    for item in report_files:
        relpath = Path(str(item["relpath"]))
        for day_key in sorted(item["day_stats"]):
            stats = item["day_stats"][day_key]
            base = {
                "symbol": relpath.stem,
                "interval": relpath.parent.name,
                "day": day_key,
            }
            if int(stats["blocked_legacy"]):
                legacy.append({**base, "rows": int(stats["blocked_legacy"])})
            if int(stats["blocked_no_contract"]):
                no_contract.append({**base, "rows": int(stats["blocked_no_contract"])})
    return {"legacy": legacy, "no_contract": no_contract}


def _format_blocked(details: list[dict[str, Any]], limit: int = 8) -> str:
    grouped: dict[tuple[str, str], int] = {}
    for item in details:
        key = (str(item["symbol"]), str(item["day"]))
        grouped[key] = grouped.get(key, 0) + int(item["rows"])
    labels = [
        f"{symbol}@{day}({rows}行)" for (symbol, day), rows in sorted(grouped.items())
    ]
    if len(labels) > limit:
        return "，".join(labels[:limit]) + f" 等 {len(labels)} 项"
    return "，".join(labels)


def _apply_file(
    path: Path,
    data_root: Path,
    backup_dir: Path,
    start: date,
    end: date,
) -> dict[str, Any] | None:
    table = pq.read_table(path)
    repaired, filled, blocked_legacy, blocked_no_contract, day_stats, samples = (
        _repair_table(table, start, end)
    )
    if filled == 0:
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
        "filled_rows": filled,
        "blocked_rows": blocked_legacy + blocked_no_contract,
        "mismatch_after": _mismatch_rows(written, start, end),
        "total_rows": table.num_rows,
        "sha256_before": sha_before,
        "sha256_after": sha256_file(path),
        "day_stats": day_stats,
        "samples": samples,
    }


def main(argv: list[str] | None = None, today: date | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="按来源证据补 K 线 series（只补空值；默认 dry-run）"
    )
    add_window_args(
        parser,
        default_days=DEFAULT_DAYS,
        intervals=DEFAULT_INTERVALS,
        backup_subdir=DEFAULT_BACKUP_SUBDIR,
    )
    parser.add_argument(
        "--symbols",
        default="",
        help="逗号分隔品种（默认全部 known_symbols；NO_SOURCE 跳过）",
    )
    parser.add_argument(
        "--data-root",
        default=str(DATA_ROOT),
        help="数据根目录（默认 backend/data）",
    )
    args = parser.parse_args(argv)

    if args.rollback is not None:
        if args.apply:
            parser.error("--rollback 不能与 --apply 同时使用")
        return rollback_manifest(args.rollback, dry_run=args.dry_run)
    if args.apply and args.dry_run:
        parser.error("--apply 与 --dry-run 互斥")

    start, end = resolve_window(args, parser, today, default_days=DEFAULT_DAYS)
    intervals = resolve_intervals(args, DEFAULT_INTERVALS)
    data_root = Path(args.data_root)
    explicit_symbols = {
        item.strip() for item in args.symbols.split(",") if item.strip()
    }
    symbols = set(explicit_symbols) if explicit_symbols else set(known_symbols())
    skipped_no_source = sorted(
        symbol for symbol in symbols if symbol.upper() in NO_SOURCE_SYMBOLS
    )
    symbols -= set(skipped_no_source)
    if not symbols:
        print(
            f"[跳过] 无可处理品种（NO_SOURCE={len(skipped_no_source)}）；未写入任何文件",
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
        "filled_rows": 0,
        "blocked_legacy_rows": 0,
        "blocked_no_contract_rows": 0,
        "mismatch_after": 0,
    }
    changes: list[Path] = []
    for path in files:
        scanned = _scan_file(path, start, end)
        if scanned is None:
            continue
        (
            rows,
            filled,
            blocked_legacy,
            blocked_no_contract,
            mismatch_after,
            day_stats,
            samples,
        ) = scanned
        totals["files"] += 1
        totals["filled_rows"] += filled
        totals["blocked_legacy_rows"] += blocked_legacy
        totals["blocked_no_contract_rows"] += blocked_no_contract
        totals["mismatch_after"] += mismatch_after
        if filled:
            totals["changed_files"] += 1
            changes.append(path)
        report_files.append(
            {
                "relpath": str(path.relative_to(data_root)),
                "rows": rows,
                "filled_rows": filled,
                "blocked_legacy_rows": blocked_legacy,
                "blocked_no_contract_rows": blocked_no_contract,
                "mismatch_after": mismatch_after,
                "day_stats": day_stats,
                "samples": samples,
            }
        )
        if day_stats:
            print(
                f"[{path.parent.name}] {path.stem} filled={filled} "
                f"blocked_legacy={blocked_legacy} "
                f"blocked_no_contract={blocked_no_contract}",
                flush=True,
            )
            _print_day_stats(path.stem, day_stats)

    blocked = _blocked_details(report_files)
    blocked_rows = (
        totals["blocked_legacy_rows"] + totals["blocked_no_contract_rows"]
    )
    print(
        f"[汇总] files={totals['files']} changed_files={totals['changed_files']} "
        f"filled_rows={totals['filled_rows']} blocked_rows={blocked_rows} "
        f"blocked_legacy={totals['blocked_legacy_rows']} "
        f"blocked_no_contract={totals['blocked_no_contract_rows']} "
        f"mismatch_after={totals['mismatch_after']} "
        f"skipped_no_source={len(skipped_no_source)}",
        flush=True,
    )
    if blocked["legacy"]:
        print(
            f"[跳过] {totals['blocked_legacy_rows']} 行空 series 无来源证据（legacy/未知），"
            f"不猜历史；symbol/day: {_format_blocked(blocked['legacy'])}",
            flush=True,
        )
    if blocked["no_contract"]:
        print(
            f"[跳过] {totals['blocked_no_contract_rows']} 行来源已知但 contract 为空，"
            f"无法证明价格序列；symbol/day: {_format_blocked(blocked['no_contract'])}",
            flush=True,
        )
    if skipped_no_source:
        print(f"[跳过] NO_SOURCE 品种: {','.join(skipped_no_source)}", flush=True)

    report: dict[str, Any] = {
        "generated_at": datetime.now().isoformat(),
        "apply": bool(args.apply),
        "start": start.isoformat(),
        "end": end.isoformat(),
        "symbols": sorted(symbols),
        "intervals": sorted(intervals),
        "skipped_no_source": skipped_no_source,
        "blocked": blocked,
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
                "[dry-run] 未写入任何文件；确认影响面后加 --apply"
                "（写前自动备份 + manifest）",
                flush=True,
            )
        return 0

    if not changes:
        print("[完成] 没有可补的空 series，未创建备份", flush=True)
        return 0

    backup_root = (
        Path(args.backup_root)
        if args.backup_root
        else data_root / DEFAULT_BACKUP_SUBDIR
    )
    timestamp = datetime.now().strftime("%Y%m%dT%H%M%S")
    backup_dir = backup_root / timestamp
    backup_dir.mkdir(parents=True, exist_ok=False)
    manifest_path = backup_dir / MANIFEST_NAME
    manifest_entries: list[dict[str, Any]] = []

    def _flush_manifest() -> None:
        _write_json(
            manifest_path,
            {
                "data_root": str(data_root.resolve()),
                "report": report,
                "entries": manifest_entries,
                "generated_at": datetime.now().isoformat(),
            },
        )

    apply_error: Exception | None = None
    for path in changes:
        try:
            entry = _apply_file(path, data_root, backup_dir, start, end)
        except Exception as exc:  # noqa: BLE001 - 已改文件必须先落 manifest
            apply_error = exc
            break
        if entry is None:
            continue
        manifest_entries.append(entry)
        print(
            f"[apply] {entry['relpath']} 补 {entry['filled_rows']} 行 "
            f"(blocked {entry['blocked_rows']}, "
            f"mismatch_after={entry['mismatch_after']}, "
            f"sha {entry['sha256_before'][:12]}→{entry['sha256_after'][:12]})",
            flush=True,
        )
        try:
            _flush_manifest()
        except OSError as exc:  # noqa: BLE001 - 无 manifest 即不可回滚
            apply_error = exc
            break
    totals["mismatch_after"] = sum(
        int(entry.get("mismatch_after", 0)) for entry in manifest_entries
    )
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
    if totals["mismatch_after"]:
        print(
            f"[错误] apply 后仍有 {totals['mismatch_after']} 行来源已知、contract 非空但 "
            f"series 为空（mismatch_after）——修复未收敛；manifest={manifest_path}",
            file=sys.stderr,
            flush=True,
        )
        return 3
    print(
        f"[完成] 写入 {len(manifest_entries)} 个文件；mismatch_after=0；"
        f"legacy/无 contract 的 blocked 行按约定保留；manifest={manifest_path}",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
