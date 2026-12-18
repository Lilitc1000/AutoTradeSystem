#!/usr/bin/env python3
"""每日补缺的 TQ 日线定向回退（ExHq 批量之后的残留 day 缺口）。

边界（永久口径见 ``docs/agents/backend.md``「day 缺口 TQ 定向回退」）：
- 只补目标交易日的 **day** 行，不写 1m/派生；1m 主路径仍由 ExHq/实时负责。
- ``KQ.m@EX.symbol`` 只用于向 TQ 取数，落盘 ``contract``/``series`` 必须是
  ``MainContractMap`` 给出的具体月份合约；映射缺失/非具体合约一律不写
  （fail-closed，不猜合约）。
- 只写本地缺失的目标日行：已有任意来源行直接跳过，落盘走
  ``append_bars(..., skip_existing=True, source="tq")``（原子写、不覆盖
  tq/ctp/tdx/legacy 行），不碰其他日期。
- 有界：单品种 45s 超时、连续 2 次超时熔断、整批 300s 预算；超限/失败只记
  deferred 日志，不抛给 backfill/maintenance，避免拖垮 tq_stream。
- TQ 日线 datetime 是 UTC 16:00（对应下一 CST 交易日 00:00），统一先转 CST
  再按日期筛选（与 ``build_roll_events.normalize_daily_opens`` 同口径），
  不直接取 UTC 日期，不写占位日/错误日期。
- TQ 凭据复用 ``processes.tq_stream._load_credentials``，本模块不打印任何
  凭据值。
"""

from __future__ import annotations

import contextlib
import signal
import sys
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import date, datetime
from datetime import time as time_of_day
from decimal import Decimal
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

import pandas as pd

from futures_trading.common.beijing_time import CST
from futures_trading.common.errors import ValidationError
from futures_trading.common.instrument import is_contract_of
from futures_trading.common.instrument_registry import (
    NO_SOURCE_SYMBOLS,
    get_instrument,
)
from futures_trading.common.market_data_dto import Bar
from futures_trading.common.types import ZERO, Price, Quantity
from futures_trading.trading.infrastructure.market_data.contract_chain import (
    MainContractMap,
)
from futures_trading.trading.infrastructure.market_data.parquet_store import (
    DATA_ROOT,
    append_bars,
    load_bars_df,
)

DAILY_SECONDS = 86400
TQ_DAY_SINGLE_TIMEOUT_SECONDS = 45.0
TQ_DAY_WAIT_TIMEOUT_SECONDS = 10.0
TQ_DAY_CONSECUTIVE_TIMEOUT_BREAKER = 2
TQ_DAY_BATCH_BUDGET_SECONDS = 300.0
TQ_DAY_KLINE_MAX_LENGTH = 10_000
TQ_DAY_KLINE_MIN_LENGTH = 60
TQ_DAY_KLINE_BUFFER = 20
CONTRACT_MAP_PATH = DATA_ROOT / "main_contract_history.json"

FetchResult = tuple[Bar | None, str]
Fetcher = Callable[[str, str], FetchResult]
Appender = Callable[..., int]
Loader = Callable[[str, str], pd.DataFrame | None]
# 取数超时异常（默认 alarm 的 TimeoutError；建连时追加 tqsdk TqTimeoutError）。
_TQ_RUNTIME: dict[str, tuple[type[BaseException], ...]] = {"timeouts": (TimeoutError,)}


def _is_no_source(symbol: str) -> bool:
    """NO_SOURCE 品种（稻谷麦类）没有 ExHq/TQ 日线，直接跳过。"""
    return symbol.upper() in NO_SOURCE_SYMBOLS


def _is_concrete_contract(symbol: str, contract: str) -> bool:
    """具体月份合约：属于该品种且月份 01–12；拒绝 KQ.m/L8/888/9999。"""
    if not contract or not is_contract_of(symbol, contract):
        return False
    symbol_key = symbol.strip().lower()
    suffix = contract.strip().lower()[len(symbol_key) :]
    return suffix.isdigit() and len(suffix) >= 3 and 1 <= int(suffix[-2:]) <= 12


