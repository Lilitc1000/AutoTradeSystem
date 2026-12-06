#!/usr/bin/env python3
"""用 TQ 具体合约日线 open 生成换月事件（唯一生产入口）。

背景与口径
- `main_contract_history.json`（TQ KQ.m 主力映射）是换月日期与 old/new 合约的
  唯一权威；本脚本只负责为 mapping 里的每次合约切换补价格与事件时间。
- 价格取 **TQ 具体合约日线** 在换月交易日的 `open`（盘中首根日 K 开盘即可得，
  不依赖收盘；只影响 live 价格锚，历史重建不受影响）：
  old_price = old_contract 在该交易日日线 open，new_price = new_contract 同日 open。
  L7/L8 仅用于离线补数据/校验（`fetch_secondary_contract_map.py`、
  `resolve_l7_underlying.py` 等），不参与本脚本生产。
- TQ 日线 datetime 是 UTC 16:00（= 次日 00:00 CST），归一到 CST 交易日后按日期取数。
- 事件 ts（换月交易日可获取日盘首根，仅价格校验/前端标记锚点）：
  * 已有旧事件（同 symbol+old+new，且 ts 所属交易日匹配 roll date）优先沿用旧 ts；
    但 CFFEX 金融品种的历史 09:00（商品口径）/集合竞价 09:25 不是可交易首根，
    复用时纠正为 09:30，避免再次生成错误锚点；
  * 新事件：有夜盘品种 = previous_trading_day(roll_date) 21:00；无夜盘商品 =
    roll_date 09:00；CFFEX 金融（IF/IH/IC/IM/T/TF/TS/TL）= roll_date 09:30
    （09:25 集合竞价不生成事件）。交易日历不可用 → 该事件 fail-closed 跳过并记录，
    绝不猜日期。
- 无夜盘判定使用 `trading_sessions.static_sessions` 的精确 session 表，而不是
  `has_night`：后者基于宽表 `NO_NIGHT`，jd/si 等无夜盘品种仍返回 True（历史坑）。

安全语义
- 读取 `--existing`（默认生产 `roll_events.json`）作为基线，只重算 `--symbols`
  指定品种；其他品种、以及目标品种中无法重算（缺日线/缺日历）的旧事件全部保留，
  不整文件覆盖删除。
- 输出默认 `/tmp/roll_events_tq.json`（不覆盖生产）；写前备份目标文件、原子替换、
  写审计；`--dry-run` 只打印摘要不落盘。
- `--status-json` 输出本轮统计（added/updated/missing/added_symbols/skipped），
  供 `refresh_roll_data.py`/maintenance 只校验新增品种并透传历史缺口。

用法（app 容器内，需 TQ_USER/TQ_PASS 或 .devcontainer/.env）：
  PYTHONPATH=src python3 scripts/data/build_roll_events.py --symbols jd \
      --out /tmp/roll_events_tq_jd.json
  PYTHONPATH=src python3 scripts/data/build_roll_events.py --symbols all \
      --out /tmp/roll_events_tq_all.json
  PYTHONPATH=src python3 scripts/data/build_roll_events.py --symbols jd --dry-run
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, time
from pathlib import Path
from typing import Any

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from futures_trading.common.instrument_registry import get_instrument  # noqa: E402
from futures_trading.common.trading_calendar import (  # noqa: E402
    TradingCalendarError,
    previous_trading_day,
    trading_day_of,
)
from futures_trading.trading.domain.model.instrument import TradingSession  # noqa: E402
from futures_trading.trading.infrastructure.parquet_store import DATA_ROOT  # noqa: E402
from futures_trading.trading.infrastructure.trading_sessions import (  # noqa: E402
    static_sessions,
)

DEFAULT_MAP = DATA_ROOT / "main_contract_history.json"
DEFAULT_EXISTING = DATA_ROOT / "roll_events.json"
DEFAULT_OUT = Path("/tmp/roll_events_tq.json")
DEFAULT_BACKUP_DIR = DATA_ROOT / "backups" / "roll_tq"
AUDIT_NAME = "roll_events_tq.audit.json"
SOURCE = "tq_daily"
DAILY_SECONDS = 86400
DAILY_LENGTH = 8000
NIGHT_START = time(21, 0)
DAY_START = time(9, 0)
# CFFEX 金融品种日盘 09:30 开盘（09:25 集合竞价不算可交易首根，不生成事件）。
CFFEX_DAY_FIRST_BAR = time(9, 30)
CFFEX_SYMBOLS = frozenset({"IF", "IH", "IC", "IM", "T", "TF", "TS", "TL"})

PrevTradingDay = Callable[[date], date]
TradingDayOf = Callable[[datetime], date]
SessionsFn = Callable[[str], Sequence[TradingSession]]
FetchDaily = Callable[[str, str], Mapping[date, float]]


@dataclass(frozen=True)
class RollPlan:
    """一次 mapping 换月：roll_date 当天主力从 old 切到 new。"""

    roll_date: date
    old_contract: str
    new_contract: str


@dataclass
class SymbolStats:
    """单品种处理统计（用于回报与审计）。"""

    generated: int = 0
    added: int = 0
    updated: int = 0
    unchanged: int = 0
    missing: list[str] = field(default_factory=list)
    error: str = ""


@dataclass
class BuildResult:
    """整批处理结果：合并后事件 + 统计。"""

    events: dict[str, list[dict[str, object]]]
    stats: dict[str, SymbolStats]
    preserved_events: int = 0

    def totals(self) -> dict[str, int]:
        return {
            "generated": sum(item.generated for item in self.stats.values()),
            "added": sum(item.added for item in self.stats.values()),
            "updated": sum(item.updated for item in self.stats.values()),
            "unchanged": sum(item.unchanged for item in self.stats.values()),
            "missing": sum(len(item.missing) for item in self.stats.values()),
            "errors": sum(1 for item in self.stats.values() if item.error),
            "preserved_events": self.preserved_events,
            "total_events": sum(len(rows) for rows in self.events.values()),
        }


def plan_rolls(mapping: Mapping[str, str]) -> list[RollPlan]:
    """把 {YYYY-MM-DD: contract} 映射转成换月列表（只在合约变化处生成）。

    首个交易日不是换月；同日多 key 时按日期字符串排序，与既有
    plan_rolls 口径一致。mapping 键非法时抛 ValueError，
    调用方按品种记录错误，不静默跳过。
    """
    prev: str | None = None
    plans: list[RollPlan] = []
    for day_text, contract in sorted(mapping.items()):
        roll_date = datetime.strptime(day_text, "%Y-%m-%d").date()
        if prev is not None and contract != prev:
            plans.append(RollPlan(roll_date, prev, contract))
        prev = contract
    return plans


def normalize_daily_opens(frame: pd.DataFrame | None) -> dict[date, float]:
    """TQ 日线 → {CST 交易日: open}。

    TQ daily 的 datetime 是 UTC 16:00（对应下一 CST 日 00:00），因此先转
    Asia/Shanghai 再取日期。空 frame/无效行（open 为 NaN/<=0）忽略；
    同一天重复行以后出现的值为准（TQ 正常不会重复）。
    """
    if frame is None or frame.empty:
        return {}
    opens: dict[date, float] = {}
    if "datetime" not in frame.columns or "open" not in frame.columns:
        return {}
    stamps = pd.to_datetime(frame["datetime"], unit="ns", utc=True).dt.tz_convert(
        "Asia/Shanghai"
    )
    for stamp, price in zip(stamps, frame["open"], strict=True):
        try:
            value = float(price)
        except (TypeError, ValueError):
            continue
        if value != value or value <= 0:  # NaN 或非法价格
            continue
        opened = stamp.date()
        if isinstance(opened, date):
            opens[opened] = value
    return opens


def symbol_has_night(
    symbol: str, sessions_fn: SessionsFn = static_sessions
) -> bool | None:
    """精确判定品种是否有夜盘；未知品种返回 None（fail-closed）。

    不能直接用 `trading_sessions.has_night`：其宽表 `NO_NIGHT` 不含 jd/si 等
    无夜盘品种，会误判为有夜盘并生成 21:00 事件。`static_sessions` 是精确表。
    """
    sessions = sessions_fn(symbol)
    if not sessions:
        return None
    return any(session.start.hour >= 20 for session in sessions)


def symbol_is_cffex(symbol: str) -> bool:
    """按品种代码判定是否中金所金融期货（兼容合约代码 IF2612/T2612）。

    CFFEX 金融品种日盘 09:30 才可交易，09:25 集合竞价不是事件锚点。
    """
    code = "".join(ch for ch in symbol if not ch.isdigit()).upper()
    return code in CFFEX_SYMBOLS


def _normalize_reused_ts(ts_text: str, *, cffex: bool) -> str:
    """复用旧 ts 时纠正 CFFEX 错误锚点（09:00/09:25 → 09:30）。

    历史数据曾把 CFFEX 事件写成商品口径 09:00（甚至集合竞价 09:25），
    两者都不是可交易首根。复用旧事件时必须归一为 09:30，否则重新生成会
    继续产出 09:00；日期与其它字段不变。
    """
    if not cffex:
        return ts_text
    try:
        moment = datetime.fromisoformat(ts_text)
    except ValueError:
        return ts_text
    if moment.hour == 9 and moment.minute < CFFEX_DAY_FIRST_BAR.minute:
        return moment.replace(
            hour=CFFEX_DAY_FIRST_BAR.hour,
            minute=CFFEX_DAY_FIRST_BAR.minute,
            second=0,
            microsecond=0,
        ).isoformat()
    return ts_text


def _ts_matches_roll_date(
    ts_text: str,
    roll_date: date,
    *,
    trading_day_of_fn: TradingDayOf = trading_day_of,
) -> bool:
    """旧事件 ts 是否属于该 roll_date 的交易日。"""
    if ts_text[:10] == roll_date.isoformat():
        return True
    try:
        moment = datetime.fromisoformat(ts_text)
    except ValueError:
        return False
    try:
        return trading_day_of_fn(moment) == roll_date
    except TradingCalendarError:
        return False


def select_event_ts(
    plan: RollPlan,
    existing_rows: Iterable[Mapping[str, object]],
    *,
    has_night: bool,
    cffex: bool = False,
    prev_day_fn: PrevTradingDay = previous_trading_day,
    trading_day_of_fn: TradingDayOf = trading_day_of,
) -> str:
    """选择事件 ts：优先沿用旧事件 ts，否则按可交易首根规则新算。

    旧事件匹配同 (old_contract, new_contract) 且交易日等于 roll_date；同 pair
    但 roll_date 不同（主力往返回切）不复用旧 ts，按本次 roll_date 新算。CFFEX
    旧 ts 若为 09:00/09:25，复用前纠正为 09:30（见 ``_normalize_reused_ts``）。
    新事件：有夜盘 = previous_trading_day(roll_date) 21:00；无夜盘商品 =
    roll_date 09:00；CFFEX 金融 = roll_date 09:30。交易日历不可用时由
    prev_day_fn 抛 TradingCalendarError，调用方 fail-closed。
    """
    candidates = [
        str(row.get("ts", ""))
        for row in existing_rows
        if str(row.get("old_contract", "")) == plan.old_contract
        and str(row.get("new_contract", "")) == plan.new_contract
        and row.get("ts")
    ]
    for ts_text in candidates:
        if _ts_matches_roll_date(
            ts_text, plan.roll_date, trading_day_of_fn=trading_day_of_fn
        ):
            return _normalize_reused_ts(ts_text, cffex=cffex)
    # 同 (old,new) 可能是主力往返回切（不同 roll_date），旧 ts 不可复用，
    # 必须按本次 roll_date 新算，否则两条事件会共用同一 ts（历史重复数据）。
    if has_night:
        prev = prev_day_fn(plan.roll_date)
        return f"{prev.isoformat()}T{NIGHT_START.strftime('%H:%M')}:00"
    day_start = CFFEX_DAY_FIRST_BAR if cffex else DAY_START
    return f"{plan.roll_date.isoformat()}T{day_start.strftime('%H:%M')}:00"


def _event_from_plan(
    plan: RollPlan,
    ts: str,
    old_price: float,
    new_price: float,
) -> dict[str, object]:
    return {
        "ts": ts,
        "old_contract": plan.old_contract,
        "new_contract": plan.new_contract,
        "old_price": str(old_price),
        "new_price": str(new_price),
        "source": SOURCE,
    }


def build_symbol_events(
    symbol: str,
    mapping: Mapping[str, str],
    existing_rows: Sequence[Mapping[str, object]],
    fetch_daily: FetchDaily,
    *,
    sessions_fn: SessionsFn = static_sessions,
    prev_day_fn: PrevTradingDay = previous_trading_day,
    trading_day_of_fn: TradingDayOf = trading_day_of,
) -> tuple[list[dict[str, object]], SymbolStats]:
    """生成单品种全部可重算事件；单事件缺日线/缺日历只跳过该事件。"""
    stats = SymbolStats()
    has_night = symbol_has_night(symbol, sessions_fn)
    if has_night is None:
        stats.error = "未注册或无静态交易时段"
        return [], stats
    cffex = symbol_is_cffex(symbol)
    try:
        plans = plan_rolls(mapping)
    except ValueError as exc:
        stats.error = f"mapping 日期非法: {exc}"
        return [], stats
    rows: list[dict[str, object]] = []
    for plan in plans:
        old_opens = fetch_daily(symbol, plan.old_contract)
        new_opens = fetch_daily(symbol, plan.new_contract)
        old_price = old_opens.get(plan.roll_date)
        new_price = new_opens.get(plan.roll_date)
        if old_price is None or new_price is None:
            stats.missing.append(
                f"{plan.roll_date} {plan.old_contract}->{plan.new_contract}: "
                f"缺日线 old={'有' if old_price is not None else '无'} "
                f"new={'有' if new_price is not None else '无'}"
            )
            continue
        try:
            ts = select_event_ts(
                plan,
                existing_rows,
                has_night=has_night,
                cffex=cffex,
                prev_day_fn=prev_day_fn,
                trading_day_of_fn=trading_day_of_fn,
            )
        except TradingCalendarError as exc:
            stats.missing.append(
                f"{plan.roll_date} {plan.old_contract}->{plan.new_contract}: "
                f"交易日历不可用（fail-closed）: {exc}"
            )
            continue
        rows.append(_event_from_plan(plan, ts, float(old_price), float(new_price)))
    rows.sort(key=lambda item: str(item["ts"]))
    stats.generated = len(rows)
    return rows, stats


def merge_symbol_events(
    existing_rows: Sequence[Mapping[str, object]],
    computed_rows: Sequence[Mapping[str, object]],
    stats: SymbolStats,
) -> list[dict[str, object]]:
    """同 (old,new,ts) 更新价格/source，其余旧事件保留，缺失事件追加。

    ts 以旧事件为准（select_event_ts 已沿用）；同 pair 不同 roll_date 的
    回切事件因 ts 不同各自保留，不会互相覆盖。目标品种中无法重算的旧事件
    不删除（由 existing_rows 原样复制保留），满足"不整文件删除"。
    """
    rows = [dict(row) for row in existing_rows]
    index_by_key: dict[tuple[str, str, str], list[int]] = {}
    for index, row in enumerate(rows):
        key = (
            str(row.get("old_contract", "")),
            str(row.get("new_contract", "")),
            str(row.get("ts", "")),
        )
        index_by_key.setdefault(key, []).append(index)
    for computed in computed_rows:
        key = (
            str(computed.get("old_contract", "")),
            str(computed.get("new_contract", "")),
            str(computed.get("ts", "")),
        )
        candidates = index_by_key.get(key, [])
        if candidates:
            index = candidates.pop(0)
            before = rows[index]
            after = dict(before)
            after["old_price"] = computed["old_price"]
            after["new_price"] = computed["new_price"]
            after["source"] = computed["source"]
            if after == before:
                stats.unchanged += 1
            else:
                stats.updated += 1
            rows[index] = after
            continue
        rows.append(dict(computed))
        index_by_key.setdefault(key, []).append(len(rows) - 1)
        stats.added += 1
    rows.sort(key=lambda item: str(item.get("ts", "")))
    return rows


def build_roll_events(
    mapping: Mapping[str, Mapping[str, str]],
    existing: Mapping[str, Sequence[Mapping[str, object]]],
    symbols: Sequence[str],
    fetch_daily: FetchDaily,
    *,
    sessions_fn: SessionsFn = static_sessions,
    prev_day_fn: PrevTradingDay = previous_trading_day,
    trading_day_of_fn: TradingDayOf = trading_day_of,
) -> BuildResult:
    """重算指定品种并与现有事件合并；其他品种原样保留。"""
    merged = {symbol: [dict(row) for row in rows] for symbol, rows in existing.items()}
    stats: dict[str, SymbolStats] = {}
    for symbol in symbols:
        existing_rows = merged.get(symbol, [])
        computed, symbol_stats = build_symbol_events(
            symbol,
            mapping.get(symbol, {}),
            existing_rows,
            fetch_daily,
            sessions_fn=sessions_fn,
            prev_day_fn=prev_day_fn,
            trading_day_of_fn=trading_day_of_fn,
        )
        if computed:
            merged[symbol] = merge_symbol_events(existing_rows, computed, symbol_stats)
        stats[symbol] = symbol_stats
    # 保留的事件 = 非目标品种全部事件 + 目标品种中未参与重算的旧事件。
    preserved = 0
    for symbol, rows in existing.items():
        item = stats.get(symbol)
        if item is None:
            preserved += len(rows)
        else:
            preserved += max(0, len(rows) - item.updated - item.unchanged)
    return BuildResult(
        events={k: v for k, v in merged.items() if v},
        stats=stats,
        preserved_events=preserved,
    )


def load_events(path: Path) -> dict[str, list[dict[str, object]]]:
    """读取 {symbol: [event...]}；文件不存在返回空（新建场景）。"""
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


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def backup_file(path: Path, backup_dir: Path, now: datetime | None = None) -> Path | None:
    """备份已存在的目标文件；不存在返回 None（首次生成）。"""
    if not path.exists():
        return None
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = (now or datetime.now()).strftime("%Y%m%d-%H%M%S")
    target = backup_dir / f"{path.stem}.{stamp}{path.suffix}"
    target.write_bytes(path.read_bytes())
    return target


def atomic_write_json(path: Path, payload: object) -> None:
    """临时文件 + os.replace 原子替换，避免半截 JSON。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def write_events(
    out: Path,
    events: dict[str, list[dict[str, object]]],
    *,
    existing_path: Path,
    stats: Mapping[str, SymbolStats],
    totals: Mapping[str, int],
    backup_dir: Path = DEFAULT_BACKUP_DIR,
    dry_run: bool = False,
    now: datetime | None = None,
) -> Path | None:
    """备份 + 原子写 + 审计；dry-run 只打印摘要，返回备份路径。"""
    total = sum(len(rows) for rows in events.values())
    if dry_run:
        print(
            f"[dry-run] 待写入 {out}：品种={len(events)} 事件={total} "
            f"生成={totals['generated']} 新增={totals['added']} "
            f"更新={totals['updated']} 不变={totals['unchanged']} "
            f"缺失={totals['missing']}"
        )
        return None
    backup = backup_file(out, backup_dir, now)
    atomic_write_json(out, events)
    digest = _sha256(out)
    record: dict[str, object] = {
        "generated_at": (now or datetime.now()).isoformat(timespec="seconds"),
        "status": "ok",
        "source": SOURCE,
        "out": str(out),
        "existing": str(existing_path),
        "symbols": sorted(stats),
        "totals": dict(totals),
        "missing": {symbol: item.missing for symbol, item in stats.items() if item.missing},
        "errors": {symbol: item.error for symbol, item in stats.items() if item.error},
        "sha256": digest,
        "backup": str(backup) if backup else "",
    }
    try:
        backup_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_json(backup_dir / AUDIT_NAME, record)
    except OSError as exc:  # noqa: BLE001 - 审计非关键路径，不能回滚已写入事件
        print(f"[警告] 审计写入失败：{exc}", file=sys.stderr)
    print(
        f"已写入 {out}：品种={len(events)} 事件={total} "
        f"生成={totals['generated']} 新增={totals['added']} "
        f"更新={totals['updated']} 不变={totals['unchanged']} "
        f"缺失={totals['missing']} sha256={digest} "
        f"备份={backup if backup else '无（首次生成）'}"
    )
    return backup


