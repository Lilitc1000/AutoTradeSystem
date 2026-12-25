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
- **tick 兜底 = provisional，source=tick 是唯一可落盘的例外**：tick 聚合出的
  1m final 及由其驱动的大周期 payload 标记 `provisional=true, source=tick`，
  策略运行时必须忽略并等 TQ final；一个桶至少 ``MIN_TICK_COVERAGE`` 个实时
  tick（启动基准 quote 不算）、末根有成交且 contract 非空才允许 flush，否则
  保持 forming 并发布 `md.data_gap`（TQ final 到达后清除）。
  **唯一例外**：session 末根 1m 及其所属派生桶以 `source=tick` **先落盘再
  发布 Parquet**（受 `ATS_PERSIST_BARS` 控制），供收盘后/重启后 REST 展示；
  其余 provisional/partial 仍只发布 Redis。读端按 `source=tick` 映射
  provisional，策略/回测默认过滤，TQ final 后到同 ts 覆盖并清 provisional。
  TQ final 缺失的其他周期仍由 backfill 补齐。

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
import sys
import time
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import replace
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from futures_trading.common.instrument_registry import get_instrument, known_symbols
from futures_trading.common.market_data_dto import Bar
from futures_trading.common.settings import persist_bars_enabled
from futures_trading.common.tq_credentials import load_tq_credentials
from futures_trading.common.trading_calendar import TradingCalendarError
from futures_trading.processes.bar_persist import (
    append_canonical_bars,
    persist_tick_bar,
    publish_bar_persist_failed,
)
from futures_trading.processes.derived_repair import is_derived_interval, mark_dirty
from futures_trading.processes.tick_final import (
    LateBarLogReporter,
    TickFinalState,
    _emit_tick_final,
    _should_persist_tick_derived,
)
from futures_trading.processes.tq_bar_format import (
    INTERVAL_SECONDS,
    _bar_from_row,
    _bar_payload,
    _payload_from_bar,
    _quote_tick,
    _to_beijing,
    _tq_source_channels,
)
from futures_trading.processes.tq_derived import (
    _gap_dirty_marks,
    _record_late_bars,
    _report_seed_observations,
)
from futures_trading.processes.tq_persist import (
    _collect_forming_bars,
    _collect_persist_rows,
    _queue_persist_bars,
    _recent_session_end,
    _row_mapping,
)
from futures_trading.processes.tq_quote import (
    QUOTE_BATCH_INTERVAL_SECONDS,
    QuoteBatchPublisher,
    _opt,
    _quote_payload,
)
from futures_trading.processes.tq_watermark import (
    _load_watermarks,
    _local_day_seed_bars,
    _merge_seed_bars,
    _seed_writable_bars,
    _watermark_for,
)
from futures_trading.trading.infrastructure.market_data.bar_aggregation import (
    AGG_INTERVALS,
    MultiIntervalAggregator,
    expected_minutes,
    interval_name,
    trading_day_start,
)
from futures_trading.trading.infrastructure.market_data.bar_aggregator import (
    BarAggregator,
    TickCoverage,
)
from futures_trading.trading.infrastructure.market_data.bar_canonical_arbiter import (
    CTP_SOURCE_CHANNEL_PREFIX,
    CanonicalBar,
    CanonicalBarArbiter,
)
from futures_trading.trading.infrastructure.market_data.parquet_store import (
    BAR_SOURCE_TICK,
    append_bars,
    latest_ts,
)
from futures_trading.trading.infrastructure.messaging.bus import (
    QUOTE_SNAPSHOT_TTL_SECONDS,
)

if TYPE_CHECKING:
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


MAIN_CONTRACT_REFRESH_SECONDS = 60.0


def _contracts_from_symbol_info(rows: Any) -> dict[str, str]:
    """从 ``query_symbol_info`` 返回表解析 ``KQ.m@EXCH.sym`` → 当前具体合约。

    TQSDK 长连接里 KQ.m 的 ``quote.underlying_symbol`` 在主力切换后可能仍是旧值
    （2026-12-25 ec2701→ec2703 实测；新会话/query_symbol_info 已返回 ec2703），
    因此主连合约必须周期用 symbol_info 刷新，不能只信长连接 quote 的初始字段。
    """
    try:
        records = rows.to_dict("records")
    except (AttributeError, TypeError, ValueError):
        return {}
    if not isinstance(records, list):
        return {}
    out: dict[str, str] = {}
    for row in records:
        if not isinstance(row, dict):
            continue
        instrument = str(row.get("instrument_id") or "").strip()
        underlying = str(row.get("underlying_symbol") or "").strip()
        if not instrument.upper().startswith("KQ.M@") or "." not in underlying:
            continue
        symbol = instrument.split("@", 1)[1].split(".", 1)[-1].strip().lower()
        contract = underlying.split(".")[-1].strip().lower()
        if symbol and contract and contract != "nan":
            out[symbol] = contract
    return out


