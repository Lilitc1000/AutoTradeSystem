#!/usr/bin/env python3
"""TQ session 末根无状态补拉 CLI（S-1）。

只做**一次**扫描：最近 N 小时（默认 12h）内各品种的 session 末根
（商品 10:14/11:29/14:59/22:59/00:59/02:29、CFFEX 11:29/14:59/15:14）中，
本地 1m 缺目标 ts（或仅有 ``source=tick`` provisional）的，才用 TQ Kline 取
目标单根补写为 ``source=tq``。10:15 小节休息前的真实末根是 10:14（10:15
本身没有 1m bar），必须纳入；CFFEX 无 10:15 休息，session 末根不变。

边界（设计页 ``docs/agents/wave-market-final-simplify.md``）：
- 无状态：不常驻、不写 Redis pending/退避/deadline；失败不落状态，下一次
  maintenance/手工调用重新扫描；同一 ``(symbol, ts)`` 幂等；CLI 有失败时
  非零退出（调度可观测），但不阻断 maintenance 的核心 build；
- TQ 只用于取数：``contract`` 必须来自 ``MainContractMap`` 的具体月份合约，
  KQ.m/L8/888/9999 等连续码一律拒绝（fail-closed 不写）；
- 校验 ts 精确、OHLC 非空且 >0、``volume>=0``；``volume=0`` 是真实 TQ final，
  接受且不合成；
- 只 ``append_bars([bar], skip_existing=True, source="tq",
  overwrite_sources={"tick"})`` 写目标单根；不写派生/day；写前必须先写 dirty；
- 不覆盖已有 ``tq/ctp/tdx`` 定稿；``NO_SOURCE`` 品种跳过；无目标退出 0。

接入：maintenance 16:30 在 backfill 之后、build 之前调用一次（兜底）；另有
收盘后短窗口重试——每个收盘时点（11:30/15:00/15:15/23:00/01:00/02:30）
+30s 首次执行，失败/仍有缺失按 2/5/10/20/30 分钟重试，成功或窗口结束停止。

用法：
    python3 scripts/data/finalize_last_bar.py
    python3 scripts/data/finalize_last_bar.py --symbols rb,TA --target-ts 2026-12-10T22:59:00
    python3 scripts/data/finalize_last_bar.py --hours 24
"""

from __future__ import annotations

import argparse
import contextlib
import logging
import sys
import time
from collections import Counter
from collections.abc import Callable
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

import pandas as pd
from redis.exceptions import RedisError
from tqsdk.exceptions import TqTimeoutError

from futures_trading.common.errors import ValidationError
from futures_trading.common.instrument import is_contract_of
from futures_trading.common.instrument_registry import (
    NO_SOURCE_SYMBOLS,
    get_instrument,
    known_symbols,
)
from futures_trading.common.market_data_dto import Bar
from futures_trading.common.trading_calendar import (
    TradingCalendarError,
    is_trading_day,
)
from futures_trading.common.types import ZERO, Price, Quantity
from futures_trading.processes.derived_repair import mark_dirty
from futures_trading.processes.tq_stream import _load_credentials, _to_beijing
from futures_trading.trading.infrastructure.market_data.contract_chain import (
    MainContractMap,
)
from futures_trading.trading.infrastructure.market_data.parquet_store import (
    BAR_SOURCE_TICK,
    DATA_ROOT,
    append_bars,
    bar_source_at,
)
from futures_trading.trading.infrastructure.trading_sessions import static_sessions

logger = logging.getLogger("finalize_last_bar")

