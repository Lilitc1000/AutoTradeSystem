"""滚动名单共享 strict resolver：严格目录 + 严格交易日窗口 + 日线读取。

职责边界（设计 §3）：

- 本模块做数据/日历编排（读 ``instrument_catalog.json``、交易日历、日线 Parquet），
  不写 DB、不生成快照行；纯评估/排序/hash 在 ``trading.domain.universe``；
- 严格性：目录缺失/损坏/注册表无法完整构建 → ``UNIVERSE_CATALOG_UNAVAILABLE``；
  日历/数据根不可用 → ``UNIVERSE_DATA_UNAVAILABLE``；不静默回退默认池/内置表；
- 日线只读 ``load_bars_range(symbol, "day", [window_start 00:00, as_of+1 00:00))``；
  只按 ``bar.ts.date()`` 分桶、忽略窗口外/非交易日行，不做 ``tail(N)`` 兜底；
- 市场页 ``router/market.py::_avg_turnover_20d`` 是展示口径，本模块不调用它、
  也不修改它；二者只共享“成交额 = close × volume × multiplier”的数学定义。

非 PIT 提示：当前资格分组映射生效日为 2026-11-15、合约乘数来自当前
``instrument_catalog.json``/内置表、注册表为当前 ``known_symbols()``；历史回测
使用它们会带幸存者/资格/乘数偏差，v1 不提供 PIT 版本化目录。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pandas as pd

from .....common import instrument_eligibility, instrument_registry, trading_calendar
from .....common.beijing_time import to_cst
from .....common.instrument import Instrument
from .....common.instrument_registry import InstrumentCatalogUnavailable
from .....common.trading_calendar import TradingCalendarError
from ....domain.universe import (
    CatalogEntry,
    CatalogSnapshot,
    RawDayRow,
    SymbolBars,
    UniverseError,
    UniverseResolution,
    build_catalog_digest,
    build_trading_day_window,
    evaluate_universe,
    normalize_auto_universe,
)
from ....domain.universe.policy import is_auto_universe
from ....infrastructure.market_data import parquet_store

# 读取函数签名与 parquet_store.load_bars_range(symbol, interval, start, end) 相同。
BarsLoader = Callable[[str, str, datetime, datetime], Any]
# 可注入时钟/日历便于离线测试；默认使用 common.trading_calendar。
NowProvider = Callable[[], datetime]


@dataclass(frozen=True)
class ResolverDeps:
    """可选依赖注入；默认全部走生产实现。"""

    data_root: Path | None = None
    bars_loader: BarsLoader | None = None
    now: datetime | None = None


def load_strict_catalog() -> dict[str, dict[str, str]]:
    """strict entry：读取/校验 instrument_catalog.json；失败抛专用异常。"""
    return instrument_registry.load_strict_catalog()


def build_catalog_snapshot(*, catalog: Mapping[str, Mapping[str, Any]] | None = None) -> CatalogSnapshot:
    """构造严格目录快照（分组/乘数/资格映射生效日 → catalog_digest）。

    市场页旧目录兜底不改：这里任何目录结构/元数据构建异常都映射为全局
    ``UNIVERSE_CATALOG_UNAVAILABLE``，由调用方 fail-closed。
    """
    try:
        raw = dict(catalog) if catalog is not None else load_strict_catalog()
    except InstrumentCatalogUnavailable as exc:
        raise UniverseError(
            "UNIVERSE_CATALOG_UNAVAILABLE",
            f"品种目录不可用：{exc}",
            status_code=503,
        ) from exc
    except Exception as exc:
        raise UniverseError(
            "UNIVERSE_CATALOG_UNAVAILABLE",
            f"品种目录加载失败：{type(exc).__name__}: {exc}",
            status_code=503,
        ) from exc
    if not raw:
        raise UniverseError("UNIVERSE_CATALOG_UNAVAILABLE", "品种目录为空，拒绝自动跟踪评估", status_code=503)
    try:
        symbols = list(instrument_registry.known_symbols())
        no_source = {symbol.upper() for symbol in instrument_registry.NO_SOURCE_SYMBOLS}
        metadata = [dict(item) for item in instrument_eligibility.eligibility_metadata()]
        entries: dict[str, CatalogEntry] = {}
        for symbol in sorted(dict.fromkeys(symbols)):
            if not isinstance(symbol, str) or not symbol.strip():
                raise InstrumentCatalogUnavailable("注册表包含空品种名")
            group_enum = instrument_eligibility.classify_exchange_eligibility(symbol)
            public_group = instrument_eligibility.public_eligibility_group(group_enum)
            group_label = instrument_eligibility.eligibility_group_label(group_enum)
            metadata_missing = False
            try:
                instrument: Instrument = instrument_registry.get_instrument(symbol)
            except KeyError:
                metadata_missing = True
                name = symbol
                exchange = ""
                multiplier = tick_size = margin_rate = None
            else:
                name = instrument.name or symbol
                exchange = (
                    instrument.exchange.value if hasattr(instrument.exchange, "value") else str(instrument.exchange)
                )
                multiplier = Decimal(instrument.multiplier)
                tick_size = Decimal(instrument.tick_size)
                margin_rate = Decimal(instrument.margin_rate)
            entries[symbol] = CatalogEntry(
                symbol=symbol,
                name=name,
                exchange=exchange,
                group=public_group,
                group_label=group_label,
                multiplier=multiplier,
                tick_size=tick_size,
                margin_rate=margin_rate,
                no_source=symbol.upper() in no_source,
                metadata_missing=metadata_missing,
            )
    except UniverseError:
        raise
    except Exception as exc:
        raise UniverseError(
            "UNIVERSE_CATALOG_UNAVAILABLE",
            f"品种注册表无法完整构建：{type(exc).__name__}: {exc}",
            status_code=503,
        ) from exc
    if not entries:
        raise UniverseError("UNIVERSE_CATALOG_UNAVAILABLE", "品种注册表为空，拒绝自动跟踪评估", status_code=503)
    effective_dates: list[date] = []
    for item in metadata:
        raw_date = item.get("effective_date")
        if isinstance(raw_date, str):
            try:
                effective_dates.append(date.fromisoformat(raw_date))
            except ValueError:
                continue
    digest = build_catalog_digest(list(entries.values()), metadata)
    return CatalogSnapshot(
        entries=entries,
        digest=digest,
        eligibility_effective_date=max(effective_dates) if effective_dates else None,
        eligibility_metadata=tuple(metadata),
    )


def _resolve_data_root(data_root: Path | None) -> Path:
    return Path(data_root) if data_root is not None else Path(parquet_store.DATA_ROOT)


def load_symbol_day_bars(
    symbol: str,
    *,
    window_start: date,
    end_exclusive: date,
    data_root: Path,
    bars_loader: BarsLoader | None = None,
) -> SymbolBars:
    """读取单品种窗口日线；文件缺失=无数据，读取异常/损坏=DATA_READ_ERROR。

    注意：``parquet_store.load_bars_range`` 旧行为对损坏文件返回 None；这里在
    None 时检查文件是否实际存在，以区分“无文件”和“读失败”，禁止静默当无数据。
    """
    path = data_root / "bars" / "day" / f"{symbol}.parquet"
    has_file = path.is_file()
    start_dt = datetime.combine(window_start, time.min)
    end_dt = datetime.combine(end_exclusive, time.min)
    loader = bars_loader or parquet_store.load_bars_range
    try:
        frame = loader(symbol, "day", start_dt, end_dt)
    except (OSError, ValueError, TypeError, KeyError, ArithmeticError, RuntimeError):
        # 单品种读取失败只排除该品种，不拖垮全局（parquet_store 内部已兜底常见读错误）。
        return SymbolBars(symbol=symbol, read_error=True, has_file=has_file)
    if frame is None:
        # 文件存在却读不出 → 读取失败；文件不存在 → NO_DAY_DATA。
        return SymbolBars(symbol=symbol, read_error=has_file, has_file=has_file)
    try:
        rows = _frame_rows(frame)
    except (TypeError, ValueError, KeyError, AttributeError, IndexError):
        # DataFrame/记录结构异常按读取失败处理。
        return SymbolBars(symbol=symbol, read_error=True, has_file=has_file)
    if not rows:
        return SymbolBars(symbol=symbol, rows=(), read_error=False, has_file=has_file)
    return SymbolBars(symbol=symbol, rows=tuple(rows), read_error=False, has_file=has_file)


def _frame_rows(frame: Any) -> list[RawDayRow]:
    """DataFrame / 记录列表 → RawDayRow（ts.date 分桶交由 domain 过滤）。"""
    if isinstance(frame, pd.DataFrame):
        records: Sequence[Mapping[str, Any]] = frame.to_dict("records")
    elif isinstance(frame, list):
        records = frame
    else:
        raise TypeError(f"不支持的日线容器 {type(frame).__name__}")
    rows: list[RawDayRow] = []
    for record in records:
        if not isinstance(record, Mapping):
            raise TypeError("日线记录必须是 mapping")
        if "ts" not in record:
            raise ValueError("日线记录缺少 ts")
        day = _record_trading_day(record["ts"])
        rows.append(
            RawDayRow(
                trading_day=day,
                close=_native_scalar(record.get("close")),
                volume=_native_scalar(record.get("volume")),
            )
        )
    return rows


def _record_trading_day(value: object) -> date:
    if isinstance(value, pd.Timestamp):
        value = value.to_pydatetime()
    if isinstance(value, datetime):
        moment = to_cst(value) if value.tzinfo is not None else value
        return moment.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        text = value.strip()
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return date.fromisoformat(text[:10])
        return parsed.date()
    raise ValueError(f"ts 非法：{value!r}")


def _native_scalar(value: object) -> object:
    """numpy/pandas 标量 → 原生标量；NaN 保留为 float('nan') 供 domain 判非法。"""
    if isinstance(value, bool):
        return value
    item = getattr(value, "item", None)
    if callable(item):
        try:
            return item()
        except (TypeError, ValueError):
            return value
    return value


def resolve_universe(
    policy: object,
    as_of: date,
    *,
    catalog: CatalogSnapshot | None = None,
    data_root: Path | str | None = None,
    bars_loader: BarsLoader | None = None,
    now: datetime | None = None,
) -> UniverseResolution:
    """严格评估 ``policy`` 在交易日 ``as_of`` 的成员；不写 DB/不排名/不回退默认池。

    全局错误抛 ``UniverseError``（code/status 见设计 §2/§3/§7）；单品种缺数据、
    缺元数据、重复桶、坏值、低于阈值都只进 item/exclusion。
    """
    normalized = normalize_auto_universe(policy, path="/policy")
    if not is_auto_universe(normalized):
        raise UniverseError("UNIVERSE_POLICY_INVALID", "仅 auto_turnover policy 可评估", path="/policy")
    count = int(normalized["window_trading_days"])
    root = _resolve_data_root(Path(data_root) if data_root is not None else None)
    if not root.is_dir():
        raise UniverseError(
            "UNIVERSE_DATA_UNAVAILABLE",
            "行情数据根不可用，无法评估自动跟踪名单",
            status_code=503,
        )
    try:
        is_trading = bool(trading_calendar.is_trading_day(as_of))
    except TradingCalendarError as exc:
        raise UniverseError(
            "UNIVERSE_DATA_UNAVAILABLE",
            f"交易日历不可用：{exc}",
            status_code=503,
        ) from exc
    if not is_trading:
        raise UniverseError(
            "UNIVERSE_AS_OF_INVALID",
            f"as_of {as_of.isoformat()} 不是交易日，不进行评估",
            status_code=422,
            context={"as_of_trading_day": as_of.isoformat()},
        )
    try:
        window = build_trading_day_window(as_of, count, trading_calendar.previous_trading_day)
        effective = trading_calendar.next_trading_day(as_of)
    except TradingCalendarError as exc:
        raise UniverseError(
            "UNIVERSE_DATA_UNAVAILABLE",
            f"交易日历不可用：{exc}",
            status_code=503,
        ) from exc
    snapshot = catalog if catalog is not None else build_catalog_snapshot()
    if not isinstance(snapshot, CatalogSnapshot):
        raise TypeError("catalog 必须是 CatalogSnapshot")
    selected = set(normalized["eligibility_groups"])
    bars: dict[str, SymbolBars] = {}
    for symbol, entry in snapshot.entries.items():
        if entry.no_source or entry.group == "UNKNOWN" or entry.group not in selected:
            continue
        if entry.metadata_missing or entry.multiplier is None:
            continue
        if entry.multiplier <= 0:
            continue
        bars[symbol] = load_symbol_day_bars(
            symbol,
            window_start=window[0],
            end_exclusive=as_of + timedelta(days=1),
            data_root=root,
            bars_loader=bars_loader,
        )
    evaluated_at = now if now is not None else datetime.now(UTC)
    return evaluate_universe(
        normalized,
        as_of=as_of,
        effective_trading_day=effective,
        window_days=window,
        catalog=snapshot,
        symbol_bars=bars,
        evaluated_at=evaluated_at,
    )


def resolve_catalog_snapshot() -> CatalogSnapshot:
    """供 catalog/preview 复用的严格目录快照（测试可 monkeypatch）。"""
    return build_catalog_snapshot()


__all__ = [
    "BarsLoader",
    "ResolverDeps",
    "build_catalog_snapshot",
    "load_strict_catalog",
    "load_symbol_day_bars",
    "resolve_catalog_snapshot",
    "resolve_universe",
]