def _refresh_main_contracts(api: Any, symbols: list[str], cache: dict[str, str]) -> None:
    """用 TQ 当前 symbol_info 刷新 KQ.m → 具体主力映射；失败保留旧缓存。"""
    wanted = [s for s in dict.fromkeys(symbols) if s]
    if not wanted or api is None:
        return
    rows: Any = None
    with suppress(Exception):
        rows = _with_retry(
            partial(api.query_symbol_info, [_tq_symbol(s) for s in wanted]),
            what="主连合约刷新",
        )
    if rows is None:
        logger.warning("主连合约刷新失败（保留旧合约，下轮再试）")
        return
    updates = _contracts_from_symbol_info(rows)
    for symbol, contract in updates.items():
        old = cache.get(symbol)
        if old and old != contract:
            logger.info("主力合约刷新 %s: %s -> %s", symbol, old, contract)
        cache[symbol] = contract


def _concretize_seed_contracts(bars: Sequence[Bar], *, contract: str, now: datetime | None = None) -> list[Bar]:
    """启动 seed 的当日桶使用刷新后的具体合约，历史桶保留 KQ.m 连续标签。

    ``_seed_symbol`` 的 TQ 200 根来自主连序列，历史桶可能跨换月，故保留
    ``KQ.m@...`` 原标签；但当日缺失桶只出现在当前主力，写成刷新后的具体合约，
    避免盘中重启时把 ``KQ.m@...`` 污染进 canonical bars。日历不可用/合约缺失时
    原样保留（fail-closed，不猜）。
    """
    if not contract or not bars:
        return list(bars)
    try:
        current_td = trading_day_start(now or datetime.now())
    except TradingCalendarError:
        return list(bars)
    out: list[Bar] = []
    for bar in bars:
        try:
            same_day = trading_day_start(bar.ts) == current_td
        except TradingCalendarError:
            same_day = False
        out.append(replace(bar, contract=contract) if same_day else bar)
    return out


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
    return api.get_kline_serial(_tq_symbol(symbol), INTERVAL_SECONDS["1m"], data_length=TQ_KLINE_LENGTH)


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


def _detect_startup_gap(symbol: str, latest: datetime | None, first: datetime) -> dict[str, Any] | None:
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


def _clear_tick_gap_on_tq_final(
    state: TickFinalState | None,
    symbol: str,
    ts: datetime,
    clear_data_gap: Callable[..., None],
) -> bool:
    """TQ final 到达同 ts：取走匹配的 tick 缺口标记并清 1m data_gap。

    只清 ``symbol + ts`` 匹配的标记与 1m 缺口，不触碰无关 ts/品种或其他周期。
    """
    if state is None or not state.take_gap_marker(symbol, ts):
        return False
    clear_data_gap(symbol, "1m", reason="tq_final_arrived")
    return True


