"""行情 API（P1）：品种列表 / K 线数据 / 实时快照。

数据来源分层：
- 实时：统一经 ``QuoteSnapshotReader`` 选源——SIM/研究读 TQ
  ``md:last:{symbol}``，LIVE 只读当前 active 账号的 CTP
  ``md:ctp:last:{account_id}:{contract}``；响应带 source/quality/environment，
  LIVE 无 CTP 时显式 ``quote_unavailable``，绝不用 TQ/日线冒充（INV-80-5/6）。
- K 线：day 直读 Parquet（akshare 日线，10 年级）；分钟周期优先专属历史
  Parquet（fetch_history 新浪源）+ min1 实时积累尾部合并（见 bar_accumulator）。
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta
from datetime import time as dtime
from decimal import Decimal
from typing import Any

import pandas as pd
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from ...common.account_environment import ENVIRONMENT_LIVE
from ...common.errors import ValidationError
from ...common.instrument_eligibility import (
    RETAIL_HIGH_MAX_RANK,
    RETAIL_MEDIUM_MAX_RANK,
    EligibilityGroup,
    LiquidityEntry,
    assess_liquidity,
    classify_exchange_eligibility,
    eligibility_metadata,
)
from ...common.instrument_registry import get_instrument, known_symbols
from ...common.settings import settings
from ...common.trading_calendar import TradingCalendarError, previous_trading_day
from ..application.account import AccountService, effective_environment
from ..application.market_data import (
    MANUAL_VIEW,
    CtpSubscriptionRegistry,
    SubscriptionDelta,
    SubscriptionPlan,
    normalize_contract,
)
from ..application.market_data import resolve as resolve_main_contract
from ..application.roll import RollBook, resolve_roll_events_path
from ..infrastructure.ctp.subscription_manager import (
    SUBSCRIBE_CHANNEL,
    RedisSubscriptionStore,
)
from ..infrastructure.market_data.bar_aggregation import day_window, trading_day_start
from ..infrastructure.market_data.parquet_store import (
    BAR_SOURCE_TICK,
    DATA_ROOT,
    list_symbols,
    load_bars_df,
    load_bars_range,
    normalize_bar_source,
    resample_bars,
)
from ..infrastructure.market_data.quote_reader import (
    QuotePurpose,
    QuoteSnapshot,
    QuoteSnapshotReader,
    QuoteUnavailableReason,
)
from ..infrastructure.messaging.bus import MessageBus
from ..infrastructure.persistence.database import database
from ..infrastructure.persistence.models import TradeAccount
from ..infrastructure.trading_sessions import static_has_night, static_sessions
from .auth import CurrentUser

router = APIRouter(prefix="/api/market", tags=["market"])
logger = logging.getLogger(__name__)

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


def _apply_quote_change(payload: dict[str, Any]) -> None:
    """按快照同源 ``pre_settlement`` 计算涨跌幅（INV-80-7）。

    ⚠️ 期货涨跌幅基准是**昨结算价**（不是股票那套"昨收盘"）。
    禁止用 ``pre_close``/``prev_close``/日线兜底；基准缺失时
    ``change_pct=null`` 并带 ``change_unavailable_reason``。
    """
    last = _f(payload.get("last"))
    base = _f(payload.get("pre_settlement"))
    payload["change_base_source"] = payload.get("source") if base not in (None, 0) else None
    if base in (None, 0):
        payload["change"] = None
        payload["change_pct"] = None
        payload["change_unavailable_reason"] = (
            QuoteUnavailableReason.PRE_SETTLEMENT_MISSING.value if last is not None else None
        )
        return
    if last is None:
        payload["change"] = None
        payload["change_pct"] = None
        payload["change_unavailable_reason"] = None
        return
    payload["change"] = last - base
    payload["change_pct"] = round((last - base) / base * 100, 2)
    payload["change_unavailable_reason"] = None


def _day_fallback_quote(symbol: str) -> dict[str, Any] | None:
    """用日线最新收盘构建静态展示快照；无日线返回 None（INV-80-7）。

    single/batch 共用同一实现，保证两条接口的回落字段完全一致。日线只有
    收盘价、没有同源 ``pre_settlement``，**不得**计算涨跌幅；否则前端会把
    "昨收基准"当成期货昨结算，LIVE/SIM 口径都会失真。
    """
    df = load_bars_df(symbol, "day")
    if df is None or df.empty:
        return None
    last = df.iloc[-1]
    prev = df.iloc[-2] if len(df) >= 2 else None
    return {
        "symbol": symbol,
        "ts": str(last["ts"]),
        "last": _f(last["close"]),
        # 仅作静态参考；不产生 change/change_pct（日线不是昨结算）。
        "prev_close": _f(prev["close"]) if prev is not None else None,
        "change": None,
        "change_pct": None,
        "change_base_source": None,
        "change_unavailable_reason": QuoteUnavailableReason.PRE_SETTLEMENT_MISSING.value,
        "source": "parquet-day",
        "quality": "stale",
        "open": _f(last["open"]),
        "high": _f(last["high"]),
        "low": _f(last["low"]),
        "volume": _f(last["volume"]),
        "open_interest": _f(last.get("open_interest")),
        "bids": [],
        "asks": [],
        "live": False,
    }


def _day_fallback_allowed(snapshot: QuoteSnapshot, *, environment: str | None, account_id: int | None) -> bool:
    """快照不可用时是否允许回落日线：仅非 LIVE（无 active 账号或 SIM）。

    LIVE 有 active 账号必须 fail-closed，绝不回落到 TQ/日线（INV-80-5/6）；
    ``REDIS_UNAVAILABLE`` 是行情服务本身不可用（single 走 503），batch 也
    不以日线掩盖，保持该项不可用。
    """
    if snapshot.available:
        return False
    if snapshot.reason is QuoteUnavailableReason.REDIS_UNAVAILABLE:
        return False
    return not (environment == ENVIRONMENT_LIVE and account_id is not None)


async def _resolve_quote_context(user: Any, account_id: int | None) -> tuple[int | None, str | None]:
    """解析行情读取的账号上下文：显式账号必须属于本人；默认取当前 active 账号。

    无账号返回 ``(None, None)``——展示按“无 active 账号”处理（TQ research_only），
    执行链由 reader 以 NO_ACTIVE_ACCOUNT fail-closed。
    """
    if user is None and account_id is None:
        return None, None
    try:
        service = AccountService()
        owner_id = int(user.id) if user is not None else None
        is_admin = bool(user is not None and user.role == "admin")
        if account_id is not None:
            for row in await service.list_accounts(owner_id=owner_id, is_admin=is_admin):
                if int(row["id"]) == int(account_id):
                    return int(account_id), str(row["effective_environment"])
            raise HTTPException(status_code=404, detail=f"交易账号 {account_id} 不存在")
        account = await service.get_active_account(owner_id=owner_id)
        if account is None:
            return None, None
        return int(account.id), effective_environment(account.environment)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - 展示上下文不可得时降级为无账号，不 500
        logger.warning("行情账号上下文解析失败（按无 active 账号处理）: %s", exc)
        return None, None


# 昨结算缓存：{symbol: (交易日, VWAP)}——列表页每 5s 轮询，避免每次全表计算
_SETTLE_CACHE: dict[str, tuple[str, float]] = {}

# R-20/R-21 流动性口径：交易所适当性门槛分组（硬编码映射）+ 散户组评分排名。
# 成交额均值只用于「散户可做」组内排名，**不**用于推导门槛；门槛映射集中在
# common/instrument_eligibility.py，禁止用保证金率反推。
LIQUIDITY_BASIS = "avg_turnover_20d"
LIQUIDITY_WINDOW_DAYS = 20


def _avg_turnover_20d(df: pd.DataFrame | None, multiplier: Decimal) -> Decimal | None:
    """近 20 个交易日日均成交额（close × volume × multiplier）；数据不足返回 None。"""
    if df is None or df.empty or multiplier <= 0:
        return None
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
            return None
        return sum(turnovers) / Decimal(LIQUIDITY_WINDOW_DAYS)
    except (KeyError, TypeError, ValueError):
        return None


# 当日分时序列短期缓存：列表页每 5s 轮询 86 品种，同一交易日窗口在 TTL 内
# 重复读 Parquet 没有意义。key=(symbol, 目标交易日)，交易日切换即换 key 自动
# 失效；TTL 只需覆盖一次轮询间隔，避免陈旧数据跨过新 bar。
TODAY_SERIES_CACHE_TTL_SECONDS = 10.0
_TODAY_SERIES_CACHE: dict[tuple[str, str], tuple[float, tuple[list[float], list[str], str | None, bool]]] = {}

# 夜盘 session 起点（集合竞价 20:55，首根 21:00）；与 bar_aggregation 同口径。
_NIGHT_SESSION_START = dtime(20, 55)


def _now() -> pd.Timestamp:
    """当前本地时间（容器 TZ=Asia/Shanghai，本地即北京时间；测试可注入）。"""
    return pd.Timestamp.now()


def _static_symbol_has_night(symbol: str) -> bool:
    """品种是否有夜盘：优先精确 session 表（CJ/广期所等无夜盘品种能正确判定），
    未知品种回退静态宽表（保持 ``static_has_night`` 既有语义）。

    不再为每品种读 14 天分钟数据推断 has_night——那是列表轮询的固定开销，
    且静态 session 表本就是品种属性。``day_window`` 的长假前无夜盘只影响
    当日窗口，不改变品种是否有夜盘。
    """
    sessions = static_sessions(symbol)
    if not sessions:
        return static_has_night(symbol)
    return any(session.start >= _NIGHT_SESSION_START for session in sessions)


def _series_points(df: pd.DataFrame | None) -> tuple[list[float], list[str]]:
    """窗口内分钟 bar → ``(closes, ts)``；close 为 NaN 的行连同时间戳一起丢弃。

    列表 sparkline 与详情分时按序对齐，closes 与 ts 必须严格一一对应。
    """
    if df is None or df.empty:
        return [], []
    work = df.copy()
    work["ts"] = pd.to_datetime(work["ts"])
    work = work[work["ts"].notna()].sort_values("ts", kind="stable")
    today_closes: list[float] = []
    today_ts: list[str] = []
    for close, stamp in zip(work["close"].tolist(), work["ts"].tolist(), strict=True):
        if close is None or pd.isna(close):
            continue
        value = _f(close)
        if value is None:
            continue
        today_closes.append(value)
        today_ts.append(str(stamp))
    return today_closes, today_ts


def _read_day_series(symbol: str, trade_day: datetime) -> tuple[list[float], list[str], str | None]:
    """读单个交易日窗口的序列：1m 优先，缺失/不可读回退 5m。

    窗口由 ``day_window`` 给出（夜盘归次一交易日、周五夜盘归周一、长假前
    无夜盘从当日日盘首根起），只读该窗口，不再扫 15 天主历史。
    """
    window = day_window(symbol, trade_day)
    if window is None:
        return [], [], None
    start, end = window
    for interval in ("1m", "5m"):
        closes, stamps = _series_points(load_bars_range(symbol, interval, start, end))
        if closes:
            return closes, stamps, trade_day.date().isoformat()
    return [], [], None


def _today_series(symbol: str, target: datetime) -> tuple[list[float], list[str], str | None, bool]:
    """目标交易日的列表分时序列（短期缓存；目标窗口无数据回退上一交易日）。

    与详情分时同口径：只取 ``day_window`` 的 ``[start, end)`` 内 1m（无则
    5m），close 与 ts 成对过滤。缓存 key 含品种与目标交易日，TTL 到点失效；
    21:00 夜盘切换后目标交易日变化 → 不会串品种/串日期。
    ``target`` 必须是交易日午夜（``trading_day_start(now)``）；日历不可用时
    fail-closed 返回空序列（不猜交易日，也不缓存不可用结果）。
    """
    has_night = _static_symbol_has_night(symbol)
    key = (symbol, target.date().isoformat())
    moment = time.monotonic()
    cached = _TODAY_SERIES_CACHE.get(key)
    if cached is not None and cached[0] > moment:
        return cached[1]
    # 顺手清理过期条目，避免长期运行时按交易日累积
    for stale_key in [k for k, (expires_at, _) in _TODAY_SERIES_CACHE.items() if expires_at <= moment]:
        _TODAY_SERIES_CACHE.pop(stale_key, None)

    payload: tuple[list[float], list[str], str | None, bool] = (
        [],
        [],
        None,
        has_night,
    )
    try:
        previous = previous_trading_day(target.date())
        for pick in (target, datetime.combine(previous, dtime.min)):
            closes, stamps, day_start = _read_day_series(symbol, pick)
            if closes:
                payload = (closes, stamps, day_start, has_night)
                break
    except TradingCalendarError as exc:
        logger.warning("%s: 交易日历不可用，跳过当日序列（fail-closed）：%s", symbol, exc)
        return [], [], None, has_night
    _TODAY_SERIES_CACHE[key] = (moment + TODAY_SERIES_CACHE_TTL_SECONDS, payload)
    return payload


def _clear_today_series_cache() -> None:
    """清空当日序列缓存（测试隔离用；交易日切换由 key 天然隔离）。"""
    _TODAY_SERIES_CACHE.clear()


def _prev_settlement(symbol: str, prev_day: str) -> float | None:
    """上一交易日的结算价近似 = 该日 1m 的成交量加权均价（VWAP）。

    商品期货结算价定义即"当日成交量加权均价"，用 1m close 加权近似
    与交易所逐笔加权的偏差极小（jd 实测 -1.17% vs 通达信 -1.15%）。
    """
    hit = _SETTLE_CACHE.get(symbol)
    if hit and hit[0] == prev_day:
        return hit[1]
    try:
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
        # 只读交易日窗口（pyarrow row-group 下推），禁止整份 load_bars_df("1m")：
        # 列表页 86 品种逐个全量读 1m 主历史会卡顿（与本接口当日序列同因）。
        m = load_bars_range(
            symbol,
            "1m",
            window_start.to_pydatetime(),
            (window_end + pd.Timedelta(minutes=1)).to_pydatetime(),
        )
        if m is None or m.empty:
            return None
        m = m.copy()
        m["ts"] = pd.to_datetime(m["ts"])
        day_rows = m[(m["ts"] >= window_start) & (m["ts"] <= window_end)]
        if day_rows.empty:  # 无夜盘/数据缺失：按 prev_day 日盘时段兜底
            day_rows = m[(m["ts"] >= day_start + pd.Timedelta(hours=9)) & (m["ts"] <= window_end)]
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
    except Exception:  # noqa: BLE001 - 昨结算价只是涨跌幅基准，取数失败返回 None 不影响主流程
        return None


@router.get("/instruments")
async def list_instruments() -> dict[str, Any]:
    """主力合约列表：注册表元数据 + 日线收盘/涨跌幅 + 门槛三组/散户评级。

    分组依据是交易所适当性硬编码映射（R-20），不是保证金公式；散户组的
    ``retail_grade/retail_rank`` 只按 20 日日均成交额在组内排名（R-21）。
    """
    minute_symbols = set(list_symbols("min1"))
    now = _now()
    # 目标交易日 = trading_day_start(now)：20:00–20:59 仍是当前交易日，
    # 21:00 夜盘起切下一交易日（周五夜盘归周一、节后首日归开市日）。
    # 日历不可用则 fail-closed：不猜交易日，只保留静态 has_night，不返回分时。
    try:
        target_day = trading_day_start(now.to_pydatetime())
    except TradingCalendarError as exc:
        logger.warning("交易日历不可用，列表当日序列跳过（fail-closed）：%s", exc)
        target_day = None
    drafts: list[dict[str, Any]] = []
    liquidity_entries: list[LiquidityEntry] = []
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
            raw_closes = [_f(c) for c in df["close"].tail(30).tolist()]
            closes = [c for c in raw_closes if c is not None]
        # 当日分时收盘序列（列表走势预览 + 分时图同源）：按**交易日窗口**
        # 读 1m（无则 5m），窗口 = day_window(symbol, 目标交易日)，含前一夜盘。
        # ⚠️ 禁止按自然日零点截取（会漏夜盘），也禁止再读 15 天主历史。
        today_closes: list[float] = []
        today_ts: list[str] = []
        day_start_iso: str | None = None
        has_night: bool | None = None
        if target_day is not None:
            today_closes, today_ts, day_start_iso, has_night = _today_series(symbol, target_day)
        if has_night is None:
            has_night = _static_symbol_has_night(symbol)
        group = classify_exchange_eligibility(symbol)
        score = _avg_turnover_20d(df, instrument.multiplier) if group is EligibilityGroup.NO_GATE else None
        liquidity_entries.append(LiquidityEntry(symbol=symbol, group=group, score=score))
        drafts.append(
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
                "today_ts": today_ts,
                "day_start": day_start_iso,
                "has_night": has_night,
                "has_minute": symbol in minute_symbols,
            }
        )

    assessments = assess_liquidity(liquidity_entries)
    score_by_symbol = {entry.symbol: entry.score for entry in liquidity_entries}
    items: list[dict[str, Any]] = []
    for draft in drafts:
        symbol = str(draft["symbol"])
        assessment = assessments[symbol]
        draft.update(
            {
                "liquidity_group": assessment.public_group,
                "liquidity_group_label": assessment.group_label,
                "retail_score": _f(score_by_symbol[symbol]),
                "retail_rank": assessment.retail_rank,
                "retail_grade": assessment.retail_grade,
                "retail_grade_label": assessment.retail_grade_label,
                "retail_reason": assessment.retail_reason,
                "default_selected": assessment.default_selected,
                "liquidity_basis": LIQUIDITY_BASIS,
            }
        )
        items.append(draft)
    return {
        "instruments": items,
        "liquidity_meta": {
            "score_basis": LIQUIDITY_BASIS,
            "score_window_days": LIQUIDITY_WINDOW_DAYS,
            "rank_scope": "RETAIL",
            "high_max_rank": RETAIL_HIGH_MAX_RANK,
            "medium_max_rank": RETAIL_MEDIUM_MAX_RANK,
            "default_symbols": [item["symbol"] for item in items if item["default_selected"]],
            "mapping": eligibility_metadata(),
        },
    }


@router.get("/quotes")
async def batch_quotes(
    user: CurrentUser,
    symbols: str = Query(..., description="逗号分隔品种，最多 100 个"),
    contract: str | None = Query(default=None, description="可选：统一指定合约"),
    account_id: int | None = None,
) -> dict[str, Any]:
    """批量行情快照：每项独立 source/quality，不用整体 source 覆盖品种。"""
    wanted = [s for s in symbols.split(",") if s][:100]
    resolved_account, environment = await _resolve_quote_context(user, account_id)
    bus = MessageBus()
    # capability 与快照同源读取：session_down 优先于快照新鲜度。
    reader = QuoteSnapshotReader(bus=bus, capability_client=bus.client)
    out: dict[str, Any] = {}
    try:
        for symbol in wanted:
            symbol_contract = contract or resolve_main_contract(symbol)
            snap = await reader.read_async(
                environment=environment or ENVIRONMENT_LIVE,
                account_id=resolved_account,
                symbol=symbol,
                contract=symbol_contract,
                purpose=QuotePurpose.DISPLAY,
            )
            # §9.1：批量接口每项独立 source/quality；不可用也必须返回
            # 该项（quality=unavailable + reason），不能静默丢品种让前端
            # 误以为“没有这个合约”。
            payload = snap.to_payload()
            _apply_quote_change(payload)
            # 与 /api/market/quote 一致：非 LIVE（无 active 账号或 SIM）且快照
            # 不可用时逐品种回落日线静态快照；无日线则保留原 unavailable 项。
            if _day_fallback_allowed(snap, environment=environment, account_id=resolved_account):
                fallback = _day_fallback_quote(symbol)
                if fallback is not None:
                    payload = fallback
            out[symbol] = payload
    finally:
        await bus.close()
    return {"quotes": out}


def _forming_day_bar(symbol: str, day_df: Any) -> Any:
    """当前交易日的形成中日 K（从 1m 聚合），day 层尚无该交易日时返回单行 DataFrame。

    交易日归属与实时聚合**完全同源**，禁止再按「21 点 +1 天 / 周末 +2」近似：
    - `trading_day_start` 把最新 1m 映射到所属交易日（21:00 夜盘与跨零点延续
      归 ``next_trading_day``，周五夜盘归周一、节后首日归开市日）；
    - `day_window` 给出该交易日的聚合窗口 [start, end)（含前一夜盘；长假前
      最后交易日当晚无夜盘，窗口从当日日盘首根开始）。
    夜盘进行中时该交易日还没有 day 层记录（day 层 16:30 才写）——即快期
    "夜盘画次一交易日日 K"的行为。缺窗口首根时仍返回 partial 行
    （final=False, partial=True），只供展示；官方 day 行始终优先。
    """
    m = load_bars_df(symbol, "1m")
    if m is None or m.empty:
        return None
    m = m.copy()
    m["ts"] = pd.to_datetime(m["ts"])
    m = m[m["ts"].notna()]
    if m.empty:
        return None
    try:
        target = trading_day_start(m["ts"].iloc[-1].to_pydatetime())
        window = day_window(symbol, target)
    except TradingCalendarError as exc:
        # 日历不可用时不猜交易日：宁缺也不画错误的日 K（fail-closed）
        logger.warning("%s: 交易日历不可用，跳过 forming 日 K：%s", symbol, exc)
        return None
    if window is None:
        return None
    start, end = pd.Timestamp(window[0]), pd.Timestamp(window[1])
    grp = m[(m["ts"] >= start) & (m["ts"] < end)].sort_values("ts", kind="stable")
    if grp.empty:
        return None
    # 覆盖率检查：组首根是否命中窗口起点（夜盘 21:00；商品 09:00 / CFFEX 09:30）。
    # 缺首根（订阅中断/启动晚于夜盘首根）时 open 与 high/low 会失真，但盘中
    # 仍返回 **partial** 日 K（final=False, partial=True）让页面日线实时跳动；
    # 只展示、不驱动策略，16:30 backfill 会用完整日线落盘并以 day 层为准。
    # 中间缺口暂不校验（需逐会话分钟表，后续跟进）。
    partial = pd.Timestamp(grp["ts"].iloc[0]) != start
    last_day = pd.to_datetime(day_df["ts"]).max() if len(day_df) else None
    if last_day is not None and not pd.isna(last_day) and target <= last_day.normalize():
        return None  # 该交易日已由 backfill 落盘（16:30 后），day 层为准
    contract = grp["contract"].iloc[-1] if "contract" in grp.columns else ""
    if pd.isna(contract):
        contract = ""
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
                "contract": contract,
                # forming 日 K 盘中仍会随 1m 更新：显式 final=False，消费侧
                # （前端 finalizedAfterRest）不得把它登记为已定稿；缺首根时
                # 额外标 partial=True，提醒 open/high/low 可能失真。
                "final": False,
                "partial": partial,
            }
        ]
    )


def _page_bars(
    df: Any,
    limit: int,
    before: datetime | None,
    around: datetime | None = None,
) -> tuple[Any, bool]:
    """截取时间正序的 ``limit`` 根；``before`` 尾部页 / ``around`` 居中页。

    ``before`` 是开区间上界（严格 ``ts < before``），不传时保持原有 tail 语义。
    ``around`` 用于成交定位：按 bar 序号把目标附近一页居中返回，避免用“时间偏移”
    猜未来窗口时被午休/隔夜/周末/不同周期放大，导致成交后 K 线几乎不可见。
    ``has_more`` 仍表示当前页之前是否还有更早 bar；``around`` 时前端不依赖它做
    向左分页，只作为通用响应字段。
    """
    ordered = df.sort_values("ts", kind="stable")
    if before is not None:
        ordered = ordered[pd.to_datetime(ordered["ts"]) < pd.Timestamp(before)]
    if around is not None:
        if len(ordered) == 0:
            return ordered, False
        ts = pd.to_datetime(ordered["ts"])
        index = int(ts.searchsorted(pd.Timestamp(around), side="left"))
        half = max(0, limit // 2)
        start = max(0, index - half)
        end = min(len(ordered), start + limit)
        start = max(0, end - limit)
        return ordered.iloc[start:end], start > 0
    has_more = len(ordered) > limit
    return ordered.tail(limit), has_more


def _reject_timezone_aware(value: datetime | None, field: str) -> None:
    """分页时间参数必须与项目口径一致：naive 本地时间；带时区直接 422。

    不做 offset 转换——容器 TZ=Asia/Shanghai，bar ts 是 naive 本地时间，带
    时区的值会导致边界与 K 线口径不一致（与全项目“禁止自行 ±8”一致）。
    """
    if value is not None and value.tzinfo is not None:
        raise HTTPException(
            status_code=422,
            detail=f"{field} 必须是本地 naive 时间（不得带时区）",
        )


@router.get("/bars")
async def get_bars(
    symbol: str,
    interval: str = Query(default="day", pattern="^(1m|3m|5m|15m|30m|60m|4h|day)$"),
    limit: int = Query(default=300, ge=10, le=30000),
    # 可选 query 参数：默认 None 便于直接调用（不经 FastAPI 依赖解析）。
    before: datetime | None = None,
    around: datetime | None = None,
) -> dict[str, Any]:
    """K 线数据（时间正序，最多 limit 根）。

    day：日线 Parquet。分钟周期（1m/3m/5m/15m/30m/60m/4h）：统一从 5m 长历史
    （fetch_history --deep 导入的新浪真实数据）重采样——不合并 SimNow 实时，
    避免仿真价与真实价基准不一致造成的价格断崖（详见分钟分支注释）。

    ``before`` 可选：严格早于该时间，返回时间正序的最后 ``limit`` 根；不传时
    保持原有“取最新 limit 根”的 tail 行为。``around`` 可选：按 bar 序号返回
    目标附近居中一页，供成交/K 线定位使用；与 ``before`` 互斥。
    响应 ``has_more`` 表示当前页之前是否还有更早数据（仅新增字段，不改变既有字段）。
    """
    _reject_timezone_aware(before, "before")
    _reject_timezone_aware(around, "around")
    if before is not None and around is not None:
        raise HTTPException(status_code=422, detail="before 与 around 不能同时使用")
    try:
        get_instrument(symbol)  # 注册表校验（未知品种 400）
    except KeyError as exc:
        raise HTTPException(status_code=400, detail=f"未知品种: {symbol}") from exc

    if interval == "day":
        df = load_bars_df(symbol, "day")
        if df is None:
            return {
                "symbol": symbol,
                "interval": interval,
                "bars": [],
                "source": "none",
                "has_more": False,
            }
        ordered = df
        # 实时形成中日 K：day 层由每日 16:30 backfill 落盘，盘中永远缺"当前
        # 交易日"——从 1m 按交易日聚合追加（夜盘期间日线画次一交易日，对齐快期）。
        # 先合并再按 before 分页，保证 forming 行也遵守同一开区间契约。
        forming = _forming_day_bar(symbol, df)
        if forming is not None:
            ordered = pd.concat([ordered, forming], ignore_index=True)
        tail, has_more = _page_bars(ordered, limit, before, around)
        return {
            "symbol": symbol,
            "interval": interval,
            "bars": _rows(tail),
            "source": "parquet",
            "has_more": has_more,
        }

    minutes = INTERVAL_MINUTES[interval]
    # 分钟周期数据源：优先对应周期 parquet（TQSDK 真主力连续 + tq_stream 盘中
    # 实时落盘——同基准可直接读）；缺失时回退 5m 长历史重采样（TQSDK 未覆盖
    # 的品种/周期）。不再像之前那样无脑用 5m 重采样——1m 显示成 5 分钟间隔、
    # 3m 重采样边界错位出 6 分钟间隔（实测）。
    direct = load_bars_df(symbol, interval)
    if direct is not None and not direct.empty:
        tail, has_more = _page_bars(direct, limit, before, around)
        return {
            "symbol": symbol,
            "interval": interval,
            "bars": _rows(tail),
            "source": f"parquet-{interval}",
            "has_more": has_more,
        }
    hist5 = load_bars_df(symbol, "5m")
    if hist5 is None or hist5.empty:
        return {
            "symbol": symbol,
            "interval": interval,
            "bars": [],
            "source": "none",
            "has_more": False,
            "hint": "分钟数据由 scripts/data/fetch_tq.py 导入（每日 16:30 定时增量）；该品种/周期暂无数据",
        }
    # 先对全量 5m 重采样再分页：分桶边界与不分页时完全一致，不能先按 before
    # 截断原始 5m（否则边界桶会被截断、内容与正常页不同）。
    df = resample_bars(hist5, minutes) if minutes != 5 else hist5
    tail, has_more = _page_bars(df, limit, before, around)
    return {
        "symbol": symbol,
        "interval": interval,
        "bars": _rows(tail),
        "source": "parquet-5m-fallback",
        "has_more": has_more,
    }


def _rows(df: Any) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for row in df.itertuples(index=False):
        ts = row.ts
        # 落盘历史默认 final=True；只有 `_forming_day_bar` 显式标记 final=False
        # （concat 后历史行的该列为 NaN，同样按 final=True）。
        final = getattr(row, "final", None)
        if final is None or pd.isna(final):
            final = True
        # partial 只属于缺首根的 day forming；历史行/其他周期为 False。
        partial = getattr(row, "partial", None)
        if partial is None or pd.isna(partial):
            partial = False
        # tick 末根：REST 必须显式返回来源，tick 行是 session 末根 provisional
        # 终态（final=true）；前端据此显示暂定徽标，不得当作 TQ 定稿。
        # 磁盘旧文件缺 source 列 → legacy；没有 source 属性的 forming 行 → None。
        raw_source = getattr(row, "source", None)
        source = None if raw_source is None else normalize_bar_source(raw_source)
        provisional = source == BAR_SOURCE_TICK
        rows.append(
            {
                "ts": ts.isoformat() if hasattr(ts, "isoformat") else str(ts),
                "open": _f(row.open),
                "high": _f(row.high),
                "low": _f(row.low),
                "close": _f(row.close),
                "volume": _f(row.volume),
                "open_interest": _f(getattr(row, "open_interest", None)),
                "final": bool(final),
                "partial": bool(partial),
                "source": source,
                "provisional": provisional,
            }
        )
    return rows


@router.get("/roll-events")
async def list_roll_events(
    _user: CurrentUser,
    symbol: str = Query(..., min_length=1, max_length=32),
) -> dict[str, Any]:
    """指定品种的换月事件（登录用户；只读展示，不参与行情主链路）。

    数据源与回测同源：``roll.resolve_roll_events_path`` 统一“validated 优先、
    缺失回落原文件”；``RollBook.events`` 已做大小写兜底（事件文件 CZCE 用
    大写 key，前端传小写 symbol）。文件缺失/损坏时返回明确状态与空列表，
    **不伪造**事件，也不让异常扩散到其它行情接口。

    状态口径（前端会消费）：
    - ``OK``：有事件；
    - ``NO_EVENT_IN_RANGE``：文件有该品种 key，但当前返回 0 条（接口无区间
      参数，通常是 key 下事件数组为空/全被过滤），**不得称为 OK**；
    - ``NO_EVENT_DATA``：文件存在但无该品种 key（该品种不适用换月）；
    - ``NO_ROLL_DATA``：事件文件不存在；``ROLL_DATA_INVALID``：文件损坏。
    """
    normalized = symbol.strip()
    if not normalized:
        raise HTTPException(status_code=422, detail="symbol 不能为空")
    if len(normalized) > 32:
        raise HTTPException(status_code=422, detail="symbol 过长")

    path = resolve_roll_events_path(DATA_ROOT)
    try:
        book = RollBook.load(path)
    except ValidationError as exc:
        # 损坏事件文件只影响本接口；返回显式不可用状态，不用空列表冒充。
        logger.warning("换月事件读取失败 %s: %s", path, exc)
        return {
            "symbol": normalized,
            "source": path.name,
            "available": False,
            "status": "ROLL_DATA_INVALID",
            "message": str(exc),
            "events": [],
        }
    if not book.source_present:
        return {
            "symbol": normalized,
            "source": None,
            "available": False,
            "status": "NO_ROLL_DATA",
            "events": [],
        }

    events = book.events(normalized)
    if events:
        status = "OK"
    elif book.has_symbol(normalized):
        status = "NO_EVENT_IN_RANGE"
    else:
        status = "NO_EVENT_DATA"
    return {
        "symbol": normalized,
        "source": path.name,
        "available": True,
        "status": status,
        "events": [
            {
                "ts": event.ts.isoformat(),
                "old_contract": event.old_contract,
                "new_contract": event.new_contract,
                "old_price": _f(event.old_price),
                "new_price": _f(event.new_price),
                "source": event.source,
                "verified": bool(event.verified),
            }
            for event in events
        ],
    }


@router.get("/quote")
async def get_quote(
    user: CurrentUser,
    symbol: str,
    contract: str | None = None,
    account_id: int | None = None,
) -> dict[str, Any]:
    """实时行情快照：统一 reader 选源；LIVE 无 CTP 不回落 TQ/日线。"""
    try:
        get_instrument(symbol)
    except KeyError as exc:
        raise HTTPException(status_code=400, detail=f"未知品种: {symbol}") from exc

    resolved_account, environment = await _resolve_quote_context(user, account_id)
    bus = MessageBus()
    reader = QuoteSnapshotReader(bus=bus, capability_client=bus.client)
    try:
        snapshot = await reader.read_async(
            environment=environment or ENVIRONMENT_LIVE,
            account_id=resolved_account,
            symbol=symbol,
            contract=contract or resolve_main_contract(symbol),
            purpose=QuotePurpose.DISPLAY,
        )
    finally:
        await bus.close()
    if snapshot.reason is QuoteUnavailableReason.REDIS_UNAVAILABLE:
        raise HTTPException(status_code=503, detail="行情服务暂不可用")
    if snapshot.available:
        payload = snapshot.to_payload()
        _apply_quote_change(payload)
        return payload
    if not _day_fallback_allowed(snapshot, environment=environment, account_id=resolved_account):
        # LIVE 有 active 账号但 CTP 行情不可用：显式不可用，绝不用 TQ/日线顶替。
        payload = snapshot.to_payload()
        _apply_quote_change(payload)
        return payload

    # 无 active 账号或 SIM 且 TQ 缺失：回落日线最新收盘（静态展示，非执行源）。
    fallback = _day_fallback_quote(symbol)
    if fallback is None:
        raise HTTPException(status_code=404, detail=f"品种 {symbol} 暂无任何行情数据")
    return fallback


class ManualViewIn(BaseModel):
    """CTP 手动查看请求：``symbol`` 或 ``contract`` 至少一个（都带时须一致）。

    ``ttl`` 是短租秒数；重复请求即续租。手动查看只往注册表加
    ``MANUAL_VIEW`` 来源，不替代持仓/策略/保护单/未完成委托来源。
    """

    symbol: str | None = Field(default=None, min_length=1, max_length=16, description="品种代码，如 cu")
    contract: str | None = Field(default=None, min_length=1, max_length=32, description="合约代码，如 cu2701")
    ttl: int | None = Field(default=None, gt=0, le=600, description="租约秒数（默认 60；重复请求续租）")
    account_id: int | None = Field(default=None, gt=0, description="显式账号；缺省用当前用户激活账号")


def _contract_symbol(contract: str) -> str:
    """合约代码 → 品种代码（cu2701 → cu）。"""
    return "".join(ch for ch in contract if not ch.isdigit())


def _manual_view_contract(payload: ManualViewIn) -> tuple[str, str]:
    """解析手动查看的 (品种, 合约)：显式合约优先，否则按主力合约解析。"""
    if payload.contract is None and payload.symbol is None:
        raise HTTPException(status_code=400, detail="symbol 与 contract 至少提供一个")
    if payload.contract is not None:
        contract = normalize_contract(payload.contract)
        symbol = _contract_symbol(contract)
        if not any(ch.isdigit() for ch in contract):
            raise HTTPException(status_code=400, detail="contract 需为具体合约（如 cu2701），不能只给品种")
        if payload.symbol is not None and payload.symbol != symbol:
            raise HTTPException(
                status_code=400,
                detail=f"symbol({payload.symbol}) 与 contract({contract}) 不一致",
            )
    else:
        symbol = str(payload.symbol)
        contract = resolve_main_contract(symbol)
    try:
        get_instrument(symbol)
    except KeyError as exc:
        raise HTTPException(status_code=400, detail=f"未知品种: {symbol}") from exc
    if not contract or contract.endswith("9999"):
        # 主力解析失败时 9999 只是占位符，不是可订阅合约（不向柜台发伪合约）。
        raise HTTPException(
            status_code=409,
            detail=f"品种 {symbol} 暂无可用主力合约，请显式指定 contract",
        )
    return symbol, contract


async def _manual_view_account(user: Any, account_id: int | None) -> int:
    """手动查看账号：显式账号校验归属（非本人 403）；缺省取当前用户 active 账号。"""
    owner_id = int(getattr(user, "id", 0) or 0)
    is_admin = getattr(user, "role", None) == "admin"
    if account_id is not None:
        async with database.session() as session:
            row = await session.get(TradeAccount, int(account_id))
        if row is None:
            raise HTTPException(status_code=404, detail=f"交易账号 {account_id} 不存在")
        if not is_admin and int(row.owner_id or 0) != owner_id:
            raise HTTPException(status_code=403, detail="只能请求自己名下交易账号的行情")
        return int(row.id)
    active = await AccountService().get_active_account(owner_id=owner_id)
    if active is None:
        raise HTTPException(status_code=409, detail="当前用户没有激活交易账号，请先激活后再请求行情")
    return int(active.id)


@router.post("/ctp/manual-view")
async def request_ctp_manual_view(payload: ManualViewIn, user: CurrentUser) -> dict[str, Any]:
    """登记/续租 CTP 手动查看（``MANUAL_VIEW`` 短租）。

    写 ``md:ctp:want:{account_id}`` 并发布 ``md.ctp.subscribe`` delta：md_gateway
    的控制通道可立即订阅；即使发布丢失，协调器每轮 ``plan()`` 轮询也会补齐。
    """
    symbol, contract = _manual_view_contract(payload)
    account_id = await _manual_view_account(user, payload.account_id)
    ttl_seconds = int(payload.ttl or settings.md_ctp_manual_view_ttl_seconds)
    bus = MessageBus()
    delta: SubscriptionDelta | None = None
    plan: SubscriptionPlan | None = None
    try:
        registry = CtpSubscriptionRegistry(
            RedisSubscriptionStore(bus.client),
            grace_seconds=settings.md_ctp_unsub_grace_seconds,
            manual_view_ttl_seconds=settings.md_ctp_manual_view_ttl_seconds,
        )
        try:
            delta = await registry.add_manual_view(account_id, contract, ttl_seconds=ttl_seconds)
            plan = await registry.plan(account_id)
            if delta.to_subscribe:
                await bus.publish(
                    SUBSCRIBE_CHANNEL,
                    {
                        "account_id": account_id,
                        "contracts": list(delta.to_subscribe),
                        "reason": MANUAL_VIEW,
                    },
                )
        except Exception as exc:
            raise HTTPException(status_code=503, detail="行情订阅服务暂不可用") from exc
    finally:
        await bus.close()
    assert delta is not None and plan is not None
    return {
        "ok": True,
        "account_id": account_id,
        "symbol": symbol,
        "contract": contract,
        "source": MANUAL_VIEW,
        "ttl_seconds": ttl_seconds,
        "expires_at": (datetime.now() + timedelta(seconds=ttl_seconds)).isoformat(),
        "to_subscribe": list(delta.to_subscribe),
        "wanted": list(plan.active),
    }


@router.get("/intervals")
async def list_intervals() -> dict[str, Any]:
    """可用周期（前端下拉选项数据源）。"""
    return {"intervals": [{"key": key, "minutes": minutes} for key, minutes in INTERVAL_MINUTES.items()]}


__all__ = ["router", "INTERVAL_MINUTES"]