# 默认回看窗口：覆盖日盘 + 前一晚夜盘（收盘短窗口与 16:30 兜底都能命中）。
SCAN_WINDOW_HOURS = 12
# TQ 单序列服务端上限（根）；超出该窗口的目标不取数、不猜。
TQ_KLINE_MAX_LENGTH = 10_000
# 末尾缓冲：目标根之外多取若干根，避免边界抖动导致正好漏掉目标。
TQ_KLINE_BUFFER = 120
# 最小取数长度：必须覆盖默认 12h 回看（720 根）再留缓冲。
# 旧值 200 根仅约 3.3 小时，补约 6h 前的夜盘末根会 target_ts_missing。
TQ_KLINE_MIN_LENGTH = 1_200
# TQ 建连后等待首帧 K 线（秒）；不等待时 get_kline_serial 返回全 NaN 占位行。
TQ_WAIT_TIMEOUT_SECONDS = 10.0
# 主力连续只用于取数；落盘 contract 必须取本金映射的具体月份合约。
CONTRACT_MAP_PATH = DATA_ROOT / "main_contract_history.json"
_contract_map_cache: tuple[tuple[int, int], MainContractMap] | None = None


def _is_no_source(symbol: str) -> bool:
    """NO_SOURCE 品种（长期无 1m 源）：不补末根，也不该有目标。"""
    return symbol.upper() in NO_SOURCE_SYMBOLS


def _tq_symbol(symbol: str) -> str:
    """品种 → TQSDK 主力连续代码（只用于取数，绝不作为 contract 落盘）。"""
    inst = get_instrument(symbol)
    return f"KQ.m@{inst.exchange.value}.{symbol}"


def _is_concrete_contract(symbol: str, contract: str) -> bool:
    """具体月份合约：属于该品种且末两位为 01–12。

    排除 TQ 连续码（KQ.m@...）、TDX L8（RBL8）与 888/9999 归一连续码，
    避免把不可交易序列写成 bar 的 contract/series。
    """
    if not contract or not is_contract_of(symbol, contract):
        return False
    symbol_key = symbol.strip().lower()
    suffix = contract.strip().lower()[len(symbol_key) :]
    return suffix.isdigit() and len(suffix) >= 3 and 1 <= int(suffix[-2:]) <= 12


def _load_contract_map() -> MainContractMap | None:
    """读取主力映射（按 mtime/size 缓存）；缺失/损坏返回 None 供 fail-closed。"""
    global _contract_map_cache
    try:
        stat = CONTRACT_MAP_PATH.stat()
    except OSError as exc:
        logger.error("主力合约映射不可用，无法确定 contract（fail-closed 不写）：%s", exc)
        return None
    key = (stat.st_mtime_ns, stat.st_size)
    if _contract_map_cache is not None and _contract_map_cache[0] == key:
        return _contract_map_cache[1]
    try:
        mapping = MainContractMap.load(CONTRACT_MAP_PATH)
    except ValidationError as exc:
        logger.error("主力合约映射不可读，无法确定 contract（fail-closed 不写）：%s", exc)
        return None
    _contract_map_cache = (key, mapping)
    return mapping


def _session_targets_for_day(sessions: tuple[Any, ...], day: Any) -> list[datetime]:
    """某 anchor 日的 session 末根 ts（每个 session 段取 end-1min）。

    10:15 小节休息前的真实末根是 10:14（10:15 本身没有 1m bar），因此
    **不能**按短休跳过该段；CFFEX/国债 session 无 10:15 分段，目标不变。
    """
    segments: list[tuple[datetime, datetime]] = []
    for session in sessions:
        start = datetime.combine(day, session.start)
        end = datetime.combine(day, session.end)
        if session.end <= session.start:  # 夜盘跨午夜
            end += timedelta(days=1)
        segments.append((start, end))
    segments.sort()
    return [end - timedelta(minutes=1) for _start, end in segments]


def session_end_targets(
    symbol: str,
    since: datetime,
    until: datetime,
    *,
    trading_day_checker: Callable[[Any], bool] = is_trading_day,
) -> list[datetime]:
    """[since, until] 内该品种所有收盘末根 ts（按 static_sessions 计算）。

    交易日历不可用直接抛 ``TradingCalendarError``（调用方 fail-closed，
    不猜目标）；周末不生成目标，夜盘跨午夜按 anchor 日归属。
    ``NO_SOURCE`` 品种没有行情源，不生成任何末根目标。
    """
    if _is_no_source(symbol):
        return []
    sessions = static_sessions(symbol)
    if not sessions:
        return []
    targets: set[datetime] = set()
    day = since.date() - timedelta(days=1)
    last_day = until.date()
    while day <= last_day:
        if day.weekday() < 5 and trading_day_checker(day):
            for target in _session_targets_for_day(sessions, day):
                if since <= target <= until:
                    targets.add(target)
        day += timedelta(days=1)
    return sorted(targets)


