"""tq_stream 行情快照格式化：TQSDK quote → tick/batch payload。

从 ``tq_stream`` 抽出，保持原样迁移（零行为变化）：

- ``_quote_payload``：单品种 tick payload（与 CTP ``tick_to_payload`` 约定一致）；
- ``_batch_payload``/``QuoteBatchPublisher``：``md.quotes.batch`` 单条汇总频道；
- 涨跌/质量判定：期货涨跌幅基准是昨结算价（INV-80-7），TQ 永不 executable。

日志名沿用 ``tq_stream``：既有巡检/测试按该 logger 过滤（不得改渠道）。
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from futures_trading.common.beijing_time import to_cst
from futures_trading.trading.infrastructure.market_data.bar_aggregation import (
    trading_segments,
)
from futures_trading.trading.infrastructure.market_data.quote_reader import (
    DEFAULT_DISPLAY_MAX_AGE_SECONDS,
    QuoteQuality,
)

logger = logging.getLogger("tq_stream")

# 全品种行情汇总：列表页只订阅这一条频道，避免 86 条 md.tick 连接/频道放大。
# 200–500ms 汇总一次；内容与上次完全相同不重发（收盘/休市/心跳不刷屏）。
QUOTE_BATCH_CHANNEL = "md.quotes.batch"
QUOTE_BATCH_INTERVAL_SECONDS = 0.4


def _opt(value: Any) -> str | None:
    if value is None or value != value:  # None / NaN
        return None
    return str(value)


def _quote_payload(quote: Any, symbol: str, *, contract: str | None = None) -> dict[str, Any]:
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
        # md:last 语义收敛为 TQ-only；source 供读端/前端区分来源。
        "source": "tq",
        "depth_levels": min(len(bids), len(asks)),
        "contract": contract or getattr(quote, "underlying_symbol", "") or symbol,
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


def _batch_quote_entry(
    symbol: str, quote: Any, now: datetime, *, contract_for: Callable[[str], str] | None = None
) -> dict[str, Any]:
    """单个品种的批量行情项：tick 全字段 + 涨跌 + 质量。

    ``quote is None``（订阅失败品种）仍输出一条 ``unavailable`` 占位，
    保证列表页的品种集合稳定（与 REST 批量行情同口径：不静默丢品种）。
    """
    resolved_contract = contract_for(symbol) if contract_for is not None and quote is not None else None
    payload = _quote_payload(quote, symbol, contract=resolved_contract)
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
    contract_for: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    """全品种行情汇总 payload（``md.quotes.batch`` 单条频道）。

    ``symbols`` 中的品种即使 quote 订阅失败也输出 unavailable 占位；``quotes``
    里按需订阅新增的品种一并纳入。顶层 ``ts`` 取本轮最新 quote 时间（不用
    ``datetime.now()``，否则每次节拍都变化，内容去重永远失效）。
    """
    codes = list(dict.fromkeys([*(symbols or ()), *quotes]))
    items = {
        symbol: _batch_quote_entry(symbol, quotes.get(symbol), now, contract_for=contract_for) for symbol in codes
    }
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
        contract_for: Callable[[str], str] | None = None,
    ) -> bool:
        """到达节拍且有内容变化时发布一次；返回是否真的发出。"""
        moment = self._clock()
        if not force and self._last_at is not None and moment - self._last_at < self._interval:
            return False
        self._last_at = moment
        batch = _batch_payload(quotes, now=now, symbols=symbols, contract_for=contract_for)
        if batch["quotes"] == self._last_quotes:
            return False
        self._last_quotes = batch["quotes"]
        self._publish(QUOTE_BATCH_CHANNEL, batch)
        return True