def added_symbols(stats: Mapping[str, SymbolStats]) -> list[str]:
    """本次严格新增事件的品种。"""
    return sorted(symbol for symbol, item in stats.items() if item.added > 0)


def changed_symbols(stats: Mapping[str, SymbolStats]) -> list[str]:
    """本次新增或更新了事件的品种（refresh 校验集合；价格被重算也要重校验）。"""
    return sorted(
        symbol
        for symbol, item in stats.items()
        if item.added > 0 or item.updated > 0
    )


def status_payload(result: BuildResult, *, dry_run: bool = False) -> dict[str, object]:
    """生成本轮状态 JSON（refresh/maintenance 透传真实统计，不只靠退出码）。

    `skipped` 与 `missing` 同时给出：`missing` 是计数，`skipped` 是逐条原因的
    扁平列表，refresh 用 `skipped_count` 记录历史缺口，避免 OK 掩盖缺日线。
    `changed_symbols` 含新增与价格更新的品种：更新后的事件也必须重跑 validate，
    否则 validated 会继续保留旧价格。
    """
    totals = result.totals()
    skipped = [
        f"{symbol}: {reason}"
        for symbol, item in result.stats.items()
        for reason in item.missing
    ]
    skipped.extend(
        f"{symbol}: {item.error}" for symbol, item in result.stats.items() if item.error
    )
    return {
        "status": "DRY_RUN" if dry_run else "OK",
        "source": SOURCE,
        "added": totals["added"],
        "updated": totals["updated"],
        "unchanged": totals["unchanged"],
        "missing": totals["missing"],
        "added_symbols": added_symbols(result.stats),
        "changed_symbols": changed_symbols(result.stats),
        "events": totals["total_events"],
        "skipped": skipped,
        "skipped_count": len(skipped),
        "totals": totals,
    }


