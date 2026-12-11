#!/usr/bin/env python3
"""一次性修复：用 TQ 日线具体合约回填 1m 的 ``contract``（保持 series/source/OHLCV）。

背景（Wave D / INV-D-7）：
- 12-07～09 等历史 1m 由通达信 L8 写入，``series``/``contract`` 仍是 ``apl8``，
  派生周期已由 ``ap705``/``ap701`` 等具体合约生成，导致一致性报 lineage
  mismatch；
- 本脚本只改 1m 的 ``contract`` 列：``series``、``source`` 与 OHLCV 原样保留。

安全策略：
1. 默认 dry-run：只输出报告，不写任何 Parquet；
2. 仅当 ``series`` 属于 L8/L9/L7、日线 ``contract`` 是**具体月份合约**且价格
   证据（close/volume/high/low）匹配时才回填；任一不满足记 BLOCKED，不猜；
3. ``--apply`` 写前备份到 ``<data-root>/backups/legacy-contract-repair/<ts>/``，
   写 manifest（sha256/变更行/报告），原子替换；``--rollback <manifest>`` 可回滚；
4. 不覆盖 1m OHLCV、不改 series/source、不改 day 文件。

用法（容器内 /workspace/backend）：
    PYTHONPATH=src python3 scripts/data/repair_legacy_contract.py \
        --start 2026-12-07 --end 2026-12-09 --symbols AP --dry-run \
        --report-json /tmp/legacy-contract-report.json
    PYTHONPATH=src python3 scripts/data/repair_legacy_contract.py \
        --start 2026-12-07 --end 2026-12-09 --symbols AP --apply
    PYTHONPATH=src python3 scripts/data/repair_legacy_contract.py \
        --rollback data/backups/legacy-contract-repair/<ts>/manifest.json

@stability: oneoff（历史 contract 回填；修复后由入口侧规范保证不再产生）
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import shutil
import sys
from datetime import date, datetime, timedelta
from datetime import time as time_of_day
from pathlib import Path
from typing import Any, cast

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

_BACKEND_DIR = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_BACKEND_DIR / "src"))
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from futures_trading.common.contract_key import contract_key, is_month_contract  # noqa: E402
from futures_trading.common.trading_calendar import TradingCalendarError, trading_day_of  # noqa: E402
from futures_trading.trading.infrastructure.market_data.bar_aggregation import day_window  # noqa: E402
from futures_trading.trading.infrastructure.market_data.parquet_store import (  # noqa: E402
    DATA_ROOT,
    normalize_contract_label,
)
from scripts.repair.manifest_rollback import (  # noqa: E402
    rollback_manifest,
)

MANIFEST_NAME = "manifest.json"
DEFAULT_BACKUP_SUBDIR = Path("backups") / "legacy-contract-repair"
# 价格证据容差：同一天 L8 与具体合约价格可能有 1 个跳动差异（12-08 AP
# 1m low 4785 vs day low 4784），按 0.5% 相对容差；成交量按 0.1% 收敛。
PRICE_TOLERANCE_RATIO = 0.005
VOLUME_TOLERANCE_RATIO = 0.001
SAMPLE_LIMIT = 10
LEGACY_SERIES_SUFFIXES = ("l8", "l9", "l7")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _text(value: object) -> str:
    if value is None:
        return ""
    try:
        if pd.isna(value):
            return ""
    except (TypeError, ValueError):
        pass
    return str(value).strip()


def _is_legacy_series(value: object) -> bool:
    return bool(contract_key(_text(value)).endswith(LEGACY_SERIES_SUFFIXES))


def _trading_day(ts: pd.Timestamp) -> date | None:
    try:
        return cast(date, trading_day_of(ts.to_pydatetime()))
    except TradingCalendarError as exc:
        print(f"[错误] 交易日历不可用：{exc}", flush=True)
        return None


def _counts(frame: pd.DataFrame) -> dict[str, float]:
    return {
        "open": float(frame["open"].iloc[0]),
        "high": float(frame["high"].max()),
        "low": float(frame["low"].min()),
        "close": float(frame["close"].iloc[-1]),
        "volume": float(frame["volume"].sum()),
    }


def _price_evidence_ok(one: pd.DataFrame, day_row: pd.Series) -> tuple[bool, str]:
    one_values = _counts(one)
    try:
        day_close = float(day_row["close"])
        day_high = float(day_row["high"])
        day_low = float(day_row["low"])
        day_volume = float(day_row["volume"])
    except (KeyError, TypeError, ValueError):
        return False, "day_ohlcv_missing"
    if any(pd.isna(value) for value in (day_close, day_high, day_low, day_volume)):
        return False, "day_ohlcv_missing"
    price_tol = max(0.01, abs(day_close) * PRICE_TOLERANCE_RATIO)
    volume_tol = max(1.0, abs(day_volume) * VOLUME_TOLERANCE_RATIO)
    if abs(one_values["close"] - day_close) > price_tol:
        return False, "close_mismatch"
    if one_values["high"] > day_high + price_tol:
        return False, "high_mismatch"
    if one_values["low"] < day_low - price_tol:
        return False, "low_mismatch"
    if abs(one_values["volume"] - day_volume) > volume_tol:
        return False, "volume_mismatch"
    return True, "ok"


def _day_frame(path: Path) -> pd.DataFrame | None:
    if not path.exists():
        return None
    try:
        frame = pd.read_parquet(path)
    except (OSError, ValueError) as exc:
        print(f"[跳过] 日线无法读取 {path}: {exc}", flush=True)
        return None
    if "ts" not in frame.columns:
        return None
    frame = frame.copy()
    frame["ts"] = pd.to_datetime(frame["ts"]).dt.normalize()
    return frame


def _loose_window(
    symbol: str, start: date, end: date
) -> tuple[datetime, datetime]:
    """粗剪窗口：覆盖 start 交易日的夜盘起点到 end 交易日的收盘。

    不能用 ``start - 2 天``：有夜盘品种的周一交易日窗口从前一交易日（周五）
    21:00 开始，简单减两天会漏掉周五夜盘（12-07 起就漏 12-04 21:00 段）。
    这里直接取交易日窗口 ``day_window`` 的 ``[start, end)``；非交易日/未知
    品种/日历不可用时回退宽松自然日窗口（后续逐行仍按 ``trading_day_of``
    精确过滤，不会误改范围外数据）。
    """
    try:
        start_window = day_window(symbol, datetime.combine(start, time_of_day.min))
        end_window = day_window(symbol, datetime.combine(end, time_of_day.min))
    except TradingCalendarError:
        start_window = end_window = None
    if start_window is not None and end_window is not None:
        return start_window[0], end_window[1]
    return (
        datetime.combine(start, time_of_day.min) - timedelta(days=3),
        datetime.combine(end, time_of_day.min) + timedelta(days=3),
    )


def _scan_symbol(
    path: Path,
    start: date,
    end: date,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[int, str]]:
    """扫描单个 1m 文件；返回 (planned, blocked, 行号→目标 contract)。"""
    symbol = path.stem
    try:
        frame = pd.read_parquet(path)
    except (OSError, ValueError) as exc:
        return [], [{"symbol": symbol, "trading_day": "", "reason": "read_error", "detail": str(exc)}], {}
    required = {"ts", "open", "high", "low", "close", "volume", "series", "contract"}
    missing = sorted(required - set(frame.columns))
    if missing:
        return [], [{"symbol": symbol, "trading_day": "", "reason": "missing_columns", "detail": ",".join(missing)}], {}

    frame = frame.copy()
    frame["ts"] = pd.to_datetime(frame["ts"])
    # 先按交易日窗口粗剪，避免对整份历史逐行判交易日；起点必须覆盖
    # 前一交易日 21:00 夜盘（周一 start 不能只减自然日）。
    loose_start, loose_end = _loose_window(symbol, start, end)
    loose = frame[
        (frame["ts"] >= pd.Timestamp(loose_start))
        & (frame["ts"] < pd.Timestamp(loose_end))
    ].copy()
    if loose.empty:
        return [], [], {}

    trading_days: list[date | None] = []
    for ts in loose["ts"]:
        day = _trading_day(pd.Timestamp(ts))
        if day is None:
            return [], [{"symbol": symbol, "trading_day": "", "reason": "calendar_unavailable", "detail": ""}], {}
        trading_days.append(day)
    loose["_trading_day"] = trading_days
    loose = loose[
        loose["_trading_day"].map(
            lambda value: value is not None and start <= value <= end
        )
    ]
    if loose.empty:
        return [], [], {}
    # 不 reset_index：group 的 index 即 Arrow 表行号，回填必须定点对应。
    loose = loose.sort_values("ts", kind="stable")
    day = _day_frame(path.parent.parent / "day" / f"{symbol}.parquet")
    day_index = day.set_index("ts") if day is not None else None
    planned: list[dict[str, Any]] = []
    blocked: list[dict[str, Any]] = []
    targets: dict[int, str] = {}

    for trading_day, group in loose.groupby("_trading_day", sort=True):
        if trading_day is None:
            continue
        day_key = trading_day.isoformat()
        series_values = {_text(value).lower() for value in group["series"]}
        if not series_values or "" in series_values:
            blocked.append(
                {"symbol": symbol, "trading_day": day_key, "reason": "series_missing", "detail": ""}
            )
            continue
        if not all(_is_legacy_series(value) for value in series_values):
            blocked.append(
                {
                    "symbol": symbol,
                    "trading_day": day_key,
                    "reason": "series_not_l8_l9_l7",
                    "detail": ",".join(sorted(series_values)),
                }
            )
            continue
        if day_index is None or pd.Timestamp(trading_day) not in day_index.index:
            blocked.append(
                {"symbol": symbol, "trading_day": day_key, "reason": "day_row_missing", "detail": ""}
            )
            continue
        day_row = day_index.loc[pd.Timestamp(trading_day)]
        if isinstance(day_row, pd.DataFrame):
            day_row = day_row.iloc[-1]
        day_contract = _text(day_row.get("contract"))
        if not day_contract or not is_month_contract(symbol, day_contract):
            blocked.append(
                {
                    "symbol": symbol,
                    "trading_day": day_key,
                    "reason": "day_contract_not_concrete",
                    "detail": day_contract,
                }
            )
            continue
        ok, reason = _price_evidence_ok(group, day_row)
        if not ok:
            blocked.append(
                {"symbol": symbol, "trading_day": day_key, "reason": reason, "detail": ""}
            )
            continue
        target = contract_key(normalize_contract_label(day_contract))
        changed = [
            int(index)
            for index, value in group["contract"].items()
            if _text(value).lower() != target
        ]
        if not changed:
            planned.append(
                {
                    "symbol": symbol,
                    "trading_day": day_key,
                    "contract": target,
                    "changed_rows": 0,
                    "status": "already",
                }
            )
            continue
        for index in changed:
            targets[index] = target
        planned.append(
            {
                "symbol": symbol,
                "trading_day": day_key,
                "contract": target,
                "changed_rows": len(changed),
                "status": "planned",
                "sample_before": sorted({_text(group.loc[index, "contract"]) for index in changed})[
                    :SAMPLE_LIMIT
                ],
            }
        )
    return planned, blocked, targets


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _atomic_write_table(table: pa.Table, path: Path) -> None:
    compression = "snappy"
    with contextlib.suppress(OSError, pa.ArrowException, IndexError):
        compression = str(
            pq.ParquetFile(path).metadata.row_group(0).column(0).compression
            or "snappy"
        ).lower()
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        pq.write_table(table, tmp, compression=compression)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _apply_file(
    path: Path,
    data_root: Path,
    backup_dir: Path,
    targets: dict[int, str],
) -> dict[str, Any] | None:
    if not targets:
        return None
    table = pq.read_table(path)
    if "contract" not in table.column_names:
        return None
    index = table.schema.get_field_index("contract")
    field = table.schema.field(index)
    values = table.column(index).to_pylist()
    changed = 0
    for row_index, target in targets.items():
        if 0 <= row_index < len(values) and _text(values[row_index]).lower() != target:
            values[row_index] = target
            changed += 1
    if changed == 0:
        return None
    new_column = pa.array(values, type=pa.string()).cast(field.type)
    updated = table.set_column(index, field, new_column)

    relpath = path.relative_to(data_root)
    backup_rel = Path("files") / relpath
    backup_path = backup_dir / backup_rel
    backup_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(path, backup_path)
    sha_before = _sha256(backup_path)
    _atomic_write_table(updated, path)
    return {
        "relpath": str(relpath),
        "backup": str(backup_rel),
        "changed_rows": changed,
        "total_rows": table.num_rows,
        "sha256_before": sha_before,
        "sha256_after": _sha256(path),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="回填 1m contract（TQ day 证据；默认 dry-run）")
    parser.add_argument("--start", required=False, help="起始交易日 YYYY-MM-DD")
    parser.add_argument("--end", required=False, help="结束交易日 YYYY-MM-DD（含）")
    parser.add_argument("--symbols", default="", help="逗号分隔品种（默认全部）")
    parser.add_argument("--data-root", default=str(DATA_ROOT), help="backend/data 根目录")
    parser.add_argument(
        "--backup-root",
        default="",
        help="备份根目录（默认 <data-root>/backups/legacy-contract-repair）",
    )
    parser.add_argument("--report-json", default="", help="报告 JSON 路径")
    parser.add_argument("--apply", action="store_true", help="实际写入（默认 dry-run）")
    parser.add_argument("--dry-run", action="store_true", help="只扫描不写入（默认行为）")
    parser.add_argument("--rollback", type=Path, default=None, help="按 manifest 回滚")
    args = parser.parse_args(argv)

    if args.rollback is not None:
        if args.apply:
            parser.error("--rollback 不能与 --apply 同时使用")
        return rollback_manifest(args.rollback, dry_run=args.dry_run)
    if args.apply and args.dry_run:
        parser.error("--apply 与 --dry-run 互斥")
    if not args.start or not args.end:
        parser.error("--start/--end 必填（除非 --rollback）")
    try:
        start = date.fromisoformat(args.start)
        end = date.fromisoformat(args.end)
    except ValueError:
        parser.error("--start/--end 应为 YYYY-MM-DD")
    if end < start:
        parser.error("--end 不能早于 --start")

    data_root = Path(args.data_root)
    symbols = {item.strip().upper() for item in args.symbols.split(",") if item.strip()}
    files = sorted((data_root / "bars" / "1m").glob("*.parquet"))
    if symbols:
        files = [path for path in files if path.stem.upper() in symbols]
    if not files:
        print(f"[错误] 未找到 1m 文件: {data_root / 'bars' / '1m'}", flush=True)
        return 2

    all_planned: list[dict[str, Any]] = []
    all_blocked: list[dict[str, Any]] = []
    file_targets: dict[Path, dict[int, str]] = {}
    for path in files:
        planned, blocked, targets = _scan_symbol(path, start, end)
        all_planned.extend(planned)
        all_blocked.extend(blocked)
        if targets:
            file_targets[path] = targets

    changed_rows = sum(int(item["changed_rows"]) for item in all_planned)
    summary = {
        "files": len(files),
        "planned_days": sum(1 for item in all_planned if item["changed_rows"] > 0),
        "already_ok_days": sum(1 for item in all_planned if item["changed_rows"] == 0),
        "blocked_days": len(all_blocked),
        "changed_rows": changed_rows,
    }
    report: dict[str, Any] = {
        "generated_at": datetime.now().isoformat(),
        "start": start.isoformat(),
        "end": end.isoformat(),
        "apply": bool(args.apply),
        "summary": summary,
        "planned": all_planned,
        "blocked": all_blocked,
    }
    for item in all_planned[:20]:
        print(
            f"[计划] {item['symbol']} {item['trading_day']} contract={item['contract']} "
            f"changed_rows={item['changed_rows']} status={item['status']}",
            flush=True,
        )
    if len(all_planned) > 20:
        print(f"  ... 其余 {len(all_planned) - 20} 个 symbol/day 未展开", flush=True)
    for item in all_blocked[:20]:
        print(
            f"[BLOCKED] {item['symbol']} {item['trading_day'] or '-'} "
            f"reason={item['reason']} detail={item['detail']}",
            flush=True,
        )
    if len(all_blocked) > 20:
        print(f"  ... 其余 {len(all_blocked) - 20} 个 BLOCKED 未展开", flush=True)
    print(
        f"[汇总] files={summary['files']} planned_days={summary['planned_days']} "
        f"already_ok_days={summary['already_ok_days']} blocked_days={summary['blocked_days']} "
        f"changed_rows={summary['changed_rows']}",
        flush=True,
    )

    if not args.apply:
        if args.report_json:
            _write_json(Path(args.report_json), report)
            print(f"[dry-run] 报告已写入 {args.report_json}；未写入任何 Parquet", flush=True)
        else:
            print("[dry-run] 未写入任何文件；确认影响面后加 --apply（写前自动备份）", flush=True)
        return 0

    if not file_targets:
        print("[完成] 无需要修改的 contract，未创建备份", flush=True)
        if args.report_json:
            _write_json(Path(args.report_json), report)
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
        """落 manifest（逐文件刷新；中途失败也能回滚已改文件）。"""
        _write_json(
            manifest_path,
            {
                "generated_at": datetime.now().isoformat(),
                "data_root": str(data_root),
                "entries": entries,
                "report": report,
            },
        )

    failure: Exception | None = None
    for path, targets in file_targets.items():
        try:
            entry = _apply_file(path, data_root, backup_dir, targets)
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
    print(
        f"[完成] 写入 {len(entries)} 个文件；manifest={manifest_path}",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
