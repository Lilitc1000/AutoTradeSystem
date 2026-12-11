#!/usr/bin/env python3
"""用 tqsdk 具体合约日线校验换月事件（M4-D 收尾）。

校验口径（B-8，2026-11-27；2026-11-28 事件源切换为 TQ 日线）：换月事件价格
来自 **TQ 具体合约日线 open**（换月交易日）；与 tqsdk 对应旧/新合约在事件 ts 的
15m/3m bar open 比较（允许 3 tick/0.2% 误差）。tqsdk ts 是自然时间，与事件
ts 同口径直接按 ts 查找：有夜盘品种为前一自然日 21:00、无夜盘商品 09:00、
CFFEX 金融 09:30（09:25 集合竞价不生成事件）。

输出 `data/roll_events_validated.json`：保留全部事件，写入 verified/validation。
回测自动优先使用该文件；未校验事件会在报告里计入 roll_unverified。

用法（容器内，需 TQ_USER/TQ_PASS）：
  # 自动刷新：只校验本次新增品种，合并进旧 validated（F-94）
  PYTHONPATH=src python3 scripts/data/validate_roll_events.py --symbols rb,hc --merge-validated
  # 手工分批：resume 保留未点名品种结果
  PYTHONPATH=src python3 scripts/data/validate_roll_events.py --symbols rb,hc,TA
  # 手工全量重校验
  PYTHONPATH=src python3 scripts/data/validate_roll_events.py --no-resume

每个品种结束即写回 validated 文件；全品种一次跑完可能占用较大内存。

模式说明：
- `--merge-validated`：以旧 validated 为基底，仅用 `roll_events.json` 中指定
  品种的行替换对应品种（包含本次新增事件），其他品种原样保留；指定品种在
  roll_events 中缺失/为空时保留旧行并标 `validation=not_in_roll_events`，
  绝不整文件删除其他品种。自动刷新只走这条增量路径，避免全量超时。
  **增量语义（2026-12-11 修复）**：同 `(ts, old_contract, new_contract,
  old_price, new_price)` 的旧已验证结果原样沿用，只有新增或价格/合约变更
  的事件才重新走 15m/3m 校验；不因重跑整品种把历史 `ok_tq_daily` 降级。
- `--no-resume`：从 roll_events 全量重校验（手工兜底，可能耗时数十分钟）。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from futures_trading.common.instrument_registry import get_instrument
from futures_trading.trading.infrastructure.market_data.parquet_store import DATA_ROOT


def _near(price: Decimal, actual: float, tick: Decimal) -> bool:
    diff = abs(float(price) - actual)
    return diff <= max(float(tick) * 3, abs(actual) * 0.002)


def load_events(path: Path) -> dict[str, list[dict[str, object]]]:
    """读取 roll_events；结构非法时抛 ValueError（不写任何文件）。"""
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"{path} 不是 {{symbol: [event...]}}")
    return {
        str(symbol): [dict(row) for row in rows if isinstance(row, dict)]
        for symbol, rows in raw.items()
        if isinstance(rows, list)
    }


def load_validated(path: Path) -> dict[str, list[dict[str, object]]]:
    """读取旧 validated；不存在返回空，损坏/结构非法抛出（调用方决定是否继续）。"""
    if not path.exists():
        return {}
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"{path} 不是 {{symbol: [event...]}}")
    return {
        str(symbol): [dict(row) for row in rows if isinstance(row, dict)]
        for symbol, rows in raw.items()
        if isinstance(rows, list)
    }


def _event_key(event: dict[str, object]) -> tuple[str, str, str, str, str]:
    """事件身份键：ts + 旧/新合约 + 旧/新价格（任一变化都视为新事件）。"""
    return (
        str(event.get("ts")),
        str(event.get("old_contract")),
        str(event.get("new_contract")),
        str(event.get("old_price")),
        str(event.get("new_price")),
    )


def _carry_previous_validation(
    target: dict[str, object], source: dict[str, object]
) -> None:
    """同 key 的旧结果原样沿用；旧行缺 verified 时不伪造，留给本次校验。"""
    if "verified" not in source:
        return
    target["verified"] = source["verified"]
    if "validation" in source:
        target["validation"] = source["validation"]
    if "validation_note" in source:
        target["validation_note"] = source["validation_note"]


def merge_validated_events(
    events: dict[str, list[dict[str, object]]],
    previous: dict[str, list[dict[str, object]]],
    wanted: set[str],
) -> tuple[dict[str, list[dict[str, object]]], list[str], list[str]]:
    """合并模式：旧 validated 为基底，仅替换/更新 wanted 中的品种。

    返回 (merged, missing_symbols, empty_symbols)：
    - missing：wanted 中 roll_events 完全没有该品种；
    - empty：wanted 中该品种存在但没有事件。
    这两类保留旧 validated 行并显式标 `not_in_roll_events`（fail-closed），
    绝不删除未点名或其他品种；未点名品种原样保留。

    增量语义：wanted 品种中与旧 validated 同 `(ts, old_contract,
    new_contract, old_price, new_price)` 的事件沿用旧 verified/validation/
    validation_note；main 只校验仍缺 verified 的新增/变更事件。
    """
    merged = {symbol: [dict(row) for row in rows] for symbol, rows in previous.items()}
    missing: list[str] = []
    empty: list[str] = []
    for symbol in sorted(wanted):
        rows = events.get(symbol)
        if rows is None:
            missing.append(symbol)
        elif not rows:
            empty.append(symbol)
        else:
            previous_by_key = {
                _event_key(row): row for row in previous.get(symbol, [])
            }
            merged_rows: list[dict[str, object]] = []
            for row in rows:
                new_row = dict(row)
                old_row = previous_by_key.get(_event_key(row))
                if old_row is not None:
                    _carry_previous_validation(new_row, old_row)
                merged_rows.append(new_row)
            merged[symbol] = merged_rows
            continue
        # 指定品种本次无法校验：保留旧行但明确置为未验证，回测会计入 unverified。
        for event in merged.get(symbol, []):
            event["verified"] = False
            event["validation"] = "not_in_roll_events"
    return merged, missing, empty


def load_events_for_validation(
    events_path: Path,
    out_path: Path,
    wanted: set[str] | None,
    *,
    no_resume: bool = False,
) -> dict[str, list[dict[str, object]]]:
    """读取待校验事件；默认继承旧 validated 中未点名品种的结果。

    `no_resume=True` 时不加载旧 validated，从 roll_events 全量校验（手工兜底）。
    自动刷新已改为 `merge_validated_events` 增量合并，不再走本函数的 resume 语义。
    """
    raw = load_events(events_path)
    if no_resume or not out_path.exists():
        return raw
    try:
        previous = load_validated(out_path)
    except (OSError, json.JSONDecodeError, ValueError):
        return raw
    # 分批校验：未点名的品种保留上次 verified/validation；点名品种重新校验。
    for symbol, rows in previous.items():
        if wanted is not None and symbol in wanted:
            continue
        if symbol in raw:
            raw[symbol] = rows
    return raw


def main() -> int:
    parser = argparse.ArgumentParser(description="用 tqsdk 合约行情校验换月事件")
    parser.add_argument("--events", default=str(DATA_ROOT / "roll_events.json"))
    parser.add_argument("--out", default=str(DATA_ROOT / "roll_events_validated.json"))
    parser.add_argument("--symbols", default="", help="逗号分隔；缺省全部")
    parser.add_argument("--no-resume", action="store_true", help="不继承已有 validated 结果（全量）")
    parser.add_argument(
        "--merge-validated",
        action="store_true",
        help="增量合并：仅替换 --symbols 指定品种，其他品种原样保留",
    )
    args = parser.parse_args()

    path = Path(args.events)
    if not path.exists():
        print(f"缺少 {path}", file=sys.stderr)
        return 2
    wanted = (
        None
        if not args.symbols or args.symbols == "all"
        else {symbol for symbol in args.symbols.split(",") if symbol}
    )
    if args.merge_validated and not wanted:
        print("--merge-validated 必须配合 --symbols 指定本次新增品种", file=sys.stderr)
        return 2
    if args.merge_validated and args.no_resume:
        print("--merge-validated 与 --no-resume 互斥", file=sys.stderr)
        return 2
    out_path = Path(args.out)
    skipped_symbols: set[str] = set()
    if args.merge_validated:
        try:
            events = load_events(path)
            previous = load_validated(out_path)
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            # 旧 validated 不可读时拒绝覆盖：否则会把其他品种全部丢掉。
            print(f"读取 roll_events/旧 validated 失败（不写文件）：{exc}", file=sys.stderr)
            return 2
        raw, missing, empty = merge_validated_events(events, previous, wanted or set())
        skipped_symbols = set(missing) | set(empty)
        if missing:
            print(f"[警告] roll_events 无这些品种：{','.join(missing)}（保留旧行并标 not_in_roll_events）")
        if empty:
            print(f"[警告] roll_events 这些品种无事件：{','.join(empty)}（保留旧行并标 not_in_roll_events）")
    else:
        raw = load_events_for_validation(path, out_path, wanted, no_resume=args.no_resume)

    def save() -> None:
        """每个品种结束即落盘，避免大品种池校验被 OOM 杀掉后全部丢失。"""
        tmp = out_path.with_suffix(out_path.suffix + ".tmp")
        tmp.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, out_path)

    if args.merge_validated:
        pending_events = [
            (symbol, event)
            for symbol, rows in raw.items()
            if symbol not in skipped_symbols
            and (wanted is None or symbol in wanted)
            for event in rows
            if "verified" not in event
        ]
        if not pending_events:
            # 点名品种全部是旧事件（同 key 结果已沿用）：不启动 tqsdk，也不重跑。
            save()
            print(f"已写入 {out_path}；无新增/变更事件，跳过 tqsdk 校验")
            return 0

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

    verified = unverified = checked_symbols = 0
    try:
        for symbol, rows in raw.items():
            if symbol in skipped_symbols:
                # 本次无法校验（roll_events 缺失/为空）：旧行保持 not_in_roll_events。
                continue
            if wanted is not None and symbol not in wanted:
                # 未点名的品种原样保留，不补默认字段（merge 模式尤其如此）。
                continue
            checked_symbols += 1
            try:
                tick = get_instrument(symbol).tick_size
            except KeyError:
                tick = Decimal("1")
            for event in rows:
                if args.merge_validated and "verified" in event:
                    # 同 key 旧结果已由 merge 沿用，不重新校验（防历史结果被降级）。
                    continue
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
    print(
        f"已写入 {out_path}；symbols={checked_symbols} skipped={len(skipped_symbols)} "
        f"verified={verified} unverified={unverified}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
