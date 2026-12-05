"""@owner backend
@scope data
@stability stable
@since 2026-12-04
@doc backend/scripts/README.md

只读审计换月事件与 1m Parquet 的价格对齐情况（夜盘/收盘后修复前评估）。

口径
- 对每个换月事件，取该品种 1m 在事件 ts 的 bar；没有则取事件 ts 后 1 小时内
  第一根。事件 ts 之前的数据不参与，避免把换月前 bar 误判成新合约。
- 用该 bar 的 open/close 与事件的 old_price/new_price 比较，容差为
  ``max(0.01, |expected| * 1e-4)``（绝对 0.01 或相对 1e-4，取较大者）。
- 状态：
  * ``new``：open/close 至少一个匹配 new_price，且都不匹配 old_price；
  * ``old``：至少一个匹配 old_price，且都不匹配 new_price；
  * ``both``：同时匹配 old/new（换月发生在该 bar 内，或价差小于容差）；
  * ``unknown``：都不匹配（价差过大、事件价格缺失或非价格因素）；
  * ``no_bar``：无 1m 文件 / 事件 ts 后 1 小时内无 bar（旧事件无数据不报错）。
- ``action``：new→keep_new，old→needs_old，both/unknown→manual，no_bar→no_bar，
  只作为收盘后修复的提示，本脚本不修改任何 Parquet。

本脚本全程只读：不写 bars、不写 roll_events、不访问网络。输出 JSON（全量明细）
和 Markdown（按状态/品种汇总 + old/both/unknown 明细）到 ``--output-dir``。

用法（容器内 / backend 目录）：
    PYTHONPATH=src python3 scripts/data/audit_roll_alignment.py
    PYTHONPATH=src python3 scripts/data/audit_roll_alignment.py \
        --symbols rb,cu,AP --start 2025-01-01 --end 2025-12-31
    PYTHONPATH=src python3 scripts/data/audit_roll_alignment.py \
        --output-dir data/acceptance/20261204/roll-alignment
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from futures_trading.common.contract_key import contract_key  # noqa: E402
from futures_trading.trading.infrastructure.parquet_store import DATA_ROOT  # noqa: E402

DEFAULT_EVENTS = DATA_ROOT / "roll_events_validated.json"
DEFAULT_BARS_DIR = DATA_ROOT / "bars" / "1m"
DEFAULT_OUTPUT_DIR = DATA_ROOT / "acceptance" / "roll-alignment"
JSON_NAME = "roll_alignment.json"
MARKDOWN_NAME = "roll_alignment.md"

# 事件 ts 之后允许取第一根 bar 的窗口。
BAR_LOOKAHEAD = np.timedelta64(1, "h")
ABS_TOLERANCE = 0.01
REL_TOLERANCE = 1e-4

STATUSES = ("new", "old", "both", "unknown", "no_bar")
ACTION_BY_STATUS = {
    "new": "keep_new",
    "old": "needs_old",
    "both": "manual",
    "unknown": "manual",
    "no_bar": "no_bar",
}


@dataclass(frozen=True)
class AuditReport:
    """一次审计的完整结果（JSON 全量明细 + Markdown 汇总共用）。"""

    generated_at: str
    total: int
    status: dict[str, int]
    by_symbol: dict[str, dict[str, int]]
    rows: list[dict[str, object]]


def load_events(path: Path) -> dict[str, list[dict[str, object]]]:
    """读取 ``{symbol: [event...]}``；结构非法时抛 ValueError，不写任何文件。"""
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"{path} 不是 {{symbol: [event...]}}")
    return {
        str(symbol): [dict(row) for row in rows if isinstance(row, dict)]
        for symbol, rows in raw.items()
        if isinstance(rows, list)
    }


def parse_moment(value: str, *, end: bool) -> datetime:
    """解析 --start/--end；纯日期时 end 取当日 23:59:59.999999（闭区间）。"""
    text = value.strip()
    try:
        moment = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"非法时间 {value!r}：需要 ISO 日期/时间") from exc
    if end and len(text) == 10:
        return moment.replace(hour=23, minute=59, second=59, microsecond=999999)
    return moment


def load_bars_frame(bars_dir: Path, symbol: str) -> pd.DataFrame | None:
    """读取某品种 1m；文件不存在返回 None，读取/结构异常告警后按无数据返回。"""
    candidates = [symbol]
    swapped = symbol.swapcase()
    if swapped != symbol:
        candidates.append(swapped)
    for candidate in candidates:
        path = bars_dir / f"{candidate}.parquet"
        if not path.exists():
            continue
        try:
            frame = pd.read_parquet(path)
        except Exception as exc:  # noqa: BLE001 - 审计脚本按无数据跳过，不中断整批
            print(f"[警告] 读取 {path} 失败，按 no_bar 处理：{exc}", file=sys.stderr)
            return None
        required = {"ts", "open", "close"}
        if not required.issubset(frame.columns):
            print(
                f"[警告] {path} 缺少列 {sorted(required - set(frame.columns))}，按 no_bar 处理",
                file=sys.stderr,
            )
            return None
        frame = frame.copy()
        frame["ts"] = pd.to_datetime(frame["ts"])
        return frame.sort_values("ts", ignore_index=True)
    return None


def find_bar(frame: pd.DataFrame, event_ts: pd.Timestamp) -> pd.Series | None:
    """取事件 ts 的 bar；缺失则取事件 ts 后 1 小时内第一根（按 ts 升序）。"""
    times = frame["ts"].to_numpy(dtype="datetime64[ns]")
    target = event_ts.to_datetime64()
    index = int(times.searchsorted(target, side="left"))
    if index >= len(times):
        return None
    if times[index] - target > BAR_LOOKAHEAD:
        return None
    return frame.iloc[index]


def near(actual: float, expected: float) -> bool:
    """价格是否在容差内：绝对 0.01 或相对 1e-4，取较大者。"""
    return abs(actual - expected) <= max(ABS_TOLERANCE, abs(expected) * REL_TOLERANCE)


def classify_status(
    open_price: float | None,
    close_price: float | None,
    old_price: float | None,
    new_price: float | None,
) -> str:
    """按 open/close 与 old/new 的匹配情况返回 new/old/both/unknown。"""
    if open_price is None or close_price is None or old_price is None or new_price is None:
        return "unknown"
    matches_old = near(open_price, old_price) or near(close_price, old_price)
    matches_new = near(open_price, new_price) or near(close_price, new_price)
    if matches_old and matches_new:
        return "both"
    if matches_old:
        return "old"
    if matches_new:
        return "new"
    return "unknown"


def _safe_float(value: object) -> float | None:
    """JSON/Parquet 标量 → float；None/NaN/非法值返回 None。"""
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _contract_text(value: object) -> str:
    """Parquet contract 列 → 规范身份键；None/NaN → 空串。"""
    if value is None:
        return ""
    try:
        if pd.isna(value):
            return ""
    except (TypeError, ValueError):
        pass
    return contract_key(value)


def _timestamp_text(value: object) -> str:
    return str(pd.Timestamp(value))


def _event_row(
    symbol: str,
    event_ts: pd.Timestamp,
    event: dict[str, object],
    bar: pd.Series | None,
) -> dict[str, object]:
    old_price = _safe_float(event.get("old_price"))
    new_price = _safe_float(event.get("new_price"))
    if bar is None:
        status = "no_bar"
        bar_ts: str | None = None
        current_open: float | None = None
        current_close: float | None = None
        current_contract = ""
    else:
        current_open = _safe_float(bar.get("open"))
        current_close = _safe_float(bar.get("close"))
        current_contract = _contract_text(bar.get("contract"))
        status = classify_status(current_open, current_close, old_price, new_price)
        bar_ts = _timestamp_text(bar.get("ts"))
    return {
        "symbol": symbol,
        "ts": _timestamp_text(event_ts),
        "bar_ts": bar_ts,
        "old_contract": str(event.get("old_contract", "")),
        "new_contract": str(event.get("new_contract", "")),
        "old_price": old_price,
        "new_price": new_price,
        "current_open": current_open,
        "current_close": current_close,
        "current_contract": current_contract,
        "status": status,
        "action": ACTION_BY_STATUS[status],
    }


def audit_events(
    events: dict[str, list[dict[str, object]]],
    bars_dir: Path,
    *,
    start: datetime | None = None,
    end: datetime | None = None,
    symbols: set[str] | None = None,
) -> list[dict[str, object]]:
    """审计事件并按 symbol/ts 升序返回明细；无 1m 数据的旧事件记 no_bar。"""
    rows: list[dict[str, object]] = []
    for symbol in sorted(events):
        if symbols is not None and symbol not in symbols:
            continue
        pending: list[tuple[pd.Timestamp, dict[str, object]]] = []
        for event in events[symbol]:
            raw_ts = event.get("ts")
            if raw_ts is None:
                continue
            try:
                event_ts = pd.Timestamp(str(raw_ts))
            except (TypeError, ValueError):
                print(f"[警告] {symbol} 事件 ts 非法：{raw_ts!r}，跳过", file=sys.stderr)
                continue
            if start is not None and event_ts.to_pydatetime() < start:
                continue
            if end is not None and event_ts.to_pydatetime() > end:
                continue
            pending.append((event_ts, event))
        if not pending:
            continue
        frame = load_bars_frame(bars_dir, symbol)
        for event_ts, event in sorted(pending, key=lambda item: item[0]):
            bar = find_bar(frame, event_ts) if frame is not None else None
            rows.append(_event_row(symbol, event_ts, event, bar))
    return rows


def summarize(rows: list[dict[str, object]]) -> tuple[dict[str, int], dict[str, dict[str, int]]]:
    """返回 (按状态计数, 按品种×状态计数)；所有状态键都补齐为 0。"""
    status = {name: 0 for name in STATUSES}
    by_symbol: dict[str, dict[str, int]] = {}
    for row in rows:
        name = str(row["status"])
        status[name] += 1
        symbol = str(row["symbol"])
        counts = by_symbol.setdefault(symbol, {key: 0 for key in STATUSES})
        counts[name] += 1
    return status, by_symbol


def build_report(rows: list[dict[str, object]]) -> AuditReport:
    """汇总审计行；generated_at 使用本地时间（容器已设 Asia/Shanghai）。"""
    status, by_symbol = summarize(rows)
    return AuditReport(
        generated_at=datetime.now().isoformat(timespec="seconds"),
        total=len(rows),
        status=status,
        by_symbol=by_symbol,
        rows=rows,
    )


def _format_number(value: object) -> str:
    return "-" if value is None else str(value)


def render_markdown(report: AuditReport) -> str:
    """渲染 Markdown 汇总：状态表、品种表、需关注事件明细（不含 no_bar 明细）。"""
    lines = [
        "# Roll alignment audit",
        "",
        f"- 生成时间：{report.generated_at}",
        f"- 事件总数：{report.total}",
        f"- 状态：`{json.dumps(report.status, ensure_ascii=False)}`",
        f"- 判定：bar open/close 与 old/new price 比较；容差 max({ABS_TOLERANCE}, 相对 {REL_TOLERANCE})",
        "",
        "## 按状态",
        "",
        "| status | count |",
        "|---|---:|",
    ]
    for name in STATUSES:
        lines.append(f"| {name} | {report.status[name]} |")

    lines.extend(
        [
            "",
            "## 按品种",
            "",
            "| symbol | new | old | both | unknown | no_bar | total |",
            "|---|---:|---:|---:|---:|---:|---:|",
        ]
    )
    for symbol, counts in report.by_symbol.items():
        lines.append(
            f"| {symbol} | {counts['new']} | {counts['old']} | {counts['both']} | "
            f"{counts['unknown']} | {counts['no_bar']} | {sum(counts.values())} |"
        )

    lines.extend(
        [
            "",
            "## 需关注事件（old / both / unknown）",
            "",
            "| symbol | ts | bar_ts | old_contract | new_contract | old_price | new_price | "
            "current_open | current_close | current_contract | status | action |",
            "|---|---|---|---|---|---:|---:|---:|---:|---|---|---|",
        ]
    )
    focus_rows = [
        row for row in report.rows if row["status"] in {"old", "both", "unknown"}
    ]
    for row in focus_rows:
        lines.append(
            f"| {row['symbol']} | {row['ts']} | {_format_number(row['bar_ts'])} | "
            f"{row['old_contract']} | {row['new_contract']} | "
            f"{_format_number(row['old_price'])} | {_format_number(row['new_price'])} | "
            f"{_format_number(row['current_open'])} | {_format_number(row['current_close'])} | "
            f"{row['current_contract']} | {row['status']} | {row['action']} |"
        )
    if not focus_rows:
        lines.append("| — | — | — | — | — | — | — | — | — | — | — | — |")
    lines.extend(
        [
            "",
            f"> `no_bar` 共 {report.status['no_bar']} 条，多为早于 1m 数据起点的旧事件，"
            "只计数不逐条列出。",
            "",
        ]
    )
    return "\n".join(lines)


def write_report(report: AuditReport, output_dir: Path) -> tuple[Path, Path]:
    """原子写入 JSON + Markdown；只写报告目录，不触碰任何 Parquet。"""
    output_dir.mkdir(parents=True, exist_ok=True)
    json_path = output_dir / JSON_NAME
    md_path = output_dir / MARKDOWN_NAME
    payload = {
        "generated_at": report.generated_at,
        "total": report.total,
        "status": report.status,
        "by_symbol": report.by_symbol,
        "rows": report.rows,
    }
    for path, text in (
        (json_path, json.dumps(payload, ensure_ascii=False, indent=2)),
        (md_path, render_markdown(report)),
    ):
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        try:
            tmp.write_text(text, encoding="utf-8")
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)
    return json_path, md_path


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="只读审计换月事件与 1m bar 的价格对齐（不修改 Parquet）"
    )
    parser.add_argument(
        "--events", default=str(DEFAULT_EVENTS), help="换月事件 JSON（默认 validated）"
    )
    parser.add_argument(
        "--bars-dir", default=str(DEFAULT_BARS_DIR), help="1m Parquet 目录"
    )
    parser.add_argument("--start", default="", help="事件 ts 起始（ISO，闭区间）")
    parser.add_argument("--end", default="", help="事件 ts 结束（ISO；纯日期含当日）")
    parser.add_argument("--symbols", default="", help="逗号分隔品种；缺省全部")
    parser.add_argument(
        "--output-dir",
        default=str(DEFAULT_OUTPUT_DIR),
        help="报告输出目录（JSON + Markdown）",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    events_path = Path(args.events)
    if not events_path.exists():
        print(f"缺少 {events_path}", file=sys.stderr)
        return 2
    try:
        start = parse_moment(args.start, end=False) if args.start else None
        end = parse_moment(args.end, end=True) if args.end else None
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if start is not None and end is not None and start > end:
        print("--start 晚于 --end", file=sys.stderr)
        return 2
    symbols = (
        None
        if not args.symbols or args.symbols == "all"
        else {symbol for symbol in args.symbols.split(",") if symbol}
    )
    try:
        events = load_events(events_path)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(f"读取事件失败：{exc}", file=sys.stderr)
        return 2

    rows = audit_events(
        events,
        Path(args.bars_dir),
        start=start,
        end=end,
        symbols=symbols,
    )
    report = build_report(rows)
    json_path, md_path = write_report(report, Path(args.output_dir))
    print(
        json.dumps(
            {
                "total": report.total,
                "status": report.status,
                "symbols": len(report.by_symbol),
                "json": str(json_path),
                "markdown": str(md_path),
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
