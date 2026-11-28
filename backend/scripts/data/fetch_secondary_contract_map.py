#!/usr/bin/env python3
"""按日线成交量推断每日次主力合约，生成 `secondary_contract_history.json`。

背景：`fetch_contract_map.py` 只维护每日主力（TQ `KQ.m`）；L7 次主连需要知道
每个交易日除主力外的“次主力”具体合约，用于给 L7 bar 标注底层合约、校验/生成
换月事件。TQ 具体合约日线有 200+ 天历史（1m 只有约 1 个月），因此用日线
volume 推断。

口径（与 main_contract_history.json 一致，纯数据层，不改运行时/回测/事件生成）：
- TQ 日线 datetime 是 UTC 16:00，对应下一 CST 交易日；统一用
  `pd.to_datetime(raw, unit="ns", utc=True).tz_convert("Asia/Shanghai").date()`
  归一到 CST 交易日，禁止直接 `dt.date()`。
- 每个交易日排除主力（来自 main_contract_history.json），在 volume > 0 的
  候选中选 volume 最大；volume 相同取 close_oi 较大者；仍相同按合约代码排序
  （稳定）。
- 主力缺失或当日无候选时跳过该日，不猜主力。

输出（gitignore）：
  {"jd": {"2026-11-17": "jd2612", ...}, ...}

安全增量（与 fetch_contract_map.py 同构）：
- 同品种增量合并旧文件，旧品种/旧日期原样保留，新结果只能追加或覆盖同日值；
- 合并后必须覆盖旧文件的全部 (品种, 日期)，否则拒绝替换；
- 旧文件损坏/结构异常时 fail-closed（不写、保留原文件）；
- 全部品种失败（没有任何新数据）时不写文件；
- 写前备份旧文件到 `data/backups/roll/`，原子替换，并写最近一次运行审计
  （品种数/最新日期/SHA/备份路径）；支持 `--dry-run`。

用法（app 容器内，需 TQ_USER/TQ_PASS；不打印凭证）：
  PYTHONPATH=src python3 scripts/data/fetch_secondary_contract_map.py --symbols jd --days 800
  PYTHONPATH=src python3 scripts/data/fetch_secondary_contract_map.py \
      --symbols jd --days 800 --out /tmp/secondary_jd.json --backup-dir /tmp/secondary_backup
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, cast

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from futures_trading.common.contract_key import contract_key  # noqa: E402
from futures_trading.common.instrument_registry import get_instrument  # noqa: E402
from futures_trading.trading.infrastructure.parquet_store import DATA_ROOT  # noqa: E402

DEFAULT_MAIN_MAP = DATA_ROOT / "main_contract_history.json"
DEFAULT_OUT = DATA_ROOT / "secondary_contract_history.json"
DEFAULT_BACKUP_DIR = DATA_ROOT / "backups" / "roll"
AUDIT_NAME = "secondary_contract_history.audit.json"
DEFAULT_SYMBOLS = "jd"
DAILY_SECONDS = 86400
MIN_VALID_DATE = date(2000, 1, 1)


@dataclass(frozen=True)
class DailyBar:
    """单个合约某交易日的日线摘要（只保留推断次主力所需字段）。"""

    day: date
    contract: str
    volume: float
    close_oi: float


def normalize_trading_date(raw_ns: Any) -> date | None:
    """TQ 日线纳秒时间戳 → CST 交易日。

    TQ 日线 timestamp 是 UTC 16:00（对应下一 CST 交易日 00:00），必须先
    转 Asia/Shanghai 再取 date；直接 `dt.date()` 会得到前一自然日。
    """
    try:
        value = int(raw_ns)
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None
    stamp = pd.to_datetime(value, unit="ns", utc=True)
    if pd.isna(stamp):
        return None
    return cast(date, stamp.tz_convert("Asia/Shanghai").date())


def _to_float(value: object) -> float:
    """把日线字段转成有限 float；缺失/NaN/inf 统一记 0。"""
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0
    return number if math.isfinite(number) else 0.0


def extract_daily_bars(frame: Any, contract: str) -> list[DailyBar]:
    """从 TQ 日线 DataFrame 提取有效日线；无效日期/1970 padding 丢弃。"""
    if frame is None or bool(getattr(frame, "empty", True)):
        return []
    bars: list[DailyBar] = []
    for row in frame.itertuples(index=False):
        day = normalize_trading_date(getattr(row, "datetime", None))
        if day is None or day <= MIN_VALID_DATE:
            continue
        bars.append(
            DailyBar(
                day=day,
                contract=contract,
                volume=_to_float(getattr(row, "volume", 0.0)),
                close_oi=_to_float(getattr(row, "close_oi", 0.0)),
            )
        )
    return bars


def _rank(bar: DailyBar) -> tuple[float, float, str]:
    """次主力排序键：volume 降序 → close_oi 降序 → 合约代码升序（稳定）。"""
    volume = bar.volume if math.isfinite(bar.volume) else 0.0
    close_oi = bar.close_oi if math.isfinite(bar.close_oi) else 0.0
    return (-volume, -close_oi, contract_key(bar.contract))


def select_secondary(bars: Iterable[DailyBar], main: str) -> str | None:
    """单日选次主力：排除主力，volume > 0，volume 优先、OI 次之、代码兜底。"""
    main_key = contract_key(main)
    eligible = [
        bar
        for bar in bars
        if bar.volume > 0 and contract_key(bar.contract) != main_key
    ]
    if not eligible:
        return None
    eligible.sort(key=_rank)
    return eligible[0].contract


def build_secondary_map(
    main_by_day: Mapping[str, str],
    bars_by_contract: Mapping[str, Iterable[DailyBar]],
) -> dict[str, str]:
    """按交易日聚合并选次主力；主力缺失/无候选的日期跳过。"""
    by_day: dict[date, list[DailyBar]] = {}
    for bars in bars_by_contract.values():
        for bar in bars:
            if bar.day <= MIN_VALID_DATE:
                continue
            by_day.setdefault(bar.day, []).append(bar)

    result: dict[str, str] = {}
    for day in sorted(by_day):
        main = main_by_day.get(day.isoformat(), "")
        if not main:
            continue
        selected = select_secondary(by_day[day], main)
        if selected is not None:
            result[day.isoformat()] = selected
    return result


def merge_maps(
    old: dict[str, dict[str, str]], new: dict[str, dict[str, str]]
) -> dict[str, dict[str, str]]:
    """旧映射为底、新结果覆盖同一日期；新结果缺失的品种/日期全部保留。"""
    merged: dict[str, dict[str, str]] = {
        symbol: dict(rows) for symbol, rows in old.items()
    }
    for symbol, rows in new.items():
        merged.setdefault(symbol, {}).update(rows)
    return merged


def _latest_by_symbol(mapping: dict[str, dict[str, str]]) -> dict[str, str]:
    return {symbol: max(rows) for symbol, rows in mapping.items() if rows}


def latest_date(mapping: dict[str, dict[str, str]]) -> str | None:
    """全部品种中的最新映射日期（ISO 字符串，可直接比较）。"""
    latest = _latest_by_symbol(mapping)
    return max(latest.values()) if latest else None


def coverage_error(
    old: dict[str, dict[str, str]], merged: dict[str, dict[str, str]]
) -> str | None:
    """覆盖倒退检查：品种不能丢、旧文件每个日期都必须仍在。返回原因或 None。"""
    for symbol, rows in old.items():
        if symbol not in merged:
            return f"品种 {symbol} 丢失"
        missing = sorted(set(rows) - set(merged[symbol]))
        if missing:
            return f"品种 {symbol} 日期覆盖倒退：缺 {missing[0]} 等 {len(missing)} 天"
        old_latest = max(rows) if rows else None
        new_latest = max(merged[symbol]) if merged[symbol] else None
        if old_latest is not None and (new_latest is None or new_latest < old_latest):
            return f"品种 {symbol} 最新日期倒退：{old_latest} → {new_latest}"
    if len(merged) < len(old):
        return f"品种数倒退：{len(old)} → {len(merged)}"
    return None


def _load_mapping(path: Path) -> dict[str, dict[str, str]]:
    """读取现有映射；不存在返回空，损坏/结构异常抛 ValueError（fail-closed）。

    旧文件损坏时绝不能当空映射合并——那会把新结果当全量覆盖写，丢掉其他品种
    既有历史。调用方必须保留旧文件并失败退出。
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
        raise ValueError("顶层不是 {symbol: {date: contract}} 对象")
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
    record: dict[str, object] = {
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


def _normalize(contract: object) -> str:
    text = str(contract or "")
    return text.split(".")[-1] if "." in text else text


def _fetch_bars(api: Any, symbol: str, days: int) -> dict[str, list[DailyBar]]:
    """拉取该品种全部合约的日线；单合约失败跳过，不中断品种。"""
    try:
        instrument = get_instrument(symbol)
    except KeyError as exc:
        raise ValueError(f"未注册品种 {symbol}") from exc
    exchange = instrument.exchange.value
    contracts = api.query_quotes(
        ins_class="FUTURE", exchange_id=exchange, product_id=symbol
    )
    out: dict[str, list[DailyBar]] = {}
    for raw in contracts:
        contract = _normalize(raw)
        if not contract or contract_key(contract) == contract_key(f"{symbol}9999"):
            continue
        tq_symbol = str(raw) if "." in str(raw) else f"{exchange}.{contract}"
        try:
            frame = api.get_kline_serial(
                tq_symbol, DAILY_SECONDS, data_length=days
            )
        except Exception as exc:  # noqa: BLE001 - 单合约失败继续
            print(f"[跳过] {symbol}.{contract}: {str(exc)[:80]}")
            continue
        bars = extract_daily_bars(frame, contract)
        if bars:
            out[contract] = bars
    return out


def main() -> int:
    parser = argparse.ArgumentParser(
        description="按日线成交量推断次主力合约（增量合并，安全写回）"
    )
    parser.add_argument(
        "--symbols", default=DEFAULT_SYMBOLS, help=f"逗号分隔；默认 {DEFAULT_SYMBOLS}"
    )
    parser.add_argument("--days", type=int, default=800, help="每个合约日线回溯条数")
    parser.add_argument("--main-map", default=str(DEFAULT_MAIN_MAP))
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    parser.add_argument("--backup-dir", default=str(DEFAULT_BACKUP_DIR))
    parser.add_argument("--dry-run", action="store_true", help="只打印摘要，不落盘")
    args = parser.parse_args()

    if args.days <= 0:
        print("--days 必须为正整数", file=sys.stderr)
        return 2
    user = os.getenv("TQ_USER", "")
    password = os.getenv("TQ_PASS", "")
    if not user or not password:
        print("缺少 TQ_USER / TQ_PASS", file=sys.stderr)
        return 2

    try:
        main_map_path = Path(args.main_map)
        if not main_map_path.exists():
            print(f"主力映射不存在：{main_map_path}", file=sys.stderr)
            return 2
        main_map = _load_mapping(main_map_path)
    except ValueError as exc:
        print(f"主力映射不可用（{exc}），拒绝继续", file=sys.stderr)
        return 2
    symbols = [item.strip() for item in args.symbols.split(",") if item.strip()]
    if not symbols:
        print("--symbols 为空", file=sys.stderr)
        return 2

    from tqsdk import TqApi, TqAuth

    api = TqApi(auth=TqAuth(user, password))
    fetched: dict[str, dict[str, str]] = {}
    failed: list[str] = []
    try:
        for index, symbol in enumerate(symbols, start=1):
            main_rows = main_map.get(symbol, {})
            if not main_rows:
                print(f"[跳过] {symbol}: 主力映射缺失")
                failed.append(symbol)
                continue
            try:
                bars_by_contract = _fetch_bars(api, symbol, args.days)
            except Exception as exc:  # noqa: BLE001 - 单品种失败继续
                print(f"[跳过] {symbol}: {str(exc)[:100]}")
                failed.append(symbol)
                continue
            mapping = build_secondary_map(main_rows, bars_by_contract)
            if mapping:
                fetched[symbol] = mapping
                print(
                    f"[{index}/{len(symbols)}] {symbol}: {len(mapping)} 交易日"
                    f" / {len(bars_by_contract)} 合约"
                )
            else:
                print(f"[跳过] {symbol}: 无可推断交易日")
                failed.append(symbol)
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
