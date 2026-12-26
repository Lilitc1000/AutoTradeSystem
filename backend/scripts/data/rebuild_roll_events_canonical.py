"""@owner backend
@scope data
@stability stable
@since 2026-12-26
@doc backend/scripts/README.md

离线重建换月事实表（唯一、版本化）：

- 真实合约段（默认 2024-10-25～2025-12-31，按交易日归属）从本地 5m 原始
  ``contract`` 标签切换生成事件：``ts`` = 新合约首根 5m bar 时间，
  ``old_price`` = 旧合约最后一根 5m close，``new_price`` = 新合约首根 5m open；
  过滤 ``l8/l9`` 伪合约，不猜测缺失。
- 覆盖范围内每个有 5m 文件的品种都重新生成并覆盖旧事件，因此旧的 TQ 残留
  （包括早 24h/漏换/多换）会被清理；该范围之外保留旧 validated 事件（旧段
  default40 已是 TDX L8 推断事件；其余为历史口径），由 meta 明确披露。
- 写前备份 ``roll_events_validated.json``；输出 ``roll_events_meta.json`` 记录
  version/生成时间/规则/覆盖/逐事件审计；默认 dry-run，``--apply`` 才写。
- 回测/复权/实盘检测都读同一 ``roll_events_validated.json``（RollBook 默认
  优先级），不再按策略或回测路径自行构造第二套事件。

用法（容器内 backend 目录）：
    PYTHONPATH=src python3 scripts/data/rebuild_roll_events_canonical.py
    PYTHONPATH=src python3 scripts/data/rebuild_roll_events_canonical.py --apply
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
from collections import Counter
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

from futures_trading.common.trading_calendar import trading_day_of

DATA_ROOT = Path(__file__).resolve().parents[2] / "data"
EVENT_FILE = "roll_events_validated.json"
META_FILE = "roll_events_meta.json"
BACKUP_DIR = DATA_ROOT / "backups" / "roll"
DEFAULT_START = "2024-10-25"
DEFAULT_END = "2025-12-31"
CONTRACT_RE = re.compile(r"^[A-Za-z]+\d{3,4}$")


def _is_real_contract(value: object) -> bool:
    text = str(value or "").strip()
    return bool(CONTRACT_RE.match(text)) and "l8" not in text.lower() and "l9" not in text.lower()


def _price(value: object) -> str:
    try:
        return str(Decimal(str(value)))
    except (InvalidOperation, ValueError):
        return ""


def _derive_symbol(path: Path, start_day: date, end_day: date) -> list[dict[str, Any]]:
    table = pq.read_table(path, columns=["ts", "contract", "open", "close"])
    ts_values = np.asarray(table["ts"])
    contracts = table["contract"].to_pylist()
    opens = table["open"].to_pylist()
    closes = table["close"].to_pylist()
    events: list[dict[str, Any]] = []
    for index in range(1, len(contracts)):
        old_contract = str(contracts[index - 1] or "").strip()
        new_contract = str(contracts[index] or "").strip()
        if old_contract == new_contract or not (_is_real_contract(old_contract) and _is_real_contract(new_contract)):
            continue
        ts_text = str(ts_values[index])[:19]
        try:
            moment = datetime.fromisoformat(ts_text)
            roll_day = trading_day_of(moment)
        except (TypeError, ValueError):
            continue
        if not (start_day <= roll_day <= end_day):
            continue
        old_price = _price(closes[index - 1])
        new_price = _price(opens[index])
        if not old_price or not new_price:
            continue
        events.append(
            {
                "ts": ts_text,
                "roll_date": roll_day.isoformat(),
                "old_contract": old_contract,
                "new_contract": new_contract,
                "old_price": old_price,
                "new_price": new_price,
                "source": "raw_5m_switch",
                "verified": True,
                "validation": "ok_raw_5m_switch",
                "validation_note": "raw 5m contract label switch; prices from old last close / new first open",
            }
        )
    return events


def _event_day(event: dict[str, Any]) -> date | None:
    try:
        return trading_day_of(datetime.fromisoformat(str(event.get("ts", ""))[:19]))
    except (TypeError, ValueError):
        return None


def build(start_day: date, end_day: date) -> tuple[dict[str, list[dict[str, Any]]], dict[str, Any]]:
    existing_path = DATA_ROOT / EVENT_FILE
    old = json.loads(existing_path.read_text(encoding="utf-8")) if existing_path.exists() else {}
    if not isinstance(old, dict):
        raise SystemExit("roll_events_validated.json 不是 {symbol: [...]} 映射")
    symbols = sorted(set(old) | {p.stem for p in (DATA_ROOT / "bars" / "5m").glob("*.parquet")})
    merged: dict[str, list[dict[str, Any]]] = {}
    raw_events: dict[str, list[dict[str, Any]]] = {}
    replaced: Counter[str] = Counter()
    preserved_outside: Counter[str] = Counter()
    missing_5m: list[str] = []
    for symbol in symbols:
        before = [dict(item) for item in old.get(symbol, []) if isinstance(item, dict)]
        path = DATA_ROOT / "bars" / "5m" / f"{symbol}.parquet"
        if not path.exists():
            missing_5m.append(symbol)
            merged[symbol] = sorted(before, key=lambda item: str(item.get("ts", "")))
            continue
        try:
            derived = _derive_symbol(path, start_day, end_day)
        except (OSError, ValueError, TypeError, KeyError, ArithmeticError, pa.ArrowException):
            # 单个品种文件异常不拖垮整表，保留旧事件并记审计
            missing_5m.append(symbol)
            merged[symbol] = sorted(before, key=lambda item: str(item.get("ts", "")))
            continue
        raw_events[symbol] = derived
        outside = [
            item for item in before if (_event_day(item) is None or not (start_day <= _event_day(item) <= end_day))
        ]
        replaced[symbol] = len(before) - len(outside)
        preserved_outside[symbol] = len(outside)
        merged[symbol] = sorted([*outside, *derived], key=lambda item: str(item.get("ts", "")))
    # 审计：重建后真实段每个有 5m 的品种只应有 raw5m 事件；旧 TQ/其他残留应为 0。
    mismatch = missing = extra = non_raw_events = 0
    for symbol, derived in raw_events.items():
        built = [
            e for e in merged.get(symbol, []) if _event_day(e) is not None and start_day <= _event_day(e) <= end_day
        ]
        non_raw_events += sum(1 for e in built if str(e.get("source", "")) != "raw_5m_switch")
        if len(built) != len(derived):
            mismatch += abs(len(built) - len(derived))
        raw_keys = {(str(e["ts"]), str(e["new_contract"])) for e in derived}
        built_keys = {(str(e["ts"]), str(e["new_contract"])) for e in built}
        missing += len(raw_keys - built_keys)
        extra += len(built_keys - raw_keys)
        for a, b in zip(built, derived, strict=False):
            if str(a.get("ts")) != str(b.get("ts")) or str(a.get("new_contract")) != str(b.get("new_contract")):
                mismatch += 1
    if mismatch or missing or extra or non_raw_events:
        raise SystemExit(f"事件审计失败：mismatch={mismatch} missing={missing} extra={extra} non_raw={non_raw_events}")
    meta = {
        "schema_version": 1,
        "version": "canonical-raw5m-20261226",
        "generated_at": datetime.now(UTC).astimezone().isoformat(),
        "event_file": EVENT_FILE,
        "authoritative_window": {"start_trading_day": start_day.isoformat(), "end_trading_day": end_day.isoformat()},
        "rule": (
            "ts=new contract first raw 5m bar; old_price=old contract last raw 5m close; "
            "new_price=new contract first raw 5m open; l8/l9 excluded"
        ),
        "outside_window": (
            "inherited from previous roll_events_validated.json "
            "(default40 old segment TDX L8 inferred; other symbols legacy TQ daily); "
            "not authoritative for the canonical window"
        ),
        "coverage": {
            "symbols_total": len(merged),
            "symbols_with_5m": len(raw_events),
            "symbols_missing_5m_or_error": missing_5m,
            "events_in_authoritative_window": sum(len(v) for v in raw_events.values()),
            "events_replaced_in_window": int(sum(replaced.values())),
            "events_preserved_outside_window": int(sum(preserved_outside.values())),
        },
        "audit": {
            "mismatch": mismatch,
            "missing": missing,
            "extra": extra,
            "non_raw5m_events_in_window": non_raw_events,
        },
        "legacy_inputs": {
            "roll_events.json": "TQ/maintenance staging input; not read as execution fact while validated exists",
            "roll_events_validated.pre-b8.json": "historical archive",
        },
    }
    return merged, meta


def main() -> int:
    parser = argparse.ArgumentParser(description="离线重建唯一版本化换月事件事实表")
    parser.add_argument("--start-day", default=DEFAULT_START)
    parser.add_argument("--end-day", default=DEFAULT_END)
    parser.add_argument("--apply", action="store_true", help="写入 validated + meta；默认只 dry-run 打印摘要")
    args = parser.parse_args()
    start_day = date.fromisoformat(args.start_day)
    end_day = date.fromisoformat(args.end_day)
    merged, meta = build(start_day, end_day)
    if meta["audit"]["mismatch"]:
        raise SystemExit(f"事件审计失败：mismatch={meta['audit']['mismatch']}")
    print(json.dumps(meta, ensure_ascii=False, indent=2))
    if not args.apply:
        print("DRY-RUN：未写文件（加 --apply 才写入）")
        return 0
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = BACKUP_DIR / f"canonical-{stamp}"
    backup.mkdir(parents=True, exist_ok=True)
    for name in (EVENT_FILE, META_FILE):
        source = DATA_ROOT / name
        if source.exists():
            shutil.copy2(source, backup / name)
    events_path = DATA_ROOT / EVENT_FILE
    meta_path = DATA_ROOT / META_FILE
    events_path.write_text(json.dumps(merged, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"已写入 {events_path} / {meta_path}；备份 {backup}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
