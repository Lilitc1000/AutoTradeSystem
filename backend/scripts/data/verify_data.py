#!/usr/bin/env python3
"""数据质量自动校验（每日维护后运行——不依赖人工逐条复查）。

校验维度：
1. **OHLC 逻辑**：high >= max(open, close)、low <= min(open, close)、
   high >= low、volume >= 0、价格 > 0；
2. **时间间隔**：盘中时段内相邻 bar 间隔应为周期整数倍（排除休市/夜盘边界）；
3. **覆盖完整性**：今日数据应到收盘（日盘 15:00）——**仅目标日收盘后检查**
   （盘中实时数据尚未完整，跳过以免把正常积累当成缺失）；另核对历史已收盘
   交易日：只要 5m/1m 有 bar，主层 day 必须有当日 bar（Q-12 的 day 整日缺失
   门禁）；NO_SOURCE 品种（无 ExHq/tqsdk 数据源、长期停更）跳过 day 覆盖检查，
   其余真实问题照常上报；
4. **跨周期一致性**：5m 聚合出的 15m/30m/60m 与 parquet 中对应周期抽样比对
   （容差 1e-6）——证明 resample 可靠；
5. **价格连续性**：相邻 bar 无异常跳变（|涨跌幅| > 20% 视为可疑，期货涨跌停约
   5-10%，20% 阈值留足余量）；
6. **未来日期**：ts.date() > 校验日期（默认今天）的 bar 报异常——ExHq 未开盘占位日
   或 TDX 凌晨未归一会写入未来日期（F-90）；`--future-only` 供 maintenance 补缺后门禁。

主层（`data/bars`）与次主连 L7（`data/bars_l7`）都要校验；L7 只检查已存在的
目录/文件（缺失不报“无数据”，避免 NO_SOURCE 品种误报），消息前缀区分层名。
L7 **不做价格跳变检查**（次主力连续换约跳空是预期形态）；OHLC/未来日期/间隔缺口照检查。

已知源差异通过 `backend/config/data_quality_exceptions.json` 豁免（默认空列表）：
每条只能精确命中一个「层 + 品种 + 周期 + 问题类别」（可选 date/match 进一步收窄），
必须带 reason/source/evidence/created_at/expires_at/owner。未命中、过期、配置格式
错误的条目一律 fail-closed（不允许通配整品种/整周期，避免把新问题一起豁免）。

输出：问题清单（层/品种/周期/类型/数量）+ 新问题/已知豁免统计 +
退出码（0 全通过或仅命中未过期豁免 / 1 存在未豁免问题或配置错误）。
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from futures_trading.common.instrument_registry import (
    NO_SOURCE_SYMBOLS as NO_SOURCE,
)
from futures_trading.common.trading_calendar import (
    DEFAULT_CLOSE_TIME,
    TradingCalendarError,
    is_trading_day,
    trading_day_of,
)
from futures_trading.trading.infrastructure.market_data.parquet_store import DATA_ROOT, load_bars_df
from futures_trading.trading.infrastructure.trading_sessions import CFFEX

INTERVAL_MIN = {"1m": 1, "3m": 3, "5m": 5, "15m": 15, "30m": 30, "60m": 60, "4h": 240, "day": 1440}
# 数据层：主层 bars + 次主连 L7 bars_l7（与 fetch_exhq/backfill 的路径规则一致）
LAYER_BARS = "bars"
LAYER_L7 = "bars_l7"
LAYERS = (LAYER_BARS, LAYER_L7)
# 盘中时段（分钟，右界留 5 分钟缓冲）：商品日盘 09:00-11:35 / 13:00-15:05 /
# 夜盘 21:00-23:00。CFFEX 金融日盘 09:30 开盘（09:25 集合竞价不计），国债
# 收盘 15:15 → 右界 15:20；不能沿用商品 09:00 口径误判金融数据。
SESSIONS = [(540, 695), (780, 905), (1260, 1380)]
CFFEX_SESSIONS = [(570, 695), (780, 920)]  # 09:30-11:35 / 13:00-15:20
# 可从 5m 聚合出的周期（整数倍关系，数学上等价）
AGGREGABLE = {"15m": 3, "30m": 6, "60m": 12, "4h": 48}
# 已知休市边界（分钟）：午休 120、日盘→夜盘 360（这些间隔不算异常）
SETTLEMENT_BREAKS = {120, 360}

# 问题类别（kind）：豁免条目必须精确到其中之一，不允许用大类掩盖多个问题
KIND_MISSING_DATA = "missing_data"
KIND_MISSING_TS = "missing_ts"
KIND_TS_DTYPE = "ts_dtype"
KIND_OHLC_MISSING_COLUMN = "ohlc_missing_column"
KIND_OHLC_NULL = "ohlc_null"
KIND_OHLC_HIGH_LOW = "ohlc_high_low"
KIND_OHLC_HIGH_OPEN_CLOSE = "ohlc_high_open_close"
KIND_OHLC_LOW_OPEN_CLOSE = "ohlc_low_open_close"
KIND_OHLC_NONPOSITIVE = "ohlc_nonpositive"
KIND_VOLUME_NEGATIVE = "volume_negative"
KIND_FUTURE = "future"
KIND_GAP = "gap"
KIND_JUMP = "jump"
KIND_INCOMPLETE_CLOSE = "incomplete_close"
KIND_DAY_COVERAGE = "day_coverage"
KIND_CROSS_MISMATCH = "cross_mismatch"
KINDS = frozenset(
    {
        KIND_MISSING_DATA,
        KIND_MISSING_TS,
        KIND_TS_DTYPE,
        KIND_OHLC_MISSING_COLUMN,
        KIND_OHLC_NULL,
        KIND_OHLC_HIGH_LOW,
        KIND_OHLC_HIGH_OPEN_CLOSE,
        KIND_OHLC_LOW_OPEN_CLOSE,
        KIND_OHLC_NONPOSITIVE,
        KIND_VOLUME_NEGATIVE,
        KIND_FUTURE,
        KIND_GAP,
        KIND_JUMP,
        KIND_INCOMPLETE_CLOSE,
        KIND_DAY_COVERAGE,
        KIND_CROSS_MISMATCH,
    }
)
# 豁免来源（source）：仅接受已归档的已知源限制，避免“随手加白”；
# aggregation 表示大周期聚合（跨休市/缓跌累计）导致的假阳性，1m 本身无异常。
SOURCES = frozenset({"tdx", "kq", "source_missing", "roll", "aggregation"})
# 例外配置：入库文件（非 data/），路径相对 backend/；可用 --exceptions 覆盖
EXCEPTIONS_PATH = Path(__file__).resolve().parents[2] / "config" / "data_quality_exceptions.json"


def _next_trading_day(day: date) -> date | None:
    """下一交易日（最多向后找 20 天；日历异常返回 None，fail-closed 不豁免）。"""
    cursor = day + timedelta(days=1)
    try:
        for _ in range(20):
            if is_trading_day(cursor):
                return cursor
            cursor += timedelta(days=1)
    except TradingCalendarError:
        return None
    return None


def _load_roll_jump_days(path: Path | None = None) -> dict[str, frozenset[date]]:
    """从已验证换月事件构造“合约切换日/次一交易日”集合。

    ``_check_jumps`` 对相邻 bar 的 ``contract`` 变化且 bar 落在这些日期的跳变
    不再报“可疑跳变”（真实换月价差，非同一合约价格错误）；未带合约变化、
    或者虽跨合约但落在缺数断档（如 RS 2024-11-15）的跳变仍正常上报/走豁免。
    文件缺失/损坏返回空映射（不豁免任何跳变）。
    """
    file = Path(path) if path is not None else DATA_ROOT / "roll_events_validated.json"
    try:
        raw = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    out: dict[str, frozenset[date]] = {}
    for symbol, events in raw.items():
        if not isinstance(events, list):
            continue
        days: set[date] = set()
        for event in events:
            if not isinstance(event, dict):
                continue
            try:
                event_dt = datetime.fromisoformat(str(event.get("ts") or ""))
                event_day = trading_day_of(event_dt)
            except (ValueError, TradingCalendarError):
                continue
            days.add(event_day)
            next_day = _next_trading_day(event_day)
            if next_day is not None:
                days.add(next_day)
        if days:
            out[str(symbol)] = frozenset(days)
    return out


ENTRY_REQUIRED_FIELDS = (
    "layer",
    "symbol",
    "interval",
    "kind",
    "reason",
    "source",
    "evidence",
    "created_at",
    "expires_at",
    "owner",
)
ENTRY_OPTIONAL_FIELDS = ("date", "match")
_WILDCARDS = ("*", "?", "[", "]")


def _in_session(ts: pd.Timestamp, symbol: str = "") -> bool:
    """ts 是否落在该品种盘中时段（CFFEX 09:30 起，商品 09:00 起）。"""
    m = ts.hour * 60 + ts.minute
    code = "".join(ch for ch in symbol if not ch.isdigit()).upper()
    intervals = CFFEX_SESSIONS if code in CFFEX else SESSIONS
    return any(a <= m <= b for a, b in intervals)


FRAME_COLUMNS = ("open", "high", "low", "close", "volume")


def _layer_path(layer: str, symbol: str, interval: str) -> Path:
    """层文件路径：DATA_ROOT/bars/{interval}/{symbol}.parquet 或 bars_l7 同名规则。"""
    safe = symbol.replace("/", "_")
    return DATA_ROOT / layer / interval / f"{safe}.parquet"


def _load_layer_df(layer: str, symbol: str, interval: str) -> pd.DataFrame | None:
    """按层读取 parquet；L7 缺失文件返回 None（只检查已存在目录/文件，不误报）。"""
    if layer == LAYER_BARS:
        return load_bars_df(symbol, interval)
    path = _layer_path(layer, symbol, interval)
    if not path.exists():
        return None
    return pd.read_parquet(path)


def _label(layer: str, iv: str, sym: str) -> str:
    """问题前缀：有层名时输出 bars/1m/rb，便于区分主层与 L7。"""
    return f"{layer}/{iv}/{sym}" if layer else f"{iv}/{sym}"


def _normalize_frame(df: pd.DataFrame) -> pd.DataFrame:
    """统一列存在性与 dtype 后再分发给各检查（F-93）。

    只转换**已存在**的列，不补造缺列（缺列由 _check_ohlc 按原列名报出）；
    numeric 归一可避免 object 列（如全 None）在下游比较/pct_change 触发
    TypeError，ts 归一可避免非法字符串在 to_datetime 时抛异常。
    """
    d = df.copy()
    for name in FRAME_COLUMNS:
        if name in d.columns:
            d[name] = pd.to_numeric(d[name], errors="coerce")
    if "ts" in d.columns:
        d["ts"] = pd.to_datetime(d["ts"], errors="coerce")
    return d


def _resample_from_5m(df5: pd.DataFrame, factor: int) -> pd.DataFrame:
    """5m → 大周期聚合（open 首/high max/low min/close 末/volume sum）。"""
    required = ("ts", *FRAME_COLUMNS)
    if any(col not in df5.columns for col in required):
        return pd.DataFrame()
    d = df5.copy()
    d["ts"] = pd.to_datetime(d["ts"])
    # 按自然时段边界对齐（商品 09:00 / CFFEX 09:30 起算，跳过休市由数据本身决定）
    d = d.sort_values("ts").set_index("ts")
    agg = d.resample(f"{factor * 5}min").agg(
        {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}
    )
    return agg.dropna(subset=["close"]).reset_index()


@dataclass(frozen=True)
class Issue:
    """一条问题的结构化身份（与展示消息分离，供例外精确匹配）。"""

    layer: str
    symbol: str
    interval: str
    kind: str
    message: str
    date: str = ""


@dataclass(frozen=True)
class ExceptionEntry:
    """一条已归档的数据质量豁免（对应 config/data_quality_exceptions.json 的一项）。"""

    layer: str
    symbol: str
    interval: str
    kind: str
    reason: str
    source: str
    evidence: str
    created_at: str
    expires_at: str
    owner: str
    date: str = ""
    match: str = ""


class Report:
    def __init__(self) -> None:
        self.issues: list[str] = []
        self.records: list[Issue] = []
        self.checked = 0
        self.clean = 0

    def add(
        self,
        msg: str,
        *,
        layer: str = "",
        symbol: str = "",
        interval: str = "",
        kind: str = "",
        date: str = "",
    ) -> None:
        self.issues.append(msg)
        self.records.append(
            Issue(
                layer=layer,
                symbol=symbol,
                interval=interval,
                kind=kind,
                message=msg,
                date=date,
            )
        )

    @property
    def ok(self) -> bool:
        return len(self.issues) == 0


def _first_date(df: pd.DataFrame, mask: pd.Series | None = None) -> str:
    """取（命中行的）最早日期，供例外 date 精确匹配；无 ts/无命中返回空串。"""
    if "ts" not in df.columns:
        return ""
    ts = pd.to_datetime(df["ts"], errors="coerce")
    if mask is not None:
        ts = ts[mask]
    ts = ts.dropna()
    return str(ts.min().date()) if not ts.empty else ""


def _check_ohlc(rep: Report, sym: str, iv: str, df: pd.DataFrame, *, layer: str = "") -> None:
    """OHLC 逻辑校验（F-93）：缺列/NaN/None/全 null 全部入 Report，不因比较崩溃。"""
    required = ("open", "high", "low", "close", "volume")
    missing = [c for c in required if c not in df.columns]
    if missing:
        rep.add(
            f"{_label(layer, iv, sym)}: OHLC 异常[缺列 {','.join(missing)}]",
            layer=layer,
            symbol=sym,
            interval=iv,
            kind=KIND_OHLC_MISSING_COLUMN,
            date=_first_date(df),
        )
        return
    cols = {name: pd.to_numeric(df[name], errors="coerce") for name in ("open", "high", "low", "close", "volume")}
    # high/low 整列为 null：无法判断逻辑，单独报（也不参与后续比较）
    null_hl = [name for name in ("high", "low") if bool(cols[name].isna().all())]
    if null_hl:
        rep.add(
            f"{_label(layer, iv, sym)}: OHLC 异常[{'/'.join(null_hl)} 全为 null] {len(df)} 根",
            layer=layer,
            symbol=sym,
            interval=iv,
            kind=KIND_OHLC_NULL,
            date=_first_date(df),
        )
    price_null = pd.Series(False, index=df.index)
    for name in ("open", "high", "low", "close"):
        price_null |= cols[name].isna()
    if bool(price_null.any()):
        rep.add(
            f"{_label(layer, iv, sym)}: OHLC 异常[NaN/None] {int(price_null.sum())} 根",
            layer=layer,
            symbol=sym,
            interval=iv,
            kind=KIND_OHLC_NULL,
            date=_first_date(df, price_null),
        )
    volume_null = cols["volume"].isna()
    if bool(volume_null.any()):
        rep.add(
            f"{_label(layer, iv, sym)}: OHLC 异常[volume NaN/None] {int(volume_null.sum())} 根",
            layer=layer,
            symbol=sym,
            interval=iv,
            kind=KIND_OHLC_NULL,
            date=_first_date(df, volume_null),
        )
    valid = ~price_null
    o, h, low, c = cols["open"], cols["high"], cols["low"], cols["close"]
    bad_hl = valid & (h < low)
    bad_h = valid & (h < pd.concat([o, c], axis=1).max(axis=1) - 1e-9)
    bad_l = valid & (low > pd.concat([o, c], axis=1).min(axis=1) + 1e-9)
    bad_p = valid & ((c <= 0) | (o <= 0))
    bad_v = cols["volume"].notna() & (cols["volume"] < 0)
    for name, bad, kind in (
        ("high<low", bad_hl, KIND_OHLC_HIGH_LOW),
        ("high<max(o,c)", bad_h, KIND_OHLC_HIGH_OPEN_CLOSE),
        ("low>min(o,c)", bad_l, KIND_OHLC_LOW_OPEN_CLOSE),
        ("价格<=0", bad_p, KIND_OHLC_NONPOSITIVE),
        ("volume<0", bad_v, KIND_VOLUME_NEGATIVE),
    ):
        if bool(bad.any()):
            rep.add(
                f"{_label(layer, iv, sym)}: OHLC 异常[{name}] {int(bad.sum())} 根",
                layer=layer,
                symbol=sym,
                interval=iv,
                kind=kind,
                date=_first_date(df, bad),
            )


_TRADING_DAY_CACHE: dict[pd.Timestamp, date | None] = {}


def _minute_trading_days(minute_df: pd.DataFrame, today: date) -> set[date]:
    """从分钟线推导已收盘的交易日集合（仅用于历史日线覆盖核对）。

    5m/1m 的 ts 是自然时间，夜盘归属要按 ``trading_day_of`` 映射；同一时刻在
    all-symbol 校验中反复出现，缓存映射避免几十万次日历查询。
    """
    if "ts" not in minute_df.columns:
        return set()
    ts = pd.to_datetime(minute_df["ts"], errors="coerce").dropna()
    days: set[date] = set()
    for value in pd.unique(ts):
        key = pd.Timestamp(value)
        if key in _TRADING_DAY_CACHE:
            day = _TRADING_DAY_CACHE[key]
        else:
            try:
                day = trading_day_of(key.to_pydatetime())
            except (TradingCalendarError, ValueError, KeyError):
                day = None
            _TRADING_DAY_CACHE[key] = day
        if day is not None and day < today:
            days.add(day)
    return days


def _check_day_coverage(
    rep: Report,
    sym: str,
    iv: str,
    day_df: pd.DataFrame,
    minute_df: pd.DataFrame | None,
    today: str,
    *,
    layer: str = "",
) -> None:
    """历史日线覆盖门禁：分钟线证明开过市的交易日，主层 day 必须存在。

    原来的 day 覆盖只检查 ``today``（且仅在收盘后）；若缺口发生在 11-12、而
    当天未跑维护/运行在缺口前，之后的 verify 不会再发现，形成 Q-12 的“历史
    day 整日缺失但 5m/1m 有数据”审计盲区。这里按 5m（缺失时回退 1m）推导
    交易日，只要求 ``< today`` 的已收盘交易日（today 仍由既有收盘覆盖检查负责），
    并跳过 L7（离线次主连，不保证逐日同步）与 NO_SOURCE 品种。
    """
    if layer != LAYER_BARS or iv != "day":
        return
    if sym.upper() in NO_SOURCE or minute_df is None or minute_df.empty:
        return
    if "ts" not in day_df.columns or "ts" not in minute_df.columns:
        return
    day_ts = pd.to_datetime(day_df["ts"], errors="coerce").dropna()
    if day_ts.empty:
        return
    target = pd.Timestamp(today).date()
    day_dates = set(day_ts.dt.date)
    missing = sorted(day for day in _minute_trading_days(minute_df, target) if day not in day_dates)
    if missing:
        preview = "、".join(str(day) for day in missing[:5])
        more = f" 等 {len(missing)} 日" if len(missing) > 5 else ""
        rep.add(
            f"{_label(layer, iv, sym)}: 历史日线覆盖缺失 {len(missing)} 个交易日"
            f"（5m/1m 有数据但 day 无 bar；{preview}{more}）",
            layer=layer,
            symbol=sym,
            interval=iv,
            kind=KIND_DAY_COVERAGE,
            date=str(missing[0]),
        )


def _check_gaps(rep: Report, sym: str, iv: str, df: pd.DataFrame, expect: int, *, layer: str = "") -> None:
    if iv == "day" or "ts" not in df.columns:
        return
    d = df.copy()
    d["ts"] = pd.to_datetime(d["ts"], errors="coerce")
    d = d.dropna(subset=["ts"])
    if d.empty:
        return
    ins = d[d["ts"].apply(lambda ts: _in_session(ts, sym))]
    if len(ins) < 5:
        return
    diffs = ins["ts"].diff().dropna().dt.total_seconds() / 60
    # 排除已知休市边界：午休 11:30→13:30（120 分钟）、日盘→夜盘 15:00→21:00（360 分钟）
    abnormal = diffs[(diffs > expect * 1.5) & (diffs < 200) & (~diffs.round(0).isin(SETTLEMENT_BREAKS))]
    if len(abnormal) / max(len(diffs), 1) > 0.2:
        gap_mask = pd.Series(False, index=d.index)
        gap_mask.loc[abnormal.index] = True
        rep.add(
            f"{_label(layer, iv, sym)}: 间隔异常 {len(abnormal)}/{len(diffs)}",
            layer=layer,
            symbol=sym,
            interval=iv,
            kind=KIND_GAP,
            date=_first_date(d, gap_mask),
        )


def _check_jumps(
    rep: Report,
    sym: str,
    iv: str,
    df: pd.DataFrame,
    *,
    layer: str = "",
    roll_days: frozenset[date] | None = None,
) -> None:
    # L7 是次主力连续（KQ.i），换月换约跳空是预期形态，不是数据缺陷——
    # 整层跳过跳变检查；OHLC/未来日期/间隔缺口等真实检查照常执行。
    if layer == LAYER_L7:
        return
    # 日线含换约跳空（不同月份合约价格本就不同）——不参与跳变检查
    if iv == "day" or len(df) < 2 or "close" not in df.columns:
        return
    pct = pd.to_numeric(df["close"], errors="coerce").pct_change().abs()
    jumps = pct > 0.2
    # 非 1m 周期由 1m 聚合/多日拼成：相邻 bar 时间跨度明显大于周期本身时，
    # 中间隔着休市、夜盘、换月（如 fu 4h 的 12:00→20:00），价格本就可累积
    # 较大变化，不能按“相邻 bar 跳变”报假阳性；同交易时段内的真实跳变仍检查。
    if iv != "1m" and iv in INTERVAL_MIN and "ts" in df.columns:
        ts = pd.to_datetime(df["ts"], errors="coerce")
        gap_min = ts.diff().dt.total_seconds() / 60
        jumps &= gap_min <= INTERVAL_MIN[iv] * 1.5
    # 已确认换月：相邻 bar 合约变化且 bar 在验证换月日/次一交易日 → 换月价差，
    # 属已知合约切换而非同合约异常；只在有 contract 列且事件与合约变化同时成立时豁免。
    if roll_days and "contract" in df.columns and "ts" in df.columns and len(df) == len(jumps):
        contracts = df["contract"].astype(str).str.strip().str.lower()
        prev_contracts = contracts.shift(1, fill_value="")
        valid = contracts.ne("") & contracts.ne("nan") & prev_contracts.ne("") & prev_contracts.ne("nan")
        contract_changed = valid & contracts.ne(prev_contracts)
        if bool(contract_changed.any()):
            # 只对实际发生 contract 变化的相邻行查交易日（换月次数很少），避免
            # 对几十万根 1m 逐行查日历拖慢 verify_data。
            ts_series = pd.to_datetime(df["ts"], errors="coerce")
            in_roll_days = pd.Series(False, index=df.index)
            for idx in contract_changed[contract_changed].index:
                value = ts_series.loc[idx]
                if pd.isna(value):
                    continue
                try:
                    bar_day = trading_day_of(value.to_pydatetime())
                except TradingCalendarError:
                    continue
                if bar_day in roll_days:
                    in_roll_days.loc[idx] = True
            jumps &= ~(contract_changed & in_roll_days)
    if bool(jumps.any()):
        rep.add(
            f"{_label(layer, iv, sym)}: 价格跳变 >20% {int(jumps.sum())} 处（换约/异常？）",
            layer=layer,
            symbol=sym,
            interval=iv,
            kind=KIND_JUMP,
            date=_first_date(df, jumps),
        )


def _check_future(rep: Report, sym: str, iv: str, df: pd.DataFrame, today: str, *, layer: str = "") -> None:
    """未来日期检查（F-90）：ts.date() > today 的 bar 必须报异常。

    源数据可能含未开盘占位日（如周日写入周一日期），或 TDX 交易日日期未归一
    导致凌晨 bar 落在未来；这类数据会污染 1m/day 并让维护在错误数据上继续聚合。
    """
    if "ts" not in df.columns:
        return
    ts = pd.to_datetime(df["ts"], errors="coerce").dropna()
    if ts.empty:
        return
    limit = pd.Timestamp(today).normalize()
    future = ts[ts.dt.normalize() > limit]
    if len(future) > 0:
        rep.add(
            f"{_label(layer, iv, sym)}: 未来日期 {len(future)} 根（最大 {future.max()}）",
            layer=layer,
            symbol=sym,
            interval=iv,
            kind=KIND_FUTURE,
            date=str(future.min().date()),
        )


def _today_coverage_due(today: str, as_of: datetime) -> bool:
    """目标日是否已收盘（决定要不要做“今日覆盖收盘”检查）。

    盘中（目标日 == as_of 当天且早于项目收盘时间）数据仍在积累，检查必然
    误报；历史日期视为已收盘，未来日期不检查。收盘时间以 trading_calendar
    的 ``DEFAULT_CLOSE_TIME``（16:30，与 maintenance 运行时刻一致）为唯一真相源。
    """
    target = pd.Timestamp(today).date()
    if target < as_of.date():
        return True
    if target > as_of.date():
        return False
    return as_of.time() >= DEFAULT_CLOSE_TIME


def verify_symbol(
    symbol: str,
    rep: Report,
    today: str,
    check_cross: bool,
    layer: str = LAYER_BARS,
    *,
    as_of: datetime | None = None,
    roll_days_by_symbol: dict[str, frozenset[date]] | None = None,
) -> None:
    # 非交易日（周末/法定节假日）没有“今日日盘”，跳过今日覆盖检查；
    # 盘中（收盘前）实时数据尚未完整，同样跳过，不计 issue。
    # 交易日历不可用时 is_trading_day 会抛错（fail-closed），不静默放行。
    moment = as_of or datetime.now()
    coverage_due = _today_coverage_due(today, moment)
    today_is_trading = coverage_due and is_trading_day(pd.Timestamp(today).date())
    for iv, expect in INTERVAL_MIN.items():
        df = _load_layer_df(layer, symbol, iv)
        if df is None or df.empty:
            # 主层缺失视为问题；L7 只检查已存在文件，缺失不误报（NO_SOURCE 品种）
            if layer == LAYER_BARS:
                rep.add(
                    f"{_label(layer, iv, symbol)}: 无数据",
                    layer=layer,
                    symbol=symbol,
                    interval=iv,
                    kind=KIND_MISSING_DATA,
                )
            continue
        rep.checked += 1
        # 统一列存在性/numeric 归一后再分发（F-93）：缺 close/ts、close 全 null
        # 的坏文件只入 Report，不能 KeyError/TypeError 中止整个脚本
        if "ts" in df.columns and not pd.api.types.is_datetime64_any_dtype(df["ts"]):
            # 独立修复脚本把 ts 写成字符串时，所有读端仍可能 to_datetime 通过，
            # 但 append_bars 的 Timestamp/str 混排会崩；在源头门禁直接报出（Q-15）。
            rep.add(
                f"{_label(layer, iv, symbol)}: ts 列不是时间类型（dtype={df['ts'].dtype}）",
                layer=layer,
                symbol=symbol,
                interval=iv,
                kind=KIND_TS_DTYPE,
                date=_first_date(df),
            )
        df = _normalize_frame(df)
        if "ts" not in df.columns:
            rep.add(
                f"{_label(layer, iv, symbol)}: 缺列 ts",
                layer=layer,
                symbol=symbol,
                interval=iv,
                kind=KIND_MISSING_TS,
            )
        _check_ohlc(rep, symbol, iv, df, layer=layer)
        _check_future(rep, symbol, iv, df, today, layer=layer)
        _check_gaps(rep, symbol, iv, df, expect, layer=layer)
        _check_jumps(
            rep,
            symbol,
            iv,
            df,
            layer=layer,
            roll_days=roll_days_by_symbol.get(symbol) if roll_days_by_symbol else None,
        )
        if iv == "day" and layer == LAYER_BARS and symbol.upper() not in NO_SOURCE:
            # 历史 day 整日缺失（分钟线仍在）是 Q-12 暴露的门禁盲区；today 的
            # 日线覆盖仍由下方收盘覆盖检查负责，这里只核对 < today 的已收盘日。
            minute_df = _load_layer_df(layer, symbol, "5m")
            if minute_df is None or minute_df.empty:
                minute_df = _load_layer_df(layer, symbol, "1m")
            _check_day_coverage(rep, symbol, iv, df, minute_df, today, layer=layer)
        # 今日覆盖：大周期为**起点标注**（label=left），末根 bin 只需覆盖 15:00
        # 收盘即可——如 5m 末根 14:55（覆盖 14:55~15:00）为正常形态。
        # 只认**今日日盘** bar（自然日 == today 且 08:00~20:59）：周六凌晨的夜盘
        # （周五夜盘跨零点）自然日归周六，maintenance 周六 16:30 运行时会把它当成
        # “今日只到 02:29”→ 假失败；非交易日（周末/节假日）直接跳过今日覆盖。
        if "ts" in df.columns and today_is_trading:
            ts = pd.to_datetime(df["ts"], errors="coerce")
            if iv == "day" and layer == LAYER_BARS:
                # day 没有“盘中积累”语义：主层目标日是交易日且已收盘时，日线必须
                # 存在该自然日 bar。只看 iv != "day" 的分钟覆盖会漏掉 day 整条缺失，
                # 让“day/1m 未补”被 verify 判 OK（假绿）。L7 日线不参与：维护只保证
                # 次主连 1m 与其他层同步，L7 day 滞后不能判主层数据失败。
                # NO_SOURCE 品种长期停更（ExHq/tqsdk 均无源），day 覆盖不应计入维护
                # 失败；但仅跳过本条覆盖检查，future/坏文件/OHLC 等真实问题照常上报。
                if symbol.upper() not in NO_SOURCE and not bool((ts.dt.normalize() == pd.Timestamp(today)).any()):
                    rep.add(
                        f"{_label(layer, iv, symbol)}: 目标日 {today} 无日线 bar（未覆盖）",
                        layer=layer,
                        symbol=symbol,
                        interval=iv,
                        kind=KIND_INCOMPLETE_CLOSE,
                        date=today,
                    )
            else:
                day_mask = (ts.dt.normalize() == pd.Timestamp(today)) & (ts.dt.hour >= 8) & (ts.dt.hour < 21)
                t = df.loc[day_mask]
                if len(t) > 0:
                    last = t["ts"].max()
                    close_ts = pd.Timestamp(f"{today} 15:00")
                    covers_close = last + pd.Timedelta(minutes=expect) >= close_ts
                    if not covers_close and last < close_ts:
                        rep.add(
                            f"{_label(layer, iv, symbol)}: 今日只到 {last}（未覆盖收盘）",
                            layer=layer,
                            symbol=symbol,
                            interval=iv,
                            kind=KIND_INCOMPLETE_CLOSE,
                            date=today,
                        )
        # 跨周期一致性（5m 聚合 vs 直接存储）——证明 resample 可靠
        if check_cross and iv in AGGREGABLE and "close" in df.columns:
            df5 = load_bars_df(symbol, "5m")
            if df5 is not None and not df5.empty:
                df5 = _normalize_frame(df5)
                agg = _resample_from_5m(df5, AGGREGABLE[iv])
                if not agg.empty:
                    merged = pd.merge(
                        agg.assign(ts=agg["ts"]),
                        df.assign(ts=df["ts"]),
                        on="ts",
                        suffixes=("_agg", "_stored"),
                        how="inner",
                    )
                    if len(merged) >= 5:
                        diff_close = (merged["close_agg"] - merged["close_stored"]).abs()
                        mismatch = (diff_close > 1e-6).sum()
                        if mismatch / len(merged) > 0.05:
                            bad_ts = merged.loc[diff_close > 1e-6, "ts"]
                            rep.add(
                                f"{_label(layer, iv, symbol)}: 5m 聚合与存储不一致 {mismatch}/{len(merged)}",
                                layer=layer,
                                symbol=symbol,
                                interval=iv,
                                kind=KIND_CROSS_MISMATCH,
                                date=str(bad_ts.min().date()) if len(bad_ts) else "",
                            )


def verify_future_symbol(symbol: str, rep: Report, today: str, layer: str = LAYER_BARS) -> None:
    """只做未来日期检查（maintenance 补缺后门禁，不触发 OHLC/覆盖等噪音）。

    主层与 L7 两层都扫；L7 缺失文件/目录直接跳过，不报“无数据”。
    """
    for iv in INTERVAL_MIN:
        df = _load_layer_df(layer, symbol, iv)
        if df is None or df.empty:
            continue
        rep.checked += 1
        _check_future(rep, symbol, iv, _normalize_frame(df), today, layer=layer)


def _parse_as_of(value: str) -> datetime:
    """严格解析 --as-of 本地时间（ISO 格式）；拒绝时区，避免与容器时区歧义。"""
    try:
        moment = datetime.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"无效的 --as-of（需 ISO 本地时间，如 2026-11-09T16:30）: {value}") from exc
    if moment.tzinfo is not None:
        raise argparse.ArgumentTypeError("--as-of 不允许带时区（容器本地时间即北京时间）")
    return moment


def _parse_day(value: str) -> date | None:
    """严格解析 YYYY-MM-DD（datetime 形式一律拒绝，避免时区/时间部分歧义）。"""
    if len(value) != 10:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _validate_entry(raw: object, index: int) -> tuple[ExceptionEntry | None, list[str]]:
    """校验单条例外配置；任何不确定项都返回错误（fail-closed），不静默跳过。"""
    prefix = f"exceptions[{index}]"
    if not isinstance(raw, dict):
        return None, [f"{prefix}: 必须是 JSON 对象"]
    errors: list[str] = []
    allowed = set(ENTRY_REQUIRED_FIELDS) | set(ENTRY_OPTIONAL_FIELDS)
    unknown = sorted(set(raw) - allowed)
    if unknown:
        errors.append(f"{prefix}: 未知字段 {','.join(unknown)}")
    for field in ENTRY_REQUIRED_FIELDS:
        if field not in raw:
            errors.append(f"{prefix}: 缺少必填字段 {field}")
    for field in (*ENTRY_REQUIRED_FIELDS, *ENTRY_OPTIONAL_FIELDS):
        if field in raw and not isinstance(raw[field], str):
            errors.append(f"{prefix}.{field}: 必须是字符串")
    if errors:
        return None, errors

    values = {field: raw[field].strip() for field in raw}
    for field, value in values.items():
        if not value:
            errors.append(f"{prefix}.{field}: 不能为空")
    if errors:
        return None, errors

    if values["layer"] not in LAYERS:
        errors.append(f"{prefix}.layer: 必须是 {','.join(LAYERS)} 之一")
    symbol = values["symbol"]
    if any(token in symbol for token in _WILDCARDS) or "," in symbol or any(ch.isspace() for ch in symbol):
        errors.append(f"{prefix}.symbol: 必须是单个明确品种（禁止通配符/逗号/空白）")
    if values["interval"] not in INTERVAL_MIN:
        errors.append(f"{prefix}.interval: 必须是 {','.join(INTERVAL_MIN)} 之一")
    if values["kind"] not in KINDS:
        errors.append(f"{prefix}.kind: 未知问题类别 {values['kind']}（可选 {','.join(sorted(KINDS))}）")
    if values["source"] not in SOURCES:
        errors.append(f"{prefix}.source: 必须是 {','.join(sorted(SOURCES))} 之一")
    match = values.get("match", "")
    if match and any(token in match for token in _WILDCARDS):
        errors.append(f"{prefix}.match: 禁止通配符（只允许精确子串）")
    day_value = values.get("date", "")
    if day_value and _parse_day(day_value) is None:
        errors.append(f"{prefix}.date: 必须是 YYYY-MM-DD")
    created = _parse_day(values["created_at"])
    expires = _parse_day(values["expires_at"])
    if created is None:
        errors.append(f"{prefix}.created_at: 必须是 YYYY-MM-DD")
    if expires is None:
        errors.append(f"{prefix}.expires_at: 必须是 YYYY-MM-DD")
    if created is not None and expires is not None and expires < created:
        errors.append(f"{prefix}: expires_at 不能早于 created_at")
    if errors:
        return None, errors

    return (
        ExceptionEntry(
            layer=values["layer"],
            symbol=values["symbol"],
            interval=values["interval"],
            kind=values["kind"],
            reason=values["reason"],
            source=values["source"],
            evidence=values["evidence"],
            created_at=values["created_at"],
            expires_at=values["expires_at"],
            owner=values["owner"],
            date=day_value,
            match=match,
        ),
        [],
    )


def load_exceptions(path: Path | None = None) -> tuple[list[ExceptionEntry], list[str]]:
    """加载并校验例外配置；文件缺失/解析失败/任一条目非法都返回错误（fail-closed）。"""
    target = path or EXCEPTIONS_PATH
    if not target.exists():
        return [], [f"例外配置不存在: {target}"]
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [], [f"例外配置无法读取/解析: {target}: {exc}"]
    if not isinstance(raw, list):
        return [], [f"例外配置顶层必须是数组: {target}"]

    entries: list[ExceptionEntry] = []
    errors: list[str] = []
    seen: set[tuple[str, str, str, str, str, str]] = set()
    for index, item in enumerate(raw):
        entry, item_errors = _validate_entry(item, index)
        errors.extend(item_errors)
        if entry is None:
            continue
        key = (entry.layer, entry.symbol, entry.interval, entry.kind, entry.date, entry.match)
        if key in seen:
            errors.append(f"exceptions[{index}]: 与前面的条目重复（匹配条件完全相同）")
            continue
        seen.add(key)
        entries.append(entry)
    return entries, errors


def _entry_matches(entry: ExceptionEntry, issue: Issue) -> bool:
    """精确匹配：层/品种/周期/类别必须一致；date/match 是进一步收窄条件。"""
    if (
        entry.layer != issue.layer
        or entry.symbol != issue.symbol
        or entry.interval != issue.interval
        or entry.kind != issue.kind
    ):
        return False
    if entry.date and entry.date != issue.date:
        return False
    return not (entry.match and entry.match not in issue.message)


@dataclass
class ExceptionVerdict:
    """分类结果：未豁免问题（含命中的过期条目）、已知豁免、全部过期条目。"""

    new_issues: list[tuple[Issue, list[ExceptionEntry]]]
    known: list[tuple[Issue, ExceptionEntry]]
    expired: list[ExceptionEntry]


def _entry_expired(entry: ExceptionEntry, today: date) -> bool:
    """到期日当天仍有效；次日开始不再豁免。"""
    expires = _parse_day(entry.expires_at)
    return expires is not None and expires < today


def classify_issues(records: list[Issue], entries: list[ExceptionEntry], today: date | None = None) -> ExceptionVerdict:
    """按例外配置分类问题；过期条目不再豁免（命中即计入未豁免并标注）。"""
    current = today or datetime.now().date()
    new_issues: list[tuple[Issue, list[ExceptionEntry]]] = []
    known: list[tuple[Issue, ExceptionEntry]] = []
    expired: list[ExceptionEntry] = []
    expired_seen: set[tuple[str, str, str, str, str, str]] = set()
    for entry in entries:
        if _entry_expired(entry, current):
            key = (entry.layer, entry.symbol, entry.interval, entry.kind, entry.date, entry.match)
            if key not in expired_seen:
                expired_seen.add(key)
                expired.append(entry)
    for issue in records:
        matches = [entry for entry in entries if _entry_matches(entry, issue)]
        active = [entry for entry in matches if not _entry_expired(entry, current)]
        if active:
            known.append((issue, active[0]))
            continue
        expired_matches = [entry for entry in matches if _entry_expired(entry, current)]
        new_issues.append((issue, expired_matches))
    return ExceptionVerdict(new_issues=new_issues, known=known, expired=expired)


def main() -> int:
    parser = argparse.ArgumentParser(description="数据质量自动校验")
    parser.add_argument("--symbols", default="", help="逗号分隔品种（默认全部注册品种）")
    parser.add_argument("--today", default=None, help="校验日期（默认取 --as-of 的日期）")
    parser.add_argument(
        "--as-of",
        type=_parse_as_of,
        default=None,
        help="校验时刻（ISO 本地时间，默认当前时间）；用于判定目标日是否已收盘",
    )
    parser.add_argument("--cross", action="store_true", help="做跨周期一致性校验（较慢）")
    parser.add_argument(
        "--future-only",
        action="store_true",
        help="只检查未来日期（maintenance 补缺后门禁；有则退出码 1）",
    )
    parser.add_argument(
        "--exceptions",
        default=str(EXCEPTIONS_PATH),
        help="例外配置路径（默认 backend/config/data_quality_exceptions.json）",
    )
    args = parser.parse_args()
    as_of = args.as_of or datetime.now()
    today = args.today or str(as_of.date())

    entries, config_errors = load_exceptions(Path(args.exceptions))
    if config_errors:
        print("❌ 例外配置无效（fail-closed，不做任何豁免）：", file=sys.stderr)
        for error in config_errors:
            print(f"  {error}", file=sys.stderr)
        return 1

    from futures_trading.common.instrument_registry import known_symbols

    symbols = [s for s in args.symbols.split(",") if s] or known_symbols()
    rep = Report()
    roll_days_by_symbol = {} if args.future_only else _load_roll_jump_days()
    for sym in symbols:
        for layer in LAYERS:
            if args.future_only:
                verify_future_symbol(sym, rep, today, layer)
            else:
                verify_symbol(
                    sym,
                    rep,
                    today,
                    args.cross,
                    layer,
                    as_of=as_of,
                    roll_days_by_symbol=roll_days_by_symbol,
                )

    verdict = classify_issues(rep.records, entries)
    mode = "未来日期" if args.future_only else "数据质量"
    print(f"=== {mode}校验（{today}）===")
    if not args.future_only:
        print(f"ℹ️ NO_SOURCE 品种跳过 day 覆盖检查（无数据源、长期停更）：{','.join(sorted(NO_SOURCE))}")
    # 盘中/未来日期不做今日覆盖检查：输出 info（不计 issue），避免把实时积累误报为缺失
    if not args.future_only and not _today_coverage_due(today, as_of):
        print(
            f"ℹ️ as-of {as_of:%Y-%m-%d %H:%M} 早于收盘 {DEFAULT_CLOSE_TIME:%H:%M}"
            f"（或目标日 {today} 晚于 as-of），跳过今日覆盖收盘检查"
        )
    print(
        f"校验 {rep.checked} 个品种/周期组合，问题 {len(rep.issues)} 条："
        f"新问题 {len(verdict.new_issues)} 条，已知豁免 {len(verdict.known)} 条"
    )
    if verdict.expired:
        print("\n已过期豁免（不生效，需续期或删除）：")
        for entry in verdict.expired[:40]:
            print(
                f"  - {entry.layer}/{entry.interval}/{entry.symbol} {entry.kind}"
                f"（expires_at={entry.expires_at}，owner={entry.owner}）"
            )
    if verdict.known:
        print("\n已知豁免（未过期）：")
        for issue, entry in verdict.known[:40]:
            print(
                f"  - {issue.message}"
                f"（{entry.reason}；source={entry.source}；expires={entry.expires_at}；owner={entry.owner}）"
            )
    if verdict.new_issues:
        print("\n未豁免问题清单（前 40 条）：")
        for issue, expired_matches in verdict.new_issues[:40]:
            suffix = ""
            if expired_matches:
                entry = expired_matches[0]
                suffix = f"（豁免已于 {entry.expires_at} 过期，owner={entry.owner}）"
            print(" ", issue.message + suffix)
        return 1
    if args.future_only:
        print("✅ 无未来日期")
    else:
        print("✅ 全部通过（OHLC 逻辑、间隔、覆盖、跳变、跨周期一致性、未来日期）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
