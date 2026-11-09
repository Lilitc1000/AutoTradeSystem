#!/usr/bin/env python3
"""生成换月事件（M4-D），支持 TDX 本地导出与 ExHq API 两种来源。

规则（已用 tqsdk 历史合约日线交叉验证 rb/hc/TA）：
- 换月前：L8=旧主力，L7=接下来的新主力；
- 换月后：L8=新主力，L7=刚退下来的旧主力；
- 取换月日首个 09:00 后的 L7/L8 bar：old_price=L7.open，new_price=L8.open。

来源：
- `--source tdx`（默认）：读 `D:/ds/minline/{market}#{PRODUCT}L7.lc1 / L8.lc1`
  （WSL 路径 `/mnt/d/ds/minline`），生成事件后与既有 `roll_events.json` 合并；
  缺 L7/L8 的品种保留旧事件（不得整文件覆盖删除其他品种）；
- `--source api`（云上自动化，F-94）：用 `fetch_exhq.connect/fetch_one` 按换月日
  拉取 L7/L8 的 1m，只处理 `main_contract_history.json` 中新增/缺失的换月事件；
  已有 `roll_events.json` 原样保留并增量合并，API 缺失的事件跳过并记录，绝不伪造。

输出：`backend/data/roll_events.json`。写前备份到 `data/backups/roll/`，原子替换，
并在同目录写最近一次运行审计（事件数/新增数/跳过原因/SHA/备份路径）。
`--status-json <path>` 输出本次状态（含 `added_symbols` / added / skipped 统计），
供 refresh/maintenance 只校验本次新增品种并解析历史缺口（F-94）。

用法（WSL/容器）：
  python3 scripts/data/build_roll_events.py
  python3 scripts/data/build_roll_events.py --symbols rb,hc --src /mnt/d/ds/minline
  python3 scripts/data/build_roll_events.py --source api
  python3 scripts/data/build_roll_events.py --source api --dry-run
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import struct
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from futures_trading.common.instrument_registry import (  # noqa: E402
    NO_SOURCE_SYMBOLS,
    get_instrument,
)
from futures_trading.trading.infrastructure.parquet_store import DATA_ROOT  # noqa: E402

EX_MARKET = {"SHFE": 30, "INE": 30, "DCE": 29, "CZCE": 28, "CFFEX": 47, "GFEX": 66}
LC1 = struct.Struct("<HHfffffii")
DEFAULT_MAP = DATA_ROOT / "main_contract_history.json"
DEFAULT_OUT = DATA_ROOT / "roll_events.json"
DEFAULT_BACKUP_DIR = DATA_ROOT / "backups" / "roll"
AUDIT_NAME = "roll_events.audit.json"
# 单交易日分钟线取数上限：与 fetch_exhq.ONLY_TODAY_MIN_BARS 对齐（含夜盘约 555 根）
API_ONLY_TODAY_BARS = 600
SOURCE_TDX = "tdx"
SOURCE_API = "api"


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


def _tdx_events(
    src: Path, symbol: str, mapping: dict[str, str]
) -> tuple[list[dict[str, object]], str]:
    """从本地 TDX L7/L8 生成事件；缺少文件时返回空与原因。"""
    try:
        exchange = get_instrument(symbol).exchange.value
    except KeyError:
        return [], "未注册品种"
    market = EX_MARKET.get(exchange)
    if market is None:
        return [], "无对应市场码"
    code = symbol.upper()
    l7 = _decode(src / f"{market}#{code}L7.lc1")
    l8 = _decode(src / f"{market}#{code}L8.lc1")
    if not l7 or not l8:
        return [], "缺 L7/L8"
    rows: list[dict[str, object]] = []
    for day, old, new in _rolls(mapping):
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
    return rows, ""


def _first_open(df: object, day: str) -> tuple[str, float] | None:
    """取换月日自然日 09:00 后首根 bar：(ts ISO, open)；无则 None。

    fetch_one 返回的是整个交易日窗口（含前夜 21:00 起夜盘），这里必须按
    自然日 + 09:00 过滤，避免把前一晚的夜盘 bar 当成换月首根。
    """
    if df is None or bool(getattr(df, "empty", True)):
        return None
    same_day = df[df["ts"].dt.strftime("%Y-%m-%d") == day]  # type: ignore[index]
    day_rows = same_day[same_day["ts"].dt.hour >= 9].sort_values("ts")
    if day_rows.empty:
        return None
    row = day_rows.iloc[0]
    open_price = float(row["open"])
    if open_price <= 0:
        return None
    return day_rows["ts"].iloc[0].strftime("%Y-%m-%dT%H:%M:%S"), open_price


def _existing_days(events: dict[str, list[dict[str, object]]]) -> set[tuple[str, str]]:
    """已有事件按 (symbol, 日期) 去重；已有行原样保留，不重算价格。"""
    days: set[tuple[str, str]] = set()
    for symbol, rows in events.items():
        for row in rows:
            days.add((symbol, str(row.get("ts", ""))[:10]))
    return days


def _added_symbols(
    existing: dict[str, list[dict[str, object]]],
    merged: dict[str, list[dict[str, object]]],
) -> list[str]:
    """返回本次新增了事件的品种，供 refresh 只校验这些品种（F-94 防全量超时）。"""
    before = _existing_days(existing)
    after = _existing_days(merged)
    return sorted({symbol for symbol, _day in after - before})


def _api_events(
    mapping: dict[str, dict[str, str]],
    existing: dict[str, list[dict[str, object]]],
    symbols: list[str],
    fetch_one: object,
) -> tuple[dict[str, list[dict[str, object]]], list[str]]:
    """按换月日拉取 L7/L8 1m 生成事件；只处理已有事件缺失的日期。

    fetch_one(symbol, suffix, target_day) 为注入点：生产环境由 ExHq 包装，
    测试注入假数据；任何异常/缺数据都跳过并记录，不伪造价格。
    """
    done = _existing_days(existing)
    new: dict[str, list[dict[str, object]]] = {}
    skipped: list[str] = []
    for symbol in symbols:
        if symbol.upper() in NO_SOURCE_SYMBOLS:
            skipped.append(f"{symbol}: ExHq 无该品种行情")
            continue
        for day, old, new_contract in _rolls(mapping.get(symbol, {})):
            if (symbol, day) in done:
                continue
            try:
                l7 = fetch_one(symbol, "L7", day)  # type: ignore[operator]
                l8 = fetch_one(symbol, "L8", day)  # type: ignore[operator]
            except Exception as exc:  # noqa: BLE001 - 单事件失败跳过并记录
                skipped.append(f"{symbol} {day}: {str(exc)[:80]}")
                continue
            first7 = _first_open(l7, day)
            first8 = _first_open(l8, day)
            if first7 is None or first8 is None:
                skipped.append(f"{symbol} {day}: API 缺 L7/L8 09:00 后首根")
                continue
            ts7, old_price = first7
            ts8, new_price = first8
            if ts7[:16] != ts8[:16]:
                skipped.append(f"{symbol} {day}: L7/L8 首根时间不一致 {ts7} vs {ts8}")
                continue
            new.setdefault(symbol, []).append(
                {
                    "ts": ts7,
                    "old_contract": old,
                    "new_contract": new_contract,
                    "old_price": str(old_price),
                    "new_price": str(new_price),
                    "source": "l7_l8",
                }
            )
    return new, skipped


def merge_events(
    existing: dict[str, list[dict[str, object]]],
    new: dict[str, list[dict[str, object]]],
) -> tuple[dict[str, list[dict[str, object]]], int]:
    """已有事件原样保留，只追加 (symbol, 日期) 不存在的换月事件。"""
    merged = {symbol: [dict(row) for row in rows] for symbol, rows in existing.items()}
    done = _existing_days(existing)
    added = 0
    for symbol, rows in new.items():
        for row in rows:
            key = (symbol, str(row["ts"])[:10])
            if key in done:
                continue
            merged.setdefault(symbol, []).append(dict(row))
            done.add(key)
            added += 1
    for rows in merged.values():
        rows.sort(key=lambda item: str(item["ts"]))
    return {symbol: rows for symbol, rows in merged.items() if rows}, added


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _backup(path: Path, backup_dir: Path, now: datetime | None = None) -> Path | None:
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
    try:
        backup_dir.mkdir(parents=True, exist_ok=True)
        _atomic_write_json(backup_dir / AUDIT_NAME, record)
    except OSError as exc:  # noqa: BLE001 - 审计非关键路径，不能回滚已写入的事件
        print(f"[警告] 审计写入失败：{exc}")


def _write_status(path_text: str, payload: dict[str, object]) -> None:
    """写本次运行状态 JSON（供 refresh/maintenance 解析 skipped）；失败只告警。"""
    if not path_text:
        return
    path = Path(path_text)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:  # noqa: BLE001 - 状态文件仅辅助观测
        print(f"[警告] 状态文件写入失败：{exc}", file=sys.stderr)


def _load_events(path: Path) -> dict[str, list[dict[str, object]]]:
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


def write_events(
    out: Path,
    events: dict[str, list[dict[str, object]]],
    *,
    source: str,
    added: int,
    skipped: list[str],
    backup_dir: Path = DEFAULT_BACKUP_DIR,
    dry_run: bool = False,
    now: datetime | None = None,
) -> Path | None:
    """备份 + 原子写 + 审计；dry-run 只打印摘要，返回备份路径。"""
    total = sum(len(rows) for rows in events.values())
    if dry_run:
        print(
            f"[dry-run] 待写入 {out}：来源={source} 品种={len(events)} 事件={total} 新增={added}"
        )
        for reason in skipped:
            print(f"  [跳过] {reason}")
        return None
    backup = _backup(out, backup_dir, now)
    _atomic_write_json(out, events)
    digest = _sha256(out)
    _write_audit(
        backup_dir,
        {
            "generated_at": (now or datetime.now()).isoformat(timespec="seconds"),
            "status": "ok",
            "source": source,
            "path": str(out),
            "symbols": len(events),
            "events": total,
            "added": added,
            "skipped": skipped,
            "sha256": digest,
            "backup": str(backup) if backup else "",
        },
    )
    print(
        f"已写入 {out}：来源={source} 品种={len(events)} 事件={total} 新增={added} "
        f"sha256={digest} 备份={backup if backup else '无（首次生成）'}"
    )
    if skipped:
        print(f"[跳过] {len(skipped)} 个换月日无可用数据（未伪造）：")
        for reason in skipped:
            print(f"  - {reason}")
    return backup


def _api_fetcher(api: object) -> object:
    """把 ExHq 连接包装成 fetch_one(symbol, suffix, day) 注入点。"""
    import fetch_exhq  # 延迟导入：TDX 模式不加载 pytdx

    def fetch(symbol: str, suffix: str, day: str) -> object:
        return fetch_exhq.fetch_one(
            api,
            symbol,
            "1m",
            True,
            API_ONLY_TODAY_BARS,
            suffix=suffix,
            target_day=day,
        )

    return fetch


def main() -> int:
    parser = argparse.ArgumentParser(description="生成换月事件（TDX 本地导出 / ExHq API）")
    parser.add_argument(
        "--source", choices=[SOURCE_TDX, SOURCE_API], default=SOURCE_TDX, help="数据来源"
    )
    parser.add_argument("--src", default="/mnt/d/ds/minline", help="TDX minline 目录（tdx 来源）")
    parser.add_argument("--map", default=str(DEFAULT_MAP))
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    parser.add_argument("--backup-dir", default=str(DEFAULT_BACKUP_DIR))
    parser.add_argument("--symbols", default="", help="逗号分隔；默认全部")
    parser.add_argument("--dry-run", action="store_true", help="只打印将写入的摘要，不落盘")
    parser.add_argument("--status-json", default="", help="把本次运行状态写入该 JSON（供编排解析）")
    args = parser.parse_args()

    mapping_path = Path(args.map)
    if not mapping_path.exists():
        print(f"缺少主力映射 {mapping_path}", file=sys.stderr)
        _write_status(args.status_json, {"status": "FAIL", "error": "missing_map"})
        return 2
    mapping = json.loads(mapping_path.read_text(encoding="utf-8"))
    symbols = [s for s in args.symbols.split(",") if s] or sorted(mapping)
    out_path = Path(args.out)
    try:
        existing = _load_events(out_path)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(f"读取现有事件失败（保留原文件，不覆盖）：{exc}", file=sys.stderr)
        _write_status(args.status_json, {"status": "FAIL", "error": "unreadable_events"})
        return 2

    backup_dir = Path(args.backup_dir)
    if args.source == SOURCE_TDX:
        collected: dict[str, list[dict[str, object]]] = {}
        skipped: list[str] = []
        for index, symbol in enumerate(symbols, start=1):
            rows, reason = _tdx_events(Path(args.src), symbol, mapping.get(symbol, {}))
            if reason:
                print(f"[{index}/{len(symbols)}] {symbol}: {reason}")
                skipped.append(f"{symbol}: {reason}")
                continue
            if rows:
                collected[symbol] = rows
            print(f"[{index}/{len(symbols)}] {symbol}: {len(rows)} 次换月")
        if not collected and not args.dry_run:
            print(f"[保留] 未生成任何换月事件，{out_path} 不变", file=sys.stderr)
            _write_status(
                args.status_json,
                {"status": "FAIL", "error": "no_events", "added_symbols": []},
            )
            return 1
        # 与 api 分支一致：只在既有事件上增量合并。部分品种缺 L7/L8 时，
        # 缺数据品种的旧事件必须保留，不能被整文件覆盖删除（F-94 复审严重 2）。
        merged, added = merge_events(existing, collected)
        write_events(
            out_path,
            merged,
            source=SOURCE_TDX,
            added=added,
            skipped=skipped,
            backup_dir=backup_dir,
            dry_run=args.dry_run,
        )
        _write_status(
            args.status_json,
            {
                "status": "DRY_RUN" if args.dry_run else "OK",
                "source": SOURCE_TDX,
                "added": added,
                "added_symbols": _added_symbols(existing, merged),
                "events": sum(len(rows) for rows in merged.values()),
                "skipped": skipped,
                "skipped_count": len(skipped),
            },
        )
        return 0

    skipped = []
    collected = {}
    try:
        import fetch_exhq  # 延迟导入：仅 api 来源需要 pytdx
    except Exception as exc:  # noqa: BLE001 - 缺少 pytdx 时明确失败，不静默
        print(f"加载 ExHq 模块失败：{exc}", file=sys.stderr)
        _write_status(args.status_json, {"status": "FAIL", "error": "exhq_import"})
        return 2
    api = fetch_exhq.connect()
    try:
        collected, skipped = _api_events(mapping, existing, symbols, _api_fetcher(api))
    finally:
        with contextlib.suppress(Exception):
            api.close()

    merged, added = merge_events(existing, collected)
    if added == 0 and not args.dry_run:
        print(f"无新增换月事件，保留 {out_path} 不变（跳过 {len(skipped)} 个待取日期）")
        for reason in skipped:
            print(f"  - {reason}")
        _write_status(
            args.status_json,
            {
                "status": "NO_CHANGE",
                "source": SOURCE_API,
                "added": 0,
                "added_symbols": [],
                "events": sum(len(rows) for rows in merged.values()),
                "skipped": skipped,
                "skipped_count": len(skipped),
            },
        )
        return 0
    write_events(
        out_path,
        merged,
        source=SOURCE_API,
        added=added,
        skipped=skipped,
        backup_dir=backup_dir,
        dry_run=args.dry_run,
    )
    _write_status(
        args.status_json,
        {
            "status": "DRY_RUN" if args.dry_run else "OK",
            "source": SOURCE_API,
            "added": added,
            "added_symbols": _added_symbols(existing, merged),
            "events": sum(len(rows) for rows in merged.values()),
            "skipped": skipped,
            "skipped_count": len(skipped),
        },
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
