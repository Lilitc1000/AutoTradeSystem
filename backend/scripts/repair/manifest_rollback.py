"""Parquet 修复脚本共享 manifest 读取与备份校验（回滚前置 fail-closed）。"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from pathlib import Path
from typing import Any


class ManifestError(RuntimeError):
    """manifest 缺失/损坏或备份校验失败；调用方应中止全部回滚。"""


def sha256_file(path: Path) -> str:
    """流式计算文件 sha256（大 Parquet 不整体读入内存）。"""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_manifest(manifest_path: Path) -> tuple[Path, list[dict[str, Any]]]:
    """读取 manifest，返回 ``(data_root, entries)``；缺失/损坏抛 ManifestError。"""
    if not manifest_path.exists():
        raise ManifestError(f"manifest 不存在: {manifest_path}")
    try:
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
        data_root = Path(str(payload["data_root"]))
        entries = list(payload["entries"])
    except (OSError, KeyError, TypeError, json.JSONDecodeError) as exc:
        raise ManifestError(f"manifest 无法解析: {exc}") from exc
    return data_root, entries


def verify_backup(
    manifest_path: Path, entry: dict[str, Any], data_root: Path
) -> tuple[Path, Path]:
    """校验备份存在且 sha256 与 manifest 一致，返回 ``(backup_path, target)``。"""
    backup_path = manifest_path.parent / str(entry["backup"])
    target = data_root / str(entry["relpath"])
    if not backup_path.exists():
        raise ManifestError(f"备份缺失，已中止全部回滚: {backup_path}")
    actual = sha256_file(backup_path)
    if actual != entry["sha256_before"]:
        raise ManifestError(
            f"备份校验失败，已中止全部回滚: {backup_path} "
            f"(期望 {entry['sha256_before']}，实际 {actual})"
        )
    return backup_path, target

def rollback_manifest(manifest_path: Path, *, dry_run: bool = False) -> int:
    """按 manifest 逐文件校验后原子回滚；任一校验失败整体中止（fail-closed）。

    - 备份 sha256 必须与 manifest ``sha256_before`` 一致；
    - 目标当前 sha256 必须等于 apply 后 ``sha256_after``（否则 apply 后又被
      其它写入修改，回滚会覆盖丢失，必须中止）；
    - 恢复后再次校验 ``sha256_before``。
    返回 0 成功/预览，2 失败（错误已打印）。
    """
    try:
        data_root, entries = load_manifest(manifest_path)
    except ManifestError as exc:
        print(f"[错误] {exc}", flush=True)
        return 2
    verified: list[tuple[dict[str, Any], Path, Path]] = []
    for entry in entries:
        try:
            backup_path, target = verify_backup(manifest_path, entry, data_root)
        except ManifestError as exc:
            print(f"[错误] {exc}", flush=True)
            return 2
        expected_after = str(entry.get("sha256_after") or "")
        if not expected_after:
            print(
                f"[错误] manifest 缺少 apply 后 sha256，已中止全部回滚: {target}",
                flush=True,
            )
            return 2
        if not target.exists():
            print(f"[错误] 目标文件缺失，已中止全部回滚: {target}", flush=True)
            return 2
        if sha256_file(target) != expected_after:
            print(
                f"[错误] 目标文件在 apply 后被其它写入修改，已中止全部回滚"
                f"（避免覆盖丢失）: {target}",
                flush=True,
            )
            return 2
        verified.append((entry, backup_path, target))
    for entry, backup_path, target in verified:
        print(
            f"[{'预览' if dry_run else '恢复'}] {entry['relpath']} ← {backup_path}",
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
        if sha256_file(target) != entry["sha256_before"]:
            print(f"[错误] 恢复后校验失败: {target}", flush=True)
            return 2
    print(
        f"[完成] {'预览' if dry_run else '回滚'} {len(verified)} 个文件"
        f"（manifest={manifest_path}）",
        flush=True,
    )
    return 0

def add_common_repair_args(parser: Any) -> None:
    """Argparse 公共安全参数：默认 dry-run、显式 --apply、--rollback。"""
    parser.add_argument("--apply", action="store_true", help="实际写入（默认 dry-run）")
    parser.add_argument("--dry-run", action="store_true", help="只统计不写入（默认行为）")
    parser.add_argument("--rollback", type=Path, default=None, help="按 manifest 回滚")


def scan_changes(
    files: list[Path],
    scanner: Any,
) -> tuple[dict[str, dict[str, int]], list[tuple[Path, int, int, list[list[str]]]]]:
    """按周期汇总扫描结果；``scanner(path)`` 返回 (rows, changed, samples)|None。"""
    from collections import defaultdict

    totals: dict[str, dict[str, int]] = defaultdict(
        lambda: {"files": 0, "changed_files": 0, "rows": 0, "changed_rows": 0}
    )
    changes: list[tuple[Path, int, int, list[list[str]]]] = []
    for path in files:
        interval = path.parent.name
        totals[interval]["files"] += 1
        scanned = scanner(path)
        if scanned is None:
            continue
        rows, changed, samples = scanned
        totals[interval]["rows"] += rows
        if changed:
            totals[interval]["changed_files"] += 1
            totals[interval]["changed_rows"] += changed
            changes.append((path, rows, changed, samples))
    return totals, changes


def print_scan_summary(
    totals: dict[str, dict[str, int]],
    changes: list[tuple[Path, int, int, list[list[str]]]],
    data_root: Path,
) -> None:
    """打印按周期汇总与变更样本（dry-run/apply 共用，截断到 20 个文件）。"""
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