def _tq_continuous_symbol(symbol: str) -> str:
    """品种 → TQ 主力连续代码（只用于取数，绝不作为 contract 落盘）。"""
    inst = get_instrument(symbol)
    return f"KQ.m@{inst.exchange.value}.{symbol}"


def _resolve_contract(mapping: MainContractMap | None, symbol: str, target_day: date) -> str | None:
    """目标交易日的主力具体合约；目标日无显式映射/非具体合约返回 None（fail-closed）。"""
    if mapping is None or not mapping.has_mapping(symbol, target_day):
        return None
    contract = mapping.contract_for(symbol, target_day)
    if contract is None or not _is_concrete_contract(symbol, contract):
        return None
    return contract


def _load_contract_map(path: Path | None = None) -> MainContractMap | None:
    """读取主力映射；缺失/损坏返回 None（调用方 fail-closed 不写）。"""
    target = path or CONTRACT_MAP_PATH
    try:
        return MainContractMap.load(target)
    except (OSError, ValueError, ValidationError) as exc:
        print(f"[TQ day] 主力映射不可用，跳过 TQ 日线回退：{type(exc).__name__}", flush=True)
        return None


def safe_call(
    fn: Callable[..., Any],
    *args: Any,
    reraise: tuple[type[BaseException], ...] = (),
    **kwargs: Any,
) -> tuple[bool, Any]:
    """回退边界统一兜底：已知异常按 reraise 上抛，其余意外异常返回 (False, exc)。"""
    try:
        return True, fn(*args, **kwargs)
    except reraise:
        raise
    except Exception as exc:  # noqa: BLE001 - TQ 回退边界兜底：意外异常只记 deferred，不拖垮 backfill/maintenance
        return False, exc


def _alarm_handler(_signum: int, _frame: Any) -> None:
    raise TimeoutError("tq day fetch timeout")


@contextmanager
def _alarm_timeout(seconds: float) -> Iterator[None]:
    """单品种取数硬超时（signal.setitimer）；非主线程/非正值不设闹钟。"""
    if seconds <= 0 or threading.current_thread() is not threading.main_thread():
        yield
        return
    previous = signal.getsignal(signal.SIGALRM)
    signal.signal(signal.SIGALRM, _alarm_handler)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def _kline_length(target_day: date, now: datetime | None = None) -> int | None:
    """按目标日回看自然日数估算 TQ 日线长度；超出 TQ 上限返回 None。"""
    current = now or datetime.now()
    age_days = max(0, (current.date() - target_day).days)
    needed = age_days + TQ_DAY_KLINE_BUFFER
    if needed > TQ_DAY_KLINE_MAX_LENGTH:
        return None
    return max(TQ_DAY_KLINE_MIN_LENGTH, needed)


def _normalize_daily_stamps(values: pd.Series) -> pd.Series:
    """TQ 日线纳秒时间戳 → naive CST 零点（UTC 16:00 归下一 CST 交易日）。"""
    stamps = pd.to_datetime(values, unit="ns", utc=True)
    return stamps.dt.tz_convert(CST.key).dt.tz_localize(None).dt.normalize()


