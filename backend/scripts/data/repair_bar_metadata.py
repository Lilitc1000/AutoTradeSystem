#!/usr/bin/env python3
"""一次性修复：派生 Parquet 缺失的 ``symbol`` / ``interval_minutes`` 元数据。

背景（2026-12-11 P1）：
- ``build_intervals._aggregate_session`` 早期只聚合 OHLCV，输出没有
  ``symbol``/``interval_minutes``；``save_bars`` 对缺列按通用行为补 None，
  于是 3m/5m/15m/30m/60m/4h 的大量新写行两列为 NaN。
- 本脚本只补这两列：值由**文件名**（symbol）与**目录名**（interval）决定，
  已有非空值原样保留；OHLCV/series/contract/source 等列绝不改动。

安全策略：
1. 默认 dry-run：只统计受影响文件/行与样本，不写任何文件；
2. ``--apply`` 写前把原文件备份到 ``<data-root>/backups/bar-metadata/<ts>/``，
   写 manifest（原/新 sha256、变更行数、样本），临时文件 + ``os.replace``
   原子替换；
3. ``--rollback <manifest>`` 逐文件校验 sha256 后原子恢复，任一备份校验
   失败即整体中止（fail-closed）；
4. 只处理派生周期（默认 3m/5m/15m/30m/60m/4h），``--intervals`` 可显式指定。

用法（容器内 /workspace/backend）：
    PYTHONPATH=src python3 scripts/data/repair_bar_metadata.py --dry-run
    PYTHONPATH=src python3 scripts/data/repair_bar_metadata.py --apply
    PYTHONPATH=src python3 scripts/data/repair_bar_metadata.py \\
        --rollback data/backups/bar-metadata/<timestamp>/manifest.json

@stability: oneoff（历史派生元数据修复；修复后 build_intervals 入口保证不再产生）
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq

_BACKEND_DIR = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_BACKEND_DIR / "src"))
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from futures_trading.trading.infrastructure.market_data.parquet_store import DATA_ROOT  # noqa: E402
from scripts.repair.manifest_rollback import (  # noqa: E402
    add_common_repair_args,
    print_scan_summary,
    rollback_manifest,
    scan_changes,
    sha256_file,
)

MANIFEST_NAME = "manifest.json"
DEFAULT_BACKUP_SUBDIR = Path("backups") / "bar-metadata"
# 派生周期及其分钟数（day 由 backfill 提供，不在本脚本默认范围）。
INTERVAL_MINUTES = {
    "1m": 1,
    "3m": 3,
    "5m": 5,
    "15m": 15,
    "30m": 30,
    "60m": 60,
    "4h": 240,
    "day": 1440,
}
DEFAULT_INTERVALS = ("3m", "5m", "15m", "30m", "60m", "4h")
SAMPLE_LIMIT = 10


def _is_missing(value: object) -> bool:
    """None / NaN / 空串都视为缺失；其余（含数值 0）保留。"""
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    try:
        return bool(value != value)  # NaN 自比较为 False
    except (TypeError, ValueError):
        return False


def _iter_files(
    root: Path, intervals: set[str], symbols: set[str] | None
) -> list[Path]:
    bars_root = root / "bars"
    files: list[Path] = []
    for interval in sorted(intervals):
        interval_dir = bars_root / interval
        if not interval_dir.is_dir():
            continue
        for path in sorted(interval_dir.glob("*.parquet")):
            if symbols is not None and path.stem not in symbols:
                continue
            files.append(path)
    return files


def _repair_table(
    table: pa.Table, symbol: str, minutes: int
) -> tuple[pa.Table, int, list[list[str]]]:
    """只补 symbol/interval_minutes 的缺失值；返回 (新表, 变更行数, 样本)。"""
    columns = set(table.column_names)
    row_count = table.num_rows
    changed_rows: set[int] = set()
    samples: list[list[str]] = []
    updates: dict[str, tuple[pa.Field, pa.Array]] = {}

    def _fill(column_name: str, target: object, target_type: pa.DataType) -> None:
        if column_name not in columns:
            updates[column_name] = (
                pa.field(column_name, target_type),
                pa.array([target] * row_count, type=target_type),
            )
            changed_rows.update(range(row_count))
            if row_count and len(samples) < SAMPLE_LIMIT:
                samples.append([column_name, "<missing>", str(target)])
            return
        index = table.schema.get_field_index(column_name)
        values = table.column(index).to_pylist()
        new_values = list(values)
        column_changed = 0
        for row, value in enumerate(values):
            if _is_missing(value):
                new_values[row] = target
                changed_rows.add(row)
                column_changed += 1
                if column_changed <= SAMPLE_LIMIT and len(samples) < SAMPLE_LIMIT:
                    samples.append([column_name, "<missing>", str(target)])
        if column_changed:
            # 历史文件这两列可能是 float64（全 NaN 时 pandas 推断）甚至
            # string；元数据修复必须恢复标准类型：symbol=string、
            # interval_minutes=int64。其它列类型保持原样。
            updates[column_name] = (
                pa.field(column_name, target_type, nullable=True),
                pa.array(new_values, type=target_type),
            )

    _fill("symbol", symbol, pa.string())
    _fill("interval_minutes", int(minutes), pa.int64())

    for column_name, (field, values) in updates.items():
        if column_name in columns:
            index = table.schema.get_field_index(column_name)
            table = table.set_column(index, field, values)
        else:
            table = table.append_column(field, values)
    return table, len(changed_rows), samples


def _compression(path: Path) -> str:
    try:
        compression = pq.ParquetFile(path).metadata.row_group(0).column(0).compression
        return str(compression or "snappy").lower()
    except (OSError, pa.ArrowException, IndexError):
        return "snappy"


def _scan_file(path: Path) -> tuple[int, int, list[list[str]]] | None:
    """只读统计单文件；读失败返回 None（不中断其它文件）。"""
    interval = path.parent.name
    minutes = INTERVAL_MINUTES.get(interval)
    if minutes is None:
        return None
    try:
        table = pq.read_table(path)
    except (OSError, pa.ArrowException) as exc:
        print(f"[跳过] 无法读取 {path}: {exc}", flush=True)
        return None
    _, changed, samples = _repair_table(table, path.stem, minutes)
    return table.num_rows, changed, samples


def _atomic_write_table(table: pa.Table, path: Path, compression: str) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        pq.write_table(table, tmp, compression=compression)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _apply_file(
    path: Path,
    data_root: Path,
    backup_dir: Path,
) -> dict[str, Any] | None:
    interval = path.parent.name
    minutes = INTERVAL_MINUTES.get(interval)
    if minutes is None:
        return None
    table = pq.read_table(path)
    repaired, changed, samples = _repair_table(table, path.stem, minutes)
    if changed == 0:
        return None
    relpath = path.relative_to(data_root)
    backup_rel = Path("files") / relpath
    backup_path = backup_dir / backup_rel
    backup_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(path, backup_path)
    sha_before = sha256_file(backup_path)
    _atomic_write_table(repaired, path, _compression(path))
    return {
        "relpath": str(relpath),
        "backup": str(backup_rel),
        "changed_rows": changed,
        "total_rows": table.num_rows,
        "sha256_before": sha_before,
        "sha256_after": sha256_file(path),
        "samples": samples,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="派生 Parquet 的 symbol/interval_minutes 元数据修复（默认 dry-run）"
    )
    parser.add_argument(
        "--data-root",
        default=str(DATA_ROOT),
        help="数据根目录（默认 backend/data；只扫描其下 bars/）",
    )
    parser.add_argument(
        "--intervals",
        default="",
        help=f"逗号分隔派生周期（默认 {','.join(DEFAULT_INTERVALS)}）",
    )
    parser.add_argument("--symbols", default="", help="逗号分隔品种（默认全部）")
    parser.add_argument("--report-json", default="", help="报告 JSON 路径")
    parser.add_argument(
        "--backup-root",
        default="",
        help=f"备份根目录（默认 <data-root>/{DEFAULT_BACKUP_SUBDIR.as_posix()}）",
    )
    add_common_repair_args(parser)
    args = parser.parse_args(argv)

    if args.rollback is not None:
        if args.apply:
            parser.error("--rollback 不能与 --apply 同时使用")
        return rollback_manifest(args.rollback, dry_run=args.dry_run)
    if args.apply and args.dry_run:
        parser.error("--apply 与 --dry-run 互斥")

    intervals = {
        item.strip() for item in args.intervals.split(",") if item.strip()
    } or set(DEFAULT_INTERVALS)
    unknown = sorted(intervals - set(INTERVAL_MINUTES))
    if unknown:
        parser.error(f"未知周期: {','.join(unknown)}")
    symbols = {item.strip() for item in args.symbols.split(",") if item.strip()} or None
    data_root = Path(args.data_root)
    files = _iter_files(data_root, intervals, symbols)
    if not files:
        print(f"[错误] 未找到派生 Parquet: {data_root / 'bars'}", flush=True)
        return 2

    totals, changes = scan_changes(files, _scan_file)
    print_scan_summary(totals, changes, data_root)

    summary = {
        "files": len(files),
        "changed_files": len(changes),
        "changed_rows": sum(item[2] for item in changes),
    }
    report: dict[str, Any] = {
        "generated_at": datetime.now().isoformat(),
        "apply": bool(args.apply),
        "intervals": sorted(intervals),
        "summary": summary,
        "files": {
            interval: dict(stat) for interval, stat in sorted(totals.items())
        },
        "changes": [
            {
                "relpath": str(path.relative_to(data_root)),
                "rows": rows,
                "changed_rows": changed,
                "samples": samples,
            }
            for path, rows, changed, samples in changes
        ],
    }

    if not args.apply:
        if args.report_json:
            _write_json(Path(args.report_json), report)
            print(f"[dry-run] 报告已写入 {args.report_json}；未写入任何 Parquet", flush=True)
        else:
            print(
                "[dry-run] 未写入任何文件；确认影响面后加 --apply（写前自动备份 + manifest）",
                flush=True,
            )
        return 0

    if not changes:
        print("[完成] 没有缺失的 symbol/interval_minutes，未创建备份", flush=True)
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
    entries: list[dict[str, Any]] = []

    def _persist_manifest() -> None:
        _write_json(
            manifest_path,
            {
                "generated_at": datetime.now().isoformat(),
                "data_root": str(data_root.resolve()),
                "entries": entries,
                "report": report,
            },
        )

    failure: Exception | None = None
    for path, _rows, _changed, _samples in changes:
        try:
            entry = _apply_file(path, data_root, backup_dir)
        except Exception as exc:  # noqa: BLE001 - 已改文件必须先落 manifest
            failure = exc
            break
        if entry is not None:
            entries.append(entry)
            print(
                f"[apply] {entry['relpath']} 更新 {entry['changed_rows']} 行 "
                f"(sha {entry['sha256_before'][:12]}→{entry['sha256_after'][:12]})",
                flush=True,
            )
            try:
                _persist_manifest()
            except OSError as exc:  # noqa: BLE001 - 无 manifest 即不可回滚
                failure = exc
                break
    try:
        _persist_manifest()
    except OSError as exc:  # noqa: BLE001 - 无 manifest 即不可回滚
        print(f"[错误] manifest 写入失败，回滚不可用: {exc}", flush=True)
        return 2
    report["manifest"] = str(manifest_path)
    if args.report_json:
        _write_json(Path(args.report_json), report)
    if failure is not None:
        print(
            f"[错误] apply 中途失败（已处理 {len(entries)} 个文件，"
            f"manifest 已保留，可用 --rollback 恢复）：{failure}",
            flush=True,
        )
        return 2
    print(f"[完成] 写入 {len(entries)} 个文件；manifest={manifest_path}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