def write_status(path_text: str, payload: Mapping[str, object]) -> None:
    """原子写状态 JSON；失败只告警，不改变已写入的事件文件。"""
    if not path_text:
        return
    path = Path(path_text)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(
            json.dumps(dict(payload), ensure_ascii=False, indent=2), encoding="utf-8"
        )
        os.replace(tmp, path)
    except OSError as exc:  # noqa: BLE001 - 状态文件仅辅助观测
        print(f"[警告] 状态文件写入失败：{exc}", file=sys.stderr)


def _load_credentials() -> tuple[str, str]:
    """TQ 凭据：环境变量明文 → .devcontainer/.env（只读，不打印值）。"""
    user = os.getenv("TQ_USER", "")
    password = os.getenv("TQ_PASS", "")
    if user and password:
        return user, password
    env_file = Path(__file__).resolve().parents[3] / ".devcontainer" / ".env"
    if not env_file.exists():
        return "", ""
    user_plain = pass_plain = ""
    for line in env_file.read_text(encoding="utf-8").splitlines():
        if line.startswith("TQ_USER="):
            user_plain = line.split("=", 1)[1].strip().strip('"')
        elif line.startswith("TQ_PASS="):
            pass_plain = line.split("=", 1)[1].strip().strip('"')
    return user_plain, pass_plain


