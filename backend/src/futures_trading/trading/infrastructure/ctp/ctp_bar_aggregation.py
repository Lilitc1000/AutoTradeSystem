"""CTP tick → 1m / 多周期 bar 聚合与源频道发布（CTP-A，2026-11-22）。

边界（``docs/features/system-trading.md``「CTP bar / 策略选源 / 保护单回退」、``docs/features/inventory.md`` §8.8）：

- 输入是 ``md_gateway`` 每账号 CTP tick（naive 北京时间；``volume`` 是当日
  累计量、``open_interest`` 是存量），按**合约**维护 1m 聚合器，换月不混桶；
- 1m 由 ``BarAggregator`` 聚合；3m/5m/15m/30m/60m/4h/day **只由守卫通过的
  1m final** 经 ``MultiIntervalAggregator`` 派生，时段/午休/夜盘/交易日归属
  全部复用 ``bar_aggregation``，本模块不另造规则；派生聚合器**按合约独立**，
  换月/多合约同分钟 1m final 不得进入同一大周期桶（否则 contract/OHLCV 混源）；
- 只发布 ``md.bar.ctp.{symbol}`` 源频道，**不发布 canonical ``md.bar``、
  不写 Parquet、不写 ``md:last``/TQ 键**（canonical 仍由 tq_stream 唯一发布，
  CTP-B 才接仲裁）；
- payload 必须披露账号来源：``environment``（LIVE/SIM/UNKNOWN，来自
  ``trade_accounts.environment``）、``ctp_profile``（STANDARD/SIMNOW_7X24）、
  ``simulated``（仅显式 SIM 为 True）与 ``canonical_eligible``。**只有 LIVE
  且合约是当前引用（动态订阅集合）时才可能是 canonical 候选**；SIM/UNKNOWN
  一律 ``canonical_eligible=false``，只允许测试/验收消费源频道（禁止写正式
  Parquet，不新增表）；
- 1m final 守卫：桶内首 tick 晚于桶起点 ``CTP_BAR_FIRST_TICK_GRACE_SECONDS``、
  相邻 tick 间隔超 ``CTP_BAR_MAX_GAP_SECONDS``、非基准 tick 覆盖不足
  ``MIN_TICK_COVERAGE`` → ``partial=True, final=False``：只发源频道，不派生；
- 无 tick 的分钟**不伪造 OHLC**（与 TQ 聚合同口径），跨交易分钟的缺口登记
  ``CtpBarGap``（data_gap），不生成假 bar；
- 断线/重连必须 ``reset()``：上一会话的未完成桶不得带入新会话；
- MD 健康键 ``{prefix}:md:ctp:health:{account_id}``（TTL 30s）：
  ``session_up/md_ready/epoch/last_tick_ts/first_tick_ok/max_gap_ms/
  subscribed/canonical_eligible/reason``。``md_ready`` 按设计 §8.1 的
  **120s tick age** 判定（与 bar 连续性 30s 的 ``max_gap_ms`` 观测分开）。

本模块不做 IO 副作用以外的决策：发布通过注入的 ``publish``，健康写入通过
注入的 Redis client；纯聚合方法（``feed_tick``/``flush_due``/``health_payload``）
同步可测。
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any

from ....common.account_environment import ENVIRONMENT_LIVE, ENVIRONMENT_SIM, normalize_environment
from ....common.market_data_dto import Bar, Tick
from ....common.settings import settings
from ..market_data.bar_aggregation import (
    AGG_INTERVALS,
    GapInfo,
    MultiIntervalAggregator,
    bucket_final_at,
    bucket_start,
    expected_minutes,
    interval_name,
)
from ..market_data.bar_aggregator import MIN_TICK_COVERAGE, BarAggregator
from .ctp_session_profile import ctp_session_profile_or_default

logger = logging.getLogger(__name__)

CTP_BAR_SOURCE = "ctp"
# 1m 桶内首 tick 允许的迟到（首 tick 晚于桶起点即 volume 差值少算，只能 partial）
CTP_BAR_FIRST_TICK_GRACE_SECONDS = 5
# 1m 桶内相邻 tick 最大间隔；超限说明该分钟覆盖不可信，只能 partial
CTP_BAR_MAX_GAP_SECONDS = 30
CTP_BAR_CHANNEL_PREFIX = "md.bar.ctp"
MD_CTP_HEALTH_TTL_SECONDS = 30
# MD 健康 tick age 上限（设计 §8.1：沿用 PROTECTIVE_CTP_TICK_MAX_AGE_SECONDS=120s）。
# 只决定 md_ready；bar 连续性的 30s（max_gap_ms）是独立观测，不得混用。
MD_CTP_HEALTH_TICK_MAX_AGE_SECONDS = 120
# 健康刷新/段末 flush 节拍；1s 与 tq_stream 慢路径同量级
_BAR_FLUSH_INTERVAL_SECONDS = 1.0
_HEALTH_INTERVAL_SECONDS = 2.0


@dataclass(frozen=True)
class CtpBarEvent:
    """一条待发布的 CTP bar（source 恒为 ``ctp``，账户/合约由发布层补齐）。"""

    bar: Bar
    contract: str
    partial_reason: str = ""


@dataclass(frozen=True)
class CtpBarGap:
    """CTP 1m 聚合观测到的分钟缺口（data_gap，不生成假 bar）。"""

    symbol: str
    contract: str
    gap_start: datetime
    gap_end: datetime
    missing_minutes: int


class CtpMinuteAggregator:
    """单合约 1m 聚合 + 守卫（内部复用 ``BarAggregator`` 的 OHLCV/OI 口径）。"""

    def __init__(
        self,
        symbol: str,
        contract: str,
        *,
        first_tick_grace_seconds: int = CTP_BAR_FIRST_TICK_GRACE_SECONDS,
        max_gap_seconds: int = CTP_BAR_MAX_GAP_SECONDS,
        min_coverage: int = MIN_TICK_COVERAGE,
    ) -> None:
        if not contract:
            raise ValueError("CTP 1m 聚合必须带合约（禁止空 contract）")
        self.symbol = symbol
        self.contract = contract
        self._first_tick_grace = timedelta(seconds=max(0, int(first_tick_grace_seconds)))
        self._max_gap = timedelta(seconds=max(0, int(max_gap_seconds)))
        self._min_coverage = max(1, int(min_coverage))
        self._agg = BarAggregator(symbol, 1)
        self._bucket: datetime | None = None
        self._first_ts: datetime | None = None
        self._last_ts: datetime | None = None
        self._bucket_gap = timedelta(0)
        self._ticks = 0
        self._last_closed: datetime | None = None
        self._gaps: list[CtpBarGap] = []

    # ---- 输入 ----

    def on_tick(self, tick: Tick) -> CtpBarEvent | None:
        """喂一笔 tick；跨分钟时返回上一分钟闭合事件（final 或 partial）。"""
        bucket = bucket_start(tick.ts, 1)
        if self._last_closed is not None and bucket <= self._last_closed:
            # 迟到/乱序 tick：已发布桶不重开，避免同 ts 二次 final
            return None
        if (self._bucket is None or bucket != self._bucket) and bucket not in expected_minutes(
            self.symbol, bucket, bucket + timedelta(minutes=1)
        ):
            # 集合竞价/小节休息等非交易分钟：不进 1m 聚合（与 TQ 1m 同口径）。
            # 只在桶切换时判定，同一分钟内的后续 tick 不重复枚举 session。
            return None
        closed: CtpBarEvent | None = None
        if self._bucket is None:
            self._begin(bucket, tick.ts)
        elif bucket != self._bucket:
            previous = self._bucket
            closed = self._close()
            self._record_gap(previous, bucket)
            self._begin(bucket, tick.ts)
        else:
            gap = tick.ts - (self._last_ts or tick.ts)
            if gap > self._bucket_gap:
                self._bucket_gap = gap
            self._last_ts = tick.ts
        self._agg.on_tick(tick)
        self._ticks += 1
        return closed

    def flush_due(self, now: datetime) -> CtpBarEvent | None:
        """段末（午休/收盘/夜盘）无后续 tick 时主动闭合当前 1m 桶。"""
        if self._bucket is None:
            return None
        final_at = bucket_final_at(self.symbol, self._bucket, 1)
        if final_at is None or now < final_at:
            return None
        return self._close()

    def forming(self) -> CtpBarEvent | None:
        """当前分钟 forming（final=False），内容未变化由上层去重。"""
        if self._bucket is None:
            return None
        bar = self._agg.snapshot()
        if bar is None or bar.ts != self._bucket:
            return None
        return CtpBarEvent(
            bar=replace(bar, contract=self.contract, final=False, partial=False),
            contract=self.contract,
        )

    def pop_gaps(self) -> list[CtpBarGap]:
        gaps, self._gaps = self._gaps, []
        return gaps

    def open_bucket(self) -> datetime | None:
        """当前未闭合的 1m 桶起点（重连重置/观测用）。"""
        return self._bucket

    # ---- 内部 ----

    def _begin(self, bucket: datetime, ts: datetime) -> None:
        self._bucket = bucket
        self._first_ts = ts
        self._last_ts = ts
        self._bucket_gap = timedelta(0)
        self._ticks = 0

    def _close(self) -> CtpBarEvent | None:
        bucket = self._bucket
        if bucket is None:
            return None
        bar = self._agg.flush()
        if bar is None or bar.ts != bucket:
            return None
        reasons: list[str] = []
        if self._ticks < self._min_coverage:
            reasons.append("coverage")
        if self._first_ts is None or (self._first_ts - bucket) > self._first_tick_grace:
            reasons.append("first_tick")
        if self._bucket_gap > self._max_gap:
            reasons.append("gap")
        final = not reasons
        self._last_closed = bucket
        self._bucket = None
        return CtpBarEvent(
            bar=replace(bar, contract=self.contract, final=final, partial=not final),
            contract=self.contract,
            partial_reason=",".join(reasons),
        )

    def _record_gap(self, previous: datetime, current: datetime) -> None:
        """两段实际 tick 之间应有但未收到的交易分钟计入 data_gap。"""
        missing = expected_minutes(self.symbol, previous + timedelta(minutes=1), current)
        if not missing:
            return
        self._gaps.append(
            CtpBarGap(
                symbol=self.symbol,
                contract=self.contract,
                gap_start=min(missing),
                gap_end=current,
                missing_minutes=len(missing),
            )
        )


class CtpSymbolBarAggregator:
    """单账号单品种：多合约 1m 聚合 + 1m final 派生多周期（不落盘）。"""

    def __init__(
        self,
        symbol: str,
        *,
        intervals: dict[str, int] | None = None,
        first_tick_grace_seconds: int = CTP_BAR_FIRST_TICK_GRACE_SECONDS,
        max_gap_seconds: int = CTP_BAR_MAX_GAP_SECONDS,
    ) -> None:
        self.symbol = symbol
        self._intervals = dict(intervals or AGG_INTERVALS)
        self._first_tick_grace = int(first_tick_grace_seconds)
        self._max_gap_seconds = int(max_gap_seconds)
        self._minutes: dict[str, CtpMinuteAggregator] = {}
        # 派生周期按合约独立：不同合约的 1m final 同分钟不得进入同一大周期桶
        # （换月/多合约并行时共用聚合器会混 contract/OHLCV，P0 2026-11-22）。
        self._derived: dict[str, MultiIntervalAggregator] = {}
        self._forming_sig: dict[tuple[str, datetime], tuple[Any, ...]] = {}
        self._gaps: list[CtpBarGap] = []
        self._derived_gaps: list[GapInfo] = []

    # ---- 输入 ----

    def feed_tick(
        self, tick: Tick, contract: str, *, now: datetime | None = None
    ) -> list[CtpBarEvent]:
        """喂 tick，返回需要发布的 1m/派生 bar 事件（升序、已去重）。"""
        minute = self._minutes.get(contract)
        if minute is None:
            minute = CtpMinuteAggregator(
                self.symbol,
                contract,
                first_tick_grace_seconds=self._first_tick_grace,
                max_gap_seconds=self._max_gap_seconds,
            )
            self._minutes[contract] = minute
        events: list[CtpBarEvent] = []
        closed = minute.on_tick(tick)
        if closed is not None:
            events.append(closed)
            events.extend(self._derive(closed, now=now))
        forming = minute.forming()
        if forming is not None and self._publish_forming(forming):
            events.append(forming)
            events.extend(self._derive_forming(forming))
        self._collect_gaps()
        return events

    def flush_due(self, now: datetime) -> list[CtpBarEvent]:
        """段末闭合所有合约的当前 1m 桶并派生（无 tick 驱动时使用）。"""
        events: list[CtpBarEvent] = []
        for minute in self._minutes.values():
            closed = minute.flush_due(now)
            if closed is None:
                continue
            events.append(closed)
            events.extend(self._derive(closed, now=now))
        self._collect_gaps()
        return events

    # ---- 观测/重置 ----

    def pop_gaps(self) -> list[CtpBarGap]:
        gaps, self._gaps = self._gaps, []
        return gaps

    def pop_derived_gaps(self) -> list[GapInfo]:
        gaps, self._derived_gaps = self._derived_gaps, []
        return gaps

    def pending_buckets(self) -> list[tuple[str, datetime]]:
        buckets: set[tuple[str, datetime]] = set()
        for derived in self._derived.values():
            buckets.update(derived.pending_buckets())
        return sorted(buckets, key=lambda item: item[1])

    def open_minute_buckets(self) -> list[tuple[str, datetime]]:
        """未闭合的 1m 桶（如断线时刻的当前分钟），用于重置断言/观测。"""
        opened: list[tuple[str, datetime]] = []
        for minute in self._minutes.values():
            bucket = minute.open_bucket()
            if bucket is not None:
                opened.append((minute.contract, bucket))
        return opened

    def reset(self) -> None:
        """断线/重连：丢弃全部未完成桶与派生状态，不发布残缺 bar。"""
        self._minutes.clear()
        self._forming_sig.clear()
        self._gaps.clear()
        self._derived_gaps.clear()
        self._derived.clear()

    # ---- 内部 ----

    def _derived_for(self, contract: str) -> MultiIntervalAggregator:
        """取该合约的派生聚合器；合约之间水位/桶完全隔离。"""
        derived = self._derived.get(contract)
        if derived is None:
            derived = MultiIntervalAggregator(self.symbol, self._intervals)
            self._derived[contract] = derived
        return derived

    def _derive(self, event: CtpBarEvent, *, now: datetime | None) -> list[CtpBarEvent]:
        # 守卫失败的 1m 只是 partial 展示，不得进入大周期 final 聚合
        if event.bar.final is not True or event.bar.partial:
            return []
        # 入桶前再校验合约一致：不一致说明上游混约，只允许 partial，不得出 final
        if event.bar.contract and event.bar.contract != event.contract:
            logger.warning(
                "CTP 1m final 合约不一致（bar=%s event=%s），跳过派生",
                event.bar.contract,
                event.contract,
            )
            return []
        return [
            CtpBarEvent(bar=bar, contract=bar.contract or event.contract)
            for bar in self._derived_for(event.contract).on_final(event.bar, now=now)
        ]

    def _derive_forming(self, event: CtpBarEvent) -> list[CtpBarEvent]:
        return [
            CtpBarEvent(bar=bar, contract=bar.contract or event.contract)
            for bar in self._derived_for(event.contract).on_forming(event.bar)
        ]

    def _publish_forming(self, event: CtpBarEvent) -> bool:
        key = (event.contract, event.bar.ts)
        signature = (
            event.bar.ts,
            event.bar.open,
            event.bar.high,
            event.bar.low,
            event.bar.close,
            event.bar.volume,
            event.bar.open_interest,
        )
        if self._forming_sig.get(key) == signature:
            return False
        self._forming_sig[key] = signature
        if len(self._forming_sig) > 512:
            self._forming_sig = {key: signature}
        return True

    def _collect_gaps(self) -> None:
        for minute in self._minutes.values():
            self._gaps.extend(minute.pop_gaps())
        for derived in self._derived.values():
            self._derived_gaps.extend(derived.pop_gaps())


class CtpBarPipeline:
    """每账号 CTP bar 管道：聚合 → ``md.bar.ctp.{symbol}`` + MD 健康键。"""

    def __init__(
        self,
        *,
        account_id: int,
        publish: Callable[[str, dict[str, Any]], Awaitable[None]],
        redis_client: Any | None = None,
        prefix: str = settings.redis_key_prefix,
        subscribed_provider: Callable[[], Sequence[str]] | None = None,
        epoch_provider: Callable[[], int] | None = None,
        now: Callable[[], datetime] | None = None,
        environment: object = "UNKNOWN",
        ctp_profile: object = "STANDARD",
        intervals: dict[str, int] | None = None,
        first_tick_grace_seconds: int = CTP_BAR_FIRST_TICK_GRACE_SECONDS,
        max_tick_gap_seconds: int = CTP_BAR_MAX_GAP_SECONDS,
        first_tick_timeout_seconds: int | None = None,
        health_ttl_seconds: int = MD_CTP_HEALTH_TTL_SECONDS,
        flush_interval_seconds: float = _BAR_FLUSH_INTERVAL_SECONDS,
        health_interval_seconds: float = _HEALTH_INTERVAL_SECONDS,
    ) -> None:
        if isinstance(account_id, bool) or int(account_id) <= 0:
            raise ValueError(f"CTP bar 管道必须带合法 account_id，收到 {account_id!r}")
        self._account_id = int(account_id)
        # 账号环境/服务窗口随账号配置下发；缺失或非法按 UNKNOWN（canonical 一律
        # 拒绝），不得按账号名/前置猜测——SIM 行情只能用于测试/调试。
        self._environment = normalize_environment(environment)
        self._ctp_profile = ctp_session_profile_or_default(ctp_profile).value
        self._simulated = self._environment == ENVIRONMENT_SIM
        self._publish = publish
        self._redis = redis_client
        self._prefix = prefix
        self._subscribed_provider = subscribed_provider
        self._epoch_provider = epoch_provider
        self._now = now or datetime.now
        self._intervals = dict(intervals or AGG_INTERVALS)
        self._first_tick_grace = int(first_tick_grace_seconds)
        self._max_tick_gap = int(max_tick_gap_seconds)
        self._first_tick_timeout = timedelta(
            seconds=(
                int(first_tick_timeout_seconds)
                if first_tick_timeout_seconds is not None
                else int(settings.md_ctp_first_tick_timeout_seconds)
            )
        )
        self._health_ttl = max(1, int(health_ttl_seconds))
        self._flush_interval = max(0.05, float(flush_interval_seconds))
        self._health_interval = max(0.05, float(health_interval_seconds))
        self._ready_tick_age = max(1, int(MD_CTP_HEALTH_TICK_MAX_AGE_SECONDS))
        self._aggregators: dict[str, CtpSymbolBarAggregator] = {}
        self._gaps: list[CtpBarGap] = []
        self._derived_gaps: list[GapInfo] = []
        # 健康状态：四个独立事实（会话/首 tick/最近 tick/订阅）不互相推断
        self._session_up = False
        self._session_up_at: datetime | None = None
        self._first_tick_ok = False
        self._last_tick_ts: datetime | None = None
        self._last_tick_wall: datetime | None = None
        self._reason = "starting"
        self._last_health_write: datetime | None = None

    # ---- 发布 ----

    async def on_tick(self, contract: str, tick: Tick) -> None:
        """``CtpMarketData`` 的 tick 观察者入口（工厂内注入）。"""
        events = self.feed_tick(tick, contract)
        await self._publish_events(events)

    def feed_tick(
        self, tick: Tick, contract: str, *, now: datetime | None = None
    ) -> list[tuple[str, dict[str, Any]]]:
        """同步聚合 + 更新健康状态，返回 ``(channel, payload)`` 列表（可测）。"""
        moment = now or self._now()
        self._last_tick_ts = tick.ts
        self._last_tick_wall = moment
        if not self._first_tick_ok:
            self._first_tick_ok = True
        self._reason = "ok"
        aggregator = self._aggregators.get(tick.symbol)
        if aggregator is None:
            aggregator = CtpSymbolBarAggregator(
                tick.symbol,
                intervals=self._intervals,
                first_tick_grace_seconds=self._first_tick_grace,
                max_gap_seconds=self._max_tick_gap,
            )
            self._aggregators[tick.symbol] = aggregator
        events = self._payloads(aggregator.feed_tick(tick, contract, now=moment))
        self._collect_gaps()
        return events

    async def flush_due(self, *, now: datetime | None = None) -> None:
        """段末主动闭合 1m 尾根并发布派生 final（无 tick 时由 run 循环驱动）。"""
        moment = now or self._now()
        events: list[tuple[str, dict[str, Any]]] = []
        for aggregator in self._aggregators.values():
            events.extend(self._payloads(aggregator.flush_due(moment)))
        self._collect_gaps()
        await self._publish_events(events)

    # ---- 会话与重置 ----

    def mark_session(self, state: str, *, now: datetime | None = None) -> None:
        """会话 up/down：down 立即重置聚合，重连不继承上一会话的未完成桶。"""
        moment = now or self._now()
        if state == "down":
            self._session_up = False
            self._session_up_at = None
            self._first_tick_ok = False
            # P1：down 后不得保留上一会话的 tick 时间（健康读端会用 age 判定）
            self._last_tick_ts = None
            self._last_tick_wall = None
            self._reason = "session_down"
            self.reset()
            return
        self._session_up = True
        self._session_up_at = moment
        self._first_tick_ok = False
        self._last_tick_ts = None
        self._last_tick_wall = None
        self._reason = "waiting_first_tick"

    def reset(self) -> None:
        self._aggregators.clear()
        self._gaps.clear()
        self._derived_gaps.clear()

    # ---- 健康 ----

    def _epoch(self) -> int:
        """当前 CTP MD 会话代次；读取失败按 0（健康快照不得中断）。"""
        if self._epoch_provider is None:
            return 0
        try:
            return int(self._epoch_provider())
        except Exception as exc:  # noqa: BLE001 - 健康字段降级，不影响 bar/会话
            logger.debug("读取 CTP MD epoch 失败：%s", exc)
            return 0

    def health_payload(self, *, now: datetime | None = None) -> dict[str, Any]:
        """MD 健康键内容（与 TD/QuoteSnapshotReader 独立，不互相推断）。

        ``md_ready`` 只按设计 §8.1 的 tick age（120s）判定；bar 连续性
        （30s，``max_gap_ms``）是聚合质量观测，不参与 ready 判定。
        ``canonical_eligible`` 表示该账号**显式为 LIVE**、有真实 tick 且有
        引用合约订阅，可作为 canonical 仲裁候选源；SIM/UNKNOWN 恒 False
        （仿真行情只能测试/调试）。
        """
        moment = now or self._now()
        subscribed = self._subscriptions()
        age_ms = 0
        if self._last_tick_wall is not None:
            age_ms = max(0, int((moment - self._last_tick_wall).total_seconds() * 1000))
        if not self._session_up:
            ready = False
            reason = self._reason if self._reason != "ok" else "session_down"
        elif not subscribed:
            ready = False
            reason = "no_subscription"
        elif not self._first_tick_ok:
            ready = False
            if (
                self._session_up_at is not None
                and moment - self._session_up_at > self._first_tick_timeout
            ):
                reason = "first_tick_timeout"
            else:
                reason = "waiting_first_tick"
        elif age_ms > self._ready_tick_age * 1000:
            ready = False
            reason = "tick_stale"
        else:
            ready = True
            reason = "ok"
        return {
            "account_id": self._account_id,
            "environment": self._environment,
            "ctp_profile": self._ctp_profile,
            "simulated": self._simulated,
            "session_up": self._session_up,
            "md_ready": ready,
            "epoch": self._epoch(),
            "last_tick_ts": (
                self._last_tick_ts.isoformat() if self._last_tick_ts is not None else None
            ),
            "first_tick_ok": self._first_tick_ok,
            "max_gap_ms": age_ms,
            "subscribed": subscribed,
            "canonical_eligible": bool(
                self._environment == ENVIRONMENT_LIVE
                and self._session_up
                and self._first_tick_ok
                and subscribed
            ),
            "reason": reason,
            "updated_at": moment.isoformat(),
        }

    def health_key(self) -> str:
        if self._prefix:
            return f"{self._prefix}:md:ctp:health:{self._account_id}"
        return f"md:ctp:health:{self._account_id}"

    # ---- 环境/合约门禁 ----

    def _subscriptions(self) -> list[str]:
        """当前动态订阅（引用合约）集合；未注入时为空（fail-closed）。"""
        if self._subscribed_provider is None:
            return []
        return [str(item) for item in self._subscribed_provider() or ()]

    def _canonical_eligible(self, contract: str) -> bool:
        """该 bar 是否可作为 canonical 候选：仅 LIVE + 当前引用合约。

        SIM/UNKNOWN 一律 False（仿真行情不得进入正式历史）；引用集合不可得
        或合约未订阅也按 False，不能靠“看起来像主力”放行。
        """
        if self._environment != ENVIRONMENT_LIVE:
            return False
        wanted = str(contract or "").strip().lower()
        if not wanted:
            return False
        return wanted in {
            str(item).strip().lower() for item in self._subscriptions() if str(item).strip()
        }
    async def write_health(self, *, now: datetime | None = None) -> None:
        if self._redis is None:
            return
        payload = self.health_payload(now=now)
        await self._redis.set(
            self.health_key(), json.dumps(payload, ensure_ascii=False), ex=self._health_ttl
        )
        self._last_health_write = now or self._now()

    # ---- 观测 ----

    def pop_gaps(self) -> list[CtpBarGap]:
        gaps, self._gaps = self._gaps, []
        return gaps

    def pop_derived_gaps(self) -> list[GapInfo]:
        gaps, self._derived_gaps = self._derived_gaps, []
        return gaps

    def pending_buckets(self) -> list[tuple[str, datetime]]:
        buckets: list[tuple[str, datetime]] = []
        for aggregator in self._aggregators.values():
            buckets.extend(aggregator.pending_buckets())
        return buckets

    def open_minute_buckets(self) -> list[tuple[str, datetime]]:
        buckets: list[tuple[str, datetime]] = []
        for aggregator in self._aggregators.values():
            buckets.extend(aggregator.open_minute_buckets())
        return buckets

    # ---- 主循环 ----

    async def run(self) -> None:
        """周期 flush 段末 1m 尾根 + 刷新 MD 健康（TTL 内持续续租）。"""
        while True:
            try:
                moment = self._now()
                await self.flush_due(now=moment)
                if (
                    self._last_health_write is None
                    or (moment - self._last_health_write).total_seconds()
                    >= self._health_interval
                ):
                    await self.write_health(now=moment)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - bar/健康失败不能拖垮行情进程
                logger.warning(
                    "CTP bar 管道循环失败（%s），下一轮重试：%s", type(exc).__name__, exc
                )
            await asyncio.sleep(self._flush_interval)

    # ---- 内部 ----

    def _payloads(
        self, events: list[CtpBarEvent]
    ) -> list[tuple[str, dict[str, Any]]]:
        return [
            (f"{CTP_BAR_CHANNEL_PREFIX}.{event.bar.symbol}", self._payload(event))
            for event in events
        ]

    def _payload(self, event: CtpBarEvent) -> dict[str, Any]:
        bar = event.bar
        oi = str(bar.open_interest)
        contract = event.contract or bar.contract
        return {
            "symbol": bar.symbol,
            "contract": contract,
            "interval": interval_name(bar.interval_minutes),
            "interval_minutes": bar.interval_minutes,
            "ts": bar.ts.isoformat(),
            "open": str(bar.open),
            "high": str(bar.high),
            "low": str(bar.low),
            "close": str(bar.close),
            "volume": str(bar.volume),
            "open_interest": oi,
            # 任务口径同时要求 `oi` 字段；与 open_interest 同值，禁止跨源补齐
            "oi": oi,
            "source": CTP_BAR_SOURCE,
            "account_id": self._account_id,
            # 账号来源披露：arbiter 据此拒绝 SIM/UNKNOWN 进入 canonical
            "environment": self._environment,
            "ctp_profile": self._ctp_profile,
            "simulated": self._simulated,
            "canonical_eligible": self._canonical_eligible(contract),
            "final": bool(bar.final),
            # CTP 路径没有 TQ 的 tick 兜底语义：provisional 恒 False
            "provisional": False,
            "partial": bool(bar.partial),
            "bar_source": CTP_BAR_SOURCE,
        }

    async def _publish_events(
        self, events: list[tuple[str, dict[str, Any]]]
    ) -> None:
        for channel, payload in events:
            await self._publish(channel, payload)

    def _collect_gaps(self) -> None:
        for aggregator in self._aggregators.values():
            self._gaps.extend(aggregator.pop_gaps())
            self._derived_gaps.extend(aggregator.pop_derived_gaps())


__all__ = [
    "CTP_BAR_CHANNEL_PREFIX",
    "CTP_BAR_FIRST_TICK_GRACE_SECONDS",
    "CTP_BAR_MAX_GAP_SECONDS",
    "CTP_BAR_SOURCE",
    "MD_CTP_HEALTH_TTL_SECONDS",
    "CtpBarEvent",
    "CtpBarGap",
    "CtpBarPipeline",
    "CtpMinuteAggregator",
    "CtpSymbolBarAggregator",
]
