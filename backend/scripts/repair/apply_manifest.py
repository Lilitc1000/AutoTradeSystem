"""Parquet 修复脚本共享的 apply + manifest 流程。

`repair_bar_metadata.py` 与 `repair_legacy_contract.py` 的写前备份、逐文件
manifest 刷新、失败保留 manifest 的语义一致；差异（`_apply_file` 参数、
`data_root` 是否 resolve、JSON 原子写实现）由调用方注入。
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import datetime
from pathlib import Path
from typing import Any


def apply_with_manifest(
    items: Iterable[tuple[Path, object]],
    *,
    data_root: Path,
    backup_root: Path,
    manifest_name: str,
    report: dict[str, Any],
    report_json: Path | None,
    apply_file: Callable[[Path, Path, Path, object], tuple[dict[str, Any] | None, Exception | None]],
    write_json: Callable[[Path, dict[str, Any]], None],
    resolve_data_root: bool,
) -> int:
    """逐文件 apply 并刷新 manifest；行为与原两份脚本内联实现一致。

    返回 0 成功、2 失败（中途异常或 manifest 写入失败）；调用方负责备份
    目录已不存在等启动期异常按原样抛出。
    """
    timestamp = datetime.now().strftime("%Y%m%dT%H%M%S")
    backup_dir = backup_root / timestamp
    backup_dir.mkdir(parents=True, exist_ok=False)
    manifest_path = backup_dir / manifest_name
    entries: list[dict[str, Any]] = []

    def _persist_manifest() -> None:
        write_json(
            manifest_path,
            {
                "generated_at": datetime.now().isoformat(),
                "data_root": str(data_root.resolve() if resolve_data_root else data_root),
                "entries": entries,
                "report": report,
            },
        )

    failure: Exception | None = None
    for path, target in items:
        entry, error = apply_file(path, data_root, backup_dir, target)
        if error is not None:
            failure = error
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
            except OSError as exc:
                failure = exc
                break
    try:
        _persist_manifest()
    except OSError as exc:
        print(f"[错误] manifest 写入失败，回滚不可用: {exc}", flush=True)
        return 2
    report["manifest"] = str(manifest_path)
    if report_json:
        write_json(report_json, report)
    if failure is not None:
        print(
            f"[错误] apply 中途失败（已处理 {len(entries)} 个文件，manifest 已保留，可用 --rollback 恢复）：{failure}",
            flush=True,
        )
        return 2
    print(f"[完成] 写入 {len(entries)} 个文件；manifest={manifest_path}", flush=True)
    return 0