def is_close_target(
    symbol: str,
    target_ts: datetime,
    *,
    trading_day_checker: Callable[[Any], bool] = is_trading_day,
) -> bool:
    """目标是否某交易日的 session 末根（含商品 10:14）；日历不可用时 False。"""
    try:
        for anchor in (target_ts.date() - timedelta(days=1), target_ts.date()):
            if anchor.weekday() >= 5 or not trading_day_checker(anchor):
                continue
            if target_ts in _session_targets_for_day(static_sessions(symbol), anchor):
                return True
    except TradingCalendarError as exc:
        logger.error("交易日历不可用，无法校验目标 %s（fail-closed）：%s", target_ts, exc)
        return False
    return False


def select_target_bar(
    frame: pd.DataFrame | None,
    symbol: str,
    target_ts: datetime,
    contract: str,
) -> tuple[Bar | None, str]:
    """TQ 1m DataFrame → 目标单根 Bar；不满足校验返回 (None, 原因)。

    只接受 ts 精确等于目标、OHLC 非空且 >0、volume>=0；``volume=0`` 合法
    （零成交平盘是真实 TQ final）。不合成、不取相邻根、不改写 TQ 数值。
    """
    if frame is None or frame.empty or "datetime" not in frame.columns:
        return None, "tq_empty"
    stamps = frame["datetime"].map(_to_beijing)
    matches = frame.loc[stamps == pd.Timestamp(target_ts)]
    if matches.empty:
        return None, "target_ts_missing"
    row = matches.iloc[-1]
    ts = _to_beijing(row["datetime"]).to_pydatetime()
    if ts != target_ts:
        return None, "ts_mismatch"
    values: dict[str, Decimal] = {}
    for field in ("open", "high", "low", "close", "volume"):
        raw = row.get(field)
        if raw is None or pd.isna(raw):
            return None, f"{field}_nan"
        try:
            values[field] = Decimal(str(raw))
        except (ArithmeticError, ValueError):
            return None, f"{field}_invalid"
    if any(values[field] <= 0 for field in ("open", "high", "low", "close")):
        return None, "ohlc_non_positive"
    if values["volume"] < 0:
        return None, "negative_volume"
    oi_raw = row.get("close_oi")
    oi = ZERO if oi_raw is None or pd.isna(oi_raw) else Decimal(str(oi_raw))
    bar = Bar(
        symbol=symbol,
        interval_minutes=1,
        ts=target_ts,
        open=Price(values["open"]),
        high=Price(values["high"]),
        low=Price(values["low"]),
        close=Price(values["close"]),
        volume=Quantity(values["volume"]),
        open_interest=Quantity(oi),
        contract=contract,
        final=True,
    )
    return bar, ""


