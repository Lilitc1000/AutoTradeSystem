"""strategy_core 策略调度/bar 消费 mixin：LIVE 选源、SIM 直读、换月指标平移。

从 ``processes/strategy_core.py`` 拆出（LF5-C）。只迁移定义，方法体逐字
保留：历史预热、源频道消费、迟到源观测、执行 bar 的信号/执行窗口排序，
以及路 A（Q3③）实盘指标窗口后复权的 seed 与逐 bar 平移。不定义
``__init__``/``super()``。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable, Coroutine
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from ..common.errors import ValidationError
from ..common.market_data_dto import Bar
from ..common.trading_calendar import TradingCalendarError, trading_day_of
from ..trading.application.roll import RollBook
from ..trading.application.strategy import heartbeat, log_message, record_audit
from ..trading.application.strategy.live.strategy_live_bar_payload import (
    _TF_BY_MINUTES,
    _parse_live_bar,
)
from ..trading.application.strategy.live.strategy_live_bar_source import (
    BAR_SOURCE_TQ,
    BAR_SOURCE_TQ_FALLBACK,
    BarSelection,
    LateSourceDrop,
    LiveBarSelector,
    PendingGrace,
)
from ..trading.application.strategy.live.strategy_live_gate import (
    BLOCK_QUOTE_UNAVAILABLE,
    live_execution_price,
)
from ..trading.application.strategy.live.strategy_live_runtime import (
    LiveIntent,
    LiveRollAdjuster,
)
from ..trading.application.strategy.live.strategy_live_service import LiveInstance
from ..trading.application.strategy.live.strategy_runtime import HISTORY_LIMIT
from ..trading.infrastructure.market_data.parquet_store import DATA_ROOT, load_bars
from ..trading.infrastructure.messaging.bus import MessageBus
from .derived_bucket_consistency import entries_consistency_issues
from .derived_consistency import DERIVED_INTERVALS
from .derived_repair import read_dirty_entries_strict
from .strategy_core_helpers import live_bar_channels, offer_live_bar
from .strategy_core_types import (
    AUDIT_BAR_LATE_SOURCE,
    CTP_SOURCE_CHANNEL_PREFIX,
    HISTORY_FRESHNESS_READ_TIMEOUT_SECONDS,
    HistoryStaleError,
    LiveRuntime,
    logger,
)


def _scan_live_history_freshness(live: LiveInstance) -> tuple[set[str], list[str], str | None]:
    """同步扫描 live 相关 dirty：返回 ``(stale_symbols, failure_messages, read_error)``。

    ``_assert_live_history_fresh``（static/旧路径，整实例 fail-closed）与
    ``_live_history_freshness``（auto 分类：staged defer / 既有成员 blocked）共用同一口径。
    """
    timeframes = set(live.evaluation_timeframes) | {live.execution_timeframe}
    allowed_derived = {timeframe for timeframe in timeframes if timeframe in DERIVED_INTERVALS}
    symbols = set(live.symbols)
    stale: set[str] = set()
    messages: list[str] = []
    try:
        entries = read_dirty_entries_strict()
    except Exception as exc:
        logging.getLogger(__name__).exception("读取历史脏标记失败，无法确认历史新鲜度")
        return set(symbols), [], str(exc)
    relevant: dict[str, list[dict[str, Any]]] = {}
    for entry in entries:
        symbol = str(entry.get("symbol") or "").strip()
        interval = str(entry.get("late_interval") or "").strip()
        if symbol not in symbols:
            continue
        if interval != "1m" and interval not in timeframes:
            continue
        relevant.setdefault(symbol, []).append(entry)
    for symbol in sorted(relevant):
        symbol_entries = relevant[symbol]
        affected: set[str] = set()
        for entry in symbol_entries:
            interval = str(entry.get("late_interval") or "").strip()
            if interval == "1m":
                affected.update(allowed_derived)
            elif interval in DERIVED_INTERVALS:
                affected.add(interval)
        scope = ",".join(sorted(affected)) or "无派生周期"
        try:
            issues = entries_consistency_issues(
                symbol,
                symbol_entries,
                allowed_intervals=timeframes,
                now=datetime.now(),
            )
        except Exception as exc:
            logging.getLogger(__name__).exception("历史派生一致性校验异常 symbol=%s timeframe=%s", symbol, scope)
            stale.add(symbol)
            messages.append(f"历史派生一致性校验异常，拒绝启动预热（symbol={symbol} timeframe={scope}）：{exc}")
            continue
        if issues:
            stale.add(symbol)
            messages.append(
                f"历史派生尚未修复一致，拒绝启动预热（symbol={symbol} timeframe={scope} 首个不一致：{issues[0]}）"
            )
    return stale, messages, None


class _StrategyBarsBase:
    logger: logging.Logger
    _live_bar_selectors: dict[str, LiveBarSelector]
    _live_roll_book: RollBook | None
    _live_roll_book_loaded: bool
    _live_roll_adjusters: dict[str, dict[str, LiveRollAdjuster]]
    _ensure_account_unchanged: Callable[..., Coroutine[Any, Any, None]]
    _refresh_roll_gate: Callable[..., Coroutine[Any, Any, None]]
    _apply_live_execution_gate: Callable[..., Coroutine[Any, Any, bool]]
    _flush_live: Callable[..., Coroutine[Any, Any, set[str]]]
    _apply_resting_cancels: Callable[..., Coroutine[Any, Any, None]]
    _publish_live_intents: Callable[..., Coroutine[Any, Any, None]]


class StrategyBarsMixin(_StrategyBarsBase):
    async def _assert_live_history_fresh(self, live: LiveInstance) -> None:
        """启动预热前校验相关 dirty 是否已修复一致；未修复/无法确认 fail-closed。

        只关心 ``live.symbols`` 与 ``evaluation_timeframes | {execution_timeframe}``：
        ``late_interval=1m`` 只展开这些周期中的派生周期，派生 entry 只影响对应
        周期，其它 symbol/interval 忽略（不关心的 4h 未定稿/不一致不得阻塞启动）。
        Redis 读取与 Parquet 一致性校验都在线程中执行，避免阻塞事件循环；
        无法确认无 dirty（Redis/超时/解析/校验异常）一律抛 ``HistoryStaleError``，
        并由外层受 ``HISTORY_FRESHNESS_READ_TIMEOUT_SECONDS`` 总超时兜底。
        """
        timeframes = set(live.evaluation_timeframes) | {live.execution_timeframe}
        scope_desc = f"symbols={','.join(sorted(live.symbols))} timeframes={','.join(sorted(timeframes))}"

        def check() -> None:
            _stale, messages, read_error = _scan_live_history_freshness(live)
            if read_error is not None:
                raise HistoryStaleError(
                    f"读取历史脏标记失败，无法确认历史新鲜度，拒绝启动预热（{scope_desc}）：{read_error}"
                )
            if messages:
                raise HistoryStaleError(messages[0])

        try:
            await asyncio.wait_for(
                asyncio.to_thread(check),
                timeout=HISTORY_FRESHNESS_READ_TIMEOUT_SECONDS,
            )
        except TimeoutError as exc:
            raise HistoryStaleError(
                f"校验历史脏标记超时（>{HISTORY_FRESHNESS_READ_TIMEOUT_SECONDS:.1f}s），拒绝启动预热（{scope_desc}）"
            ) from exc

    async def _live_history_freshness(self, live: LiveInstance) -> tuple[set[str], bool]:
        """auto 启动的新鲜度分类（不整实例抛错）：返回 ``(stale_symbols, unreadable)``。

        - 读取脏标记失败/超时 → ``(set(live.symbols), True)``：既有成员按数据失败阻断实例，
          staged 新成员仅 defer 该 symbol；
        - 单 symbol 脏/校验异常 → 该 symbol 计入 stale，其它 symbol 继续分类。
        """

        def check() -> tuple[set[str], bool]:
            stale, _messages, read_error = _scan_live_history_freshness(live)
            if read_error is not None:
                return set(live.symbols), True
            return stale, False

        try:
            return await asyncio.wait_for(
                asyncio.to_thread(check),
                timeout=HISTORY_FRESHNESS_READ_TIMEOUT_SECONDS,
            )
        except TimeoutError:
            return set(live.symbols), True

    @staticmethod
    def _load_live_history(live: LiveInstance) -> dict[tuple[str, str], list[Bar]]:
        """加载实例品种/周期的历史闭合 bar（只预热指标，不产生信号）。"""
        timeframes = sorted(set(live.evaluation_timeframes) | {live.execution_timeframe})
        history: dict[tuple[str, str], list[Bar]] = {}
        for symbol in live.symbols:
            for timeframe in timeframes:
                try:
                    bars = load_bars(symbol, timeframe)
                except Exception as exc:  # noqa: BLE001 - 单品种历史失败不阻断启动
                    logger.warning("加载历史失败 %s %s：%s", symbol, timeframe, exc)
                    continue
                if bars:
                    history[(symbol, timeframe)] = list(bars[-HISTORY_LIMIT:])
        return history

    async def _consume_live_bars(
        self,
        runtime: LiveRuntime,
        live: LiveInstance,
        bus: MessageBus,
    ) -> None:
        """消费 bar 源频道；LIVE 先选源（CTP 优先/宽限 TQ 回退）再驱动 runtime。"""
        allowed = set(live.evaluation_timeframes) | {live.execution_timeframe}
        is_live = live.environment == "LIVE"
        channels = live_bar_channels(live, is_live=is_live)
        if not channels:
            return
        if not is_live:
            await self._consume_sim_bars(runtime, live, bus, allowed)
            return
        selector = LiveBarSelector(account_id=live.account_id)
        self._live_bar_selectors[live.instance_id] = selector
        queue: asyncio.Queue[object] = asyncio.Queue()
        _done = object()
        grace_tasks: set[asyncio.Task[None]] = set()

        async def _grace_wait(due_at: datetime) -> None:
            delay = max(0.0, (due_at - datetime.now()).total_seconds())
            await asyncio.sleep(delay)
            for selection in selector.poll(datetime.now()):
                queue.put_nowait(selection)

        async def _feed() -> None:
            try:
                async for channel, raw in bus.subscribe(*channels):
                    offer = offer_live_bar(selector, channel, raw, allowed)
                    if offer is None:
                        continue
                    if isinstance(offer, PendingGrace):
                        task = asyncio.create_task(_grace_wait(offer.due_at))
                        grace_tasks.add(task)
                        task.add_done_callback(grace_tasks.discard)
                        continue
                    queue.put_nowait(offer)
            finally:
                queue.put_nowait(_done)

        feed_task = asyncio.create_task(_feed(), name=f"live-bars-feed-{live.instance_id}")
        last_hb = 0.0
        loop = asyncio.get_running_loop()
        try:
            while True:
                item = await queue.get()
                if item is _done:
                    return
                if isinstance(item, LateSourceDrop):
                    await self._record_late_source_drop(live, item)
                    continue
                if isinstance(item, BarSelection):
                    await self._process_live_bar(runtime, live, bus, item)
                now = loop.time()
                if now - last_hb > 10:
                    last_hb = now
                    await heartbeat(live.instance_id)
        finally:
            feed_task.cancel()
            for task in list(grace_tasks):
                task.cancel()
            await asyncio.gather(feed_task, *grace_tasks, return_exceptions=True)
            if self._live_bar_selectors.get(live.instance_id) is selector:
                self._live_bar_selectors.pop(live.instance_id, None)

    async def _consume_sim_bars(
        self,
        runtime: LiveRuntime,
        live: LiveInstance,
        bus: MessageBus,
        allowed: set[str],
    ) -> None:
        """SIM：只消费 TQ final（不选源、不感知 CTP 频道）。"""
        last_hb = 0.0
        loop = asyncio.get_running_loop()
        channels = live_bar_channels(live, is_live=False)
        async for channel, raw in bus.subscribe(*channels):
            if channel.startswith(f"{CTP_SOURCE_CHANNEL_PREFIX}."):
                continue
            bar = _parse_live_bar(raw, allowed)
            if bar is None:
                continue
            await self._process_live_bar(
                runtime,
                live,
                bus,
                BarSelection(bar=bar, source=BAR_SOURCE_TQ),
            )
            now = loop.time()
            if now - last_hb > 10:
                last_hb = now
                await heartbeat(live.instance_id)

    async def _record_late_source_drop(self, live: LiveInstance, drop: LateSourceDrop) -> None:
        """迟到 CTP 源只观测：不重评、不改已落库 intent。"""
        payload = {
            "instance_id": live.instance_id,
            "account_id": live.account_id,
            "environment": live.environment,
            "event": "BAR_LATE_SOURCE_DROPPED",
            "symbol": drop.bar.symbol,
            "contract": drop.bar.contract,
            "bar_ts": drop.bar.ts.isoformat(),
            "timeframe": _TF_BY_MINUTES.get(drop.bar.interval_minutes),
            "late_source": drop.source,
            "selected_source": drop.selected_source,
        }
        with contextlib.suppress(Exception):
            await record_audit(AUDIT_BAR_LATE_SOURCE, "system", payload)
        with contextlib.suppress(Exception):
            await log_message(
                live.instance_id,
                f"bar 迟到源丢弃：{drop.bar.symbol} {drop.bar.ts:%H:%M} "
                f"{drop.source}（已用 {drop.selected_source} 决策）",
                "WARNING",
            )

    async def _process_live_bar(
        self,
        runtime: LiveRuntime,
        live: LiveInstance,
        bus: MessageBus,
        selection: BarSelection,
    ) -> None:
        """单根已选源 final bar：执行窗口 → 信号评估 → 落库 → 报单。"""
        bar = selection.bar
        source = selection.source
        timeframe = _TF_BY_MINUTES.get(bar.interval_minutes)
        if timeframe is None:
            return
        if live.universe is not None:
            accepts = getattr(runtime, "accepts_symbol", None)
            if callable(accepts) and not accepts(bar.symbol):
                # 已释放 exit-only 的迟到 bar：原地丢弃输入（不重启、不影响其他符号）。
                return
            ensure_boundary = getattr(self, "_ensure_universe_boundary", None)
            if callable(ensure_boundary):
                # 只有 DB apply 成功才标记已应用；失败保留 due，下一根 bar/协调器重试。
                await ensure_boundary(runtime, live, bar)
            prepare = getattr(runtime, "prepare_universe_bar", None)
            if callable(prepare):
                # bar 所属交易日门禁：E 首根前切换状态并取消被拒品种 PENDING OPEN。
                prepare(bar)
        close_ts = bar.ts + timedelta(minutes=bar.interval_minutes)
        # 来源只用于标注 intent/观测，不改变执行价格（执行仍走 CTP 报价）。
        runtime.note_bar_source(bar, source)
        blocked_changed = False
        if live.environment == "LIVE" and runtime.set_bar_source_blocked(bar.symbol, None, ts=close_ts):
            blocked_changed = True
        intents_before = [
            (intent.intent_key, intent.status, intent.ttl_remaining, intent.cancel_requested_at, intent.order_ids)
            for intent in runtime.intents
        ]
        runtime.advance_to(close_ts)
        # 路 A（Q3③）：换月交易日首根 bar 到达时平移已注册指标窗口（空仓
        # 照做，与 roll_executor/门控无关）；必须在 register_bar 之前，触发
        # 根本身不平移（其交易日 >= 事件交易日）。
        await self._apply_live_roll_shift(runtime, live, bar)
        accepted = runtime.register_bar(bar)
        if not accepted:
            if blocked_changed:
                await self._flush_live(runtime, live)
            return
        handed: tuple[LiveIntent, ...] = ()
        tick_changed = False
        if timeframe == live.execution_timeframe:
            # B-02 P2b：执行 bar 开始先扣已挂 resting 的 TTL；归零只标撤单请求，
            # 不把 EXECUTING 伪造成 CANCELLED。PENDING/首次提交当 bar 不扣。
            tick = getattr(runtime, "tick_resting", None)
            if callable(tick):
                tick_changed = bool(tick(bar.symbol, bar.ts))
            # 换月期间（ownership.rolling_plan_id 非空）拒绝该
            # 品种的 OPEN/CLOSE，避免与移仓腿重复开/平（INV-ROLL-10）。
            await self._refresh_roll_gate(runtime, live)
            # LIVE 执行窗口前先过行情/交易会话门禁；不可用时
            # runtime 取消 PENDING OPEN（CLOSE 保留），恢复后下一根重评。
            blocked_changed = (await self._apply_live_execution_gate(runtime, live, bar, bus=bus)) or blocked_changed
            # 执行窗口必须先于同 close_ts 的信号评估（backtest 同排序）。
            handed = runtime.execution_window(bar)
        rule_ids = runtime.rules_for_timeframe(timeframe)
        for rule_id in rule_ids:
            # C3：CODE 在 bwrap worker 内执行；IR 同方法内同步求值。
            await runtime.evaluate_signal_bar(bar, rule_id)
        intents_after = [
            (intent.intent_key, intent.status, intent.ttl_remaining, intent.cancel_requested_at, intent.order_ids)
            for intent in runtime.intents
        ]
        skipped: set[str] = set()
        if handed or rule_ids or intents_after != intents_before or blocked_changed or tick_changed:
            skipped = await self._flush_live(runtime, live)
        if handed:
            # CTP-C：TQ 回退 bar 只决定信号/时点，普通开仓的执行价格必须取
            # 本账号 CTP 报价；取不到即 fail-closed，取消本轮执行（不发 TQ 价单）。
            limit_price = Decimal(bar.open)
            if live.environment == "LIVE" and source == BAR_SOURCE_TQ_FALLBACK:
                ctp_price = await live_execution_price(
                    environment=live.environment,
                    account_id=live.account_id,
                    symbol=bar.symbol,
                    contract=bar.contract,
                    bus=bus,
                )
                if ctp_price is None:
                    now = datetime.now()
                    kept_close = 0
                    for intent in handed:
                        if intent.action == "CLOSE":
                            # 平仓/保护性减仓不得因 TQ 回退价不可用被取消：
                            # 保留 intent（不发 TQ 价单），等待下一根执行
                            # bar / 恢复后的 CTP 报价；保护单不受影响。
                            kept_close += 1
                            continue
                        runtime.cancel_execution(intent.intent_key, BLOCK_QUOTE_UNAVAILABLE, ts=now)
                    await self._flush_live(runtime, live)
                    await self._apply_resting_cancels(runtime, live)
                    with contextlib.suppress(Exception):
                        await log_message(
                            live.instance_id,
                            f"{bar.symbol}: TQ 回退 bar 但本账号 CTP 报价不可用，"
                            f"取消本批 OPEN 执行（保留 CLOSE {kept_close} 笔，"
                            "不用 TQ 价格报单）",
                            "WARNING",
                        )
                    return
                limit_price = ctp_price
            await self._ensure_account_unchanged(live.instance_id, live.owner_id, live.account_id)
            await self._publish_live_intents(runtime, live, handed, limit_price, skipped=skipped)
        await self._apply_resting_cancels(runtime, live)

    def _load_live_roll_book(self) -> RollBook | None:
        """加载换月事件文件（进程内缓存一次；Q4：唯一事实源，因子不持久化）。"""
        if self._live_roll_book_loaded:
            return self._live_roll_book
        self._live_roll_book_loaded = True
        try:
            self._live_roll_book = RollBook.load_default(DATA_ROOT)
        except ValidationError as exc:
            # fail-closed（Q4）：不平移 + WARNING，绝不静默装作已复权。
            logger.warning("换月事件文件不可用，实盘指标序列不做复权平移: %s", exc)
            self._live_roll_book = None
        return self._live_roll_book

    def _prepare_live_roll_adjustment(self, live: LiveInstance, history: dict[tuple[str, str], list[Bar]]) -> None:
        """seed 前对历史窗口做精确后复权，并为每品种建增量平移器（路 A Q3③）。

        - seed 段只应用「事件交易日 <= seed 最新交易日」的事件（per-bar 精确，
          与回测 ``adjust_bars`` 逐位一致，INV-ADJ-3）；更晚的事件延迟到
          ``_apply_live_roll_shift`` 触发时对整个窗口平移（seed 段 + live 段
          同时平移，序列保持连续）；
        - 事件文件缺失/品种无事件/日历不可用 → 不平移 + WARNING（Q4
          fail-closed），空仓与否无关。
        """
        self._live_roll_adjusters.pop(live.instance_id, None)
        book = self._load_live_roll_book()
        if book is None:
            return
        adjusters: dict[str, LiveRollAdjuster] = {}
        for symbol in live.symbols:
            events = book.events(symbol)
            if not events:
                logger.warning(
                    "实例 %s 品种 %s 无换月事件数据，指标序列不做复权（fail-closed）",
                    live.instance_id,
                    symbol,
                )
                continue
            try:
                adjuster = LiveRollAdjuster(symbol, events)
            except TradingCalendarError as exc:
                logger.warning(
                    "实例 %s 品种 %s 换月事件交易日判定失败，不做复权: %s",
                    live.instance_id,
                    symbol,
                    exc,
                )
                continue
            newest_td: date | None = None
            calendar_ok = True
            for key, bars in history.items():
                if key[0] != symbol or not bars:
                    continue
                try:
                    td = trading_day_of(bars[-1].ts)
                except TradingCalendarError as exc:
                    logger.warning(
                        "实例 %s 品种 %s 交易日历不可用，seed 不复权（fail-closed）: %s",
                        live.instance_id,
                        symbol,
                        exc,
                    )
                    calendar_ok = False
                    break
                if newest_td is None or td > newest_td:
                    newest_td = td
            if not calendar_ok:
                continue
            if newest_td is not None:
                try:
                    scoped_events = [event for event in events if trading_day_of(event.ts) <= newest_td]
                except TradingCalendarError as exc:
                    logger.warning(
                        "实例 %s 品种 %s 换月事件交易日判定失败，不做复权: %s",
                        live.instance_id,
                        symbol,
                        exc,
                    )
                    continue
                scoped = RollBook({symbol: scoped_events}, source_present=True)
                for key in list(history):
                    if key[0] != symbol:
                        continue
                    history[key] = scoped.adjust_bars(history[key])
            adjuster.mark_seeded(newest_td)
            adjusters[symbol] = adjuster
        if adjusters:
            self._live_roll_adjusters[live.instance_id] = adjusters

    async def _apply_live_roll_shift(self, runtime: LiveRuntime, live: LiveInstance, bar: Bar) -> None:
        """换月交易日的首根 bar 到达时，平移该品种已注册指标窗口（路 A Q3③）。

        与 ``_refresh_roll_gate`` 同级但**独立**：空仓照做，roll_executor
        完成与否不影响（设计 §1 Q3：不用 roll_executor/门控做触发源）。
        平移在 ``register_bar`` 之前执行，触发根本身不平移（其交易日 >=
        事件交易日，INV-ADJ-2）。日历不可用跳过并 WARNING（fail-closed：
        宁可不平移也不误移）。
        """
        adjuster = self._live_roll_adjusters.get(live.instance_id, {}).get(bar.symbol)
        if adjuster is None:
            return
        try:
            bar_td = trading_day_of(bar.ts)
        except TradingCalendarError as exc:
            logger.warning(
                "实例 %s 品种 %s 交易日历不可用，跳过本次复权平移判定: %s",
                live.instance_id,
                bar.symbol,
                exc,
            )
            return
        for event, kwargs in adjuster.on_bar_trading_day(bar_td):
            offset = kwargs.get("offset")
            factor = kwargs.get("factor")
            shifted = runtime.shift_symbol_history(bar.symbol, offset=offset, factor=factor)
            detail = (
                f"指标窗口后复权平移 {bar.symbol} "
                f"{event.old_contract}->{event.new_contract} "
                f"gap={event.gap} bars={shifted}（空仓照做，与 roll_executor 无关）"
            )
            logger.info("%s %s", live.instance_id, detail)
            with contextlib.suppress(Exception):
                await log_message(live.instance_id, detail, "INFO")
            with contextlib.suppress(Exception):
                await record_audit(
                    "strategy.roll_series_shifted",
                    "system",
                    {
                        "instance_id": live.instance_id,
                        "symbol": bar.symbol,
                        "event_ts": event.ts.isoformat(),
                        "old_contract": event.old_contract,
                        "new_contract": event.new_contract,
                        "gap": str(event.gap),
                        "shifted_bars": shifted,
                        "mode": adjuster.mode,
                    },
                )
