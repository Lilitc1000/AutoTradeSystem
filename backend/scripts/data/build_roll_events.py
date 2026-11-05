#!/usr/bin/env python3
"""从 TDX L7/L8 生成换月事件（M4-D）。

规则（已用 tqsdk 历史合约日线交叉验证 rb/hc/TA）：
- 换月前：L8=旧主力，L7=接下来的新主力；
- 换月后：L8=新主力，L7=刚退下来的旧主力；
- 取换月日首个 09:00 后的 L7/L8 bar：old_price=L7.open，new_price=L8.open。

输入：
  backend/data/main_contract_history.json（tqsdk 主力映射）
  D:/ds/minline/{market}#{PRODUCT}L7.lc1 / L8.lc1
输出：
  backend/data/roll_events.json

用法（WSL/容器）：
  python3 scripts/data/build_roll_events.py
  python3 scripts/data/build_roll_events.py --symbols rb,hc --src /mnt/d/ds/minline
"""

from __future__ import annotations

import argparse
import json
import os
import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from futures_trading.common.instrument_registry import get_instrument  # noqa: E402

EX_MARKET = {"SHFE": 30, "INE": 30, "DCE": 29, "CZCE": 28, "CFFEX": 47, "GFEX": 66}
LC1 = struct.Struct("<HHfffffii")


def _decode(path: Path) -> dict[str, tuple[int, float, float]]:
    """date(YYYYMMDD) → 当日首个 >=09:00 bar 的 (time, open, close)。"""
    if not path.exists():
        return {}
    data = path.read_bytes()
    out: dict[str, tuple[int, float, float]] = {}
    for offset in range(0, len(data) - 31, 32):
        dcode, tcode, open_, _high, _low, close, _amt, _vol, _res = LC1.unpack_from(data, offset)
        if tcode < 9 * 60:
            continue
        year, rem = divmod(dcode, 2048)
        month, day = divmod(rem, 100)
        key = f"{year + 2004:04d}{month:02d}{day:02d}"
        if key not in out:
            out[key] = (tcode, float(open_), float(close))
    return out


def _rolls(mapping: dict[str, str]) -> list[tuple[str, str, str]]:
    """返回 [(date, old_contract, new_contract)]。"""
    prev: str | None = None
    rolls: list[tuple[str, str, str]] = []
    for day, contract in sorted(mapping.items()):
        if prev is not None and contract != prev:
            rolls.append((day, prev, contract))
        prev = contract
    return rolls


def main() -> int:
    parser = argparse.ArgumentParser(description="从 TDX L7/L8 生成换月事件")
    parser.add_argument("--src", default="/mnt/d/ds/minline")
    parser.add_argument("--map", default="data/main_contract_history.json")
    parser.add_argument("--out", default="data/roll_events.json")
    parser.add_argument("--symbols", default="", help="逗号分隔；默认全部")
    args = parser.parse_args()

    mapping_path = Path(args.map)
    if not mapping_path.exists():
        print(f"缺少主力映射 {mapping_path}", file=sys.stderr)
        return 2
    mapping = json.loads(mapping_path.read_text(encoding="utf-8"))
    symbols = [s for s in args.symbols.split(",") if s] or sorted(mapping)
    src = Path(args.src)

    events: dict[str, list[dict[str, object]]] = {}
    for index, symbol in enumerate(symbols, start=1):
        try:
            exchange = get_instrument(symbol).exchange.value
        except KeyError:
            continue
        market = EX_MARKET.get(exchange)
        if market is None:
            continue
        code = symbol.upper()
        l7 = _decode(src / f"{market}#{code}L7.lc1")
        l8 = _decode(src / f"{market}#{code}L8.lc1")
        if not l7 or not l8:
            print(f"[{index}/{len(symbols)}] {symbol}: 缺 L7/L8")
            continue
        rows: list[dict[str, object]] = []
        for day, old, new in _rolls(mapping.get(symbol, {})):
            dkey = day.replace("-", "")
            if dkey not in l7 or dkey not in l8:
                continue
            t7, old_price, _ = l7[dkey]
            t8, new_price, _ = l8[dkey]
            if t7 != t8 or old_price <= 0 or new_price <= 0:
                continue
            # TDX 分钟戳是 END；项目统一 START，因此换月事件也 -1 分钟。
            start_minutes = max(t7 - 1, 0)
            rows.append(
                {
                    "ts": f"{day}T{start_minutes // 60:02d}:{start_minutes % 60:02d}:00",
                    "old_contract": old,
                    "new_contract": new,
                    "old_price": str(old_price),
                    "new_price": str(new_price),
                    "source": "l7_l8",
                }
            )
        if rows:
            events[symbol] = rows
        print(f"[{index}/{len(symbols)}] {symbol}: {len(rows)} 次换月")

    path = Path(args.out)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(events, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)
    print(f"已写入 {path}（{len(events)} 个品种）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
