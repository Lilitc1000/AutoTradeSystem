"""tq_stream K 线格式化：TQSDK kline row / quote → bar payload 与落盘 Bar。

从 ``tq_stream`` 抽出，保持原样迁移（零行为变化）：

- ``_to_beijing``：TQSDK kline datetime（UTC 纳秒纪元）→ 北京时间 naive；
- ``_bar_payload``/``_bar_from_row``：实时发布 payload 与 domain ``Bar``；
- ``_quote_tick``：quote → 秒级 1m forming 聚合输入；
- ``_payload_from_bar``/``_tq_source_channels``：聚合 bar 发布与 TQ 源频道。

日志名沿用 ``tq_stream``：既有巡检/测试按该 logger 过滤（不得改渠道）。
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from futures_trading.common.beijing_time import CST, to_cst
from futures_trading.common.market_data_dto import Bar, Tick
from futures_trading.common.types import Price, Quantity
from futures_trading.processes.tq_quote import _opt
from futures_trading.trading.infrastructure.market_data.bar_canonical_arbiter import (
    TQ_SOURCE_CHANNEL_PREFIX,
)

if TYPE_CHECKING:
    import pandas as pd

logger = logging.getLogger("tq_stream")

# tq_stream 只向 TQSDK 订阅 1m；全部页面周期由本地聚合（见 AGG_INTERVALS）
INTERVAL_SECONDS = {"1m": 60}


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


def _bar_payload(row: Any, symbol: str, interval_minutes: int, contract: str, *, final: bool) -> dict[str, Any]:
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


def _bar_from_row(row: Any, symbol: str, interval_minutes: int, contract: str, *, final: bool = True) -> Bar:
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


def _tq_source_channels(symbol: str, payload: Mapping[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """TQ 源频道发布计划（CTP-B）：只发 ``source=tq`` 的 bar。

    ``md.bar.tq.{symbol}`` 是 LIVE 策略/仲裁的 TQ 源；tick provisional
    （``source=tick``）只是 canonical 展示兜底，不得混入 TQ 源频道。
    """
    if str(payload.get("source") or "") != "tq":
        return []
    return [(f"{TQ_SOURCE_CHANNEL_PREFIX}.{symbol}", dict(payload))]
