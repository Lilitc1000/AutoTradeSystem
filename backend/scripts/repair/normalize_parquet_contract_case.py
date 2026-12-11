#!/usr/bin/env python3
"""P2-12：把既有 data/bars Parquet 的 contract 列统一为小写（可回滚）。

背景：
- F-105 起 import_tdx/fetch_exhq 写入 contract 已统一小写，但 2026-11 之前
  的历史 Parquet 仍混存大写（RB2701/RBL8/KQ.m@CFFEX.IF 等），精确比较可能漏匹配。
- 本脚本只改 contract 列，**不改任何行情值**（symbol/ts/OHLC/volume/
  open_interest 原样保留），不读写 /mnt/d/ds 原始文件。

安全策略：
1. 默认 dry-run：只统计受影响文件/行与样本，不写任何文件；
2. --apply 写前把原文件备份到 ``data/backups/contract_case/<timestamp>/``，
   并写 manifest.json（原/新 sha256、变更行数、样本），使用临时文件 + os.replace
   原子替换；
3. --rollback <manifest> 按备份逐文件校验 sha256 后原子恢复；
4. 任一备份校验失败即整体中止（fail-closed），不部分恢复。

用法（容器内 /workspace/backend）：
    PYTHONPATH=src python3 scripts/repair/normalize_parquet_contract_case.py --dry-run
    PYTHONPATH=src python3 scripts/repair/normalize_parquet_contract_case.py --apply
    PYTHONPATH=src python3 scripts/repair/normalize_parquet_contract_case.py \
        --rollback data/backups/contract_case/<timestamp>/manifest.json

@stability: oneoff（数据修复脚本，历史大小写统一后由入口侧规范保证不再产生）
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from futures_trading.trading.infrastructure.market_data.parquet_store import (
    CONTRACT_CANONICAL_CASE,
    DATA_ROOT,
    normalize_contract_label,
)
from scripts.repair.manifest_rollback import (
    add_common_repair_args,
    print_scan_summary,
    rollback_manifest,
    scan_changes,
)

DEFAULT_BACKUP_ROOT = DATA_ROOT / "backups" / "contract_case"
MANIFEST_NAME = "manifest.json"
SAMPLE_LIMIT = 10


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _iter_files(
    root: Path, intervals: set[str] | None, symbols: set[str] | None
) -> list[Path]:
    bars_root = root / "bars"
    if not bars_root.exists():
        return []
    files: list[Path] = []
    for interval_dir in sorted(p for p in bars_root.iterdir() if p.is_dir()):
        if intervals is not None and interval_dir.name not in intervals:
            continue
        for path in sorted(interval_dir.glob("*.parquet")):
            if symbols is not None and path.stem not in symbols:
                continue
            files.append(path)
    return files


def _changed_values(values: list[Any]) -> tuple[list[Any], int, list[list[str]]]:
    """返回 (新值列表, 变更行数, 样本)。非字符串值原样保留。"""
    updated: list[Any] = []
    changed = 0
    samples: list[list[str]] = []
    seen: set[tuple[str, str]] = set()
    for value in values:
        if isinstance(value, str):
            normalized = normalize_contract_label(value)
            if normalized != value:
                changed += 1
                if len(samples) < SAMPLE_LIMIT and (value, normalized) not in seen:
                    seen.add((value, normalized))
                    samples.append([value, normalized])
            updated.append(normalized)
        else:
            updated.append(value)
    return updated, changed, samples


def _scan_contract_column(path: Path) -> tuple[int, int, list[list[str]]] | None:
    """只读 contract 列统计；无 contract 列返回 None。"""
    try:
        table = pq.read_table(path, columns=["contract"])
    except (OSError, pa.ArrowException) as exc:
        print(f"[跳过] 无法读取 {path}: {exc}", flush=True)
        return None
    values = table.column("contract").to_pylist()
    _, changed, samples = _changed_values(values)
    return len(values), changed, samples


def _compression(path: Path) -> str:
    try:
        metadata = pq.ParquetFile(path).metadata
        compression = metadata.row_group(0).column(0).compression
        return str(compression or "snappy").lower()
    except (OSError, pa.ArrowException, IndexError):
        return "snappy"


def _normalize_table(table: pa.Table) -> tuple[pa.Table, int, list[list[str]]]:
    if "contract" not in table.column_names:
        return table, 0, []
    index = table.schema.get_field_index("contract")
    field = table.schema.field(index)
    values = table.column(index).to_pylist()
    updated, changed, samples = _changed_values(values)
    if changed == 0:
        return table, 0, []
    # 保持 contract 列原有 Arrow 类型；字典编码列先 materialize 再 cast。
    new_column = pa.array(updated, type=pa.string()).cast(field.type)
    return table.set_column(index, field, new_column), changed, samples


def _atomic_write_parquet(table: pa.Table, path: Path, compression: str) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        pq.write_table(table, tmp, compression=compression)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _write_manifest(path: Path, payload: dict[str, Any]) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _apply_file(
    path: Path, data_root: Path, backup_dir: Path, *, compression: str
) -> dict[str, Any] | None:
    table = pq.read_table(path)
    normalized, changed, samples = _normalize_table(table)
    if changed == 0:
        return None
    relpath = path.relative_to(data_root)
    backup_rel = Path("files") / relpath
    backup_path = backup_dir / backup_rel
    backup_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(path, backup_path)
    sha_before = _sha256(backup_path)
    _atomic_write_parquet(normalized, path, compression)
    sha_after = _sha256(path)
    return {
        "relpath": str(relpath),
        "backup": str(backup_rel),
        "changed_rows": changed,
        "total_rows": table.num_rows,
        "sha256_before": sha_before,
        "sha256_after": sha_after,
        "samples": samples,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="P2-12 data/bars Parquet contract 列大小写归一（默认 dry-run）"
    )
    parser.add_argument(
        "--data-root",
        default=str(DATA_ROOT),
        help="数据根目录（默认 backend/data；只扫描其下 bars/，绝不碰 /mnt/d/ds）",
    )
    parser.add_argument("--intervals", default="", help="逗号分隔周期（如 1m,day；默认全部）")
    parser.add_argument("--symbols", default="", help="逗号分隔品种（默认全部）")
    parser.add_argument("--backup-root", default=str(DEFAULT_BACKUP_ROOT), help="备份根目录")
    add_common_repair_args(parser)
    args = parser.parse_args(argv)

    if args.rollback is not None:
        if args.apply:
            parser.error("--rollback 不能与 --apply 同时使用")
        return rollback_manifest(args.rollback, dry_run=args.dry_run)
    if args.apply and args.dry_run:
        parser.error("--apply 与 --dry-run 互斥")

    data_root = Path(args.data_root)
    intervals = {item.strip() for item in args.intervals.split(",") if item.strip()} or None
    symbols = {item.strip() for item in args.symbols.split(",") if item.strip()} or None
    files = _iter_files(data_root, intervals, symbols)
    if not files:
        print(f"[错误] 未找到 Parquet 文件: {data_root / 'bars'}", flush=True)
        return 2

    totals, changes = scan_changes(files, _scan_contract_column)
    print_scan_summary(totals, changes, data_root)

    if not args.apply:
        print(
            "[dry-run] 未写入任何文件；确认影响面后加 --apply（写前自动备份 + manifest）",
            flush=True,
        )
        return 0

    if not changes:
        print("[完成] 没有需要修改的 contract 大小写，未创建备份", flush=True)
        return 0
    timestamp = datetime.now().strftime("%Y%m%dT%H%M%S")
    backup_dir = Path(args.backup_root) / timestamp
    backup_dir.mkdir(parents=True, exist_ok=False)
    entries: list[dict[str, Any]] = []
    for path, _rows, _changed, _samples in changes:
        entry = _apply_file(
            path,
            data_root,
            backup_dir,
            compression=_compression(path),
        )
        if entry is not None:
            entries.append(entry)
            print(
                f"[apply] {entry['relpath']} 已更新 {entry['changed_rows']} 行 "
                f"(sha {entry['sha256_before'][:12]}→{entry['sha256_after'][:12]})",
                flush=True,
            )
    manifest = {
        "revision": "P2-12",
        "canonical_case": CONTRACT_CANONICAL_CASE,
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "data_root": str(data_root.resolve()),
        "entries": entries,
    }
    _write_manifest(backup_dir / MANIFEST_NAME, manifest)
    print(
        f"[完成] 修改 {len(entries)} 个文件；备份与 manifest: {backup_dir / MANIFEST_NAME}",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