class TqDailyFetcher:
    """TqApi 具体合约日线取数器（按合约缓存，失败记为缺失并保留原因）。"""

    def __init__(self, api: Any) -> None:
        self._api = api
        self._cache: dict[str, dict[date, float]] = {}
        self.errors: dict[str, str] = {}

    def __call__(self, symbol: str, contract: str) -> Mapping[date, float]:
        try:
            exchange = get_instrument(symbol).exchange.value
        except KeyError:
            self.errors[contract] = "未注册品种"
            return {}
        key = f"{exchange}.{contract}"
        if key in self._cache:
            return self._cache[key]
        try:
            frame = self._api.get_kline_serial(
                key, DAILY_SECONDS, data_length=DAILY_LENGTH
            )
        except Exception as exc:  # noqa: BLE001 - 单合约取数失败按缺失处理并记录
            self.errors[key] = str(exc)[:120]
            self._cache[key] = {}
            return {}
        opens = normalize_daily_opens(frame)
        if not opens:
            self.errors[key] = "无有效日线"
        self._cache[key] = opens
        return opens


def _parse_symbols(text: str, mapping: Mapping[str, object]) -> list[str]:
    cleaned = text.strip()
    if cleaned.lower() in ("", "all", "*"):
        return sorted(mapping)
    return [item.strip() for item in cleaned.split(",") if item.strip()]


