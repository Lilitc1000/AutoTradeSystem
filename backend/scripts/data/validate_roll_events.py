#!/usr/bin/env python3
"""用 tqsdk 具体合约日线校验 L7/L8 换月事件（M4-D 收尾）。

校验口径：换月事件价格来自 TDX L7/L8 换月后首个 09:00 分钟 bar 的 open；
与 tqsdk 对应旧/新合约当日日线 open 比较（允许 3 tick/0.2% 误差）。

输出 `data/roll_events_validated.json`：保留全部事件，写入 verified/validation。
回测自动优先使用该文件；未校验事件会在报告里计入 roll_unverified。

用法（容器内，需 TQ_USER/TQ_PASS）：
  PYTHONPATH=src python3 scripts/data/validate_roll_events.py --symbols rb,hc,TA
  PYTHONPATH=src python3 scripts/data/validate_roll_events.py --symbols all

每个品种结束即写回 validated 文件；全品种一次跑完可能占用较大内存，
建议按 10~15 个品种分批，默认 resume 会保留未点名品种结果。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from futures_trading.common.instrument_registry import get_instrument  # noqa: E402
from futures_trading.trading.infrastructure.parquet_store import DATA_ROOT  # noqa: E402


def _near(price: Decimal, actual: float, tick: Decimal) -> bool:
    diff = abs(float(price) - actual)
    return diff <= max(float(tick) * 3, abs(actual) * 0.002)


def main() -> int:
    parser = argparse.ArgumentParser(description="校验 L7/L8 换月事件")
    parser.add_argument("--events", default=str(DATA_ROOT / "roll_events.json"))
    parser.add_argument("--out", default=str(DATA_ROOT / "roll_events_validated.json"))
    parser.add_argument("--symbols", default="", help="逗号分隔；缺省全部")
    parser.add_argument("--no-resume", action="store_true", help="不继承已有 validated 结果")
    args = parser.parse_args()

    path = Path(args.events)
    if not path.exists():
        print(f"缺少 {path}", file=sys.stderr)
        return 2
    raw = json.loads(path.read_text(encoding="utf-8"))
    wanted = None if not args.symbols or args.symbols == "all" else set(args.symbols.split(","))
    out_path = Path(args.out)
    if out_path.exists() and not args.no_resume:
        try:
            previous = json.loads(out_path.read_text(encoding="utf-8"))
            # 分批校验：未点名的品种保留上次 verified/validation；
            # 点名的品种从 roll_events.json 重新校验。
            for symbol, rows in previous.items():
                if wanted is not None and symbol in wanted:
                    continue
                if symbol in raw:
                    raw[symbol] = rows
        except (OSError, json.JSONDecodeError):
            pass
    user = os.getenv("TQ_USER", "")
    password = os.getenv("TQ_PASS", "")
    if not user or not password:
        print("缺少 TQ_USER / TQ_PASS", file=sys.stderr)
        return 2
    from tqsdk import TqApi, TqAuth

    api = TqApi(auth=TqAuth(user, password))
    import pandas as pd

    cache: dict[tuple[str, int], dict[str, float]] = {}

    def bars(symbol: str, contract: str, seconds: int) -> dict[str, float]:
        """合约 bar 的 open，按北京时间起点时间索引。"""
        exchange = get_instrument(symbol).exchange.value
        tq_symbol = f"{exchange}.{contract}"
        key = (tq_symbol, seconds)
        if key in cache:
            return cache[key]
        try:
            frame = api.get_kline_serial(tq_symbol, seconds, data_length=10000)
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

    def save() -> None:
        """每个品种结束即落盘，避免大品种池校验被 OOM 杀掉后全部丢失。"""
        tmp = out_path.with_suffix(out_path.suffix + ".tmp")
        tmp.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, out_path)

    verified = unverified = 0
    try:
        for symbol, rows in raw.items():
            if wanted is not None and symbol not in wanted:
                for event in rows:
                    event.setdefault("verified", False)
                    event.setdefault("validation", "not_checked")
                continue
            try:
                tick = get_instrument(symbol).tick_size
            except KeyError:
                tick = Decimal("1")
            for event in rows:
                event_date = str(event["ts"])[:10]
                event_ts = str(event["ts"])
                old_ts = event_ts
                new_ts = event_ts
                old_map: dict[str, float] = {}
                new_map: dict[str, float] = {}
                for seconds in (900, 180):
                    old_map = bars(symbol, str(event["old_contract"]), seconds)
                    new_map = bars(symbol, str(event["new_contract"]), seconds)
                    if old_ts in old_map and new_ts in new_map:
                        break
                old_price = Decimal(str(event["old_price"]))
                new_price = Decimal(str(event["new_price"]))
                if old_ts in old_map and new_ts in new_map:
                    if _near(old_price, old_map[old_ts], tick) and _near(
                        new_price, new_map[new_ts], tick
                    ):
                        event["verified"] = True
                        event["validation"] = "ok"
                        verified += 1
                    elif _near(old_price, new_map[new_ts], tick) and _near(
                        new_price, old_map[old_ts], tick
                    ):
                        event["verified"] = False
                        event["validation"] = "l7_l8_swapped_date_shift"
                        unverified += 1
                    else:
                        event["verified"] = False
                        event["validation"] = "price_mismatch"
                        unverified += 1
                else:
                    event["verified"] = False
                    event["validation"] = "missing_contract_3m"
                    unverified += 1
                print(
                    f"{symbol} {event_date} {event['old_contract']}->{event['new_contract']} "
                    f"{event['validation']}"
                )
            save()
            cache.clear()
    finally:
        api.close()

    save()
    print(f"已写入 {out_path}；verified={verified} unverified={unverified}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
