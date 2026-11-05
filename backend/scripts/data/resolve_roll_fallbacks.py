#!/usr/bin/env python3
"""用 tqsdk 合约级报价兜底未验证换月事件的旧/新价格（快期日期不变）。

仅处理 roll_events_validated.json 中 verified=false 的事件：
- 同日 tqsdk 旧/新开盘价可用 → 写回价格，source=tqsdk，validation=ok_tqsdk
- 合约到期月份回切（new < old）→ 保留未验证，标记 mapping_anomaly，等待人工确认
- tqsdk 取不到 → 保留未验证

用法（app 容器内，需 TQ_USER/TQ_PASS）：
  PYTHONPATH=src python3 scripts/data/resolve_roll_fallbacks.py
  PYTHONPATH=src python3 scripts/data/resolve_roll_fallbacks.py --symbols PF,RS --dry-run
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from futures_trading.common.instrument_registry import get_instrument  # noqa: E402
from futures_trading.trading.infrastructure.parquet_store import DATA_ROOT  # noqa: E402


def _expiry(contract: str) -> int | None:
    match = re.search(r"(\d{3,4})$", contract)
    if not match:
        return None
    digits = match.group(1)
    if len(digits) == 4:
        return int(digits)
    if len(digits) == 3:
        return 2000 + int(digits[0]) * 100 + int(digits[1:])
    return None


def _is_rollback(event: dict[str, object]) -> bool:
    old = _expiry(str(event.get("old_contract", "")))
    new = _expiry(str(event.get("new_contract", "")))
    return old is not None and new is not None and new < old


def main() -> int:
    parser = argparse.ArgumentParser(description="用 tqsdk 兜底未验证换月事件价格")
    parser.add_argument("--events", default=str(DATA_ROOT / "roll_events.json"))
    parser.add_argument("--validated", default=str(DATA_ROOT / "roll_events_validated.json"))
    parser.add_argument("--symbols", default="")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--overrides",
        default=str(Path(__file__).resolve().parents[1] / "config" / "roll_mapping_overrides.json"),
        help="mapping 异常显式处理配置",
    )
    args = parser.parse_args()

    validated_path = Path(args.validated)
    events_path = Path(args.events)
    if not validated_path.exists() or not events_path.exists():
        print("缺少 roll_events.json 或 roll_events_validated.json", file=sys.stderr)
        return 2

    wanted = {s for s in args.symbols.split(",") if s}
    validated = json.loads(validated_path.read_text(encoding="utf-8"))
    source = json.loads(events_path.read_text(encoding="utf-8"))
    overrides_path = Path(args.overrides)
    overrides: dict[str, dict[str, dict[str, str]]] = {}
    if overrides_path.exists():
        overrides = json.loads(overrides_path.read_text(encoding="utf-8"))
        print("overrides", overrides_path)
    targets = {
        symbol: [event for event in rows if not event.get("verified")]
        for symbol, rows in validated.items()
        if not wanted or symbol in wanted
    }
    targets = {symbol: rows for symbol, rows in targets.items() if rows}
    print("targets", len(targets), "events", sum(len(rows) for rows in targets.values()))

    from tqsdk import TqApi, TqAuth

    api = TqApi(auth=TqAuth(os.environ["TQ_USER"], os.environ["TQ_PASS"]))
    import pandas as pd

    cache: dict[tuple[str, int], dict[str, float]] = {}

    def bars(symbol: str, contract: str, seconds: int) -> dict[str, float]:
        try:
            exchange = get_instrument(symbol).exchange.value
        except KeyError:
            return {}
        key = (f"{exchange}.{contract}", seconds)
        if key in cache:
            return cache[key]
        try:
            frame = api.get_kline_serial(key[0], seconds, data_length=10000)
            frame = frame[frame["close"].notna()]
            mapping: dict[str, float] = {}
            for row in frame.itertuples(index=False):
                ts = (
                    pd.Timestamp(int(row.datetime), unit="ns", tz="UTC")
                    .tz_convert("Asia/Shanghai")
                    .strftime("%Y-%m-%dT%H:%M:%S")
                )
                mapping[ts] = float(row.open)
            cache[key] = mapping
            return mapping
        except Exception:  # noqa: BLE001 - 单合约无历史
            cache[key] = {}
            return {}

    filled = mapping_anomalies = missing = 0
    try:
        for symbol, rows in targets.items():
            for event in rows:
                key = (symbol, str(event["ts"]), str(event["old_contract"]), str(event["new_contract"]))
                override = overrides.get(symbol, {}).get(key[1][:10], {})
                override_action = str(override.get("action", ""))
                if _is_rollback(event) and override_action != "accept_tqsdk":
                    event["validation"] = "mapping_anomaly"
                    event["verified"] = False
                    mapping_anomalies += 1
                    print(symbol, key[1][:10], "mapping_anomaly")
                    continue
                old_price = new_price = None
                for seconds in (900, 180):
                    old_map = bars(symbol, str(event["old_contract"]), seconds)
                    new_map = bars(symbol, str(event["new_contract"]), seconds)
                    old_price = old_map.get(key[1])
                    new_price = new_map.get(key[1])
                    if old_price is not None and new_price is not None:
                        break
                if old_price is None or new_price is None:
                    event["validation"] = "missing_tqsdk"
                    event["verified"] = False
                    missing += 1
                    print(symbol, key[1][:10], "missing_tqsdk")
                    continue
                if not args.dry_run:
                    event["old_price"] = str(old_price)
                    event["new_price"] = str(new_price)
                    event["source"] = "tqsdk"
                    event["validation"] = "ok_tqsdk"
                    event["verified"] = True
                    if override_action:
                        event["mapping_override"] = override_action
                        event["mapping_note"] = str(override.get("reason", ""))
                filled += 1
                print(symbol, key[1][:10], "ok_tqsdk", old_price, new_price)
    finally:
        api.close()

    if not args.dry_run:
        # 把对应的 roll_events.json（价格源）同步，保证重建/回测不会回到 TDX 错价。
        for symbol, rows in targets.items():
            source_rows = {
                (str(e["ts"]), str(e["old_contract"]), str(e["new_contract"])): e
                for e in source.get(symbol, [])
            }
            for event in rows:
                target = source_rows.get(
                    (str(event["ts"]), str(event["old_contract"]), str(event["new_contract"]))
                )
                if target is None:
                    continue
                target["old_price"] = event["old_price"]
                target["new_price"] = event["new_price"]
                target["source"] = event.get("source", "tqsdk")
        for path, data in ((validated_path, validated), (events_path, source)):
            tmp = path.with_suffix(path.suffix + ".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, path)

    print(
        f"filled={filled} mapping_anomaly={mapping_anomalies} missing={missing} "
        f"dry_run={args.dry_run}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