def _print_symbol_report(
    symbol: str,
    rows: Sequence[Mapping[str, object]],
    stats: SymbolStats,
    exchange: str,
) -> None:
    print(f"  {symbol}: 生成={stats.generated} 新增={stats.added} 更新={stats.updated} 不变={stats.unchanged}")
    for row in rows:
        print(
            f"    {str(row.get('ts'))[:16]} {row.get('old_contract')}->{row.get('new_contract')} "
            f"old={row.get('old_price')} new={row.get('new_price')} [{exchange}]"
        )
    for reason in stats.missing:
        print(f"    [缺失] {reason}")
    if stats.error:
        print(f"    [错误] {stats.error}")


def main() -> int:
    parser = argparse.ArgumentParser(description="用 TQ 具体合约日线 open 生成换月事件")
    parser.add_argument("--map", default=str(DEFAULT_MAP), help="main_contract_history.json")
    parser.add_argument("--symbols", default="all", help="逗号分隔；all/空 = 全部品种")
    parser.add_argument("--out", default=str(DEFAULT_OUT), help="输出 JSON（默认 /tmp，不覆盖生产）")
    parser.add_argument(
        "--existing",
        default=str(DEFAULT_EXISTING),
        help="现有事件基线（默认生产 roll_events.json，只读）",
    )
    parser.add_argument("--backup-dir", default=str(DEFAULT_BACKUP_DIR))
    parser.add_argument("--dry-run", action="store_true", help="只打印摘要，不落盘")
    parser.add_argument(
        "--status-json", default="", help="把本轮统计写入该 JSON（供 refresh 解析）"
    )
    args = parser.parse_args()

    mapping_path = Path(args.map)
    if not mapping_path.exists():
        print(f"缺少主力映射 {mapping_path}", file=sys.stderr)
        write_status(args.status_json, {"status": "FAIL", "error": "missing_map"})
        return 2
    mapping: dict[str, dict[str, str]] = json.loads(mapping_path.read_text(encoding="utf-8"))
    existing_path = Path(args.existing)
    try:
        existing = load_events(existing_path)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(f"读取现有事件失败（不覆盖）：{exc}", file=sys.stderr)
        write_status(args.status_json, {"status": "FAIL", "error": "unreadable_events"})
        return 2

    symbols = _parse_symbols(args.symbols, mapping)
    if not symbols:
        print("没有可处理的品种", file=sys.stderr)
        write_status(args.status_json, {"status": "FAIL", "error": "no_symbols"})
        return 2

    user, password = _load_credentials()
    if not user or not password:
        print("缺少 TQ_USER/TQ_PASS（环境变量或 .devcontainer/.env）", file=sys.stderr)
        write_status(args.status_json, {"status": "FAIL", "error": "missing_credentials"})
        return 2

    from tqsdk import TqApi, TqAuth

    api = TqApi(auth=TqAuth(user, password))
    try:
        fetcher = TqDailyFetcher(api)
        result = build_roll_events(mapping, existing, symbols, fetcher)
    finally:
        api.close()

    if fetcher.errors:
        print(f"[取数失败] {len(fetcher.errors)} 个合约无日线/取数异常：")
        for contract, reason in sorted(fetcher.errors.items())[:50]:
            print(f"  - {contract}: {reason}")
        if len(fetcher.errors) > 50:
            print(f"  ... 其余 {len(fetcher.errors) - 50} 条略")

    print(
        f"处理品种 {len(symbols)}：生成={sum(s.generated for s in result.stats.values())} "
        f"新增={sum(s.added for s in result.stats.values())} "
        f"更新={sum(s.updated for s in result.stats.values())} "
        f"不变={sum(s.unchanged for s in result.stats.values())} "
        f"缺失={sum(len(s.missing) for s in result.stats.values())} "
        f"错误={sum(1 for s in result.stats.values() if s.error)}"
    )
    print("== 明细 ==")
    for symbol in symbols:
        exchange = "?"
        with contextlib.suppress(KeyError):
            exchange = get_instrument(symbol).exchange.value
        _print_symbol_report(
            symbol, result.events.get(symbol, []), result.stats[symbol], exchange
        )

    totals = result.totals()
    write_events(
        Path(args.out),
        result.events,
        existing_path=existing_path,
        stats=result.stats,
        totals=totals,
        backup_dir=Path(args.backup_dir),
        dry_run=args.dry_run,
    )
    write_status(args.status_json, status_payload(result, dry_run=args.dry_run))
    if any(item.error for item in result.stats.values()):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
