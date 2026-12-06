"""tq_stream：TQSDK 真实行情源 → Redis 总线（与 CTP/SimNow 输出完全一致）。

用途：替代 SimNow 的**行情**角色（仿真价与真实市场有偏离），交易仍走
SimNow/实盘（trade_gateway）。天勤账号本身就是行情源（免费），无需交易账户。

  md.tick.{symbol}   实时 tick（五档/OHLC/昨收，与 CTP payload 约定一致）
  md.quotes.batch    全品种行情汇总（每 200–500ms 一条、内容无变化不重发；
                     列表页只订阅这一条，详情页仍用 md.tick.{symbol}）
  md.bar.tq.{symbol} TQ 源 bar（final/forming，source=tq；CTP-B 起供 LIVE/仲裁）
  md.bar.{symbol}    canonical K 线（多周期；payload 必带 final，true=定稿
                     false=forming）。CTP-B 起不再无条件等于 TQ：定稿 final
                     先进入 `CanonicalBarArbiter`，收盘后 CTP_BAR_GRACE_SECONDS
                     内 CTP final 优先，未到才回退 TQ；落盘按仲裁 source 写
  md:last:{symbol}   行情快照（保留到下一交易日，REST/前端读取）
  md.data_gap.{symbol}  K 线缺口事件（数据层标记，上层据此不评估）
  autotrade:md:data_gap:{symbol}  缺口标记（Redis string，TTL 7 天）
  autotrade:md:derived_dirty:{symbol}  迟到 1m 待重建派生周期的品种标记
                         （JSON list，合并多个迟到桶，TTL 7 天；maintenance 修复后清）
  md.bar.final_conflict  TQ final 后到且与 tick 末根不一致的审计事件
                         （action=overwrite，1m 与大周期按 TQ 覆盖）

订阅范围（2026-11-16 改造）：
- **只向 TQSDK 订阅 86 个 quote + 86 个 1m K 线**，不再订阅多周期 K 线
  （旧配置数百次 get_kline_serial 受 TQ 限流，pause/restart 需 11–28 分钟）；
- 3m/5m/15m/30m/60m/4h/day 由 `bar_aggregation.MultiIntervalAggregator` 从
  1m 本地聚合，按交易时段/午休/夜盘/收盘边界判定桶结束（day 按交易日归属，
  夜盘归下一交易日），final 落 Parquet、forming 只发布；
- 1m final 仍以 TQ Kline 为准；1m forming 由 TQ quote→BarAggregator 聚合
  （ATS_TICK_FORMING=1，默认关闭；关闭时沿用 TQ kline 最后一根 forming）。
- 收盘末根：session 结束（11:30/15:00/15:15/23:00/01:00/02:30 及小节休息）
  时按精确 session 表判定 TQ 最后一根是否可补发 final，不再只看
  `now >= ts + 1m`。ATS_TICK_FORMING 开启时还会 flush tick 聚合兜底末根：
  同 (symbol, ts) 以 TQ final 优先，tick flush 只补 TQ 未到的末根；TQ 后到且
  值不同时记录审计并覆盖（1m 与大周期同 ts 覆盖，不产生重复行）。
- **tick 兜底 = provisional**：tick 聚合出的 1m final 及由其驱动的大周期
  payload 标记 `provisional=true, source=tick`，策略运行时必须忽略并等 TQ
  final；一个桶至少 ``MIN_TICK_COVERAGE`` 个实时 tick（启动基准 quote 不算）
  才允许 flush，不足则保持 forming 并发布 `md.data_gap`（TQ final 到达后清除）。
  provisional **只发布 Redis 展示，不落 Parquet**（1m 与大周期一致）：
  Parquet 只写 TQ final / maintenance build，TQ final 缺失时由 backfill 补齐；
  重启后的策略恢复/回测/启动水位因此不会读到暂定末根。

重要实现说明：
- **TQSDK 3.x 的同步 API（get_quote_list/get_kline_serial/wait_update）不能
  在 asyncio 协程里调用**——内部跨事件循环桥接会 KeyError/RuntimeError。
  故本进程主体是**同步**风格：TqApi 同步循环 + 同步 Redis 客户端。
- quote 分批订阅（单批失败逐个重试）；1m 序列串行分批订阅，带指数退避；
  单品种失败只记录并继续（Redis `md:tq:subscribe_failure:{symbol}` + 事件），
  不拖垮其余品种。`data_length=200` 是 TQ 单序列上限，也是盘中可补缺口上限。

用法（容器内）：
    TQ_USER=xxx TQ_PASS=yyy python3 processes/tq_stream.py --symbols rb,hc,i
    --symbols 缺省取全部注册品种；--intervals 只接受 1m（默认）。
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from futures_trading.common.beijing_time import CST, to_cst  # noqa: E402
from futures_trading.common.instrument_registry import get_instrument, known_symbols  # noqa: E402
from futures_trading.common.settings import persist_bars_enabled  # noqa: E402
from futures_trading.common.trading_calendar import TradingCalendarError  # noqa: E402
from futures_trading.common.types import Price, Quantity  # noqa: E402
from futures_trading.processes.derived_repair import (  # noqa: E402
    DERIVED_DIRTY_KEY,
    is_derived_interval,
)
from futures_trading.trading.application.dtos import Bar, Tick  # noqa: E402
from futures_trading.trading.infrastructure.bar_aggregation import (  # noqa: E402
    AGG_INTERVALS,
    MultiIntervalAggregator,
    bucket_final_at,
    bucket_start,
    day_window,
    expected_minutes,
    interval_name,
    trading_day_start,
    trading_segments,
)
from futures_trading.trading.infrastructure.bar_aggregator import (  # noqa: E402
    BarAggregator,
    TickCoverage,
)
from futures_trading.trading.infrastructure.bar_canonical_arbiter import (  # noqa: E402
    CTP_SOURCE_CHANNEL_PREFIX,
    TQ_SOURCE_CHANNEL_PREFIX,
    CanonicalBar,
    CanonicalBarArbiter,
)
from futures_trading.trading.infrastructure.market_data.quote_reader import (  # noqa: E402
    DEFAULT_DISPLAY_MAX_AGE_SECONDS,
    QuoteQuality,
)
from futures_trading.trading.infrastructure.messaging.bus import (  # noqa: E402
    QUOTE_SNAPSHOT_TTL_SECONDS,
)
from futures_trading.trading.infrastructure.parquet_store import (  # noqa: E402
    BAR_SOURCE_LEGACY,
    append_bars,
    df_to_bars,
    latest_ts,
    load_bars_range,
    normalize_bar_source,
)

if TYPE_CHECKING:
    import pandas as pd

    from futures_trading.common.settings import Settings

logger = logging.getLogger("tq_stream")


# TQSDK 单序列上限；也是盘中重启后可补的 1m 缺口上限（超窗须 backfill）
TQ_KLINE_LENGTH = 200
# 订阅节奏：串行 + 分批日志；TQ 限流时指数退避后重试，单品种失败不中断
SUBSCRIBE_BATCH_SIZE = 10
SUBSCRIBE_BATCH_PAUSE_SECONDS = 0.2
SUBSCRIBE_RETRIES = 3
SUBSCRIBE_BACKOFF_SECONDS = (2, 4, 8)
# 运行中重试失败订阅的最小间隔
SUBSCRIBE_RETRY_INTERVAL_SECONDS = 60
# CTP-B：每轮主循环最多处理的 CTP 源 bar 消息数（防止洪峰阻塞行情/落盘）
_CTP_BAR_DRAIN_LIMIT = 500
# 1m 缺口标记 TTL：覆盖一个长假，避免标记过早过期导致上层误评估
DATA_GAP_TTL_SECONDS = 7 * 24 * 3600
# 迟到 1m 落入已 final 桶后，该品种的派生周期需要重建。标记按品种合并
# 多条 entry（同一品种可能有多个迟到桶），TTL 与缺口标记一致覆盖一个长假；
# 每日 maintenance 修复成功且内容门禁通过后才清除。
DERIVED_DIRTY_TTL_SECONDS = 7 * 24 * 3600
# 防止同一品种 7 天内迟到次数异常导致 Redis 值无限增长；维护每天消费。
DERIVED_DIRTY_MAX_ENTRIES = 500
# 收盘末根 tick flush 探测窗口：session 结束后仍在窗口内检查（幂等守卫防重复）。
# 主循环唤醒 5s（tick forming 时 1s），窗口只需覆盖一次循环抖动。
SESSION_FLUSH_GRACE = timedelta(minutes=5)

# tq_stream 只向 TQSDK 订阅 1m；全部页面周期由本地聚合（见 AGG_INTERVALS）
INTERVAL_SECONDS = {"1m": 60}

# 全品种行情汇总：列表页只订阅这一条频道，避免 86 条 md.tick 连接/频道放大。
# 200–500ms 汇总一次；内容与上次完全相同不重发（收盘/休市/心跳不刷屏）。
QUOTE_BATCH_CHANNEL = "md.quotes.batch"
QUOTE_BATCH_INTERVAL_SECONDS = 0.4



def _opt(value: Any) -> str | None:
    if value is None or value != value:  # None / NaN
        return None
    return str(value)


def _quote_payload(quote: Any, symbol: str) -> dict[str, Any]:
    """TQSDK quote → tick payload（与 CTP 的 tick_to_payload 约定一致）。

    前端消费约定：last/bid1/ask1/pre_close/open/high/low/avg 为标量字符串；
    bids/asks 为 [[price, volume], ...] 买一→买五 / 卖一→卖五。

    F-71：TQSDK ``Quote`` 的当日最高/最低/均价字段名是
    ``highest`` / ``lowest`` / ``average``（tqsdk 3.10.3 `objs.Quote` 不存在
    ``high`` / ``low`` / ``avg_price``，取错会全部得到 None → md:last 的快照
    high/low/avg 恒为 null）。对外 payload 键名保持 CTP 契约的 high/low/avg，
    消费侧（前端 QuoteSnapshot、trade_gateway._tick_from_snapshot）不变。
    """

    def _f(field: str) -> str | None:
        return _opt(getattr(quote, field, None))

    bids, asks = [], []
    for i in range(1, 6):
        p, v = _f(f"bid_price{i}"), _f(f"bid_volume{i}")
        if p is not None:
            bids.append([p, v or "0"])
        p, v = _f(f"ask_price{i}"), _f(f"ask_volume{i}")
        if p is not None:
            asks.append([p, v or "0"])
    return {
        "symbol": symbol,
        "ts": str(getattr(quote, "datetime", "")),
        "last": _f("last_price") or "",
        "volume": _f("volume") or "0",
        "open_interest": _f("open_interest") or "0",
        "bid1": _f("bid_price1"),
        "ask1": _f("ask_price1"),
        "pre_close": _f("pre_close"),
        # 昨结算价——期货涨跌幅的法定基准（股票才用昨收）
        "pre_settlement": _f("pre_settlement"),
        "open": _f("open"),
        # F-71：TQSDK 字段名 highest/lowest/average，对外契约仍是 high/low/avg
        "high": _f("highest"),
        "low": _f("lowest"),
        "avg": _f("average"),
        "turnover": _f("amount"),
        "bids": bids,
        "asks": asks,
        # F80-A：md:last 语义收敛为 TQ-only；source 供读端/前端区分来源。
        "source": "tq",
        "depth_levels": min(len(bids), len(asks)),
        "contract": getattr(quote, "underlying_symbol", "") or symbol,
    }


def _decimal_or_none(value: Any) -> Decimal | None:
    """宽松解析行情字段；空串/非法/非有限一律 None（不得按 0 兜底）。"""
    if value is None or value == "":
        return None
    try:
        parsed = Decimal(str(value))
    except (ArithmeticError, ValueError):
        return None
    return parsed if parsed.is_finite() else None


def _quote_change(last: Any, pre_settlement: Any) -> tuple[float | None, float | None]:
    """按同源昨结算算涨跌（与 ``router/market._apply_quote_change`` 同口径）。

    期货涨跌幅基准是**昨结算价**，不是昨收盘；基准缺失/为 0 时不给涨跌，
    绝不用 ``pre_close``/日线兜底（INV-80-7）。
    """
    last_value = _decimal_or_none(last)
    base = _decimal_or_none(pre_settlement)
    if last_value is None or base is None or base == 0:
        return None, None
    delta = last_value - base
    return float(delta), round(float(delta / base * 100), 2)


def _quote_age_seconds(ts: str, now: datetime) -> float | None:
    """quote 时间戳（北京时间字符串）→ 距 now 的秒数；缺失/非法返回 None。"""
    if not ts:
        return None
    try:
        parsed = datetime.fromisoformat(ts)
    except ValueError:
        return None
    if parsed.tzinfo is not None:  # 协议层防御：统一为容器本地 naive 时间
        parsed = to_cst(parsed).replace(tzinfo=None)
    return (now - parsed).total_seconds()


def _in_trading_session(symbol: str, now: datetime) -> bool:
    """now 是否落在该品种的精确交易时段内（静态 session 表，不查日历）。"""
    return bool(trading_segments(symbol, now, now + timedelta(seconds=1)))


def _quote_quality(symbol: str, payload: Mapping[str, Any], now: datetime) -> QuoteQuality:
    """批量行情质量：TQ 只作展示源，永不 executable。

    - 非交易时段（含午休/收盘后）→ ``closed``：保留收盘价/昨结算/涨跌供展示；
    - 交易时段内 60s 内有更新 → ``display_only``；超过 60s → ``stale``；
    - 无最新价 → ``unavailable``（不伪装成可展示）。
    """
    if not payload.get("last"):
        return QuoteQuality.UNAVAILABLE
    if not _in_trading_session(symbol, now):
        return QuoteQuality.CLOSED
    age = _quote_age_seconds(str(payload.get("ts") or ""), now)
    if age is None or age > DEFAULT_DISPLAY_MAX_AGE_SECONDS:
        return QuoteQuality.STALE
    return QuoteQuality.DISPLAY_ONLY


def _batch_quote_entry(symbol: str, quote: Any, now: datetime) -> dict[str, Any]:
    """单个品种的批量行情项：tick 全字段 + 涨跌 + 质量。

    ``quote is None``（订阅失败品种）仍输出一条 ``unavailable`` 占位，
    保证列表页的品种集合稳定（与 REST 批量行情同口径：不静默丢品种）。
    """
    payload = _quote_payload(quote, symbol)
    if quote is None:
        payload["contract"] = ""
    change, change_pct = _quote_change(payload.get("last"), payload.get("pre_settlement"))
    quality = _quote_quality(symbol, payload, now)
    payload.update(
        {
            "change": change,
            "change_pct": change_pct,
            "quality": quality.value,
            "available": quality is not QuoteQuality.UNAVAILABLE,
            # TQ 不是交易执行源（LIVE 只认本账号 CTP 快照），批量行情永远不可执行。
            "executable": False,
            "live": quality is QuoteQuality.DISPLAY_ONLY,
        }
    )
    return payload


def _batch_payload(
    quotes: Mapping[str, Any],
    *,
    now: datetime,
    symbols: Sequence[str] | None = None,
) -> dict[str, Any]:
    """全品种行情汇总 payload（``md.quotes.batch`` 单条频道）。

    ``symbols`` 中的品种即使 quote 订阅失败也输出 unavailable 占位；``quotes``
    里按需订阅新增的品种一并纳入。顶层 ``ts`` 取本批最新 quote 时间（不用
    ``datetime.now()``，否则每次节拍都变化，内容去重永远失效）。
    """
    codes = list(dict.fromkeys([*(symbols or ()), *quotes]))
    items = {symbol: _batch_quote_entry(symbol, quotes.get(symbol), now) for symbol in codes}
    latest_ts = max((str(item.get("ts") or "") for item in items.values()), default="")
    return {
        "type": "quotes.batch",
        "source": "tq",
        "count": len(items),
        "ts": latest_ts,
        "quotes": items,
    }


class QuoteBatchPublisher:
    """按最小间隔把全品种 quote 汇总为单条 ``md.quotes.batch``。

    - 最小间隔由主循环 wait_update deadline 节拍保障（默认 0.4s，200–500ms）；
    - 内容与上次发布完全相同则**不重发**（收盘/休市/30s 兜底心跳都不会刷屏）；
    - ``force=True`` 只用于启动初值，仍然遵守内容去重（不会重复发同一份）。
    """

    def __init__(
        self,
        publish: Callable[[str, dict[str, Any]], None],
        *,
        interval_seconds: float = QUOTE_BATCH_INTERVAL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._publish = publish
        self._interval = max(interval_seconds, 0.0)
        self._clock = clock
        self._last_at: float | None = None
        self._last_quotes: dict[str, dict[str, Any]] | None = None

    def maybe_publish(
        self,
        quotes: Mapping[str, Any],
        *,
        now: datetime,
        symbols: Sequence[str] | None = None,
        force: bool = False,
    ) -> bool:
        """到达节拍且有内容变化时发布一次；返回是否真的发出。"""
        moment = self._clock()
        if (
            not force
            and self._last_at is not None
            and moment - self._last_at < self._interval
        ):
            return False
        self._last_at = moment
        batch = _batch_payload(quotes, now=now, symbols=symbols)
        if batch["quotes"] == self._last_quotes:
            return False
        self._last_quotes = batch["quotes"]
        self._publish(QUOTE_BATCH_CHANNEL, batch)
        return True


def _to_beijing(value: Any) -> pd.Timestamp:
    """TQSDK datetime（UTC 纳秒）→ 北京时间 naive datetime。

    TQSDK 的 kline datetime 列是 unix epoch 纳秒（UTC）——直接 pd.Timestamp
    得到的是 UTC 时间，必须 +8h 转北京（fetch_tq 同样处理），否则落盘的
    bar 时间会差 8 小时、排序错乱。

    某些 tqsdk 版本的 datetime 列是 float64 纳秒纪元（1.79e18，ulp≈256ns），
    `pd.Timestamp(float)` 会带 ns 级偏移，导致同一分钟出现两个 ts。bar 的 ts
    都是整分钟，round 到秒（10^9 ns 恰为 ulp 的整数倍，float 可精确表示）
    即可无损恢复。
    """
    import pandas as pd

    if isinstance(value, float):
        value = int(round(value, -9))
    return pd.Timestamp(value, tz="UTC").tz_convert(CST.key).tz_localize(None)


def _bar_payload(
    row: Any, symbol: str, interval_minutes: int, contract: str, *, final: bool
) -> dict[str, Any]:
    """TQSDK kline row → bar payload（与 CTP 的 _bar_payload 约定一致）。

    F-82：实时 payload 必须显式携带 ``final``——消费侧对缺字段 fail-closed
    （forming 只更新缓存、不驱动策略决策）。``final`` 不用默认值，强制发布
    入口显式声明终态，避免把 forming 冒充 final。
    """
    return {
        "symbol": symbol,
        "contract": contract,
        "interval_minutes": interval_minutes,
        "ts": _to_beijing(row.get("datetime")).isoformat(),
        "open": str(row.get("open", "")),
        "high": str(row.get("high", "")),
        "low": str(row.get("low", "")),
        "close": str(row.get("close", "")),
        "volume": str(row.get("volume", "")),
        "open_interest": str(row.get("close_oi", "")),
        "final": bool(final),
        # TQ kline 才是定稿来源；tick 兜底由 `_payload_from_bar` 单独标记
        "provisional": False,
        "partial": False,
        "source": "tq",
    }


def _bar_from_row(
    row: Any, symbol: str, interval_minutes: int, contract: str, *, final: bool = True
) -> Bar:
    """TQSDK kline row → 落盘 Bar。

    F-88：open_interest 必须取 close_oi，与 `_bar_payload` 发布口径一致；
    否则实时落盘的 1m/大周期 OI 恒为 0。NaN/缺失按 0 处理，不写 NaN。
    F-82：``final`` 仅用于内存语义（Parquet 不落该字段）；默认 True 只服务
    历史/测试构造，实时路径必须显式传。
    """
    return Bar(
        symbol=symbol,
        interval_minutes=interval_minutes,
        ts=_to_beijing(row["datetime"]).to_pydatetime(),
        open=Price(Decimal(str(row["open"]))),
        high=Price(Decimal(str(row["high"]))),
        low=Price(Decimal(str(row["low"]))),
        close=Price(Decimal(str(row["close"]))),
        volume=Quantity(Decimal(str(row["volume"]))),
        open_interest=Quantity(Decimal(_opt(row.get("close_oi")) or "0")),
        contract=contract,
        final=final,
    )


def _quote_tick(quote: Any, symbol: str) -> Tick | None:
    """TQ quote → Tick（秒级 1m forming 聚合输入）。

    TQSDK ``Quote.datetime`` 是**北京时间字符串**（不是 kline 的 UTC 纳秒
    纪元，见 `_to_beijing`），可直接当本地 tick 时间。缺时间/缺最新价/价格
    或量不可转 Decimal（空串、非数字）时返回 None（不喂聚合器，等下一次
    有效行情更新）——异常若从这里冒泡会终止整个 tq_stream 进程。
    """
    raw_ts = str(getattr(quote, "datetime", "") or "")
    last = _opt(getattr(quote, "last_price", None))
    if not raw_ts or last is None:
        return None
    try:
        ts = datetime.fromisoformat(raw_ts)
    except ValueError:
        return None
    if ts.tzinfo is not None:  # 协议层防御：统一为容器本地 naive 时间
        ts = to_cst(ts).replace(tzinfo=None)
    try:
        return Tick(
            symbol=symbol,
            ts=ts,
            last_price=Price(Decimal(last)),
            volume=Quantity(Decimal(_opt(getattr(quote, "volume", None)) or "0")),
            open_interest=Quantity(Decimal(_opt(getattr(quote, "open_interest", None)) or "0")),
        )
    except (ArithmeticError, TypeError, ValueError):
        # decimal.InvalidOperation 属 ArithmeticError；空串/非数字行情按无效丢弃
        return None


def _payload_from_bar(bar: Bar, contract: str) -> dict[str, Any]:
    """domain Bar → 总线 payload（与 `_bar_payload` 同契约，供秒级 forming 复用）。"""
    return {
        "symbol": bar.symbol,
        "contract": contract,
        "interval_minutes": bar.interval_minutes,
        "ts": bar.ts.isoformat(),
        "open": str(bar.open),
        "high": str(bar.high),
        "low": str(bar.low),
        "close": str(bar.close),
        "volume": str(bar.volume),
        "open_interest": str(bar.open_interest),
        "final": bool(bar.final),
        # 2026-11-16：tick 兜底的 1m 末根（及由其驱动的大周期）只是暂定终态，
        # 策略运行时必须忽略；TQ final 后到同 ts 覆盖后 provisional=False。
        "provisional": bool(bar.provisional),
        # 2026-11-17：day 桶缺首根/不完整时的 partial forming（final=False），
        # 只供页面实时跳动，不落盘、不驱动策略。
        "partial": bool(bar.partial),
        "source": "tick" if bar.provisional else "tq",
    }


def _tq_source_channels(
    symbol: str, payload: Mapping[str, Any]
) -> list[tuple[str, dict[str, Any]]]:
    """TQ 源频道发布计划（CTP-B）：只发 ``source=tq`` 的 bar。

    ``md.bar.tq.{symbol}`` 是 LIVE 策略/仲裁的 TQ 源；tick provisional
    （``source=tick``）只是 canonical 展示兜底，不得混入 TQ 源频道。
    """
    if str(payload.get("source") or "") != "tq":
        return []
    return [(f"{TQ_SOURCE_CHANNEL_PREFIX}.{symbol}", dict(payload))]


def _merge_derived_dirty_entries(
    existing_raw: str | None,
    entry: Mapping[str, Any],
    *,
    limit: int = DERIVED_DIRTY_MAX_ENTRIES,
) -> list[dict[str, Any]]:
    """把一条迟到 1m 记录合并进品种级 dirty list（纯函数，便于单测）。

    同一 ``(late_interval, late_ts)`` 只保留首次记录（含首次 created_at）；
    不同桶追加。旧值损坏/类型不符按空列表处理，不能因为一条坏记录丢弃
    本次标记。超过 ``limit`` 时保留最新条目，防 7 天内异常迟到刷爆 value。
    """
    entries: list[dict[str, Any]] = []
    if existing_raw:
        try:
            parsed = json.loads(existing_raw)
        except (TypeError, ValueError):
            parsed = None
        if isinstance(parsed, list):
            entries = [item for item in parsed if isinstance(item, dict)]

    identity = (str(entry.get("late_interval")), str(entry.get("late_ts")))
    if not any(
        (str(item.get("late_interval")), str(item.get("late_ts"))) == identity
        for item in entries
    ):
        entries.append(dict(entry))
    if limit > 0 and len(entries) > limit:
        entries = entries[-limit:]
    return entries


def _record_derived_dirty(
    client: Any,
    key: str,
    entry: Mapping[str, Any],
    *,
    ttl: int = DERIVED_DIRTY_TTL_SECONDS,
) -> list[dict[str, Any]]:
    """读取-合并-写回品种级 dirty key；返回合并后的完整列表。

    调用方负责捕获 Redis 异常（标记失败不得影响行情主循环）。TTL 每次写回
    刷新，保证修复前标记不会先于长假过期。
    """
    entries = _merge_derived_dirty_entries(client.get(key), entry)
    client.set(
        key,
        json.dumps(entries, ensure_ascii=False, default=str),
        ex=ttl,
    )
    return entries


class LateBarLogReporter:
    """迟到 1m 日志聚合：同 symbol + 自然日每进程只打一次 INFO。

    一条迟到 1m 会同时落入多个已 final 的派生桶（3m/5m/…/4h），逐桶
    WARNING 会在开盘/重连补历史时刷屏。本类把一批 ``(interval, ts)`` 按
    ``ts.date()`` 汇总：INFO 只报一次根数/影响周期/最新时间；同一
    symbol+日期的后续批次降为 DEBUG，仍保留完整 interval 明细。
    空列表不产生任何日志，也不影响 dirty 写入与聚合行为。
    """

    def __init__(self) -> None:
        self._announced: set[tuple[str, date]] = set()

    def report(
        self,
        symbol: str,
        source: str,
        late: Sequence[tuple[str, datetime]],
    ) -> None:
        """记录一批迟到桶；``source`` 只用于 DEBUG 明细标注调用路径。"""
        if not late:
            return
        grouped: dict[date, list[tuple[str, datetime]]] = {}
        for interval, ts in late:
            grouped.setdefault(ts.date(), []).append((interval, ts))
        for day, entries in sorted(grouped.items()):
            detail = ", ".join(
                f"{interval}@{ts.isoformat()}" for interval, ts in entries
            )
            key = (symbol, day)
            if key in self._announced:
                logger.debug(
                    "迟到明细 %s %s（%s）：%s",
                    symbol,
                    day.isoformat(),
                    source,
                    detail,
                )
                continue
            self._announced.add(key)
            # bar.ts 是迟到 1m 时间戳，同一根会在多个派生周期各登记一次；
            # 按 1m 去重计数才是“迟到 1m 根数”，不是周期条目数。
            timestamps = sorted({ts for _interval, ts in entries})
            affected = {interval for interval, _ts in entries}
            ordered = [name for name in AGG_INTERVALS if name in affected]
            ordered += sorted(affected.difference(ordered))
            logger.info(
                "%s %s：迟到 1m %d 根，影响 %s，最新 %s，已写 dirty",
                symbol,
                day.isoformat(),
                len(timestamps),
                "/".join(ordered),
                timestamps[-1].strftime("%H:%M"),
            )
            logger.debug(
                "迟到明细 %s %s（%s）：%s",
                symbol,
                day.isoformat(),
                source,
                detail,
            )


def _record_late_bars(
    symbol: str,
    source: str,
    late: Sequence[tuple[str, datetime]],
    *,
    mark_dirty: Callable[[str, str, datetime], None],
    reporter: LateBarLogReporter,
) -> None:
    """迟到 1m 统一后处理：先逐桶写 derived_dirty，再交日志汇总。

    tick final / TQ final 两条路径共用，保证“先标记待重建、后汇总日志”
    顺序一致；标记失败由 ``mark_dirty`` 自行降级（不得打断行情主循环）。
    只有 ``DERIVED_INTERVALS``（3m/5m/15m/30m/60m/4h）才写 dirty——day 由
    backfill 提供、不在修复链内，day 迟到只保留日志，不能写 dirty 后又被
    一致性门禁清掉造成永久缺数据。``late`` 为空时不写任何 key，reporter
    也不会产生日志。
    """
    for interval, ts in late:
        if not is_derived_interval(interval):
            continue
        mark_dirty(symbol, interval, ts)
    reporter.report(symbol, source, late)


def _collect_forming_bars(
    aggregators: dict[str, BarAggregator],
    last_final_dt: dict[str, datetime],
    last_signature: dict[str, tuple[Any, ...]],
) -> list[tuple[str, Bar]]:
    """每个循环节拍选出可发布的 1m forming bar（final=False，不落盘）。

    - 已 final 的分钟（``bar.ts <= TQ final 水位``）不再发 forming，防止迟到
      tick 用未定稿 OHLCV 覆盖前端最后一根；
    - 内容未变化的 forming 不重复发布（休市/无成交时避免 86 品种每秒刷屏）。
      每轮最多一次，变化即发，满足页面秒级刷新。
    """
    result: list[tuple[str, Bar]] = []
    for symbol, aggregator in aggregators.items():
        bar = aggregator.snapshot()
        if bar is None:
            continue
        final_ts = last_final_dt.get(symbol)
        if final_ts is not None and bar.ts <= final_ts:
            continue
        signature = (
            bar.ts,
            bar.open,
            bar.high,
            bar.low,
            bar.close,
            bar.volume,
            bar.open_interest,
        )
        if last_signature.get(symbol) == signature:
            continue
        last_signature[symbol] = signature
        result.append((symbol, bar))
    return result


def _watermark_from_parquet(ts: datetime) -> str:
    """Parquet 北京 naive ts → TQ kline 原始水位坐标（UTC 纳秒纪元字符串）。

    `_collect_persist_rows` 的水位与 TQ kline 的 datetime 列同坐标系
    （tqsdk 纳秒纪元 = UTC），而 Parquet 落盘的是 `_to_beijing` 后的北京
    时间；两者差 8 小时，必须逆变换回去。否则启动水位（北京时间）会把
    所有新 bar 都判成“已处理”，重启补缺口完全失效。
    """
    import pandas as pd

    stamp = pd.Timestamp(ts)
    if stamp.tzinfo is None:
        stamp = stamp.tz_localize(CST.key)
    return str(stamp.tz_convert("UTC").value)


def _watermark_for(symbol: str, interval: str) -> str | None:
    """单个 (symbol, interval) 的启动水位（无历史返回 None）。"""
    ts = latest_ts(symbol, interval)
    if ts is None:
        return None
    # 故意回退一个周期：让 Parquet 最后一根重新进入 pending，由 TQ kline
    # 定稿值重新发布。落盘用 skip_existing：磁盘已有 ts 一律保留（官方 K
    # 优先），不再用实时值覆盖（S2）；旧版 forming 遗留需 backfill 修复。
    rewind = timedelta(seconds=INTERVAL_SECONDS[interval])
    return _watermark_from_parquet(ts - rewind)


def _load_watermarks(klines: dict[tuple[str, str], Any]) -> dict[tuple[str, str], str]:
    """从 Parquet 每个 (symbol, interval) 的 max ts 初始化完成 bar 水位。

    只恢复 ``last_closed_ts``，不设 ``last_final_ts``：Parquet 最后一根可能
    来自旧版实时路径的 forming 写入，若把它当 final 水位，TQ kline 同一根
    将永久补不上定稿值。为此水位**故意回退一个周期**，让最后一根重新进入
    pending 重新发布；**落盘 skip_existing 保留磁盘已有行**（S2：不覆盖
    官方 K），旧版 forming 遗留由 backfill 修复。

    首次启动无历史（文件缺失/空）的 key 不设水位，保持“只写最后一根完成
    bar”的现状；有历史的 key 按水位补写 pause/重启缺口。
    """
    watermarks: dict[tuple[str, str], str] = {}
    for symbol, interval in klines:
        watermark = _watermark_for(symbol, interval)
        if watermark is not None:
            watermarks[(symbol, interval)] = watermark
    return watermarks


def _local_day_seed_bars(
    symbol: str, *, now: datetime | None = None
) -> list[tuple[Bar, str]]:
    """本地 1m Parquet 中当前交易日窗口的已完成 1m（启动聚合 seed 用）。

    返回 ``(bar, source)``：source 来自 Parquet ``source`` 列（旧文件缺列/
    NaN/未知值按 ``legacy``），用于判断 seed 派生桶是否可安全落盘。CTP-B
    起本地 1m 可能含 CTP 行，seed 派生桶不得跨源。

    为什么需要：TQ 单序列只有 ``TQ_KLINE_LENGTH=200`` 根（约 3.3 小时交易
    分钟），日盘重启（如 09:00）时序列起点在前一夜盘 22:xx，缺 21:00 首根
    → day 桶 open/high/volume 失真。本地 1m 由 TQ final 落盘，包含当日完整
    窗口；启动时优先用它填 day 桶，TQ 200 根只覆盖同 ts 并补尾部。

    只读 ``[day_window_start, min(day_window_end, now))`` 区间（pyarrow
    row group 下推），不整份反序列化 1m 主历史。交易日历不可用/未知品种
    session 返回空（fail-closed 到 TQ 序列，day 会按 partial 展示而不是
    伪装完整）。
    """
    moment = now or datetime.now()
    try:
        target = trading_day_start(moment)
        window = day_window(symbol, target)
    except TradingCalendarError as exc:
        logger.warning("%s: 交易日历不可用，跳过本地 day seed：%s", symbol, exc)
        return []
    if window is None:
        return []
    start, end = window[0], min(window[1], moment)
    if end <= start:
        return []
    frame = load_bars_range(symbol, "1m", start, end)
    if frame is None or frame.empty:
        return []
    frame = frame.sort_values("ts")
    if "source" in frame.columns:
        sources = [normalize_bar_source(value) for value in frame["source"].tolist()]
    else:
        sources = [BAR_SOURCE_LEGACY] * len(frame)
    try:
        bars = df_to_bars(frame, symbol=symbol, interval_minutes=1)
    except (TypeError, ValueError) as exc:
        logger.warning("%s: 本地 1m seed 解析失败：%s", symbol, str(exc)[:120])
        return []
    # 脏行（非本窗口 ts/NaT）不得混入 day 桶
    return [
        (bar, source)
        for bar, source in zip(bars, sources, strict=True)
        if start <= bar.ts < end
    ]


def _merge_seed_bars(
    local: list[tuple[Bar, str]], tq: list[Bar]
) -> list[tuple[Bar, str]]:
    """合并启动 seed 1m：本地完整当日窗口打底，TQ 200 根覆盖同 ts 并补尾部。

    两者同 ts 以 TQ 最新值为准（source 标 ``tq``）；本地独有的窗口首根保留
    原 source（旧文件为 ``legacy``）——这正是 day open/high/volume 正确的
    关键。调用方据此拒绝把跨源/来源不可判定的桶写入 Parquet。
    """
    merged: dict[datetime, tuple[Bar, str]] = {
        bar.ts: (bar, source) for bar, source in local
    }
    for bar in tq:
        merged[bar.ts] = (bar, "tq")
    return [merged[ts] for ts in sorted(merged)]


def _seed_bucket_sources(
    bar: Bar, entries: Sequence[tuple[Bar, str]]
) -> set[str]:
    """seed 派生桶涉及的 1m 来源集合；无法判定时返回空集（调用方不写）。

    day 用 ``bucket_start`` 的交易日归属（夜盘归次一交易日），分钟周期用
    自然左对齐；与 ``MultiIntervalAggregator`` 分桶口径一致。
    """
    sources: set[str] = set()
    for item, source in entries:
        try:
            in_bucket = bucket_start(item.ts, bar.interval_minutes) == bar.ts
        except (TradingCalendarError, ValueError):
            return set()
        if in_bucket:
            sources.add(source)
    return sources


def _seed_writable_bars(
    bars: Sequence[Bar], entries: Sequence[tuple[Bar, str]]
) -> list[Bar]:
    """seed 派生桶中可安全落盘的桶：1m 来源集合必须恰好是 ``{"tq"}``。

    CTP/legacy/跨源或无法判定的桶一律不写（留 gap 给 backfill/build），
    避免生成 ``source=NULL`` 或 CTP+TQ 混合桶。
    """
    return [bar for bar in bars if _seed_bucket_sources(bar, entries) == {"tq"}]


def _row_mapping(frame: Any, position: int) -> dict[str, Any]:
    """按行逐列取标量（避免行 Series 把纳秒纪元 datetime 提升为 float64）。

    pandas 行 Series 会跨 dtype 向上转型：datetime(int64 纳秒) 与 OHLCV(float)
    合并成整行 float64，纳秒纪元变成 1.79e18（ulp≈256ns），`_to_beijing` 会
    带 ns 级偏移，使同一分钟出现两个 ts（forming 整分钟 vs final 带偏移），
    策略/前端可能把同一根 K 线当成两根。逐列 .iloc 保持原始 dtype。
    """
    return {column: frame[column].iloc[position] for column in frame.columns}


def _is_new_bar(seen: dict[tuple[str, str], str], key: tuple[str, str], ts: str) -> bool:
    """同一 key 的同一 ts 只处理一次（完成 bar / forming bar 各用独立字典）。"""
    if seen.get(key) == ts:
        return False
    seen[key] = ts
    return True


def _session_segment_end(symbol: str, moment: datetime) -> datetime | None:
    """moment 所在精确 session 段的结束时刻；非交易时刻返回 None。

    以 `bar_aggregation.trading_segments` 的精确 session 表为准：
    09:01 → 10:15（小节休息）、11:29 → 11:30（午休）、14:59 → 15:00、
    T 的 15:14 → 15:15、夜盘 22:59 → 23:00 / 00:59 → 01:00 / 02:29 → 02:30。
    不能用 `bucket_final_at(moment, 1)`：对普通 1m 它总等于 moment+1，无法
    区分“段内普通分钟”与“段的最后一分钟”。
    """
    for lo, hi in trading_segments(symbol, moment, moment + timedelta(days=1)):
        if lo == moment:
            return hi
    return None


def _is_session_last_bar(symbol: str, bar_ts: datetime, minutes: int = 1) -> bool:
    """bar [ts, ts+minutes) 是否恰好结束于一个 session 段结束时刻。

    用于收盘末根 final 兜底：只有段末那根才允许在“等不到下一根”时补发
    final；断线/停更的中间根保持非 final（宁可该根不决策）。
    """
    if minutes <= 0:
        return False
    closed_at = bar_ts + timedelta(minutes=minutes)
    if minutes == 1:
        end = _session_segment_end(symbol, bar_ts)
        return end is not None and end == closed_at
    final_at = bucket_final_at(symbol, bar_ts, minutes)
    return final_at is not None and final_at == closed_at


def _recent_session_end(
    symbol: str, now: datetime, grace: timedelta = SESSION_FLUSH_GRACE
) -> datetime | None:
    """now 之前 grace 窗口内刚结束的 session 段结束时刻（无则 None）。

    多取未来 1 分钟再过滤 `end <= now`，避免 trading_segments 把区间末端
    裁剪成“伪结束时刻”（如 11:29:30 不应把 11:29:30 当收盘）。
    """
    low = now - grace
    ends = [
        hi
        for _lo, hi in trading_segments(symbol, low, now + timedelta(minutes=1))
        if low <= hi <= now
    ]
    return max(ends) if ends else None


def _final_values(bar: Bar) -> tuple[Decimal, ...]:
    """final 去重比较口径：OHLCV + 持仓（不含 contract——tick 聚合无合约）。"""
    return (
        Decimal(bar.open),
        Decimal(bar.high),
        Decimal(bar.low),
        Decimal(bar.close),
        Decimal(bar.volume),
        Decimal(bar.open_interest),
    )


class TickFinalState:
    """收盘末根 tick final 的进程内去重/审计状态（只在同步主循环里用）。

    规则：
    - 同 (symbol, ts) TQ final 优先：TQ 已 final 到该 ts（或更晚）时不再发
      tick final；
    - tick flush 只补当段最后一分钟的 1m（`_is_session_last_bar`），无成交
      品种的旧桶不会被误发；
    - **覆盖不足不 flush**：由调用方用 `BarAggregator.tick_coverage()` 判定
      至少 ``MIN_TICK_COVERAGE`` 个实时 tick；不足只上报一次 data_gap，
      TQ final 后到同 ts 时清除标记（不静默、也不发伪 final）；
    - 同一 ts 的 tick final 幂等（每个 symbol 只记最后一次已发 ts）；
    - TQ 后到：tick 兜底块为 provisional；即使值相同也要由调用方重算大周期，
      清掉 provisional；值不同时额外返回旧 tick bar 供审计。
    """

    def __init__(self) -> None:
        self._flushed: dict[str, datetime] = {}
        self._tq_last: dict[str, datetime] = {}
        self._tick_bars: dict[tuple[str, datetime], Bar] = {}
        # symbol → 最近一次覆盖不足的桶（同一 ts 只上报一次）
        self._insufficient: dict[str, datetime] = {}

    def should_emit(self, bar: Bar) -> bool:
        """该 tick 1m 是否可发 final（TQ 未到 + 段末 + 未发过）。"""
        if not _is_session_last_bar(bar.symbol, bar.ts, bar.interval_minutes):
            return False
        tq_last = self._tq_last.get(bar.symbol)
        if tq_last is not None and tq_last >= bar.ts:
            return False
        return self._flushed.get(bar.symbol) != bar.ts

    def mark_emitted(self, bar: Bar) -> None:
        """登记已发的 tick final，并清理两天前的对比记录防内存增长。"""
        self._flushed[bar.symbol] = bar.ts
        self._tick_bars[(bar.symbol, bar.ts)] = bar
        self._insufficient.pop(bar.symbol, None)
        cutoff = bar.ts - timedelta(days=2)
        for key in [key for key in self._tick_bars if key[1] < cutoff]:
            del self._tick_bars[key]

    def should_report_insufficient(self, bar: Bar) -> bool:
        """覆盖不足的 data_gap 是否尚未上报（同一 symbol+ts 只报一次）。"""
        return self._insufficient.get(bar.symbol) != bar.ts

    def mark_insufficient(self, bar: Bar) -> None:
        """登记覆盖不足的桶，避免每次循环重复发布 data_gap。"""
        self._insufficient[bar.symbol] = bar.ts

    def take_insufficient(self, symbol: str, ts: datetime) -> bool:
        """TQ final 到达同 ts：取走覆盖不足标记（调用方清除 data_gap）。"""
        if self._insufficient.get(symbol) == ts:
            self._insufficient.pop(symbol, None)
            return True
        return False

    def note_tq_final(self, bar: Bar) -> Bar | None:
        """登记 TQ final；若覆盖了值不同的 tick final，返回旧 tick bar。"""
        current = self._tq_last.get(bar.symbol)
        if current is None or bar.ts > current:
            self._tq_last[bar.symbol] = bar.ts
        prior = self._tick_bars.pop((bar.symbol, bar.ts), None)
        if prior is not None and _final_values(prior) != _final_values(bar):
            return prior
        return None


def _queue_persist_bars(
    pending: dict[tuple[str, str, str], list[Bar]],
    symbol: str,
    interval: str,
    bars: list[Bar],
    *,
    source: str | None = None,
) -> int:
    """把 TQ 定稿 final 加入落盘队列；provisional/partial 只展示，永不写 Parquet。

    2026-11-16：tick 兜底的 provisional 末根没有 TQ 定稿值，一旦写进
    Parquet，重启后的策略恢复/回测/启动水位会把暂定 OHLCV 当成历史决策
    依据。2026-11-17：day 缺首根的 partial forming 同样不得落盘。这里统一
    过滤 ``provisional``/``partial``（及非 final）；缺失的 TQ final 由
    backfill/maintenance 补齐，页面继续消费 Redis 里的 provisional 展示。
    ``source``（CTP-B）随批落盘，同一 (symbol, interval) 的不同来源不会合并
    成一批（避免把 ctp 行写成 tq 来源）。返回实际入队根数。
    """
    persistable = [
        bar for bar in bars if bar.final and not bar.provisional and not bar.partial
    ]
    if not persistable:
        return 0
    pending.setdefault((symbol, interval, source or ""), []).extend(persistable)
    return len(persistable)


def _collect_persist_rows(
    kl: Any,
    *,
    force: bool,
    last_closed_ts: dict[tuple[str, str], str],
    last_forming_ts: dict[tuple[str, str], str],
    key: tuple[str, str],
    last_final_ts: dict[tuple[str, str], str] | None = None,
    now: datetime | None = None,
    minutes: int = 0,
    emit_forming: bool = True,
) -> list[tuple[Any, bool]]:
    """选出本次循环需要发布/落盘的 kline 行，并标记是否为 final。

    F-89：完成 bar 与 forming bar 使用独立去重键——forming bar 写入后，
    下一根完成 bar 仍会被判定为新 ts 并落盘最终 OHLCV；若两者共用一个
    去重键，完成 bar 会被误判为已写而永久跳过。

    F-82：返回 ``(row, final)``。完成 bar 一律 final=True；forming bar
    final=False。收盘末根不会等来“下一根”触发，额外用 ``now`` 判断
    ``bar.ts + interval <= now``：已过结束时刻且该 ts 尚未发布过 final 时，
    在 30s force 周期把它作为 final 发布一次（不依赖精确 session 表）。

    ``emit_forming=False``（ATS_TICK_FORMING 开启时的 1m）：不产出 forming
    行，forming 改由 quote→BarAggregator 每秒发布；final 仍以 TQ kline 为准，
    避免 aggregator 与 TQ 对同一根各写一份 final。

    pause/resume 会重建 kline 序列，但 `last_closed_ts` 保留旧水位；此处按
    水位补写所有未处理完成 bar（append_bars skip_existing 只补空白 ts），
    避免 pause 跨过多个 bar 周期后中间 bar 永久缺失。
    """
    import pandas as pd

    if last_final_ts is None:
        last_final_ts = {}
    rows: list[tuple[Any, bool]] = []
    if len(kl) < 2:
        return rows
    closed = kl.iloc[:-1]
    closed_ts = closed["datetime"]
    watermark = last_closed_ts.get(key)
    if watermark is None:
        # 首次订阅只落最后一根完成 bar，不回补整段历史
        pending = closed.tail(1)
    elif str(closed_ts.iloc[-1]) == watermark:
        pending = closed.iloc[0:0]
    else:
        # 统一成时间戳比较：兼容 tqsdk 的纳秒纪元、历史 float 水位与 datetime64
        if watermark.isdigit():
            watermark_ts = pd.Timestamp(int(watermark))
        else:
            try:
                watermark_ts = pd.Timestamp(float(watermark))
            except ValueError:
                watermark_ts = pd.Timestamp(watermark)
        pending = closed[pd.to_datetime(closed_ts) > watermark_ts]
    if not pending.empty:
        # 从列取标量，避免行 Series 跨 dtype 向上转型把纳秒纪元变成科学计数
        last_closed = str(pending["datetime"].iloc[-1])
        last_closed_ts[key] = last_closed
        last_final_ts[key] = last_closed
        # 已完成的 bar 值不再变化，全部是 final。
        rows.extend((_row_mapping(pending, i), True) for i in range(len(pending)))
    if force:
        # 同样从列取标量，保证 forming 水位格式稳定（不受行 Series 转型影响）
        ts_last = str(kl["datetime"].iloc[-1])
        if last_final_ts.get(key) == ts_last:
            return rows
        last_row = _row_mapping(kl, len(kl) - 1)
        if now is not None and _bar_is_finished(key[0], last_row, minutes, now):
            # 收盘末根/段末：已过 bar 结束时刻且结束时刻是精确 session 段末，
            # 但 tqsdk 尚未滚动出下一根——此时 OHLCV 已定稿，发布 final 一次。
            last_final_ts[key] = ts_last
            rows.append((last_row, True))
        elif emit_forming and _is_new_bar(last_forming_ts, key, ts_last):
            rows.append((last_row, False))
    return rows


def _bar_is_finished(symbol: str, row: Any, minutes: int, now: datetime) -> bool:
    """bar 是否已到精确 session 段结束时刻（收盘/午休/小节休息）。

    只使用 `trading_sessions` 的精确时段表判定 bar 的结束时刻是否恰好是
    所在交易段的结束；仅凭 `now >= ts + interval` 会在 tqsdk 断线/停更时
    把中间根误标为 final。未知品种/非交易时段返回 False（宁可该根不决策）。
    """
    if minutes <= 0:
        return False
    bar_ts = _to_beijing(row.get("datetime")).to_pydatetime()
    closed_at = bar_ts + timedelta(minutes=minutes)
    if now < closed_at:
        return False
    return _is_session_last_bar(symbol, bar_ts, minutes)


def _tq_symbol(symbol: str) -> str:
    inst = get_instrument(symbol)
    return f"KQ.m@{inst.exchange.value}.{symbol}"


# 订阅失败 fallback 用的本地主力合约配置（backend/data/main_contracts.json）。
# quote 订阅失败时拿不到 underlying_symbol，只能写具体主力合约或空串；
# 不得回退 KQ.m@ 品种码（下游按具体合约比对/下单会 CONTRACT_MISMATCH）。
_MAIN_CONTRACT_PATH = Path(__file__).resolve().parents[3] / "data" / "main_contracts.json"
_MAIN_CONTRACTS: dict[str, str] = {}
_MAIN_CONTRACTS_MTIME: float | None = None


def _configured_main_contract(symbol: str) -> str:
    """品种 → 本地配置的主力合约；文件缺失/损坏/9999 占位一律返回空串。

    按 mtime 缓存整份配置：主力换月按天，避免每根 1m 重复读文件。
    """
    global _MAIN_CONTRACTS_MTIME
    try:
        mtime = _MAIN_CONTRACT_PATH.stat().st_mtime
    except OSError:
        return ""
    if mtime != _MAIN_CONTRACTS_MTIME:
        try:
            raw = json.loads(_MAIN_CONTRACT_PATH.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return ""
        contracts = raw.get("contracts", raw) if isinstance(raw, dict) else {}
        if not isinstance(contracts, dict):
            return ""
        _MAIN_CONTRACTS.clear()
        _MAIN_CONTRACTS.update(
            {
                str(key): str(value).strip()
                for key, value in contracts.items()
                if value and not str(value).strip().endswith("9999")
            }
        )
        _MAIN_CONTRACTS_MTIME = mtime
    return _MAIN_CONTRACTS.get(symbol, "")


def _resolve_contract(symbol: str, quote: Any) -> str:
    """quote → 具体主力合约；quote 缺失（订阅失败）时回退本地主力或空串。

    TQSDK ``underlying_symbol`` 形如 SHFE.rb2701；执行侧只认 rb2701。
    """
    raw = _opt(getattr(quote, "underlying_symbol", None)) or ""
    if raw:
        return raw.split(".")[-1] if "." in raw else raw
    return _configured_main_contract(symbol)


def _normalize_intervals(intervals: list[str]) -> list[str]:
    """tq_stream 只订阅 1m；请求里的其他周期一律忽略（全部本地聚合）。"""
    supported = [i for i in intervals if i in INTERVAL_SECONDS]
    if supported != ["1m"]:
        logger.warning(
            "tq_stream 只向 TQSDK 订阅 1m（其余周期本地聚合），忽略配置: %s",
            ",".join(intervals) or "<empty>",
        )
    return ["1m"]


def _with_retry[T](action: Callable[[], T], *, what: str) -> T:
    """同步调用重试：TQ 限流/瞬时错误按 2/4/8s 退避，最终失败抛给调用方。"""
    last: Exception | None = None
    for attempt in range(SUBSCRIBE_RETRIES):
        try:
            return action()
        except Exception as exc:  # noqa: BLE001 - 限流/网络错误需重试，最终由调用方隔离
            last = exc
            logger.warning(
                "%s 失败（第 %d/%d 次）：%s",
                what,
                attempt + 1,
                SUBSCRIBE_RETRIES,
                str(exc)[:100],
            )
            if attempt < SUBSCRIBE_RETRIES - 1:
                time.sleep(SUBSCRIBE_BACKOFF_SECONDS[min(attempt, len(SUBSCRIBE_BACKOFF_SECONDS) - 1)])
    if last is None:
        raise RuntimeError(f"{what} 未执行")
    raise last


def _open_kline(api: Any, symbol: str) -> Any:
    """订阅单品种 1m 序列（显式 data_length=200，缺口上限与之一致）。"""
    return api.get_kline_serial(
        _tq_symbol(symbol), INTERVAL_SECONDS["1m"], data_length=TQ_KLINE_LENGTH
    )


def _subscribe_quotes(
    api: Any,
    symbols: list[str],
    on_failure: Callable[[str, str], None] | None = None,
) -> dict[str, Any]:
    """分批订阅 quote；单批失败后逐个重试，单品种失败只登记不中断。"""
    quotes: dict[str, Any] = {}
    for offset in range(0, len(symbols), SUBSCRIBE_BATCH_SIZE):
        batch = symbols[offset : offset + SUBSCRIBE_BATCH_SIZE]
        tq_symbols = [_tq_symbol(symbol) for symbol in batch]
        try:
            batch_quotes = _with_retry(
                partial(api.get_quote_list, tq_symbols),
                what=f"quote 批量 {offset + 1}-{offset + len(batch)}",
            )
            for symbol, quote in zip(batch, batch_quotes, strict=True):
                quotes[symbol] = quote
        except Exception as batch_exc:  # noqa: BLE001 - 批量失败降级为逐个订阅
            logger.warning("批量 quote 失败，逐个重试：%s", str(batch_exc)[:100])
            for symbol in batch:
                try:
                    quotes[symbol] = _with_retry(
                        partial(api.get_quote, _tq_symbol(symbol)),
                        what=f"quote {symbol}",
                    )
                except Exception as exc:  # noqa: BLE001 - 单品种失败不拖垮全部
                    if on_failure is not None:
                        on_failure(symbol, str(exc))
        logger.info(
            "quote 订阅进度 %d/%d（成功 %d）",
            min(offset + len(batch), len(symbols)),
            len(symbols),
            len(quotes),
        )
    return quotes


def _subscribe_klines(
    api: Any,
    symbols: list[str],
    on_failure: Callable[[str, str], None] | None = None,
) -> dict[tuple[str, str], Any]:
    """串行分批订阅 1m 序列；每批停顿给 TQ 限流让路，失败品种继续。"""
    klines: dict[tuple[str, str], Any] = {}
    t0 = time.time()
    for index, symbol in enumerate(symbols):
        try:
            klines[(symbol, "1m")] = _with_retry(
                partial(_open_kline, api, symbol),
                what=f"1m {symbol}",
            )
        except Exception as exc:  # noqa: BLE001 - 单品种失败不拖垮全部
            logger.warning("1m 订阅失败 %s：%s", symbol, str(exc)[:100])
            if on_failure is not None:
                on_failure(symbol, str(exc))
        done = index + 1
        if done % SUBSCRIBE_BATCH_SIZE == 0 or done == len(symbols):
            failed = done - len(klines)
            logger.info(
                "1m 订阅进度 %d/%d（成功 %d，失败 %d，%.0fs）",
                done,
                len(symbols),
                len(klines),
                failed,
                time.time() - t0,
            )
            if done < len(symbols):
                time.sleep(SUBSCRIBE_BATCH_PAUSE_SECONDS)
    return klines


def _detect_startup_gap(
    symbol: str, latest: datetime | None, first: datetime
) -> dict[str, Any] | None:
    """比较 Parquet 1m 水位与 TQ 序列首根，返回超窗缺口标记（无缺口 None）。

    只看交易分钟（`expected_minutes`），周末/午休/夜盘间隔不算缺口；
    缺口超过 TQ 单序列 200 根时 `needs_backfill=True`，由 backfill 补，
    本进程不静默跳过——上层读 data_gap 标记后不评估该品种。
    """
    if latest is None or first <= latest + timedelta(minutes=1):
        return None
    gap_start = latest + timedelta(minutes=1)
    missing = expected_minutes(symbol, gap_start, first)
    if not missing:
        return None
    return {
        "symbol": symbol,
        "interval": "1m",
        "gap_start": gap_start.isoformat(),
        "gap_end": first.isoformat(),
        "missing_minutes": len(missing),
        "tq_window": TQ_KLINE_LENGTH,
        "needs_backfill": len(missing) > TQ_KLINE_LENGTH,
    }


def _load_credentials() -> tuple[str, str]:
    """凭据加载：环境变量明文 → .env 明文 → .env 密文（TQ_*_ENC，Fernet 解密）。"""
    user = os.getenv("TQ_USER", "")
    pwd = os.getenv("TQ_PASS", "")
    if user and pwd:
        return user, pwd
    env_file = Path(__file__).resolve().parents[4] / ".devcontainer" / ".env"
    if not env_file.exists():
        return "", ""
    user_plain = pass_plain = user_enc = pass_enc = ""
    for line in env_file.read_text(encoding="utf-8").splitlines():
        if line.startswith("TQ_USER="):
            user_plain = line.split("=", 1)[1].strip().strip('"')
        elif line.startswith("TQ_PASS="):
            pass_plain = line.split("=", 1)[1].strip().strip('"')
        elif line.startswith("TQ_USER_ENC="):
            user_enc = line.split("=", 1)[1].strip().strip('"')
        elif line.startswith("TQ_PASS_ENC="):
            pass_enc = line.split("=", 1)[1].strip().strip('"')
    if user_plain and pass_plain:
        return user_plain, pass_plain
    if user_enc and pass_enc:
        try:
            from futures_trading.common.crypto import decrypt

            return decrypt(user_enc), decrypt(pass_enc)
        except Exception:  # noqa: BLE001 密钥不匹配时回退空
            return "", ""
    return "", ""


def _settings() -> Settings:
    from futures_trading.common.settings import settings

    return settings


def run(symbols: list[str], intervals: list[str]) -> int:
    import redis
    from tqsdk import TqApi, TqAuth

    user, pwd = _load_credentials()
    if not user or not pwd:
        logger.error("缺少 TQ_USER/TQ_PASS（环境变量或 .devcontainer/.env）")
        return 2

    intervals = _normalize_intervals(intervals)
    settings = _settings()
    r = redis.from_url(settings.redis_url, decode_responses=True)

    def channel(name: str) -> str:
        return f"{settings.redis_key_prefix}:{name}"

    def publish(name: str, payload: dict[str, Any]) -> None:
        r.publish(channel(name), json.dumps(payload, ensure_ascii=False, default=str))

    batch_publisher = QuoteBatchPublisher(publish)

    api = TqApi(auth=TqAuth(user, pwd))

    # 控制频道订阅（maintenance 的 pause/resume + trade_gateway 按需订阅）
    ps = r.pubsub()
    ps.subscribe(channel("maintenance:control"), channel("md.subscribe"))

    def _wait_resume(pubsub: Any) -> None:
        while True:
            msg = pubsub.get_message(timeout=1.0)
            if msg is not None and msg.get("data") == "resume":
                return

    # 全周期 bar 落盘开关（1m + 聚合出的 3m/5m/15m/30m/60m/4h/day）；
    # 默认开启，ATS_PERSIST_BARS=0 或兼容旧名 ATS_PERSIST_MIN1=0 关闭。
    persist = persist_bars_enabled(default=True)
    tick_forming = bool(settings.ats_tick_forming)
    # 慢路径节拍：1m 检测/大周期聚合/落盘（秒级 forming 需要 1s）。
    # wait_update 的 deadline 取它与批量行情间隔的较小值（见下），使
    # md.quotes.batch 能按 200–500ms 汇总；慢路径仍按本变量触发，避免 0.4s
    # 唤醒放大 86 品种的 pandas 解析成本。
    loop_seconds = 1 if tick_forming else 5
    wake_seconds = min(loop_seconds, QUOTE_BATCH_INTERVAL_SECONDS)

    failed_quotes: set[str] = set()
    failed_klines: set[str] = set()

    def _record_failure(symbol: str, reason: str, kind: str) -> None:
        """订阅失败可观测：Redis 标记 + 事件；不抛异常、不中断批量订阅。"""
        payload = {
            "symbol": symbol,
            "kind": kind,
            "reason": reason[:200],
            "source": "tq_stream",
            "ts": datetime.now().isoformat(),
        }
        r.set(
            channel(f"md:tq:subscribe_failure:{symbol}"),
            json.dumps(payload, ensure_ascii=False),
            ex=3600,
        )
        publish("md.tq.subscribe_failure", payload)

    def _quote_failure(symbol: str, reason: str) -> None:
        failed_quotes.add(symbol)
        _record_failure(symbol, reason, "quote")

    def _kline_failure(symbol: str, reason: str) -> None:
        failed_klines.add(symbol)
        _record_failure(symbol, reason, "1m")

    def _mark_data_gap(payload: dict[str, Any], *, source: str) -> None:
        """数据层缺口标记（上层读到后不评估；补齐前不清除，TTL 7 天）。

        同时写 symbol 级与 symbol+interval 级：清 1m 缺口时不能误删仍存在的
        各周期缺口标记。
        """
        symbol = str(payload["symbol"])
        interval = str(payload.get("interval", "1m"))
        event = {**payload, "source": source, "detected_at": datetime.now().isoformat()}
        serialized = json.dumps(event, ensure_ascii=False, default=str)
        r.set(
            channel(f"md:data_gap:{symbol}:{interval}"),
            serialized,
            ex=DATA_GAP_TTL_SECONDS,
        )
        r.set(
            channel(f"md:data_gap:{symbol}"),
            serialized,
            ex=DATA_GAP_TTL_SECONDS,
        )
        publish(f"md.data_gap.{symbol}", event)
        if payload.get("late_final"):
            logger.warning(
                "data_gap（迟到 final 不发布/不落盘）%s %s 桶 %s 结束于 %s",
                symbol,
                payload.get("interval", "1m"),
                payload.get("gap_start"),
                payload.get("gap_end"),
            )
        else:
            logger.warning(
                "data_gap %s %s 缺 %s 分钟（needs_backfill=%s）",
                symbol,
                payload.get("interval", "1m"),
                payload.get("missing_minutes"),
                payload.get("needs_backfill"),
            )

    def _clear_data_gap(symbol: str, interval: str, *, reason: str) -> None:
        """清除某周期缺口标记；symbol 级标记仅在无其他周期缺口时删除。"""
        r.delete(channel(f"md:data_gap:{symbol}:{interval}"))
        other_keys = [
            channel(f"md:data_gap:{symbol}:{name}")
            for name in ("1m", *AGG_INTERVALS)
            if name != interval
        ]
        if not r.exists(*other_keys):
            r.delete(channel(f"md:data_gap:{symbol}"))
        publish(
            "md.data_gap_cleared",
            {
                "symbol": symbol,
                "interval": interval,
                "reason": reason,
                "cleared_at": datetime.now().isoformat(),
            },
        )

    def _mark_derived_dirty(symbol: str, interval: str, ts: datetime) -> None:
        """迟到 1m 已无法回写已 final 桶：标记该品种派生周期待 maintenance 重建。

        key 形如 ``{prefix}:md:derived_dirty:{symbol}``，值为带 created_at 的
        JSON list（同品种多个迟到桶合并）；写入失败只告警，不影响行情主循环。
        仅 ``DERIVED_INTERVALS`` 写 dirty：day 由 backfill 提供，不在修复链内。
        """
        if not is_derived_interval(interval):
            return
        entry = {
            "symbol": symbol,
            "late_interval": interval,
            "late_ts": ts.isoformat(),
            "created_at": datetime.now().isoformat(),
        }
        try:
            _record_derived_dirty(r, channel(f"{DERIVED_DIRTY_KEY}:{symbol}"), entry)
        except Exception as exc:  # noqa: BLE001 - 标记失败不得打断行情主循环
            logger.warning("派生修复标记写入失败 %s %s：%s", symbol, interval, exc)

    aggregators: dict[str, MultiIntervalAggregator] = {}

    def _publish_aggregated(
        symbol: str,
        contract: str,
        bars: list[Bar],
        pending: dict[tuple[str, str, str], list[Bar]],
        *,
        now: datetime | None = None,
    ) -> None:
        """发布大周期 bar：TQ 源频道恒发；定稿 final 交 canonical 仲裁。

        CTP-B：canonical 不再无条件等于 TQ——定稿 final 先进入仲裁器
        （宽限内 CTP 优先），落盘也由仲裁结果驱动。forming / tick provisional /
        day partial 只展示，保持直通 canonical（不落盘、不驱动策略）。
        """
        for aggregated in bars:
            payload = _payload_from_bar(aggregated, contract)
            # 源频道只发 TQ 源；tick provisional（source=tick）只走 canonical
            # 展示路径，C 批 LIVE 策略按 source 过滤，不得混入 TQ 源频道。
            for source_channel, source_payload in _tq_source_channels(symbol, payload):
                publish(source_channel, source_payload)
            if (
                aggregated.final is not True
                or aggregated.provisional
                or aggregated.partial
            ):
                # 非定稿只展示：不落盘（_queue_persist_bars 也会过滤，无需入队）
                publish(f"md.bar.{symbol}", payload)
                continue
            _emit_canonical(arbiter.on_tq_final(payload, now=now), pending)

    def _record_final_conflict(tick_bar: Bar, tq_bar: Bar) -> None:
        """TQ final 后到且与 tick 末根不一致：审计并声明按 TQ 覆盖。"""
        payload = {
            "symbol": tq_bar.symbol,
            "ts": tq_bar.ts.isoformat(),
            "interval_minutes": tq_bar.interval_minutes,
            "source": "tq",
            "action": "overwrite",
            "tick": {
                "open": str(tick_bar.open),
                "high": str(tick_bar.high),
                "low": str(tick_bar.low),
                "close": str(tick_bar.close),
                "volume": str(tick_bar.volume),
                "open_interest": str(tick_bar.open_interest),
            },
            "tq": {
                "open": str(tq_bar.open),
                "high": str(tq_bar.high),
                "low": str(tq_bar.low),
                "close": str(tq_bar.close),
                "volume": str(tq_bar.volume),
                "open_interest": str(tq_bar.open_interest),
            },
            "detected_at": datetime.now().isoformat(),
        }
        publish("md.bar.final_conflict", payload)
        logger.warning(
            "TQ final 覆盖 tick 末根 %s %s（值不一致，已审计并按 TQ 覆盖）",
            tq_bar.symbol,
            tq_bar.ts.isoformat(),
        )

    def _contract_for(symbol: str) -> str:
        """当前具体合约：quote 的 underlying_symbol；订阅失败回退主力或空串。"""
        return _resolve_contract(symbol, quotes.get(symbol))

    # CTP-B：canonical 仲裁。CTP 源频道由 md_gateway 发布，tq_stream 用独立
    # pubsub 消费（与 maintenance:control 的 ps 分离，pause/resume 逻辑不变）。
    bar_ps = r.pubsub()
    bar_ps.psubscribe(channel(f"{CTP_SOURCE_CHANNEL_PREFIX}.*"))

    def _ctp_contract_eligible(symbol: str, contract: str, account_id: int) -> bool:
        """CTP bar 只接受当前主力或执行引用合约（设计 INV-CTP-03）。

        当前主力来自 TQ quote（订阅失败回退本地配置）；执行引用合约来自
        md_gateway 写的 ``md:ctp:want:{account_id}``（持仓/策略/保护单/
        未完成委托/手动查看的并集）。引用集合不可读时按非引用拒绝
        （fail-closed，只影响该 CTP 候选，不阻断 TQ 回退）。
        """
        wanted = contract.strip().lower()
        main = _contract_for(symbol).strip().lower()
        if main and wanted == main:
            return True
        try:
            refs = r.hgetall(channel(f"md:ctp:want:{int(account_id)}"))
        except Exception as exc:  # noqa: BLE001 - 观测失败按非引用拒绝（不跨合约放行）
            logger.warning(
                "读取 CTP 引用合约失败（account=%s）：%s", account_id, str(exc)[:120]
            )
            return False
        return wanted in {str(key).strip().lower() for key in refs}

    arbiter = CanonicalBarArbiter(
        grace_seconds=float(settings.ctp_bar_grace_seconds),
        eligible=_ctp_contract_eligible,
        emit=publish,
    )

    def _emit_canonical(
        items: list[CanonicalBar], pending: dict[tuple[str, str, str], list[Bar]]
    ) -> None:
        """发布仲裁产出的 canonical final，并按来源排队落盘（skip_existing）。"""
        for item in items:
            publish(f"md.bar.{item.bar.symbol}", item.payload)
            if persist:
                _queue_persist_bars(
                    pending,
                    item.bar.symbol,
                    item.interval,
                    [item.bar],
                    source=item.source,
                )

    def _flush_pending_bars(pending: dict[tuple[str, str, str], list[Bar]]) -> None:
        """批量落盘 canonical final；同 ts 已存在不覆盖并发跳过事件。"""
        for (symbol, interval, source), bars in pending.items():
            def _on_skipped(
                stamps: list[datetime],
                *,
                _symbol: str = symbol,
                _interval: str = interval,
                _source: str = source,
            ) -> None:
                publish(
                    "md.bar.persist_skipped_existing",
                    {
                        "event": "BAR_PERSIST_SKIPPED_EXISTING",
                        "symbol": _symbol,
                        "interval": _interval,
                        "source": _source or None,
                        "skipped": [stamp.isoformat() for stamp in stamps],
                        "count": len(stamps),
                        "detected_at": datetime.now().isoformat(),
                    },
                )

            try:
                append_bars(
                    bars,
                    symbol,
                    interval,
                    skip_existing=True,
                    source=source or None,
                    on_skipped=_on_skipped,
                )
            except Exception as exc:  # noqa: BLE001 - 落盘失败不影响推送
                logger.warning(
                    "bar 落盘失败 %s %s: %s", symbol, interval, str(exc)[:80]
                )

    def _drain_ctp_bars(
        pending: dict[tuple[str, str, str], list[Bar]], *, now: datetime
    ) -> None:
        """消费 CTP 源频道（非阻塞）；单轮上限防止行情洪峰阻塞主循环。"""
        for _ in range(_CTP_BAR_DRAIN_LIMIT):
            msg = bar_ps.get_message(timeout=0)
            if msg is None:
                break
            if msg.get("type") != "pmessage":
                continue
            data = msg.get("data")
            try:
                payload = json.loads(data) if isinstance(data, str) else json.loads(data)
            except (TypeError, ValueError):
                continue
            if not isinstance(payload, dict):
                continue
            _emit_canonical(arbiter.on_ctp_bar(payload, now=now), pending)

    def _ensure_aggregator(symbol: str) -> MultiIntervalAggregator:
        """每品种一个 1m→大周期聚合器；水位取大周期 Parquet 最新 ts 防重写。"""
        aggregator = aggregators.get(symbol)
        if aggregator is None:
            aggregator = MultiIntervalAggregator(symbol)
            watermarks: dict[str, datetime] = {}
            for name in AGG_INTERVALS:
                ts = latest_ts(symbol, name)
                if ts is not None:
                    watermarks[name] = ts
            aggregator.restore_watermarks(watermarks)
            aggregators[symbol] = aggregator
        return aggregator

    def _seed_symbol(symbol: str) -> None:
        """用本地当日 1m + 启动 TQ 1m 序列补写水位之后的大周期 final（不发布）。

        本地 1m 窗口优先（见 `_local_day_seed_bars`）：TQ 200 根序列头部必然
        截断，日盘重启缺前一夜盘首根会让 day open/high/volume 失真；本地完整
        当日窗口先打进 day 桶，聚合出的 day forming 才与 REST 的 1m 聚合一致。
        聚合器只对 1m 完整的桶产出 final（不完整桶只推进水位，不落盘），避免
        用缺首根/缺分钟的 3m–4h 覆盖官方 K。
        """
        # seed 来自 TQ 主力连续序列，必须保留 TQ 来源标签（KQ.m@...）：
        # 历史 200 根可能跨换月，写具体合约会制造 contract=新合约/price=旧合约。
        # 具体合约只由实时 `_contract_for` 决定。
        contract = _tq_symbol(symbol)
        kl = klines.get((symbol, "1m"))
        tq_bars: list[Bar] = []
        if kl is not None and len(kl) >= 2:
            tq_bars = [
                _bar_from_row(_row_mapping(kl, index), symbol, 1, contract, final=True)
                for index in range(len(kl) - 1)
            ]
        local_entries = _local_day_seed_bars(symbol)
        entries = _merge_seed_bars(local_entries, tq_bars)
        if not entries:
            return
        aggregator = _ensure_aggregator(symbol)
        finals = aggregator.seed([bar for bar, _source in entries])
        # seed 只做启动补写：TQ 窗口截断/本地窗口之外缺的桶不作为盘中缺口标记
        # （实时路径的缺根桶仍由 on_final/on_forming 正常登记 data_gap）。
        aggregator.pop_gaps()
        aggregator.pop_late_bars()
        if not finals:
            return
        grouped: dict[str, list[Bar]] = {}
        for bar in finals:
            grouped.setdefault(interval_name(bar.interval_minutes), []).append(bar)
        if persist:
            for name, grouped_bars in grouped.items():
                # CTP-B：seed 派生桶必须来自单一已知来源。只有全桶 1m 都是
                # tq 才写（source=tq）；含 CTP/legacy 或跨源时无法判定来源，
                # 不写（留 gap 给 backfill/build），不得生成 source=NULL 或
                # CTP+TQ 混合桶。
                writable = _seed_writable_bars(grouped_bars, entries)
                if len(writable) < len(grouped_bars):
                    logger.warning(
                        "%s %s：%d 个 seed 桶来源非纯 TQ，跳过不写（留 gap）",
                        symbol,
                        name,
                        len(grouped_bars) - len(writable),
                    )
                if writable:
                    # skip_existing：磁盘已有官方 K 的 ts 一律保留，seed 只补空白
                    append_bars(
                        writable, symbol, name, skip_existing=True, source="tq"
                    )
        logger.info(
            "启动聚合补写 %s：%s",
            symbol,
            {name: len(grouped_bars) for name, grouped_bars in grouped.items()},
        )

    quotes: dict[str, Any] = {}
    klines: dict[tuple[str, str], Any] = {}
    gap_clearable: dict[str, datetime] = {}

    def _check_gap(symbol: str) -> None:
        """启动/重连后比较 Parquet 1m 水位与 TQ 序列首根，标记可补/超窗缺口。"""
        kl = klines.get((symbol, "1m"))
        if kl is None or len(kl) == 0:
            return
        latest = latest_ts(symbol, "1m")
        _clear_stale_tick_insufficient(symbol, latest)
        startup_gap = _detect_startup_gap(
            symbol,
            latest,
            _to_beijing(kl["datetime"].iloc[0]).to_pydatetime(),
        )
        if startup_gap is None:
            return
        _mark_data_gap(startup_gap, source="startup")
        if not startup_gap["needs_backfill"]:
            gap_clearable[symbol] = datetime.fromisoformat(str(startup_gap["gap_end"]))

    def _clear_stale_tick_insufficient(symbol: str, latest: datetime | None) -> None:
        """重启对账：tick 覆盖不足的暂行缺口若已被落盘 1m 覆盖，则解除标记。

        tick_insufficient 标记 TTL 7 天；进程在 TQ final 到达前重启时，
        标记会残留。启动时若 Parquet 1m 水位已覆盖 gap_end，说明缺口已被
        TQ/回补补齐，继续留着会让上层永久不评估该品种。
        """
        raw = r.get(channel(f"md:data_gap:{symbol}:1m"))
        if not raw or latest is None:
            return
        try:
            payload = json.loads(raw)
        except ValueError:  # noqa: BLE001 - 坏标记按不存在处理（下次会重写）
            return
        if payload.get("source") != "tick_insufficient":
            return
        try:
            gap_end = datetime.fromisoformat(str(payload.get("gap_end")))
        except ValueError:
            return
        if gap_end <= latest:
            _clear_data_gap(symbol, "1m", reason="restart_reconciled")

    def _resubscribe() -> None:
        """重建订阅（pause 后 api 已关闭，重新订阅 quote + 1m）。"""
        wanted = list(dict.fromkeys([*symbols, *quotes, *(s for s, _ in klines)]))
        new_quotes = _subscribe_quotes(api, wanted, _quote_failure)
        # 1m 不依赖 quote 成功：quote 失败的品种也继续订阅 K 线（contract 回退
        # 本地配置的具体主力合约，无配置则为空串——绝不写 KQ.m@ 品种码）
        new_klines = _subscribe_klines(api, wanted, _kline_failure)
        quotes.clear()
        quotes.update(new_quotes)
        klines.clear()
        klines.update(new_klines)
        logger.info("重新订阅完成：%d quote + %d 1m", len(quotes), len(klines))
        for symbol, _interval in klines:
            _check_gap(symbol)

    # 阶段 1：quote 分批订阅（单批失败逐个重试，单品种失败不拖垮全部）
    quotes.update(_subscribe_quotes(api, symbols, _quote_failure))
    logger.info("quote 订阅完成：%d/%d 个品种", len(quotes), len(symbols))

    # 阶段 2：只订阅 1m（86 次，而非旧 344 次多周期）；串行分批 + 退避重试
    # quote 单品种失败不影响其 1m 订阅（行情快照缺失但 K 线仍可落盘）
    klines.update(_subscribe_klines(api, symbols, _kline_failure))
    logger.info(
        "tq_stream 就绪：%d 品种 × 1 周期（1m；3m/5m/15m/30m/60m/4h/day 本地聚合）",
        len(klines),
    )

    last_closed_ts: dict[tuple[str, str], str] = {}
    last_forming_ts: dict[tuple[str, str], str] = {}
    last_final_ts: dict[tuple[str, str], str] = {}
    last_push = 0.0

    # G-03：启动水位从 Parquet 1m 的 max ts 恢复，重启后按水位补写停机缺口；
    # 无历史不设水位（只写最后一根完成 bar）。
    last_closed_ts.update(_load_watermarks(klines))
    if last_closed_ts:
        logger.info("启动水位：%d 个 1m 从 Parquet 恢复", len(last_closed_ts))

    # 启动缺口检测：Parquet 水位落后于 TQ 序列首根且交易分钟 > 0 时标记；
    # ≤200 根由主循环水位补写，补到 gap_end 后清除标记；超窗 needs_backfill=True
    # （本批只标记，不执行补拉，由 backfill/maintenance 处理）。
    for symbol, _interval in klines:
        _check_gap(symbol)

    # 启动聚合补写：大周期水位之后、TQ 200 根 1m 覆盖的已结束桶
    for symbol in sorted({symbol for symbol, _interval in klines}):
        _seed_symbol(symbol)

    # 秒级 1m forming：每品种一个 BarAggregator（只产 forming；final 以 TQ
    # 1m 为准，aggregator 闭合的 bar 一律丢弃，避免同一根双写 final）。
    tick_aggs: dict[str, BarAggregator] = (
        {symbol: BarAggregator(symbol, 1) for symbol in quotes} if tick_forming else {}
    )
    tick_final_state = TickFinalState() if tick_forming else None
    # tick final / TQ final 两条路径共用，按 symbol+自然日只汇总一次 INFO。
    late_log_reporter = LateBarLogReporter()
    last_final_dt: dict[str, datetime] = {}
    last_forming_sig: dict[str, tuple[Any, ...]] = {}

    def _feed_forming_tick(symbol: str, quote: Any, *, seed: bool = False) -> Bar | None:
        """喂 tick；返回跨分钟闭合的 1m bar（仅段末才可作为 tick final）。

        ``seed=True`` 只用于启动时建立 volume/OI 基准：可作 forming 初值，
        但不计入覆盖，避免单条启动快照被当作可发布 final。
        """
        if not tick_forming or symbol not in tick_aggs:
            return None
        tick = _quote_tick(quote, symbol)
        if tick is None:
            return None
        return tick_aggs[symbol].on_tick(tick, seed=seed)

    def _emit_tick_final(
        bar: Bar,
        pending: dict[tuple[str, str, str], list[Bar]],
        coverage: TickCoverage | None,
        now: datetime,
    ) -> None:
        """tick 汇总的 1m provisional final：覆盖足 + TQ 优先 + 段末 + 幂等。

        覆盖不足（启动单 tick / 稀疏品种）不发伪 final：只上报一次 data_gap，
        等 TQ final 或回补；该桶保持 forming（flush 不重置聚合状态）。

        2026-11-16：provisional 只发布到 Redis 供页面展示，**不排队落盘**
        （1m 与由它驱动的大周期都一样）。Parquet 只写 TQ final / maintenance
        build，避免重启后的策略恢复按暂定末根决策；TQ final 缺失时保留
        data_gap，由 backfill/maintenance 补齐。
        """
        if tick_final_state is None or not tick_final_state.should_emit(bar):
            return
        if coverage is None or not coverage.is_valid():
            if tick_final_state.should_report_insufficient(bar):
                tick_final_state.mark_insufficient(bar)
                _mark_data_gap(
                    {
                        "symbol": bar.symbol,
                        "interval": "1m",
                        "gap_start": bar.ts.isoformat(),
                        "gap_end": (bar.ts + timedelta(minutes=1)).isoformat(),
                        "missing_minutes": 1,
                        "tq_window": TQ_KLINE_LENGTH,
                        "needs_backfill": False,
                        "ticks": getattr(coverage, "ticks", 0),
                        "seeded": bool(getattr(coverage, "seeded", False)),
                    },
                    source="tick_insufficient",
                )
            return
        tick_final_state.mark_emitted(bar)
        symbol = bar.symbol
        contract = _contract_for(symbol)
        # 暂定终态：策略运行时忽略；只发布展示，不落盘（TQ final 后到同 ts
        # 覆盖并驱动大周期重算）。pending 不接收 provisional。
        provisional_bar = replace(bar, final=True, provisional=True)
        publish(f"md.bar.{symbol}", _payload_from_bar(provisional_bar, contract))
        last_final_dt[symbol] = bar.ts
        aggregator = _ensure_aggregator(symbol)
        _publish_aggregated(
            symbol,
            contract,
            aggregator.on_final(provisional_bar, now=now),
            pending,
            now=now,
        )
        for gap_info in aggregator.pop_gaps():
            _mark_data_gap(
                {
                    "symbol": gap_info.symbol,
                    "interval": gap_info.interval,
                    "gap_start": gap_info.bucket_ts.isoformat(),
                    "gap_end": gap_info.bucket_end.isoformat(),
                    "missing_minutes": gap_info.missing_minutes,
                    "late_final": gap_info.late,
                    "tq_window": TQ_KLINE_LENGTH,
                    "needs_backfill": False,
                },
                source="tick_final",
            )
        late_bars = aggregator.pop_late_bars()
        _record_late_bars(
            symbol,
            "tick_final",
            late_bars,
            mark_dirty=_mark_derived_dirty,
            reporter=late_log_reporter,
        )

    try:
        # 启动即推初值（is_changing 只捕捉变化——不推初值则休市时段前端无行情）
        for symbol, quote in quotes.items():
            payload = _quote_payload(quote, symbol)
            publish(f"md.tick.{symbol}", payload)
            r.set(
                channel(f"md:last:{symbol}"),
                json.dumps(payload, ensure_ascii=False, default=str),
                ex=QUOTE_SNAPSHOT_TTL_SECONDS,
            )
            # 建立 1m 聚合的成交量/持仓基准（否则首秒 forming 的 volume 为 0）；
            # seed 不计入 tick 覆盖，单条启动快照不得产生可发布 final。
            _feed_forming_tick(symbol, quote, seed=True)
        # 启动初值批量：列表页订阅后立即有完整 86 品种快照（不必等下一次变化）
        batch_publisher.maybe_publish(
            quotes, now=datetime.now(), symbols=symbols, force=True
        )
        last_push = time.time()
        last_slow = 0.0
        last_subscribe_retry = 0.0
        # tick 聚合闭合的 1m bar：慢路径可能被跳过，先累积、在 2b) 消费后清空。
        pending_tick_closed: list[Bar] = []

        while True:
            # 控制信号：maintenance 批量拉取前发 pause（本进程主动断开 TQSDK
            # 连接释放速率配额），拉完发 resume（重建订阅继续实时推送）
            ctrl = ps.get_message(timeout=0.05)
            if ctrl is not None:
                raw_ctrl = ctrl.get("data")
                if raw_ctrl == "pause":
                    logger.info("收到 pause——断开 TQSDK 释放配额（等待 resume）")
                    api.close()
                    _wait_resume(ps)
                    logger.info("收到 resume——重建订阅恢复实时推送")
                    api = TqApi(auth=TqAuth(user, pwd))
                    _resubscribe()
                    last_push = 0.0
                    continue
                elif raw_ctrl == "resume":
                    logger.info("收到 resume（未暂停状态，忽略）")
                elif isinstance(raw_ctrl, str) and raw_ctrl.startswith("{"):
                    try:
                        request = json.loads(raw_ctrl)
                        wanted = [str(s) for s in request.get("symbols", []) if str(s)]
                        # 无论请求带什么 intervals，都只订阅 1m（大周期本地聚合）
                        added = 0
                        for symbol in wanted:
                            if symbol in quotes:
                                continue
                            try:
                                quotes[symbol] = _with_retry(
                                    partial(api.get_quote, _tq_symbol(symbol)),
                                    what=f"按需 quote {symbol}",
                                )
                            except Exception as exc:  # noqa: BLE001 - 单品种失败不拖垮
                                _quote_failure(symbol, str(exc))
                                continue
                            try:
                                klines[(symbol, "1m")] = _with_retry(
                                    partial(_open_kline, api, symbol),
                                    what=f"按需 1m {symbol}",
                                )
                            except Exception as exc:  # noqa: BLE001 - 单品种失败不拖垮
                                _kline_failure(symbol, str(exc))
                                continue
                            if (symbol, "1m") not in last_closed_ts:
                                watermark = _watermark_for(symbol, "1m")
                                if watermark is not None:
                                    last_closed_ts[(symbol, "1m")] = watermark
                            if tick_forming:
                                tick_aggs.setdefault(symbol, BarAggregator(symbol, 1))
                            _seed_symbol(symbol)
                            failed_quotes.discard(symbol)
                            failed_klines.discard(symbol)
                            added += 1
                        if added:
                            logger.info("按需订阅完成：%s（%d 个品种）", ",".join(wanted), added)
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("md.subscribe 解析失败: %s", str(exc)[:100])

            # wait_update 在周末无行情时会永久阻塞——用 deadline 周期返回，
            # 保证控制信号（pause/resume）与批量行情节拍都能被及时处理。
            # 不用 SIGALRM：0.4s 级信号可能在 wait_update 返回后的任意字节码
            # 触发，异常没有统一捕获点。
            api.wait_update(deadline=time.time() + wake_seconds)
            now = time.time()
            now_dt = datetime.now()
            force = now - last_push >= 30
            slow_due = now - last_slow >= loop_seconds
            # CTP-B：先消费 CTP 源 bar + 到期 TQ 宽限（两者都可能产出 canonical），
            # 再走行情/落盘慢路径；本轮产生的 canonical 在任一分支结束前统一落盘。
            pending_final: dict[tuple[str, str, str], list[Bar]] = {}
            _drain_ctp_bars(pending_final, now=now_dt)
            _emit_canonical(arbiter.flush_due(now=now_dt), pending_final)
            # 0) 运行中重试失败订阅（每 60s 一次；退避在 _with_retry 内）
            if (
                force
                and (failed_quotes or failed_klines)
                and now - last_subscribe_retry >= SUBSCRIBE_RETRY_INTERVAL_SECONDS
            ):
                last_subscribe_retry = now
                for symbol in list(failed_klines):
                    try:
                        klines[(symbol, "1m")] = _with_retry(
                            partial(_open_kline, api, symbol),
                            what=f"重试 1m {symbol}",
                        )
                    except Exception:  # noqa: BLE001 - 下次再试，不影响其他品种
                        continue
                    failed_klines.discard(symbol)
                    _ensure_aggregator(symbol)
                    logger.info("1m 订阅重试成功 %s", symbol)
                for symbol in list(failed_quotes):
                    try:
                        quotes[symbol] = _with_retry(
                            partial(api.get_quote, _tq_symbol(symbol)),
                            what=f"重试 quote {symbol}",
                        )
                    except Exception:  # noqa: BLE001 - 下次再试，不影响其他品种
                        continue
                    failed_quotes.discard(symbol)
                    if tick_forming:
                        tick_aggs.setdefault(symbol, BarAggregator(symbol, 1))
                    logger.info("quote 订阅重试成功 %s", symbol)
            # 1) 行情快照 → md.tick + 快照键（变化即推 + 30s 兜底）；
            #    开启秒级 forming 时把变化喂给 1m 聚合器（不落盘）。
            tick_changed = False
            for symbol, quote in quotes.items():
                changing = api.is_changing(quote)
                if changing:
                    tick_changed = True
                if changing or force:
                    payload = _quote_payload(quote, symbol)
                    publish(f"md.tick.{symbol}", payload)
                    r.set(
                        channel(f"md:last:{symbol}"),
                        json.dumps(payload, ensure_ascii=False, default=str),
                        ex=QUOTE_SNAPSHOT_TTL_SECONDS,
                    )
                    last_push = now
                if changing:
                    closed = _feed_forming_tick(symbol, quote)
                    if closed is not None:
                        pending_tick_closed.append(closed)
            # 1b) 全品种汇总 → 单条 md.quotes.batch：列表页不必订阅 86 个
            #     md.tick；详情页仍用 md.tick.{symbol}（不变）。内容无变化不发。
            batch_publisher.maybe_publish(quotes, now=now_dt, symbols=symbols)
            # 慢路径（1m 检测/大周期聚合/落盘/forming）按原节拍或行情变化触发：
            # 0.4s 唤醒只服务批量行情，不放大 86 品种的 pandas 行解析成本。
            if not (slow_due or tick_changed or force):
                # 快路径也可能产生 CTP canonical（到达即决策），必须落盘
                _flush_pending_bars(pending_final)
                continue
            last_slow = now
            # 2) 1m 新 bar 检测 + 发布；大周期 final 只能由 1m final 驱动。
            # 注意：is_changing(kl, "datetime") 对 K 线序列的 datetime 列**不触发**
            # （实测 5 分钟 0 次——datetime 列的变化不被 field 级检测捕获），
            # 故按 last_closed_ts 水位判断完成 bar，形成独立于 is_changing 的补写路径。
            for (symbol, interval), kl in klines.items():
                if len(kl) < 2:
                    continue
                minutes = 1
                # a) 新 bar 出现 → final（此时它已定稿，值不再变）
                # b) 兜底：周期性检查**当前最后一根**——收盘最后一根
                #    （如夜盘 22:59、日盘 14:59）永远不会等来"下一根"触发，
                #    历史上一整天都缺末根；过结束时刻后作为 final 发布。
                # c) 1m 的 forming 在 ATS_TICK_FORMING 开启时改由 quote 聚合
                #    每秒发布，这里不再产出 forming（final 仍以 TQ 为准）。
                rows = _collect_persist_rows(
                    kl,
                    force=force,
                    last_closed_ts=last_closed_ts,
                    last_forming_ts=last_forming_ts,
                    key=(symbol, interval),
                    last_final_ts=last_final_ts,
                    now=now_dt,
                    minutes=minutes,
                    emit_forming=not tick_forming,
                )
                contract = _contract_for(symbol)
                aggregator = _ensure_aggregator(symbol)
                for row, final in rows:
                    payload = _bar_payload(row, symbol, minutes, contract, final=final)
                    # TQ 源频道：final/forming 全量（LIVE 策略/仲裁消费）
                    for source_channel, source_payload in _tq_source_channels(symbol, payload):
                        publish(source_channel, source_payload)
                    if not final:
                        # 1m forming：只发布 + 派生大周期 forming，不落盘
                        publish(f"md.bar.{symbol}", payload)
                        forming_bar = _bar_from_row(
                            row, symbol, minutes, contract, final=False
                        )
                        for aggregated in aggregator.on_forming(forming_bar):
                            agg_payload = _payload_from_bar(aggregated, contract)
                            for source_channel, source_payload in _tq_source_channels(
                                symbol, agg_payload
                            ):
                                publish(source_channel, source_payload)
                            publish(f"md.bar.{symbol}", agg_payload)
                        continue
                    if tick_forming:
                        # 同一分钟的迟到 tick 不得再用 forming 覆盖已 final 的末根
                        last_final_dt[symbol] = _to_beijing(row["datetime"]).to_pydatetime()
                    bar = _bar_from_row(row, symbol, minutes, contract, final=True)
                    clear_at = gap_clearable.get(symbol)
                    if clear_at is not None and bar.ts >= clear_at:
                        # TQ 200 根窗口已覆盖并补写到 gap_end，解除 1m 标记
                        _clear_data_gap(symbol, "1m", reason="tq_window_bridged")
                        gap_clearable.pop(symbol, None)
                    if tick_final_state is not None and tick_final_state.take_insufficient(
                        symbol, bar.ts
                    ):
                        # tick 覆盖不足的暂行缺口已被 TQ final 补齐
                        _clear_data_gap(symbol, "1m", reason="tq_final_arrived")
                    # TQ 定稿 final 交 canonical 仲裁：宽限内 CTP 优先，否则回退
                    # TQ；落盘由仲裁结果驱动（skip_existing，不覆盖已有 1m）。
                    _emit_canonical(arbiter.on_tq_final(payload, now=now_dt), pending_final)
                    # 1m final 进入聚合器后，才生成并发布大周期 final。
                    # TQ final 后到：无论值是否相同都重算最近已 final 桶——
                    # 值相同也要把 tick provisional 清成非 provisional；
                    # 值不同时另记审计（1m 与大周期同 ts 覆盖，不新增行）。
                    aggregated_rows = aggregator.on_final(bar, now=now_dt)
                    if tick_final_state is not None:
                        prior_tick_bar = tick_final_state.note_tq_final(bar)
                        if prior_tick_bar is not None:
                            _record_final_conflict(prior_tick_bar, bar)
                        aggregated_rows = [
                            *aggregated_rows,
                            *aggregator.override_final(bar),
                        ]
                    _publish_aggregated(
                        symbol, contract, aggregated_rows, pending_final, now=now_dt
                    )
                    for gap_info in aggregator.pop_gaps():
                        _mark_data_gap(
                            {
                                "symbol": gap_info.symbol,
                                "interval": gap_info.interval,
                                "gap_start": gap_info.bucket_ts.isoformat(),
                                "gap_end": gap_info.bucket_end.isoformat(),
                                "missing_minutes": gap_info.missing_minutes,
                                "late_final": gap_info.late,
                                "tq_window": TQ_KLINE_LENGTH,
                                "needs_backfill": False,
                            },
                            source="aggregation",
                        )
                    late_bars = aggregator.pop_late_bars()
                    _record_late_bars(
                        symbol,
                        "aggregation",
                        late_bars,
                        mark_dirty=_mark_derived_dirty,
                        reporter=late_log_reporter,
                    )
            # 2b) 收盘末根 tick 兜底：TQ 最后一根尚未到达/未滚动时，用 tick
            #     聚合补 1m **provisional** final，并由它驱动全部大周期 final。
            #     同 ts 以 TQ final 优先；只在精确 session 段末发；覆盖不足
            #     （启动单 tick/稀疏品种）不发伪 final，改发 data_gap 并保持 forming。
            #     provisional 只发布展示，不进入 pending_final：Parquet 只写
            #     TQ final / maintenance build，缺失部分由 backfill 补齐。
            if tick_final_state is not None:
                candidates: list[tuple[Bar, TickCoverage | None]] = [
                    (bar, tick_aggs[bar.symbol].last_closed_coverage())
                    for bar in pending_tick_closed
                    if bar.symbol in tick_aggs
                ]
                for symbol, tick_aggregator in tick_aggs.items():
                    session_end = _recent_session_end(symbol, now_dt)
                    if session_end is None:
                        continue
                    tick_bar = tick_aggregator.flush()
                    if tick_bar is None or tick_bar.ts + timedelta(minutes=1) != session_end:
                        # 该品种最后一分钟没有 tick：不能用旧桶伪造收盘末根
                        continue
                    candidates.append((tick_bar, tick_aggregator.tick_coverage()))
                for bar, coverage in candidates:
                    _emit_tick_final(bar, pending_final, coverage, now_dt)
                pending_tick_closed.clear()
            # G-03：每 (symbol, interval, source) 一次批量 append，避免逐根
            # “读整份 Parquet + 写回”；skip_existing 保留磁盘已有官方 K。
            _flush_pending_bars(pending_final)
            # 3) 秒级 1m forming（final=false，仅展示；内容无变化不重复发）
            if tick_forming:
                for symbol, bar in _collect_forming_bars(tick_aggs, last_final_dt, last_forming_sig):
                    contract = _contract_for(symbol)
                    payload = _payload_from_bar(bar, contract)
                    for source_channel, source_payload in _tq_source_channels(symbol, payload):
                        publish(source_channel, source_payload)
                    publish(f"md.bar.{symbol}", payload)
                    for aggregated in _ensure_aggregator(symbol).on_forming(bar):
                        agg_payload = _payload_from_bar(aggregated, contract)
                        for source_channel, source_payload in _tq_source_channels(
                            symbol, agg_payload
                        ):
                            publish(source_channel, source_payload)
                        publish(f"md.bar.{symbol}", agg_payload)
    except KeyboardInterrupt:
        logger.info("tq_stream 收到退出信号")
    finally:
        bar_ps.close()
        api.close()
        r.close()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="TQSDK 真实行情 → Redis 总线")
    parser.add_argument("--symbols", default="", help="逗号分隔品种（默认全部注册品种）")
    parser.add_argument(
        "--intervals",
        default="1m",
        help="TQ kline 周期；只支持 1m（其余周期本地聚合，传其他值会被忽略）",
    )
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [tq_stream] %(message)s")
    known = sorted(known_symbols())
    # 大小写不敏感匹配：注册表的品种有大小写之分（rb 小写、TA 大写），
    # 配置里写错大小写会被静默跳过（实测 33 个只订阅到 16 个）
    by_lower = {s.lower(): s for s in known}
    wanted: list[str] = []
    skipped: list[str] = []
    for raw in args.symbols.split(","):
        s = raw.strip()
        if not s:
            continue
        hit = s if s in by_lower.values() else by_lower.get(s.lower())
        (wanted if hit else skipped).append(hit or s)
    symbols = wanted or known
    if skipped:
        logger.warning("跳过未注册品种（大小写/目录不符）：%s", ",".join(skipped))
    intervals = [i for i in args.intervals.split(",") if i in INTERVAL_SECONDS]
    return run(symbols, intervals)


if __name__ == "__main__":
    sys.exit(main())
