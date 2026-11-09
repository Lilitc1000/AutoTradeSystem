#!/usr/bin/env python3
"""拉取主力合约历史映射（M4-D 主连链数据基础），增量合并写回。

使用 tqsdk `query_his_cont_quotes()`：KQ.m 主连每个交易日对应的真实合约。
输出 backend/data/main_contract_history.json（gitignore）：
  {"rb": {"2026-01-05": "rb2605", ...}, ...}

安全增量（F-94）：
- 新结果与旧映射**合并**：旧映射中新品结果缺失的品种/日期原样保留；
- 只有覆盖不倒退（品种不丢、每品种最新日期不早于旧值）才原子替换；
- 旧映射 JSON 损坏或结构异常时 fail-closed（不写、保留原文件），不当空映射覆盖；
- 全部品种失败（没有任何新数据）时不写文件，旧映射保持不变；
- 写前备份旧文件到 data/backups/roll/，并记录品种数/最新日期/SHA/备份路径。

用法（容器内，需 TQ_USER/TQ_PASS）：
  PYTHONPATH=src python3 scripts/data/fetch_contract_map.py --days 800
  PYTHONPATH=src python3 scripts/data/fetch_contract_map.py --symbols rb,hc --days 2000
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from futures_trading.common.instrument_registry import get_instrument, known_symbols  # noqa: E402
from futures_trading.trading.infrastructure.parquet_store import DATA_ROOT  # noqa: E402

DEFAULT_OUT = DATA_ROOT / "main_contract_history.json"
DEFAULT_BACKUP_DIR = DATA_ROOT / "backups" / "roll"
AUDIT_NAME = "main_contract_history.audit.json"


def _normalize(contract: object) -> str:
    text = str(contract or "")
    return text.split(".")[-1] if "." in text else text


def _load_mapping(path: Path) -> dict[str, dict[str, str]]:
    """读取现有映射；不存在返回空，损坏/结构异常抛 ValueError（fail-closed）。

    旧文件损坏时绝不能当空映射合并——那会把新结果当全量覆盖写，丢掉其他品种
    既有历史（F-94 复审一般项 3）。调用方必须保留旧文件并失败退出。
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
        raise ValueError("顶层不是 {{symbol: {{date: contract}}}} 对象")
    out: dict[str, dict[str, str]] = {}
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


def _latest_by_symbol(mapping: dict[str, dict[str, str]]) -> dict[str, str]:
    return {symbol: max(rows) for symbol, rows in mapping.items() if rows}


def latest_date(mapping: dict[str, dict[str, str]]) -> str | None:
    """全部品种中的最新映射日期（ISO 字符串，可直接比较）。"""
    latest = _latest_by_symbol(mapping)
    return max(latest.values()) if latest else None


def merge_maps(
    old: dict[str, dict[str, str]], new: dict[str, dict[str, str]]
) -> dict[str, dict[str, str]]:
    """旧映射为底、新结果覆盖同一日期；新结果缺失的品种/日期全部保留。"""
    merged: dict[str, dict[str, str]] = {symbol: dict(rows) for symbol, rows in old.items()}
    for symbol, rows in new.items():
        merged.setdefault(symbol, {}).update(rows)
    return merged


def coverage_error(
    old: dict[str, dict[str, str]], merged: dict[str, dict[str, str]]
) -> str | None:
    """覆盖倒退检查：品种不能丢、每品种最新日期不能早于旧值。返回原因或 None。"""
    old_latest = _latest_by_symbol(old)
    merged_latest = _latest_by_symbol(merged)
    for symbol, day in old_latest.items():
        if symbol not in merged_latest:
            return f"品种 {symbol} 丢失"
        if merged_latest[symbol] < day:
            return f"品种 {symbol} 最新日期倒退：{day} → {merged_latest[symbol]}"
    if len(merged) < len(old):
        return f"品种数倒退：{len(old)} → {len(merged)}"
    return None


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _backup(path: Path, backup_dir: Path, now: datetime | None = None) -> Path | None:
    """写前备份旧映射（不存在则跳过）；返回备份路径。"""
    if not path.exists():
        return None
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = (now or datetime.now()).strftime("%Y%m%d-%H%M%S")
    target = backup_dir / f"{path.stem}.{stamp}{path.suffix}"
    target.write_bytes(path.read_bytes())
    return target