def select_day_bar(
    frame: pd.DataFrame | None,
    *,
    symbol: str,
    target_day: date,
    contract: str,
) -> tuple[Bar | None, str]:
    """TQ 日线 DataFrame → 目标交易日单根 Bar（不猜日期、不写占位日）。"""
    if frame is None or frame.empty or "datetime" not in frame.columns:
        return None, "tq_empty"
    try:
        stamps = _normalize_daily_stamps(frame["datetime"])
    except (ArithmeticError, OverflowError, TypeError, ValueError):
        return None, "datetime_invalid"
    matches = frame.loc[stamps == pd.Timestamp(target_day)].copy()
    if matches.empty:
        return None, "target_day_missing"
    matches["_stamp"] = stamps.loc[matches.index]
    row = matches.sort_values("_stamp").iloc[-1]
    values: dict[str, Decimal] = {}
    for field in ("open", "high", "low", "close", "volume"):
        raw = row.get(field)
        if raw is None or pd.isna(raw):
            return None, f"{field}_nan"
        try:
            values[field] = Decimal(str(raw))
        except (ArithmeticError, ValueError):
            return None, f"{field}_invalid"
    if any(values[field] <= ZERO for field in ("open", "high", "low", "close")):
        return None, "ohlc_non_positive"
    if values["volume"] < ZERO:
        return None, "negative_volume"
    oi_raw = row.get("close_oi")
    if oi_raw is None or pd.isna(oi_raw):
        oi = ZERO
    else:
        try:
            oi = Decimal(str(oi_raw))
        except (ArithmeticError, ValueError):
            return None, "close_oi_invalid"
    bar = Bar(
        symbol=symbol,
        interval_minutes=1440,
        ts=datetime.combine(target_day, time_of_day.min),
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


def fetch_day_bar(
    api: Any,
    symbol: str,
    target_day: date,
    contract: str,
    *,
    now: datetime | None = None,
) -> FetchResult:
    """用 KQ.m 取 TQ 日线并返回目标日 Bar；contract 由调用方从映射解析。"""
    if not _is_concrete_contract(symbol, contract):
        return None, "contract_missing"
    length = _kline_length(target_day, now)
    if length is None:
        return None, "target_out_of_window"
    try:
        tq_symbol = _tq_continuous_symbol(symbol)
    except KeyError:
        return None, "symbol_unregistered"
    timeout_types = _TQ_RUNTIME["timeouts"]
    try:
        frame = api.get_kline_serial(tq_symbol, DAILY_SECONDS, data_length=length)
        wait_update = getattr(api, "wait_update", None)
        if callable(wait_update):
            wait_update(deadline=time.time() + TQ_DAY_WAIT_TIMEOUT_SECONDS)
    except timeout_types:
        raise
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
        return None, f"tq_error:{str(exc)[:80]}"
    return select_day_bar(frame, symbol=symbol, target_day=target_day, contract=contract)


def _has_target_day(frame: pd.DataFrame | None, target_day: date) -> bool:
    """本地 day 是否已有目标交易日行（任意来源均视为已有，不覆盖）。"""
    if frame is None or frame.empty or "ts" not in frame.columns:
        return False
    stamps = pd.to_datetime(frame["ts"], errors="coerce").dropna()
    if stamps.empty:
        return False
    return bool((stamps.dt.normalize() == pd.Timestamp(target_day)).any())


def _open_api() -> Any | None:
    """建立 TQ API；凭据缺失/建连失败返回 None（不打印凭据值）。"""
    try:
        from tqsdk import TqApi, TqAuth
        from tqsdk.exceptions import TqTimeoutError
    except ImportError:
        print("[TQ day] 未安装 tqsdk，跳过 TQ 日线回退（deferred）", flush=True)
        return None
    from futures_trading.processes.tq_stream import _load_credentials

    _TQ_RUNTIME["timeouts"] = (TimeoutError, TqTimeoutError)
    try:
        user, password = _load_credentials()
    except (OSError, ValueError) as exc:
        print(f"[TQ day] TQ 凭据不可用（deferred）：{type(exc).__name__}", flush=True)
        return None
    if not user or not password:
        print("[TQ day] 缺少 TQ 凭据，跳过 TQ 日线回退（deferred）", flush=True)
        return None
    try:
        with _alarm_timeout(TQ_DAY_SINGLE_TIMEOUT_SECONDS):
            return TqApi(auth=TqAuth(user, password))
    except (TimeoutError, TqTimeoutError, OSError, RuntimeError, ValueError) as exc:
        print(f"[TQ day] TQ 建连失败（deferred）：{type(exc).__name__}", flush=True)
        return None


def _default_fetcher(
    api: Any,
    target_day: date,
    *,
    now: datetime | None,
    timeout_seconds: float,
) -> Fetcher:
    def _fetch(symbol: str, contract: str) -> FetchResult:
        with _alarm_timeout(timeout_seconds):
            return fetch_day_bar(api, symbol, target_day, contract, now=now)

    return _fetch


def run(
    symbols: Sequence[str],
    target_day: date,
    *,
    api: Any | None = None,
    contract_map: MainContractMap | None = None,
    contract_map_path: Path | None = None,
    fetcher: Fetcher | None = None,
    appender: Appender = append_bars,
    loader: Loader = load_bars_df,
    clock: Callable[[], float] = time.monotonic,
    now: datetime | None = None,
    single_timeout: float = TQ_DAY_SINGLE_TIMEOUT_SECONDS,
    max_consecutive_timeouts: int = TQ_DAY_CONSECUTIVE_TIMEOUT_BREAKER,
    budget_seconds: float = TQ_DAY_BATCH_BUDGET_SECONDS,
) -> dict[str, int]:
    """对仍缺目标交易日 day 的品种做有界 TQ 回退；返回计数摘要。

    成功写行计入 ``filled``；已有行 ``existing``；映射缺失/超时/预算/熔断/
    取数失败均计入 ``deferred``（仅日志，不抛异常）。``api/contract_map/
    fetcher/appender/loader/clock/now`` 可注入便于单测，不触网、不真等待。
    """
    ok, result = safe_call(
        _run_impl,
        symbols,
        target_day,
        api=api,
        contract_map=contract_map,
        contract_map_path=contract_map_path,
        fetcher=fetcher,
        appender=appender,
        loader=loader,
        clock=clock,
        now=now,
        single_timeout=single_timeout,
        max_consecutive_timeouts=max_consecutive_timeouts,
        budget_seconds=budget_seconds,
    )
    if ok:
        return result
    unique_count = len(dict.fromkeys(symbols))
    print(f"[TQ day] 回退异常（deferred）：{type(result).__name__}", flush=True)
    return {
        "symbols": unique_count,
        "existing": 0,
        "filled": 0,
        "deferred": unique_count,
        "contract_missing": 0,
        "timeout": 0,
        "failed": 0,
        "missing_target": 0,
        "budget_exceeded": 0,
        "breaker": 0,
        "error": 1,
    }


def _run_impl(symbols: Sequence[str], target_day: date, **opts: Any) -> dict[str, int]:
    api: Any | None = opts["api"]
    contract_map: MainContractMap | None = opts["contract_map"]
    contract_map_path: Path | None = opts["contract_map_path"]
    fetcher: Fetcher | None = opts["fetcher"]
    appender: Appender = opts["appender"]
    loader: Loader = opts["loader"]
    clock: Callable[[], float] = opts["clock"]
    now: datetime | None = opts["now"]
    single_timeout: float = opts["single_timeout"]
    max_consecutive_timeouts: int = opts["max_consecutive_timeouts"]
    budget_seconds: float = opts["budget_seconds"]
    """对仍缺目标交易日 day 的品种做有界 TQ 回退；返回计数摘要。

    成功写行计入 ``filled``；已有行 ``existing``；映射缺失/超时/预算/熔断/
    取数失败均计入 ``deferred``（仅日志，不抛异常）。``api/contract_map/
    fetcher/appender/loader/clock/now`` 可注入便于单测，不触网、不真等待。
    """
    unique_symbols = list(dict.fromkeys(symbols))
    counts: dict[str, int] = {
        "symbols": len(unique_symbols),
        "existing": 0,
        "filled": 0,
        "deferred": 0,
        "contract_missing": 0,
        "timeout": 0,
        "failed": 0,
        "missing_target": 0,
        "budget_exceeded": 0,
        "breaker": 0,
    }
    pending: list[tuple[str, str]] = []
    mapping = contract_map
    mapping_loaded = contract_map is not None
    for symbol in unique_symbols:
        if _is_no_source(symbol):
            counts["deferred"] += 1
            continue
        ok, frame = safe_call(loader, symbol, "day")
        if not ok:
            print(f"[TQ day] 读取本地 day 失败 {symbol}（deferred）：{type(frame).__name__}", flush=True)
            counts["failed"] += 1
            counts["deferred"] += 1
            continue
        if _has_target_day(frame, target_day):
            counts["existing"] += 1
            continue
        if not mapping_loaded:
            mapping = _load_contract_map(contract_map_path)
            mapping_loaded = True
        contract = _resolve_contract(mapping, symbol, target_day)
        if contract is None:
            print(f"[TQ day] 主力映射缺失/非具体合约 {symbol} {target_day}（fail-closed 不写）", flush=True)
            counts["contract_missing"] += 1
            counts["deferred"] += 1
            continue
        pending.append((symbol, contract))
    if not pending:
        return counts

    started = clock()
    owned_api = api is None
    connection = api
    if connection is None:
        ok, opened = safe_call(_open_api)
        if not ok:
            print(f"[TQ day] TQ 建连异常（deferred）：{type(opened).__name__}", flush=True)
            counts["deferred"] += len(pending)
            return counts
        connection = opened
        if connection is None:
            counts["deferred"] += len(pending)
            return counts
    active_fetcher = fetcher or _default_fetcher(connection, target_day, now=now, timeout_seconds=single_timeout)
    timeout_types = _TQ_RUNTIME["timeouts"]
    consecutive_timeouts = 0
    try:
        for index, (symbol, contract) in enumerate(pending):
            if clock() - started >= budget_seconds:
                remaining = len(pending) - index
                counts["deferred"] += remaining
                counts["budget_exceeded"] = 1
                print(
                    f"[TQ day] 整批预算 {budget_seconds:.0f}s 用尽，剩余 {remaining} 个品种 deferred",
                    flush=True,
                )
                break
            try:
                ok, fetched = safe_call(active_fetcher, symbol, contract, reraise=timeout_types)
            except timeout_types:
                consecutive_timeouts += 1
                counts["timeout"] += 1
                counts["deferred"] += 1
                print(
                    f"[TQ day] {symbol} 取数超时（{single_timeout:.0f}s，连续 {consecutive_timeouts} 次）",
                    flush=True,
                )
                if consecutive_timeouts >= max_consecutive_timeouts:
                    remaining = len(pending) - index - 1
                    counts["deferred"] += remaining
                    counts["breaker"] = 1
                    print(
                        f"[TQ day] 连续 {consecutive_timeouts} 次超时熔断，剩余 {remaining} 个品种 deferred",
                        flush=True,
                    )
                    break
                continue
            if not ok:
                consecutive_timeouts = 0
                counts["failed"] += 1
                counts["deferred"] += 1
                print(f"[TQ day] {symbol} 取数异常（deferred）：{type(fetched).__name__}", flush=True)
                continue
            consecutive_timeouts = 0
            bar, reason = fetched
            if bar is None:
                counts["deferred"] += 1
                if reason == "target_day_missing":
                    counts["missing_target"] += 1
                else:
                    counts["failed"] += 1
                print(f"[TQ day] {symbol} {target_day} 未补到（{reason}，deferred）", flush=True)
                continue
            ok, appended = safe_call(appender, [bar], symbol, "day", skip_existing=True, source="tq")
            if not ok:
                written = 0
                print(f"[TQ day] {symbol} {target_day} 写入异常（deferred）：{type(appended).__name__}", flush=True)
            else:
                written = appended
            if written > 0:
                counts["filled"] += 1
                print(f"[TQ day] {symbol} {target_day} 已补 day（contract={contract}, source=tq）", flush=True)
            else:
                counts["failed"] += 1
                counts["deferred"] += 1
                print(f"[TQ day] {symbol} {target_day} 写入未新增（deferred，保留旧行）", flush=True)
    finally:
        if owned_api and connection is not None:
            with contextlib.suppress(Exception):
                connection.close()
    return counts


__all__ = [
    "DAILY_SECONDS",
    "TQ_DAY_BATCH_BUDGET_SECONDS",
    "TQ_DAY_CONSECUTIVE_TIMEOUT_BREAKER",
    "TQ_DAY_SINGLE_TIMEOUT_SECONDS",
    "TQ_DAY_WAIT_TIMEOUT_SECONDS",
    "fetch_day_bar",
    "run",
    "safe_call",
    "select_day_bar",
]
