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

import pandas as pd
from fastapi import APIRouter, HTTPException, Query

from ...common.instrument_registry import get_instrument, known_symbols
from ..infrastructure.messaging.bus import MessageBus
from ..infrastructure.parquet_store import list_symbols, load_bars_df, resample_bars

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
    """实时快照补算 change/change_pct（tick payload 只带 last/pre_close）。"""
    if payload.get("change_pct") is not None:
        return
    last = _f(payload.get("last"))
    prev_close = _f(payload.get("prev_close"))
    if last is None or prev_close in (None, 0):
        return
    change = last - prev_close
    payload["change"] = change
    payload["change_pct"] = round(change / prev_close * 100, 2)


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
            if last_close is not None and prev_close not in (None, 0):
                change_pct = round((last_close - prev_close) / prev_close * 100, 2)
            closes = [_f(c) for c in df["close"].tail(30).tolist()]
            closes = [c for c in closes if c is not None]
        # 当日分钟线收盘序列（分时图/列表走势预览用——分时图按定义只显示当日）
        today_closes: list[float] = []
        df5 = load_bars_df(symbol, "5m")
        if df5 is not None and not df5.empty:
            today = pd.Timestamp.now().normalize()
            ts = pd.to_datetime(df5["ts"])
            today_closes = [_f(c) for c in df5.loc[ts >= today, "close"].tolist()]
            today_closes = [c for c in today_closes if c is not None]
        items.append(
            {
                "symbol": symbol,
                "name": instrument.name,
                "exchange": instrument.exchange.value,
                "multiplier": str(instrument.multiplier),
                "tick_size": str(instrument.tick_size),
                "margin_rate": str(instrument.margin_rate),
                "last_close": last_close,
                "prev_close": prev_close,
                "change_pct": change_pct,
                "closes": closes,
                "today_closes": today_closes,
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