def _kline_data_length(
    target_ts: datetime, now: datetime | None = None
) -> int | None:
    """按目标距今分钟数计算 TQ 序列长度；超出服务端上限返回 None（拒绝）。

    TQ 只返回最近 ``data_length`` 根：固定 200 根无法覆盖约 6 小时前的
    夜盘末根。这里按自然分钟数保守放大（含非交易分钟），
    下限 ``TQ_KLINE_MIN_LENGTH`` 覆盖默认 12h 回看，上限
    ``TQ_KLINE_MAX_LENGTH``（TQ 单序列上限）之外直接拒绝。
    """
    current = now or datetime.now()
    age_minutes = max(0, int((current - target_ts).total_seconds() // 60) + 1)
    needed = age_minutes + TQ_KLINE_BUFFER
    if needed > TQ_KLINE_MAX_LENGTH:
        return None
    return max(TQ_KLINE_MIN_LENGTH, needed)


def fetch_target_bar(
    api: Any,
    symbol: str,
    target_ts: datetime,
    *,
    contract_map: MainContractMap | None = None,
    now: datetime | None = None,
) -> tuple[Bar | None, str]:
    """用 TQ Kline 取目标单根；``Bar.contract`` 取主力映射的具体合约。

    ``tq_symbol``（KQ.m 连续码）只用于取数，绝不能落盘：contract 必须来自
    ``MainContractMap.contract_for(symbol, target_ts)``。映射缺失/不可读或
    映射出非具体合约一律返回 ``contract_missing``，不取数、不写任何行。
    目标超出 TQ 可回看窗口返回 ``target_out_of_window``，同样不取数。
    """
    data_length = _kline_data_length(target_ts, now)
    if data_length is None:
        logger.error(
            "finalize 目标 %s 超出 TQ 可回看窗口（上限 %d 根），拒绝取数",
            target_ts.isoformat(),
            TQ_KLINE_MAX_LENGTH,
        )
        return None, "target_out_of_window"
    mapping = contract_map if contract_map is not None else _load_contract_map()
    contract = mapping.contract_for(symbol, target_ts) if mapping is not None else None
    if contract is None or not _is_concrete_contract(symbol, contract):
        logger.warning(
            "finalize 主力映射缺失或非具体合约 %s %s（%r），fail-closed 不写",
            symbol,
            target_ts.isoformat(),
            contract,
        )
        return None, "contract_missing"
    tq_symbol = _tq_symbol(symbol)
    try:
        frame = api.get_kline_serial(tq_symbol, 60, data_length=data_length)
        wait_update = getattr(api, "wait_update", None)
        if callable(wait_update):
            wait_update(deadline=time.time() + TQ_WAIT_TIMEOUT_SECONDS)
    except (TqTimeoutError, OSError, RuntimeError, ValueError, KeyError) as exc:
        return None, f"tq_error:{str(exc)[:80]}"
    return select_target_bar(frame, symbol, target_ts, contract)


def _needs_finalize(source: str | None) -> bool:
    """本地 1m 缺目标 ts 或只有 tick provisional 时需要 TQ final。"""
    return source is None or source == BAR_SOURCE_TICK


# 计数键：出现即说明“有目标但没补成”，CLI 必须非零退出供收盘窗口/16:30 观测。
FAILURE_COUNT_KEYS = (
    "calendar_error",
    "tq_error",
    "error",
    "dirty_failed",
    "append_failed",
)


def _has_failures(counts: dict[str, int]) -> bool:
    """是否存在未补成功的目标（skip:*/取数/写盘失败）；existing/done 不算。"""
    if any(counts.get(key, 0) > 0 for key in FAILURE_COUNT_KEYS):
        return True
    return any(value > 0 for key, value in counts.items() if key.startswith("skip:"))


def finalize_target(
    symbol: str,
    target_ts: datetime,
    *,
    client: Any,
    fetcher: Callable[[str, datetime], tuple[Bar | None, str]],
    source_reader: Callable[[str, str, datetime], str | None] = bar_source_at,
    dirty_writer: Callable[..., Any] = mark_dirty,
    appender: Callable[..., int] = append_bars,
) -> str:
    """尝试补一个 session 末根；返回结果标记（done/skip:.../...）。

    写入顺序严格：已有 ``tq/ctp/tdx`` 定稿 → 跳过；否则 dirty → 1m；
    dirty 失败绝不写 1m。``skip_existing`` + 来源判定保证同一 (symbol, ts)
    幂等，且不覆盖已有定稿。
    """
    existing = source_reader(symbol, "1m", target_ts)
    if existing is not None and existing != BAR_SOURCE_TICK:
        return "existing"

    bar, reason = fetcher(symbol, target_ts)
    if bar is None:
        return f"skip:{reason}"

    if Decimal(bar.volume) == 0:
        logger.info(
            "finalize zero_volume=true %s %s（接受 TQ 零成交 final，不合成）",
            symbol,
            target_ts.isoformat(),
        )
    try:
        dirty_writer(
            client,
            symbol,
            late_interval="1m",
            late_ts=target_ts,
            reason="tq_finalize",
        )
    except (RedisError, OSError, ValueError) as exc:
        logger.warning(
            "finalize 写 dirty 失败，拒绝写 1m %s %s：%s",
            symbol,
            target_ts.isoformat(),
            str(exc)[:120],
        )
        return "dirty_failed"

    appender(
        [bar],
        symbol,
        "1m",
        skip_existing=True,
        source="tq",
        overwrite_sources={BAR_SOURCE_TICK},
    )
    written = source_reader(symbol, "1m", target_ts)
    if written is None or written == BAR_SOURCE_TICK:
        logger.warning(
            "finalize 写盘后未读到定稿行 %s %s（不落 pending，下次重新扫描）",
            symbol,
            target_ts.isoformat(),
        )
        return "append_failed"
    logger.info(
        "finalize done %s %s（source=tq，volume=%s）",
        symbol,
        target_ts.isoformat(),
        bar.volume,
    )
    return "done"


def _redis_client() -> Any:
    import redis

    from futures_trading.common.settings import settings

    return redis.from_url(settings.redis_url, decode_responses=True)


def _open_api() -> Any:
    from tqsdk import TqApi, TqAuth

    user, pwd = _load_credentials()
    if not user or not pwd:
        raise RuntimeError("缺少 TQ_USER/TQ_PASS（环境变量或 .devcontainer/.env）")
    return TqApi(auth=TqAuth(user, pwd))


def _parse_target(raw: str) -> datetime:
    """``--target-ts`` 只接受 naive 本地时间（项目统一 UTC+8 本地口径）。"""
    value = datetime.fromisoformat(raw.strip())
    if value.tzinfo is not None:
        raise ValueError("--target-ts 必须是本地 naive 时间（如 2026-12-11T14:59:00）")
    return value


def run_once(
    *,
    symbols: list[str] | None = None,
    target_ts: datetime | None = None,
    hours: int = SCAN_WINDOW_HOURS,
    now: datetime | None = None,
    client: Any | None = None,
    api: Any | None = None,
    fetcher: Callable[[str, datetime], tuple[Bar | None, str]] | None = None,
    source_reader: Callable[[str, str, datetime], str | None] = bar_source_at,
    dirty_writer: Callable[..., Any] = mark_dirty,
    appender: Callable[..., int] = append_bars,
    contract_map: MainContractMap | None = None,
) -> dict[str, int]:
    """单次扫描并补根；返回计数（供日志/单测）。无目标时不建 Redis/TQ。"""
    current = now or datetime.now()
    counts: Counter[str] = Counter()
    requested = symbols or known_symbols()
    skipped_no_source = [s for s in requested if _is_no_source(s)]
    if skipped_no_source:
        logger.info(
            "finalize 跳过 NO_SOURCE 品种（无行情源）：%s", ",".join(skipped_no_source)
        )
    selected = [s for s in requested if not _is_no_source(s)]

    targets: list[tuple[str, datetime]] = []
    if target_ts is not None:
        for symbol in selected:
            if is_close_target(symbol, target_ts):
                targets.append((symbol, target_ts))
            else:
                counts["invalid_target"] += 1
                logger.error(
                    "目标 %s 不是 %s 的 session 收盘末根（拒绝猜测）",
                    target_ts.isoformat(),
                    symbol,
                )
    else:
        since = current - timedelta(hours=max(1, hours))
        for symbol in selected:
            try:
                for target in session_end_targets(symbol, since, current):
                    targets.append((symbol, target))
            except TradingCalendarError as exc:
                logger.error("交易日历不可用，无法生成末根目标（fail-closed）：%s", exc)
                counts["calendar_error"] += 1
                return dict(counts)
    if not targets:
        logger.info(
            "finalize 无有效 session 末根目标（%s ~ %s），退出",
            (current - timedelta(hours=max(1, hours))).isoformat(),
            current.isoformat(),
        )
        return dict(counts)

    needed = [
        (symbol, target)
        for symbol, target in targets
        if _needs_finalize(source_reader(symbol, "1m", target))
    ]
    counts["checked"] = len(targets)
    if not needed:
        logger.info("finalize 目标 %d 个均已有定稿，无需补写", len(targets))
        return dict(counts)

    owned_client = client is None
    owned_api = api is None
    connection = client
    connection_api: Any | None = api
    try:
        if connection is None:
            connection = _redis_client()
        if fetcher is None:
            if connection_api is None:
                try:
                    connection_api = _open_api()
                except (TqTimeoutError, OSError, RuntimeError) as exc:
                    logger.error("TQ 建连失败（未写任何 1m）：%s", exc)
                    counts["tq_error"] += 1
                    return dict(counts)
            mapping = contract_map if contract_map is not None else _load_contract_map()
            active_api = connection_api

            def default_fetcher(
                symbol: str, target: datetime
            ) -> tuple[Bar | None, str]:
                return fetch_target_bar(
                    active_api, symbol, target, contract_map=mapping, now=current
                )

            fetcher = default_fetcher
        active_fetcher = fetcher
        if active_fetcher is None:
            counts["error"] += 1
            logger.error("finalize 缺少取数实现（未写任何 1m）")
            return dict(counts)
        for symbol, target in needed:
            result = finalize_target(
                symbol,
                target,
                client=connection,
                fetcher=active_fetcher,
                source_reader=source_reader,
                dirty_writer=dirty_writer,
                appender=appender,
            )
            if result.startswith("skip:"):
                reason = result.split(":", 2)[1]
                counts[f"skip:{reason}"] += 1
                logger.info(
                    "finalize 暂未取到 %s %s（%s，不落 pending）",
                    symbol,
                    target.isoformat(),
                    reason,
                )
            else:
                counts[result] += 1
    except (RedisError, OSError, ValueError) as exc:
        logger.error("finalize 执行失败（未伪造 1m）：%s", exc)
        counts["error"] += 1
    finally:
        if owned_api:
            with contextlib.suppress(Exception):
                if connection_api is not None:
                    connection_api.close()
        if owned_client:
            with contextlib.suppress(Exception):
                if connection is not None:
                    connection.close()
    return dict(counts)


def _configure_logging() -> None:
    """CLI 自身输出到 stderr；tqsdk 会替换 logger class（父 logger 无 handler），
    因此给本模块 logger 显式挂 handler，避免补根日志被吞。"""
    logger.setLevel(logging.INFO)
    if logger.handlers:
        return
    handler = logging.StreamHandler()
    handler.setFormatter(
        logging.Formatter("%(asctime)s [finalize_last_bar] %(message)s")
    )
    logger.addHandler(handler)


def main(argv: list[str] | None = None) -> int:
    """CLI 入口：默认单次扫描（``--once`` 可显式声明，语义相同）。"""
    parser = argparse.ArgumentParser(description="TQ session 末根无状态补拉（单次）")
    parser.add_argument("--once", action="store_true", help="只扫描一次后退出（默认语义）")
    parser.add_argument("--symbols", default="", help="逗号分隔品种（默认全部注册品种）")
    parser.add_argument("--target-ts", default="", help="目标 bar ts（手工补根）")
    parser.add_argument(
        "--hours", type=int, default=SCAN_WINDOW_HOURS, help="回看窗口小时（默认 12）"
    )
    args = parser.parse_args(argv)
    _configure_logging()
    symbols = [item.strip() for item in args.symbols.split(",") if item.strip()]
    try:
        target = _parse_target(args.target_ts) if args.target_ts else None
    except ValueError as exc:
        logger.error("--target-ts 非法：%s", exc)
        return 2
    counts = run_once(
        symbols=symbols or None,
        target_ts=target,
        hours=args.hours,
    )
    logger.info("finalize 结果：%s", counts)
    if counts.get("invalid_target"):
        return 2
    if _has_failures(counts):
        logger.warning(
            "finalize=FAIL（有目标未补成功，稍后重试；counts=%s）", counts
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