def _load_credentials() -> tuple[str, str]:
    """凭据加载：环境变量明文 → .env 明文 → .env 密文（TQ_*_ENC，Fernet 解密）。"""
    return load_tq_credentials(Path(__file__).resolve().parents[4] / ".devcontainer" / ".env")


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
    # 默认开启，ATS_PERSIST_BARS=0 关闭。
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
        各周期缺口标记。派生周期缺根桶 / late_final 额外写 derived_dirty，
        确保 backfill 后由修复链重建，不能只留 data_gap 静默等待。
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
        for interval, bucket_ts, reason in _gap_dirty_marks(payload):
            _mark_derived_dirty(symbol, interval, bucket_ts, reason=reason)

    def _clear_data_gap(symbol: str, interval: str, *, reason: str) -> None:
        """清除某周期缺口标记；symbol 级标记仅在无其他周期缺口时删除。"""
        r.delete(channel(f"md:data_gap:{symbol}:{interval}"))
        other_keys = [channel(f"md:data_gap:{symbol}:{name}") for name in ("1m", *AGG_INTERVALS) if name != interval]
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

    def _mark_derived_dirty(
        symbol: str,
        interval: str,
        ts: datetime,
        *,
        reason: str = "late_1m",
    ) -> None:
        """标记该品种派生周期待 maintenance/repair_worker 重建。

        key 形如 ``{prefix}:md:derived_dirty:{symbol}``，值为带 created_at/
        reason 的 JSON list（同品种多个迟到桶合并）；写入失败只告警，不影响
        行情主循环。派生周期与 ``1m`` 可写 dirty：day 由 backfill 提供，
        不在修复链内。
        """
        if not is_derived_interval(interval) and str(interval) != "1m":
            return
        try:
            mark_dirty(
                r,
                symbol,
                late_interval=interval,
                late_ts=ts,
                reason=reason,
            )
        except Exception as exc:  # noqa: BLE001 - 标记失败不得打断行情主循环
            logger.warning("派生修复标记写入失败 %s %s：%s", symbol, interval, exc)

    def _persist_tick_bar(bar: Bar, interval: str) -> int:
        return persist_tick_bar(
            bar,
            interval,
            on_error=lambda message: publish_bar_persist_failed(
                publish, bar.symbol, interval, BAR_SOURCE_TICK, message
            ),
        )

    aggregators: dict[str, MultiIntervalAggregator] = {}

    def _publish_aggregated(
        symbol: str,
        contract: str,
        bars: list[Bar],
        pending: dict[tuple[str, str, str], list[Bar]],
        *,
        now: datetime | None = None,
        persist_provisional_tick: bool = False,
    ) -> None:
        """发布大周期 bar：TQ 源频道恒发；定稿 final 交 canonical 仲裁。

        CTP-B：canonical 不再无条件等于 TQ——定稿 final 先进入仲裁器
        （宽限内 CTP 优先），落盘也由仲裁结果驱动。forming / tick provisional /
        day partial 只展示，保持直通 canonical（不落盘、不驱动策略）。

        tick 末根：``persist_provisional_tick=True`` 时，含 tick 末根的派生桶
        （3m–4h/day）**先落盘再发布**（source=tick）；TQ/CTP provisional 仍不落盘。
        """
        for aggregated in bars:
            payload = _payload_from_bar(aggregated, contract)
            # 源频道只发 TQ 源；tick provisional（source=tick）只走 canonical
            # 展示路径，C 批 LIVE 策略按 source 过滤，不得混入 TQ 源频道。
            for source_channel, source_payload in _tq_source_channels(symbol, payload):
                publish(source_channel, source_payload)
            if aggregated.final is not True or aggregated.provisional or aggregated.partial:
                # 非定稿只展示：默认不落盘（_queue_persist_bars 也会过滤）。
                # 唯一例外是 session 末根 tick 1m 驱动的派生桶：先落盘再发布，
                # 保证重启后 REST 仍可见（读端按 source=tick 映射 provisional）。
                # 受 ATS_PERSIST_BARS 约束：persist=False 时 1m 与派生桶都不写，
                # 保持与关闭落盘时的全局一致性。
                if _should_persist_tick_derived(
                    aggregated,
                    persist=persist,
                    persist_provisional_tick=persist_provisional_tick,
                ):
                    interval = interval_name(aggregated.interval_minutes)
                    if aggregated.contract.strip():
                        _persist_tick_bar(aggregated, interval)
                    else:
                        # INV-T-01：派生桶 contract 必须来自 1m；空值不落盘，
                        # 否则 series/contract 为空、换月末根可能回退旧合约。
                        _mark_data_gap(
                            {
                                "symbol": symbol,
                                "interval": interval,
                                "gap_start": aggregated.ts.isoformat(),
                                "gap_end": (aggregated.ts + timedelta(minutes=aggregated.interval_minutes)).isoformat(),
                                "missing_minutes": aggregated.interval_minutes,
                                "tq_window": TQ_KLINE_LENGTH,
                                "needs_backfill": False,
                            },
                            source="tick_no_contract",
                        )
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

    main_contracts: dict[str, str] = {}

    def _contract_for(symbol: str) -> str:
        """当前具体合约：优先周期刷新缓存；未命中再退回 quote/本地主力配置。"""
        cached = main_contracts.get(symbol)
        if cached:
            return cached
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
            logger.warning("读取 CTP 引用合约失败（account=%s）：%s", account_id, str(exc)[:120])
            return False
        return wanted in {str(key).strip().lower() for key in refs}

    arbiter = CanonicalBarArbiter(
        grace_seconds=float(settings.ctp_bar_grace_seconds),
        eligible=_ctp_contract_eligible,
        emit=publish,
    )

    def _emit_canonical(items: list[CanonicalBar], pending: dict[tuple[str, str, str], list[Bar]]) -> None:
        """发布仲裁产出的 canonical final，并按来源排队落盘。"""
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
        """批量落盘 canonical final；定稿来源可覆盖 tick，其余同 ts 不覆盖。"""
        for (symbol, interval, source), bars in pending.items():
            append_canonical_bars(
                bars,
                symbol,
                interval,
                source,
                publish=publish,
                mark_derived_dirty=_mark_derived_dirty,
            )

    def _drain_ctp_bars(pending: dict[tuple[str, str, str], list[Bar]], *, now: datetime) -> None:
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
                _bar_from_row(_row_mapping(kl, index), symbol, 1, contract, final=True) for index in range(len(kl) - 1)
            ]
        local_entries = _local_day_seed_bars(symbol)
        entries = _merge_seed_bars(local_entries, tq_bars)
        if not entries:
            return
        aggregator = _ensure_aggregator(symbol)
        finals = aggregator.seed([bar for bar, _source in entries])
        # seed 只做启动补写：TQ 窗口截断/本地窗口之外缺的桶不作为盘中缺口标记
        # （实时路径的缺根桶仍由 on_final/on_forming 正常登记 data_gap）。
        # seed 丢弃的迟到 1m 也不写 dirty：seed 已按 1m 序列补写水位之后的
        # final，水位之前的历史迟到以 backfill/build 官方 K 为准；写 dirty
        # 只会让每次重启立刻触发 repair 噪音。真正实时迟到仍由主循环
        # `_record_late_bars` 写 dirty。
        _report_seed_observations(
            symbol,
            aggregator.pop_gaps(),
            aggregator.pop_late_bars(),
            reporter=late_log_reporter,
        )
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
                    writable = _concretize_seed_contracts(writable, contract=_contract_for(symbol))
                    # skip_existing：磁盘已有官方 K 的 ts 一律保留，seed 只补空白
                    append_bars(writable, symbol, name, skip_existing=True, source="tq")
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
        except ValueError:
            return
        if payload.get("source") != "tick_insufficient":
            return
        try:
            gap_end = datetime.fromisoformat(str(payload.get("gap_end")))
        except ValueError:
            return
        if gap_end <= latest:
            _clear_data_gap(symbol, "1m", reason="restart_reconciled")

    contract_refresh = {"last": 0.0}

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
        _refresh_main_contracts(api, wanted, main_contracts)
        contract_refresh["last"] = time.time()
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

    # 种子/启动链路之前先取一次当前主连映射；长连接 quote 的 underlying 可能滞后。
    _refresh_main_contracts(api, list(symbols), main_contracts)
    contract_refresh["last"] = time.time()

    last_closed_ts: dict[tuple[str, str], str] = {}
    last_forming_ts: dict[tuple[str, str], str] = {}
    last_final_ts: dict[tuple[str, str], str] = {}
    last_push = 0.0

    # 启动水位从 Parquet 1m 的 max ts 恢复，重启后按水位补写停机缺口；
    # 无历史不设水位（只写最后一根完成 bar）。
    last_closed_ts.update(_load_watermarks(klines))
    if last_closed_ts:
        logger.info("启动水位：%d 个 1m 从 Parquet 恢复", len(last_closed_ts))

    # 启动缺口检测：Parquet 水位落后于 TQ 序列首根且交易分钟 > 0 时标记；
    # ≤200 根由主循环水位补写，补到 gap_end 后清除标记；超窗 needs_backfill=True
    # （此处只标记，不执行补拉，由 backfill/maintenance 处理）。
    for symbol, _interval in klines:
        _check_gap(symbol)

    # tick final / TQ final 两条路径共用，按 symbol+自然日只汇总一次 INFO。
    late_log_reporter = LateBarLogReporter()
    # 启动聚合补写：大周期水位之后、TQ 200 根 1m 覆盖的已结束桶
    for symbol in sorted({symbol for symbol, _interval in klines}):
        _seed_symbol(symbol)

    # 秒级 1m forming：每品种一个 BarAggregator（只产 forming；final 以 TQ
    # 1m 为准，aggregator 闭合的 bar 一律丢弃，避免同一根双写 final）。
    tick_aggs: dict[str, BarAggregator] = (
        {symbol: BarAggregator(symbol, 1) for symbol in quotes} if tick_forming else {}
    )
    tick_final_state = TickFinalState() if tick_forming else None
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

    def _emit_tick_final_bar(
        bar: Bar,
        pending: dict[tuple[str, str, str], list[Bar]],
        coverage: TickCoverage | None,
        now: datetime,
    ) -> None:
        """薄包装：注入主循环依赖；核心语义在模块级 ``_emit_tick_final``。"""
        _emit_tick_final(
            bar,
            pending,
            coverage,
            now,
            state=tick_final_state,
            contract_for=_contract_for,
            persist=persist,
            persist_bar=_persist_tick_bar,
            publish=publish,
            mark_data_gap=_mark_data_gap,
            ensure_aggregator=_ensure_aggregator,
            publish_aggregated=_publish_aggregated,
            record_late_bars=_record_late_bars,
            late_reporter=late_log_reporter,
            mark_derived_dirty=_mark_derived_dirty,
            last_final_dt=last_final_dt,
            payload_from_bar=_payload_from_bar,
            tq_window=TQ_KLINE_LENGTH,
        )

    try:
        # 启动即推初值（is_changing 只捕捉变化——不推初值则休市时段前端无行情）
        for symbol, quote in quotes.items():
            payload = _quote_payload(quote, symbol, contract=_contract_for(symbol))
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
            quotes, now=datetime.now(), symbols=symbols, force=True, contract_for=_contract_for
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
                            main_contracts.pop(symbol, None)
                            _refresh_main_contracts(api, [symbol], main_contracts)
                            added += 1
                        if added:
                            logger.info("按需订阅完成：%s（%d 个品种）", ",".join(wanted), added)
                    except Exception as exc:  # noqa: BLE001 - 订阅坏消息只告警跳过，行情主循环继续
                        logger.warning("md.subscribe 解析失败: %s", str(exc)[:100])

            # wait_update 在周末无行情时会永久阻塞——用 deadline 周期返回，
            # 保证控制信号（pause/resume）与批量行情节拍都能被及时处理。
            # 不用 SIGALRM：0.4s 级信号可能在 wait_update 返回后的任意字节码
            # 触发，异常没有统一捕获点。
            api.wait_update(deadline=time.time() + wake_seconds)
            now = time.time()
            now_dt = datetime.now()
            if now - contract_refresh["last"] >= MAIN_CONTRACT_REFRESH_SECONDS:
                contract_refresh["last"] = now
                _refresh_main_contracts(api, list(quotes), main_contracts)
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
                    payload = _quote_payload(quote, symbol, contract=_contract_for(symbol))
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
            batch_publisher.maybe_publish(
                quotes, now=now_dt, symbols=symbols, contract_for=_contract_for
            )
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
                        forming_bar = _bar_from_row(row, symbol, minutes, contract, final=False)
                        for aggregated in aggregator.on_forming(forming_bar):
                            agg_payload = _payload_from_bar(aggregated, contract)
                            for source_channel, source_payload in _tq_source_channels(symbol, agg_payload):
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
                    # tick 缺口（覆盖不足/无成交/空 contract）已被 TQ final 补齐
                    _clear_tick_gap_on_tq_final(tick_final_state, symbol, bar.ts, _clear_data_gap)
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
                    _publish_aggregated(symbol, contract, aggregated_rows, pending_final, now=now_dt)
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
            #     （启动单 tick/稀疏品种）或无成交/contract 空不发伪 final，
            #     改发 data_gap 并保持 forming。
            #     session 末根 1m 与派生桶以 source=tick 先落盘再发布（受
            #     ATS_PERSIST_BARS 控制）；其他 provisional 只发布展示。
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
                    _emit_tick_final_bar(bar, pending_final, coverage, now_dt)
                pending_tick_closed.clear()
            # 每 (symbol, interval, source) 一次批量 append，避免逐根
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
                        for source_channel, source_payload in _tq_source_channels(symbol, agg_payload):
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