def _atomic_write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _write_audit(backup_dir: Path, record: dict[str, object]) -> None:
    """写最近一次运行审计；审计失败不影响主文件（只告警）。"""
    try:
        backup_dir.mkdir(parents=True, exist_ok=True)
        _atomic_write_json(backup_dir / AUDIT_NAME, record)
    except OSError as exc:  # noqa: BLE001 - 审计非关键路径，不能回滚已完成的映射
        print(f"[警告] 审计写入失败：{exc}")


def update_mapping(
    path: Path,
    fetched: dict[str, dict[str, str]],
    *,
    failed: list[str] | None = None,
    backup_dir: Path = DEFAULT_BACKUP_DIR,
    dry_run: bool = False,
    now: datetime | None = None,
) -> int:
    """合并新结果并安全替换映射；失败/无数据时保留旧文件，返回进程退出码。"""
    failed = failed or []
    try:
        old = _load_mapping(path)
    except ValueError as exc:
        print(f"[拒绝替换] 现有映射损坏（{exc}），保留旧文件不变", file=sys.stderr)
        return 1
    if not fetched:
        print("[保留] 没有拿到任何新映射，旧文件不变", file=sys.stderr)
        return 1
    merged = merge_maps(old, fetched)
    reason = coverage_error(old, merged)
    if reason is not None:
        print(f"[拒绝替换] 覆盖倒退：{reason}（旧文件不变）", file=sys.stderr)
        return 1

    symbols = len(merged)
    newest = latest_date(merged)
    if dry_run:
        print(
            f"[dry-run] 待写入 {path}：品种={symbols} 最新={newest} "
            f"本次成功={len(fetched)} 失败={len(failed)}"
        )
        return 0

    backup = _backup(path, backup_dir, now)
    _atomic_write_json(path, merged)
    digest = _sha256(path)
    record = {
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
    _write_audit(backup_dir, record)
    print(
        f"已写入 {path}：品种={symbols} 最新={newest} sha256={digest} "
        f"备份={backup if backup else '无（首次生成）'}"
    )
    if failed:
        print(f"[部分失败] {len(failed)} 个品种本次未更新，已保留旧映射：{','.join(failed)}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="拉取主力连续的历史合约映射（增量合并）")
    parser.add_argument("--symbols", default="", help="逗号分隔；默认全部注册品种")
    parser.add_argument("--days", type=int, default=800, help="每个品种回溯交易日数")
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    parser.add_argument("--backup-dir", default=str(DEFAULT_BACKUP_DIR))
    parser.add_argument("--dry-run", action="store_true", help="只打印将写入的摘要，不落盘")
    args = parser.parse_args()

    user = os.getenv("TQ_USER", "")
    password = os.getenv("TQ_PASS", "")
    if not user or not password:
        print("缺少 TQ_USER / TQ_PASS", file=sys.stderr)
        return 2

    from tqsdk import TqApi, TqAuth

    symbols = (
        [item.strip() for item in args.symbols.split(",") if item.strip()]
        if args.symbols
        else known_symbols()
    )
    api = TqApi(auth=TqAuth(user, password))
    fetched: dict[str, dict[str, str]] = {}
    failed: list[str] = []
    try:
        for index, symbol in enumerate(symbols, start=1):
            try:
                instrument = get_instrument(symbol)
            except KeyError:
                print(f"[跳过] 未注册品种 {symbol}")
                failed.append(symbol)
                continue
            tq_symbol = f"KQ.m@{instrument.exchange.value}.{symbol}"
            try:
                frame = api.query_his_cont_quotes(symbol=tq_symbol, n=args.days)
            except Exception as exc:  # noqa: BLE001 - 单品种失败继续
                print(f"[跳过] {symbol}: {str(exc)[:100]}")
                failed.append(symbol)
                continue
            mapping: dict[str, str] = {}
            for row in frame.itertuples(index=False):
                values = list(row)
                day = str(values[0])[:10]
                contract = _normalize(values[1] if len(values) > 1 else "")
                if day and contract:
                    mapping[day] = contract
            if mapping:
                fetched[symbol] = mapping
            else:
                failed.append(symbol)
            print(f"[{index}/{len(symbols)}] {symbol}: {len(mapping)} 个交易日")
    finally:
        api.close()

    return update_mapping(
        Path(args.out),
        fetched,
        failed=failed,
        backup_dir=Path(args.backup_dir),
        dry_run=args.dry_run,
    )


if __name__ == "__main__":
    raise SystemExit(main())
