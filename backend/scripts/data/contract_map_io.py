"""主力/次主力合约映射脚本共用的安全 JSON 合并与写回工具。

`fetch_contract_map.py` 与 `fetch_secondary_contract_map.py` 的增量写回语义同构：
旧映射为底合并、覆盖不倒退才替换、写前备份、原子替换、最近一次运行审计。
唯一差异是 `coverage_error` 的严格程度与审计文件名，因此由调用方注入。

行为与抽取前逐字节等价：函数体原样搬移，仅把脚本模块级 `AUDIT_NAME` 改为参数。
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

MappingTable = dict[str, dict[str, str]]

# TQ query_his_cont_quotes 没有 800 天硬限制；1500 个交易日约 6 年（实测 2026-12 可回到 2020-10），
# 足以覆盖 2022-12 起的 TDX 1m 历史并留出前序换月缓冲；旧默认 800 会把映射截到 2023-07 前后，
# 导致 2022-12→2023-07 的换月事件无法生成。fetch/refresh 共用此默认，勿各自写死。
DEFAULT_HISTORY_DAYS = 1500


def normalize_contract(contract: object) -> str:
    """去掉交易所前缀，只保留合约代码（`SHFE.rb2601` → `rb2601`）。"""
    text = str(contract or "")
    return text.split(".")[-1] if "." in text else text


def load_mapping(path: Path) -> MappingTable:
    """读取现有映射；不存在返回空，损坏/结构异常抛 ValueError（fail-closed）。

    旧文件损坏时绝不能当空映射合并——那会把新结果当全量覆盖写，丢掉其他品种
    既有历史。调用方必须保留旧文件并失败退出。
    """
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ValueError(f"读取失败：{exc}") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(f"JSON 损坏：{exc}") from exc
    if not isinstance(raw, dict):
        raise ValueError("顶层不是 {symbol: {date: contract}} 对象")
    out: MappingTable = {}
    for symbol, rows in raw.items():
        if not isinstance(rows, dict):
            raise ValueError(f"品种 {symbol} 的映射不是对象")
        day_map: dict[str, str] = {}
        for day, contract in rows.items():
            if not isinstance(contract, str) or not contract:
                raise ValueError(f"品种 {symbol} 日期 {day} 的合约不是非空字符串")
            day_map[str(day)] = contract
        out[str(symbol)] = day_map
    return out


def latest_by_symbol(mapping: MappingTable) -> dict[str, str]:
    """每个品种的最新映射日期。"""
    return {symbol: max(rows) for symbol, rows in mapping.items() if rows}


def latest_date(mapping: MappingTable) -> str | None:
    """全部品种中的最新映射日期（ISO 字符串，可直接比较）。"""
    latest = latest_by_symbol(mapping)
    return max(latest.values()) if latest else None


def merge_maps(old: MappingTable, new: MappingTable) -> MappingTable:
    """旧映射为底、新结果覆盖同一日期；新结果缺失的品种/日期全部保留。"""
    merged: MappingTable = {symbol: dict(rows) for symbol, rows in old.items()}
    for symbol, rows in new.items():
        merged.setdefault(symbol, {}).update(rows)
    return merged


def sha256_file(path: Path) -> str:
    """文件内容 SHA256（备份/审计记录用）。"""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def backup_file(path: Path, backup_dir: Path, now: datetime | None = None) -> Path | None:
    """写前备份旧映射（不存在则跳过）；返回备份路径。"""
    if not path.exists():
        return None
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = (now or datetime.now()).strftime("%Y%m%d-%H%M%S")
    target = backup_dir / f"{path.stem}.{stamp}{path.suffix}"
    target.write_bytes(path.read_bytes())
    return target


def atomic_write_json(path: Path, payload: object) -> None:
    """临时文件 + os.replace 原子写 JSON。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def write_audit(backup_dir: Path, audit_name: str, record: dict[str, object]) -> None:
    """写最近一次运行审计；审计失败不影响主文件（只告警）。"""
    try:
        backup_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_json(backup_dir / audit_name, record)
    except OSError as exc:
        print(f"[警告] 审计写入失败：{exc}")


def safe_update_mapping(
    path: Path,
    fetched: MappingTable,
    *,
    merge: Callable[[MappingTable, MappingTable], MappingTable],
    coverage_error: Callable[[MappingTable, MappingTable], str | None],
    audit_name: str,
    failed: list[str] | None = None,
    backup_dir: Path,
    dry_run: bool = False,
    now: datetime | None = None,
) -> int:
    """合并新结果并安全替换映射；失败/无数据时保留旧文件，返回进程退出码。

    `merge` / `coverage_error` 由调用方注入，函数体与抽取前两份脚本的
    `update_mapping` 等价（main 与 secondary 的覆盖检查严格程度不同）。
    """
    failed = failed or []
    try:
        old = load_mapping(path)
    except ValueError as exc:
        print(f"[拒绝替换] 现有映射损坏（{exc}），保留旧文件不变", file=sys.stderr)
        return 1
    if not fetched:
        print("[保留] 没有拿到任何新映射，旧文件不变", file=sys.stderr)
        return 1
    merged = merge(old, fetched)
    reason = coverage_error(old, merged)
    if reason is not None:
        print(f"[拒绝替换] 覆盖倒退：{reason}（旧文件不变）", file=sys.stderr)
        return 1

    symbols = len(merged)
    newest = latest_date(merged)
    if dry_run:
        print(f"[dry-run] 待写入 {path}：品种={symbols} 最新={newest} 本次成功={len(fetched)} 失败={len(failed)}")
        return 0

    backup = backup_file(path, backup_dir, now)
    atomic_write_json(path, merged)
    digest = sha256_file(path)
    record: dict[str, object] = {
        "generated_at": (now or datetime.now()).isoformat(timespec="seconds"),
        "status": "partial" if failed else "ok",
        "path": str(path),
        "symbols": symbols,
        "latest": newest,
        "sha256": digest,
        "backup": str(backup) if backup else "",
        "fetched_symbols": len(fetched),
        "failed_symbols": failed,
        "dry_run": False,
    }
    write_audit(backup_dir, audit_name, record)
    print(f"已写入 {path}：品种={symbols} 最新={newest} sha256={digest} 备份={backup if backup else '无（首次生成）'}")
    if failed:
        print(f"[部分失败] {len(failed)} 个品种本次未更新，已保留旧映射：{','.join(failed)}")
    return 0


def update_mapping(
    path: Path,
    fetched: MappingTable,
    *,
    merge: Callable[[MappingTable, MappingTable], MappingTable],
    coverage_error: Callable[[MappingTable, MappingTable], str | None],
    audit_name: str,
    default_backup_dir: Path,
    failed: list[str] | None = None,
    backup_dir: Path | None = None,
    dry_run: bool = False,
    now: datetime | None = None,
) -> int:
    """脚本共用入口：未显式指定备份目录时使用各脚本的默认值。

    合并/覆盖检查/审计仍由调用方注入，行为与原脚本 ``update_mapping`` 等价。
    """
    return safe_update_mapping(
        path,
        fetched,
        merge=merge,
        coverage_error=coverage_error,
        audit_name=audit_name,
        failed=failed,
        backup_dir=backup_dir or default_backup_dir,
        dry_run=dry_run,
        now=now,
    )
