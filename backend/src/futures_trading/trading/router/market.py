"""行情 API（P1）：品种列表 / K 线数据 / 实时快照。

数据来源分层：
- 实时：Redis 快照键 md:last:{symbol}（md_gateway CTP 适配器写，TTL 600s）
  ——含五档/昨收/OHLC；无快照（非交易时段/未订阅）时回落日线收盘并标 live=false。
- K 线：day 直读 Parquet（akshare 日线，10 年级）；分钟周期优先专属历史
  Parquet（fetch_history 新浪源）+ min1 实时积累尾部合并（见 bar_accumulator）。
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import numpy as np
import pandas as pd
from fastapi import APIRouter, HTTPException, Query

from ...common.instrument_registry import get_instrument, known_symbols
from ..infrastructure.messaging.bus import MessageBus
from ..infrastructure.parquet_store import list_symbols, load_bars_df, resample_bars
from ..infrastructure.trading_sessions import static_has_night

router = APIRouter(prefix="/api/market", tags=["market"])

# 前端周期选项 → 分钟数（day 走日线文件；其余由 min1 重采样）
INTERVAL_MINUTES: dict[str, int] = {
    "1m": 1,
    "3m": 3,
    "5m": 5,
    "15m": 15,
    "30m": 30,
    "60m": 60,
    "4h": 240,
    "day": 1440,
}


def _f(value: object) -> float | None:
    if value is None:
        return None
    try:
        return float(Decimal(str(value)))
    except ArithmeticError:
        return None


def _ensure_change_fields(payload: dict[str, Any]) -> None:
    """实时快照补算 change/change_pct。

    ⚠️ 期货涨跌幅基准是**昨结算价**（不是股票那套"昨收盘"）：
    商品期货结算价 = 当日成交量加权均价（中金所为最后一小时加权），
    交易所规则明确"涨跌停板以上一交易日结算价为基准"（中期协/期货公司口径）。
    故优先用 pre_settlement，缺失才回退 prev_close。
    """
    if payload.get("change_pct") is not None:
        return
    last = _f(payload.get("last"))
    base = _f(payload.get("prev_settlement")) or _f(payload.get("pre_settlement"))
    if base in (None, 0):
        base = _f(payload.get("prev_close")) or _f(payload.get("pre_close"))
    if last is None or base in (None, 0):
        return
    payload["change"] = last - base
    payload["change_pct"] = round((last - base) / base * 100, 2)


# 昨结算缓存：{symbol: (交易日, VWAP)}——列表页每 5s 轮询，避免每次全表计算
_SETTLE_CACHE: dict[str, tuple[str, float]] = {}

# C18 流动性分组：近 20 个交易日日线成交额均值（close × volume × multiplier）。
# 阈值 50 亿 / 10 亿 / 5 亿 / 2 亿；低于 2 亿为 LOW，数据不足为 UNKNOWN。
LIQUIDITY_BASIS = "avg_turnover_20d"
LIQUIDITY_TIERS: tuple[tuple[Decimal, str], ...] = (
    (Decimal("5000000000"), "HIGH"),
    (Decimal("1000000000"), "MEDIUM"),
    (Decimal("500000000"), "TIER_500K"),
    (Decimal("200000000"), "TIER_100K"),
)
LIQUIDITY_WINDOW_DAYS = 20


def _liquidity_tier(df: pd.DataFrame | None, multiplier: Decimal) -> str:
    """按近 20 个交易日日均成交额分组；数据不足/异常降级 UNKNOWN（不 500）。"""
    if df is None or df.empty or multiplier <= 0:
        return "UNKNOWN"
    try:
        recent = df.sort_values("ts").tail(LIQUIDITY_WINDOW_DAYS)
        turnovers: list[Decimal] = []
        for close, volume in zip(recent["close"].tolist(), recent["volume"].tolist(), strict=True):
            try:
                value = Decimal(str(close)) * Decimal(str(volume)) * multiplier
            except ArithmeticError:
                continue
            if value.is_finite() and value > 0:
                turnovers.append(value)
        if len(turnovers) < LIQUIDITY_WINDOW_DAYS:
            return "UNKNOWN"
        average = sum(turnovers) / Decimal(LIQUIDITY_WINDOW_DAYS)
    except (KeyError, TypeError, ValueError):  # noqa: BLE001 - 行情缺失只降级 UNKNOWN，不能拖垮列表
        return "UNKNOWN"
    for threshold, tier in LIQUIDITY_TIERS:
        if average >= threshold:
            return tier
    return "LOW"



def _prev_settlement(symbol: str, prev_day: str) -> float | None:
    """上一交易日的结算价近似 = 该日 1m 的成交量加权均价（VWAP）。

    商品期货结算价定义即"当日成交量加权均价"，用 1m close 加权近似
    与交易所逐笔加权的偏差极小（jd 实测 -1.17% vs 通达信 -1.15%）。
    """
    hit = _SETTLE_CACHE.get(symbol)
    if hit and hit[0] == prev_day:
        return hit[1]
    try:
        m = load_bars_df(symbol, "1m")
        if m is None or m.empty:
            return None
        m = m.copy()
        m["ts"] = pd.to_datetime(m["ts"])
        # 结算 VWAP 必须按**交易日窗口**取：夜盘 21:00 起归属 prev_day，
        # 按自然日零点截取会漏掉前一晚夜盘（F-92）。跳过周末，
        # 避免周一交易日漏掉周五夜盘。
        day_start = pd.Timestamp(prev_day)
        prev = day_start - pd.Timedelta(days=1)
        while prev.weekday() >= 5:
            prev -= pd.Timedelta(days=1)
        window_start = prev + pd.Timedelta(hours=21)
        # 窗口末端 15:15：国债期货 15:00–15:15 连续交易，按 15:00 截会漏最后 15 分钟（F-92）
        window_end = day_start + pd.Timedelta(hours=15, minutes=15)
        day_rows = m[(m["ts"] >= window_start) & (m["ts"] <= window_end)]
        if day_rows.empty:  # 无夜盘/数据缺失：按 prev_day 日盘时段兜底
            day_rows = m[
                (m["ts"] >= day_start + pd.Timedelta(hours=9))
                & (m["ts"] <= window_end)
            ]
        if day_rows.empty:
            return None
        vol = pd.to_numeric(day_rows["volume"], errors="coerce").fillna(0)
        close = pd.to_numeric(day_rows["close"], errors="coerce")
        total = float(vol.sum())
        if total <= 0:
            return None
        value = float((close * vol).sum() / total)
        _SETTLE_CACHE[symbol] = (prev_day, value)
        return value
    except Exception:  # noqa: BLE001 结算价只是涨跌幅基准，失败不影响主流程
        return None


@router.get("/instruments")
async def list_instruments() -> dict[str, Any]:
    """主力合约列表：注册表元数据 + 日线最新收盘/涨跌幅/30 日收盘序列（列表页预览用）。"""
    minute_symbols = set(list_symbols("min1"))
    items: list[dict[str, Any]] = []
    for symbol in known_symbols():
        instrument = get_instrument(symbol)
        last_close = None
        prev_close = None
        change_pct = None
        closes: list[float] = []
        df = load_bars_df(symbol, "day")
        if df is not None and len(df) >= 2:
            last_close = _f(df["close"].iloc[-1])
            prev_close = _f(df["close"].iloc[-2])
            # 涨跌幅基准 = 昨结算价（期货口径），缺失才回退昨收盘
            base = None
            prev_day = str(pd.to_datetime(df["ts"]).iloc[-2].date())
            base = _prev_settlement(symbol, prev_day)
            if base in (None, 0):
                base = prev_close
            if last_close is not None and base not in (None, 0):
                change_pct = round((last_close - base) / base * 100, 2)
            closes = [_f(c) for c in df["close"].tail(30).tolist()]
            closes = [c for c in closes if c is not None]
        # 当日分时收盘序列（列表走势预览 + 分时图同源）
        # ⚠️ 必须按**交易日**取（含夜盘）：夜盘发生在前一自然日 21:00 起，
        # 按自然日零点截取会漏掉夜盘 → 列表走势与详情分时图不一致。
        today_closes: list[float] = []
        today_ts: list[str] = []
        day_start_iso: str | None = None
        has_night: bool | None = None
        df5 = load_bars_df(symbol, "5m")
        if df5 is not None and not df5.empty:
            ts5 = pd.to_datetime(df5["ts"])
            hours = ts5.dt.hour
            # has_night 数据驱动：近 14 天分钟数据里是否存在 21:00 后/凌晨的 bar
            # （比硬编码品种表可靠——新品种/无夜盘品种自动正确，如红枣 CJ）
            recent_mask = ts5 >= ts5.max() - pd.Timedelta(days=14)
            if bool(recent_mask.any()):
                has_night = bool(
                    ((hours[recent_mask] >= 21) | (hours[recent_mask] < 3)).any()
                )
            # 交易日归属（数据驱动）：**交易日 = 有日盘的自然日**；夜盘 bar（21:00 后）
            # 归属**下一个交易日**——周五晚夜盘 → 下周一，跨周末/节假日天然正确。
            # ❌ 勿用"自然日 +1"：周五夜盘会被错归到周六。
            dates = ts5.dt.normalize()
            # 交易日集合 = 有日盘的自然日 ∪ **夜盘归属日**（夜盘归下一个交易日；
            # 若新交易日刚开夜盘还没有日盘，则取 date+1——否则夜盘进行中时
            # 今日数据会被整段忽略，分时图显示上一交易日）
            day_dates = np.sort(dates[(hours >= 3) & (hours < 21)].unique())
            night_dates = np.sort(dates[hours >= 21].unique())
            extra: list = []
            for d in night_dates:
                pos = int(np.searchsorted(day_dates, d, side="right"))
                extra.append(day_dates[pos] if pos < len(day_dates) else d + pd.Timedelta(days=1))
            extra_arr = (
                np.array(extra, dtype="datetime64[ns]")
                if extra
                else np.array([], dtype="datetime64[ns]")
            )
            tdays_idx = np.unique(
                np.concatenate([day_dates.astype("datetime64[ns]"), extra_arr])
            )
            if len(tdays_idx):
                pos_ge = tdays_idx.searchsorted(dates.values, side="left")
                pos_gt = tdays_idx.searchsorted(dates.values, side="right")
                use = np.where((hours >= 21).values, pos_gt, pos_ge)
                ok = use < len(tdays_idx)
                tdays = pd.Series(
                    tdays_idx[np.where(ok, use, 0)], index=df5.index
                ).where(ok)
                # 容器 TZ=Asia/Shanghai，本地时间即北京时间（见 PROJECT.md）
                now = pd.Timestamp.now()
                pos_t = tdays_idx.searchsorted(
                    now.normalize().to_datetime64(),
                    side="right" if now.hour >= 21 else "left",
                )
                target = tdays_idx[min(pos_t, len(tdays_idx) - 1)]
                prior = tdays_idx[tdays_idx < target]
                pick = target if (tdays == target).any() else (prior[-1] if len(prior) else None)
                if pick is not None and (target - pick) <= pd.Timedelta(days=10):
                    picked = df5.loc[tdays == pick].sort_values("ts")
                    today_closes = [_f(c) for c in picked["close"].tolist()]
                    today_closes = [c for c in today_closes if c is not None]
                    today_ts = [str(t) for t in picked["ts"].tolist()]
                    day_start_iso = str(pick)  # 交易日 0 点
        if has_night is None:
            has_night = static_has_night(symbol)
        items.append(
            {
                "symbol": symbol,
                "name": instrument.name,
                "exchange": instrument.exchange.value,
                "multiplier": str(instrument.multiplier),
                "tick_size": str(instrument.tick_size),
                "margin_rate": str(instrument.margin_rate),
                "liquidity_tier": _liquidity_tier(df, instrument.multiplier),
                "liquidity_basis": LIQUIDITY_BASIS,
                "last_close": last_close,
                "prev_close": prev_close,
                "change_pct": change_pct,
                "closes": closes,
                "today_closes": today_closes,
                "today_ts": today_ts,
                "day_start": day_start_iso,
                "has_night": has_night,
                "has_minute": symbol in minute_symbols,
            }
        )
    return {"instruments": items}


@router.get("/quotes")
async def batch_quotes(symbols: str = Query(..., description="逗号分隔品种，最多 100 个")) -> dict[str, Any]:
    """批量行情快照（行情列表页轮询用——一次读多个品种的 Redis 快照）。"""
    from ..infrastructure.messaging.bus import MessageBus

    wanted = [s for s in symbols.split(",") if s][:100]
    bus = MessageBus()
    out: dict[str, Any] = {}
    try:
        for symbol in wanted:
            snap = await bus.get_quote_snapshot(symbol)
            if snap is not None:
                out[symbol] = snap
    finally:
        await bus.close()
    return {"quotes": out}


def _forming_day_bar(symbol: str, day_df: Any) -> Any:
    """当前交易日的形成中日 K（从 1m 聚合），尚未落盘到 day 层时返回单行 DataFrame。

    交易日归属：日盘/凌晨延续夜盘（03:00-21:00）归自然日；21:00 后夜盘归
    次一交易日（周五夜盘跨周末修正到周一）。夜盘进行中时该交易日还没有
    day 层记录（day 层 16:30 才写）——即快期"夜盘画次一交易日日 K"的行为。
    """
    m = load_bars_df(symbol, "1m")
    if m is None or m.empty:
        return None
    m = m.copy()
    m["ts"] = pd.to_datetime(m["ts"])
    dates = m["ts"].dt.normalize()
    hours = m["ts"].dt.hour
    night = hours >= 21
    td = dates + pd.to_timedelta(np.where(night, 1, 0), unit="D")
    target = td.max().normalize()
    weekday = target.dayofweek  # 5=周六 6=周日：周五夜盘跨周末修正到周一
    if weekday == 5:
        target += pd.Timedelta(days=2)
    elif weekday == 6:
        target += pd.Timedelta(days=1)
    grp = m[td == target]
    if grp.empty:
        return None
    # 覆盖率守卫：组首根必须命中会话起点（夜盘品种 21:00；无夜盘 09:00/09:30）。
    # 订阅中断/晚开时 open 与 high/low 会失真——宁可缺席也不给错误的日 K
    # （16:30 backfill 会用 ExHq 完整日线落盘）。盘中短暂断续的中间缺口
    # 暂不校验（需逐会话分钟表，后续跟进）。
    first = grp["ts"].iloc[0]
    starts_night = bool((grp["ts"].dt.hour >= 21).any())
    expected_starts = {(21, 0)} if starts_night else {(9, 0), (9, 30)}
    if (first.hour, first.minute) not in expected_starts:
        return None
    last_day = pd.to_datetime(day_df["ts"]).max().normalize()
    if target <= last_day:
        return None  # 该交易日已由 backfill 落盘（16:30 后），day 层为准
    return pd.DataFrame(
        [
            {
                "symbol": symbol,
                "interval_minutes": 1440,
                "ts": target,
                "open": grp["open"].iloc[0],
                "high": grp["high"].max(),
                "low": grp["low"].min(),
                "close": grp["close"].iloc[-1],
                "volume": pd.to_numeric(grp["volume"], errors="coerce").fillna(0).sum(),
                "open_interest": grp["open_interest"].iloc[-1] if "open_interest" in grp else 0,
                "contract": day_df["contract"].iloc[-1],
            }
        ]
    )


@router.get("/bars")
async def get_bars(
    symbol: str,
    interval: str = Query(default="day", pattern="^(1m|3m|5m|15m|30m|60m|4h|day)$"),
    limit: int = Query(default=300, ge=10, le=30000),
) -> dict[str, Any]:
    """K 线数据（时间正序，最多 limit 根）。

    day：日线 Parquet。分钟周期（1m/3m/5m/15m/30m/60m/4h）：统一从 5m 长历史
    （fetch_history --deep 导入的新浪真实数据）重采样——不合并 SimNow 实时，
    避免仿真价与真实价基准不一致造成的价格断崖（详见分钟分支注释）。
    """
    try:
        get_instrument(symbol)  # 注册表校验（未知品种 400）
    except KeyError as exc:
        raise HTTPException(status_code=400, detail=f"未知品种: {symbol}") from exc

    if interval == "day":
        df = load_bars_df(symbol, "day")
        if df is None:
            return {"symbol": symbol, "interval": interval, "bars": [], "source": "none"}
        tail = df.sort_values("ts").tail(limit)
        # 实时形成中日 K：day 层由每日 16:30 backfill 落盘，盘中永远缺"当前
        # 交易日"——从 1m 按交易日聚合追加（夜盘期间日线画次一交易日，对齐快期）
        forming = _forming_day_bar(symbol, df)
        if forming is not None:
            tail = pd.concat([tail, forming], ignore_index=True).sort_values("ts").tail(limit)
        return {"symbol": symbol, "interval": interval, "bars": _rows(tail), "source": "parquet"}

    minutes = INTERVAL_MINUTES[interval]
    # 分钟周期数据源：优先对应周期 parquet（TQSDK 真主力连续 + tq_stream 盘中
    # 实时落盘——同基准可直接读）；缺失时回退 5m 长历史重采样（TQSDK 未覆盖
    # 的品种/周期）。不再像之前那样无脑用 5m 重采样——1m 显示成 5 分钟间隔、
    # 3m 重采样边界错位出 6 分钟间隔（实测）。
    direct = load_bars_df(symbol, interval)
    if direct is not None and not direct.empty:
        tail = direct.sort_values("ts").tail(limit)
        return {
            "symbol": symbol,
            "interval": interval,
            "bars": _rows(tail),
            "source": f"parquet-{interval}",
        }
    hist5 = load_bars_df(symbol, "5m")
    if hist5 is None or hist5.empty:
        return {
            "symbol": symbol,
            "interval": interval,
            "bars": [],
            "source": "none",
            "hint": "分钟数据由 fetch_tq.py 导入（每日 16:30 定时增量）；该品种/周期暂无数据",
        }
    df = resample_bars(hist5, minutes) if minutes != 5 else hist5
    tail = df.sort_values("ts").tail(limit)
    return {"symbol": symbol, "interval": interval, "bars": _rows(tail), "source": "parquet-5m-fallback"}


def _rows(df: Any) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for row in df.itertuples(index=False):
        ts = row.ts
        rows.append(
            {
                "ts": ts.isoformat() if hasattr(ts, "isoformat") else str(ts),
                "open": _f(row.open),
                "high": _f(row.high),
                "low": _f(row.low),
                "close": _f(row.close),
                "volume": _f(row.volume),
                "open_interest": _f(getattr(row, "open_interest", None)),
            }
        )
    return rows


@router.get("/quote")
async def get_quote(symbol: str) -> dict[str, Any]:
    """实时行情快照：Redis 快照优先；缺失回落日线收盘（live=false）。"""
    try:
        get_instrument(symbol)
    except KeyError as exc:
        raise HTTPException(status_code=400, detail=f"未知品种: {symbol}") from exc

    bus = MessageBus()
    try:
        snapshot = await bus.get_quote_snapshot(symbol)
    finally:
        await bus.close()
    if snapshot is not None:
        snapshot["live"] = True
        # CTP/SimNow 快照常缺昨收（DepthMarketData 字段裁剪）——用日线最新
        # 收盘补（今日盘中 = 昨日收盘价），保证涨跌幅可算
        if snapshot.get("pre_close") is None and snapshot.get("prev_close") is None:
            df = load_bars_df(symbol, "day")
            if df is not None and not df.empty:
                snapshot["prev_close"] = _f(df["close"].iloc[-1])
        _ensure_change_fields(snapshot)
        return snapshot

    # 回落：日线最新收盘（静态，标注非实时）
    df = load_bars_df(symbol, "day")
    if df is None or df.empty:
        raise HTTPException(status_code=404, detail=f"品种 {symbol} 暂无任何行情数据")
    last = df.iloc[-1]
    prev = df.iloc[-2] if len(df) >= 2 else None
    last_close = _f(last["close"])
    prev_close = _f(prev["close"]) if prev is not None else None
    change = (last_close - prev_close) if (last_close is not None and prev_close is not None) else None
    change_pct = (
        round(change / prev_close * 100, 2)
        if change is not None and prev_close not in (None, 0)
        else None
    )
    return {
        "symbol": symbol,
        "ts": str(last["ts"]),
        "last": last_close,
        "prev_close": prev_close,
        "change": change,
        "change_pct": change_pct,
        "open": _f(last["open"]),
        "high": _f(last["high"]),
        "low": _f(last["low"]),
        "volume": _f(last["volume"]),
        "open_interest": _f(last.get("open_interest")),
        "bids": [],
        "asks": [],
        "live": False,
    }


@router.get("/intervals")
async def list_intervals() -> dict[str, Any]:
    """可用周期（前端下拉选项数据源）。"""
    return {"intervals": [{"key": key, "minutes": minutes} for key, minutes in INTERVAL_MINUTES.items()]}


__all__ = ["router", "INTERVAL_MINUTES"]
