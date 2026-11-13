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
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from futures_trading.trading.infrastructure.parquet_store import (  # noqa: E402
    CONTRACT_CANONICAL_CASE,
    DATA_ROOT,
    normalize_contract_label,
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


def _rollback(manifest_path: Path, *, dry_run: bool) -> int:
    if not manifest_path.exists():
        print(f"[错误] manifest 不存在: {manifest_path}", flush=True)
        return 2
    try:
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
        data_root = Path(str(payload["data_root"]))
        entries = list(payload["entries"])
    except (OSError, KeyError, TypeError, json.JSONDecodeError) as exc:
        print(f"[错误] manifest 无法解析: {exc}", flush=True)
        return 2

    # 先整体校验全部备份，任一失败即不恢复任何文件（fail-closed）。
    verified: list[tuple[dict[str, Any], Path, Path]] = []
    for entry in entries:
        backup_path = manifest_path.parent / str(entry["backup"])
        target = data_root / str(entry["relpath"])
        if not backup_path.exists():
            print(f"[错误] 备份缺失，已中止全部回滚: {backup_path}", flush=True)
            return 2
        actual = _sha256(backup_path)
        if actual != entry["sha256_before"]:
            print(
                f"[错误] 备份校验失败，已中止全部回滚: {backup_path} "
                f"(期望 {entry['sha256_before']}，实际 {actual})",
                flush=True,
            )
            return 2
        verified.append((entry, backup_path, target))

    for entry, backup_path, target in verified:
        print(
            f"[{'预览' if dry_run else '恢复'}] {entry['relpath']} "
            f"← {backup_path}（{entry['changed_rows']} 行）",
            flush=True,
        )
        if dry_run:
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f".{target.name}.{os.getpid()}.rollback.tmp")
        try:
            shutil.copyfile(backup_path, tmp)
            os.replace(tmp, target)
        finally:
            if tmp.exists():
                tmp.unlink(missing_ok=True)
        if _sha256(target) != entry["sha256_before"]:
            print(f"[错误] 恢复后校验失败: {target}", flush=True)
            return 2
    print(
        f"[完成] {'预览' if dry_run else '回滚'} {len(verified)} 个文件"
        f"（manifest={manifest_path}）",
        flush=True,
    )
    return 0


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
    parser.add_argument("--apply", action="store_true", help="实际写入（默认 dry-run）")
    parser.add_argument("--dry-run", action="store_true", help="只统计不写入（默认行为）")
    parser.add_argument("--rollback", type=Path, default=None, help="按 manifest 回滚")
    args = parser.parse_args(argv)

    if args.rollback is not None:
        if args.apply:
            parser.error("--rollback 不能与 --apply 同时使用")
        return _rollback(args.rollback, dry_run=args.dry_run)
    if args.apply and args.dry_run:
        parser.error("--apply 与 --dry-run 互斥")

    data_root = Path(args.data_root)
    intervals = {item.strip() for item in args.intervals.split(",") if item.strip()} or None
    symbols = {item.strip() for item in args.symbols.split(",") if item.strip()} or None
    files = _iter_files(data_root, intervals, symbols)
    if not files:
        print(f"[错误] 未找到 Parquet 文件: {data_root / 'bars'}", flush=True)
        return 2

    totals: dict[str, dict[str, int]] = defaultdict(
        lambda: {"files": 0, "changed_files": 0, "rows": 0, "changed_rows": 0}
    )
    changes: list[tuple[Path, int, int, list[list[str]]]] = []
    for path in files:
        interval = path.parent.name
        scanned = _scan_contract_column(path)
        totals[interval]["files"] += 1
        if scanned is None:
            continue
        rows, changed, samples = scanned
        totals[interval]["rows"] += rows
        if changed:
            totals[interval]["changed_files"] += 1
            totals[interval]["changed_rows"] += changed
            changes.append((path, rows, changed, samples))

    for interval in sorted(totals):
        stat = totals[interval]
        print(
            f"[{interval}] files={stat['files']} changed_files={stat['changed_files']} "
            f"rows={stat['rows']} changed_rows={stat['changed_rows']}",
            flush=True,
        )
    for path, rows, changed, samples in changes[:20]:
        print(
            f"  {path.relative_to(data_root)}: {changed}/{rows} 行 "
            f"样本={samples[:5]}",
            flush=True,
        )
    if len(changes) > 20:
        print(f"  ... 其余 {len(changes) - 20} 个变更文件未展开", flush=True)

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
