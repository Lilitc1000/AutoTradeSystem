"""trade_gateway 保护单触发 mixin：TD/行情门控、claim 与触发事件。

从 ``processes/trade_gateway.py`` 拆出（LF7-A）。只迁移定义，方法体逐字
保留：保护单轮询、TD 健康→报价→持仓→claim→fallback 事件→执行顺序、
行情过期判定与风险事件派发。不定义 ``__init__``/``super()``。
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Coroutine, Mapping
from datetime import datetime
from decimal import Decimal
from typing import Any

from ..common.account_environment import ENVIRONMENT_LIVE
from ..common.beijing_time import to_cst
from ..common.instrument_registry import get_instrument
from ..common.market_data_dto import Tick
from ..common.risk_severity import RiskSeverity
from ..common.types import ZERO
from ..trading.application.execution.outbox_consumer_support import symbol_of
from ..trading.application.risk_protection import (
    advance_trailing_stop,
    cancel_armed_protective_without_position,
    claim_triggered,
    list_armed_protective_orders,
)
from ..trading.infrastructure.market_data.quote_reader import QuoteSnapshotReader
from .trade_gateway_helpers import (
    PROTECTIVE_FALLBACK_REJECTED_REASONS,
    PROTECTIVE_LOG_INTERVAL_SECONDS,
    PROTECTIVE_QUOTE_SOURCE_CTP,
    PROTECTIVE_QUOTE_SOURCE_TQ_FALLBACK,
    PROTECTIVE_TICK_MAX_AGE_SECONDS,
    PROTECTIVE_TQ_FALLBACK_MAX_AGE_SECONDS,
    _normalize_contract,
    _quote_ts_for_storage,
    _tick_from_payload,
)
from .trade_gateway_support import GatewaySession

logger = logging.getLogger(__package__ + ".trade_gateway")


class _ProtectiveTriggerBase:
    logger: logging.Logger
    _stopping: bool
    _account_environments: dict[int, str]
    _protective_alert_at: dict[str, float]
    _quote_reader: QuoteSnapshotReader
    _execute_protective: Callable[..., Coroutine[Any, Any, None]]
    _persist_risk_event: Callable[..., Coroutine[Any, Any, None]]
    _log_throttled: Callable[..., None]
    _protective_rearm_allowed: Callable[..., bool]
    _protective_position: Callable[..., Coroutine[Any, Any, tuple[Decimal, Decimal, Decimal] | None]]
    _protective_tick: Callable[..., Tick | None]


class ProtectiveTriggerMixin(_ProtectiveTriggerBase):
    async def _protective_loop(self, sessions: dict[int, GatewaySession]) -> None:
        while not self._stopping:
            try:
                await self._check_protectives(sessions)
            except Exception as exc:
                self.logger.exception("保护单检查异常: %s", exc)
            await asyncio.sleep(1)

    async def _check_protectives(self, sessions: dict[int, GatewaySession]) -> None:
        rows = await list_armed_protective_orders()
        for row in rows:
            # 失败 rearm 后必须有冷却/最大重试，避免每秒重复发单。
            if not self._protective_rearm_allowed(row.id):
                continue
            session = sessions.get(row.account_id)
            # 保护单是只减仓，不能被对账状态门控（对账失败时止损/止盈
            # 仍必须生效）。普通开仓仍由 _AccountRouter 的 reconciled 检查拒绝。
            # CTP-D（设计 §8.2）：TD 健康（会话存在 && ready）与 MD 完全独立；
            # retained 会话 active=False 但仍可 reduce-only，必须能触发保护单。
            # TD 不可用时保持 ARMED + P0，限频重试，绝不在无交易链路时报单。
            if not self._protective_td_healthy(session):
                await self._note_protective_alert(
                    row,
                    "PROTECTIVE_TD_UNAVAILABLE",
                    severity=RiskSeverity.CRITICAL,
                    reason=("TD 会话不存在" if session is None else "TD 会话未 Ready"),
                )
                continue
            if session is None:  # pragma: no cover - _protective_td_healthy 已排除
                continue
            quote = self._protective_quote(row)
            if quote is None:
                # 已由 _protective_quote 写 P0/P1 或限频日志并保持 ARMED；
                # 每个检查周期都会重试，不静默跳过。
                continue
            source, tick = quote
            is_fallback = source == PROTECTIVE_QUOTE_SOURCE_TQ_FALLBACK
            last = Decimal(str(tick.last_price))
            trigger_price = row.trigger_price
            if row.trailing_mode != "NONE":
                if is_fallback:
                    # TQ 回退只用于“当前价触发”，不推进移动止损参考价：
                    # 用非执行源价格上移/下移 trail 会永久改变保护位。
                    self._log_throttled(
                        f"trail-skip-tq:{row.protective_id}",
                        "保护单 %s TQ 回退触发，跳过移动止损推进",
                        row.protective_id,
                        level=logging.WARNING,
                    )
                else:
                    instrument = get_instrument(row.symbol)
                    advanced = await advance_trailing_stop(
                        row.id,
                        last_price=last,
                        tick_size=Decimal(str(instrument.tick_size)),
                    )
                    if advanced is not None:
                        trigger_price = Decimal(str(advanced["trigger_price"]))
            if row.trigger_when == "LTE" and last > trigger_price:
                continue
            if row.trigger_when == "GTE" and last < trigger_price:
                continue
            # 先确认持仓数据可信再抢占 ARMED→TRIGGERED：查询失败/同步未完成时
            # 本轮直接延后，保护单保持 ARMED，下一 tick 继续尝试。
            position = await self._protective_position(session, row)
            if position is None:
                continue
            if position[0] <= ZERO:
                # 触价但触发前已确认无持仓：不再 claim→execute→REJECTED，
                # 直接把当前 ARMED 行取消（只动本行，策略行持仓是实例级的，
                # 不能按账号 flat sweep 批量撤）。幂等：状态已变则 no-op。
                cancelled = await cancel_armed_protective_without_position(row.id)
                if cancelled is not None:
                    self.logger.info(
                        "保护单 %s 触发前确认无持仓（account=%s contract=%s %s），自动取消为 CANCELLED",
                        row.protective_id,
                        row.account_id,
                        row.contract,
                        row.position_direction,
                    )
                continue
            # 设计 §8.2：claim 前来源与 TD 健康都必须已满足；claim 时把来源
            # 与报价时间一起落库（trigger_quote_source/ts），不允许事后补写。
            if not await claim_triggered(
                row.id,
                quote_source=source,
                quote_ts=_quote_ts_for_storage(tick) if source else None,
                reduce_only=is_fallback,
            ):
                continue
            if is_fallback:
                # 只在真正抢占成功（即将报单）时写 P1：供告警/人工复核
                # “这笔止损用的是 TQ 回退价”，未触价期间不刷事件。
                self._note_protective_fallback(row, tick)
            await self._execute_protective(
                session,
                row,
                position,
                tick,
                quote_source=source,
                reduce_only=is_fallback,
            )

    def _protective_td_healthy(self, session: GatewaySession | None) -> bool:
        """TD 健康：会话存在且 worker READY（与 MD 完全独立）。

        P0：不得用 ``session.active`` 判 TD——retained 会话（active=False）
        仍在线且只允许减仓/保护，若按 active 判会把有敞口账号的保护单永久
        卡在 ARMED。会话正在重连（worker 未 READY）时保护单不得触发：执行
        必然失败，触发会把 ARMED 误标 REJECTED，等于丢失止损。
        """
        if session is None:
            return False
        return bool(getattr(session.gateway, "ready", False))

    def _protective_quote(self, row: Any) -> tuple[str | None, Tick] | None:
        """按 CTP-D 状态机取触发行情；不可用时写 P0/限频告警并返回 None。

        - SIM：保持原行为（TQ 品种级快照，合约/时效校验不变），来源返回
          ``None``（不伪装成 CTP，也不占用 ``tq_fallback`` 语义）；
        - LIVE：CTP MD 健康（health.session_up + 本账号合约 tick ≤120s 且
          capability 非 session_down）→ ``ctp``；
          否则 TQ 快照 ≤5s + 同合约 + last>0 + 非 closed → ``tq_fallback``；
          有快照但被拒（过期/合约不符/closed/无价）→ P1
          ``PROTECTIVE_FALLBACK_REJECTED``；完全无行情 → P0
          ``PROTECTIVE_QUOTE_UNAVAILABLE``；均保持 ARMED 下轮重试。
        """
        normalized = _normalize_contract(str(row.contract))
        symbol = symbol_of(normalized)
        environment = self._account_environments.get(int(row.account_id))
        if environment is None:
            # 环境未同步时不得默认 LIVE 走 TQ 回退——SIM 保护单会被
            # 误标 tq_fallback/reduce-only。保持 ARMED，等 _sync_sessions 填环境。
            self._log_throttled(
                f"env-unknown:{row.protective_id}",
                "保护单 %s 账号环境未同步，本轮延后（不按 LIVE 走 TQ 回退）",
                row.protective_id,
                level=logging.WARNING,
            )
            return None
        if environment != ENVIRONMENT_LIVE:
            tick = self._protective_tick(row)
            if tick is None:
                return None
            if self._tick_stale(tick):
                self._log_throttled(
                    f"tick-stale:{row.contract}",
                    "保护单 %s 行情快照过期（%s），本轮延后",
                    row.protective_id,
                    tick.ts,
                    level=logging.WARNING,
                )
                return None
            return None, tick

        health = self._quote_reader.read_md_health_sync(int(row.account_id))
        session_up = bool(health.get("session_up")) if isinstance(health, Mapping) else False
        if session_up:
            snapshot = self._quote_reader.read_ctp_sync(
                account_id=int(row.account_id),
                symbol=symbol,
                contract=normalized,
                max_age_seconds=PROTECTIVE_TICK_MAX_AGE_SECONDS,
            )
            payload = dict(snapshot.raw_payload) if snapshot.raw_payload is not None else None
            tick = _tick_from_payload(payload, normalized) if payload else None
            if snapshot.executable and tick is not None and not self._tick_stale(tick):
                return PROTECTIVE_QUOTE_SOURCE_CTP, tick
        # MD 不健康（或该合约 tick 过期/不可执行）：只允许 TQ reduce-only 回退。
        fallback = self._quote_reader.read_tq_fallback_sync(
            symbol=symbol,
            contract=normalized,
            max_age_seconds=PROTECTIVE_TQ_FALLBACK_MAX_AGE_SECONDS,
        )
        payload = dict(fallback.raw_payload) if fallback.raw_payload is not None else None
        tick = _tick_from_payload(payload, normalized) if payload else None
        if tick is not None and not self._tick_stale(tick):
            return PROTECTIVE_QUOTE_SOURCE_TQ_FALLBACK, tick
        reason = fallback.reason.value if fallback.reason is not None else "QUOTE_UNAVAILABLE"
        if fallback.reason in PROTECTIVE_FALLBACK_REJECTED_REASONS:
            # 有 TQ 快照但过期/合约不符/closed/无价：P1 便于区分“回退被拒”。
            self._note_protective_fallback_rejected(row, reason)
        else:
            # 完全无行情（key 缺失/Redis 不可用）：P0。
            self._alert_protective_quote_unavailable(row, reason)
        return None

    def _note_protective_fallback(self, row: Any, tick: Tick) -> None:
        """P1：TQ 回退触发（限频 + 风险事件 + 日志），供告警分流复核。"""
        key = f"PROTECTIVE_QUOTE_FALLBACK:{row.protective_id}"
        now = time.monotonic()
        if now - self._protective_alert_at.get(key, 0.0) < PROTECTIVE_LOG_INTERVAL_SECONDS:
            return
        self._protective_alert_at[key] = now
        self.logger.warning(
            "保护单 %s CTP MD 不健康，使用 TQ 回退触发（%s，reduce-only）",
            row.protective_id,
            tick.ts,
        )
        self._spawn_risk_event(
            "PROTECTIVE_QUOTE_FALLBACK",
            {
                "protective_id": row.protective_id,
                "account_id": row.account_id,
                "contract": row.contract,
                "quote_source": "tq_fallback",
                "quote_ts": tick.ts.isoformat(),
                "reason": "CTP MD 不健康，TQ 快照新鲜（≤5s）",
            },
            severity=RiskSeverity.HIGH,
            instance_id=row.instance_id,
        )

    def _note_protective_fallback_rejected(self, row: Any, reason: str) -> None:
        """P1：TQ 有快照但被拒（过期/合约不符/closed/无价），与无行情区分。"""
        key = f"PROTECTIVE_FALLBACK_REJECTED:{row.protective_id}"
        now = time.monotonic()
        if now - self._protective_alert_at.get(key, 0.0) < PROTECTIVE_LOG_INTERVAL_SECONDS:
            return
        self._protective_alert_at[key] = now
        self.logger.warning(
            "保护单 %s 有 TQ 快照但回退不可用（%s），保持 ARMED 下轮重试",
            row.protective_id,
            reason,
        )
        self._spawn_risk_event(
            "PROTECTIVE_FALLBACK_REJECTED",
            {
                "protective_id": row.protective_id,
                "account_id": row.account_id,
                "contract": row.contract,
                "quote_source": "tq_fallback",
                "quote_ts": "",
                "reason": reason,
            },
            severity=RiskSeverity.HIGH,
            instance_id=row.instance_id,
        )

    def _alert_protective_quote_unavailable(self, row: Any, reason: str) -> None:
        """P0：TD 健康但 CTP/TQ 都无法提供可信报价；保持 ARMED 持续重试。"""
        self._log_throttled(
            f"quote-unavailable:{row.protective_id}",
            "保护单 %s 行情不可用（%s），保持 ARMED 下轮重试",
            row.protective_id,
            reason,
            level=logging.WARNING,
        )
        key = f"PROTECTIVE_QUOTE_UNAVAILABLE:{row.protective_id}"
        now = time.monotonic()
        if now - self._protective_alert_at.get(key, 0.0) < PROTECTIVE_LOG_INTERVAL_SECONDS:
            return
        self._protective_alert_at[key] = now
        self._spawn_risk_event(
            "PROTECTIVE_QUOTE_UNAVAILABLE",
            {
                "protective_id": row.protective_id,
                "account_id": row.account_id,
                "contract": row.contract,
                "quote_source": "",
                "quote_ts": "",
                "reason": reason,
            },
            severity=RiskSeverity.CRITICAL,
            instance_id=row.instance_id,
        )

    async def _note_protective_alert(
        self,
        row: Any,
        rule: str,
        *,
        severity: RiskSeverity,
        reason: str,
    ) -> None:
        """TD 不可用等 P0 告警：限频写 risk_events，但每轮仍继续尝试触发。"""
        self._log_throttled(
            f"{rule}:{row.protective_id}",
            "保护单 %s %s（%s），保持 ARMED 下轮重试",
            row.protective_id,
            rule,
            reason,
            level=logging.WARNING,
        )
        key = f"{rule}:{row.protective_id}"
        now = time.monotonic()
        if now - self._protective_alert_at.get(key, 0.0) < PROTECTIVE_LOG_INTERVAL_SECONDS:
            return
        self._protective_alert_at[key] = now
        await self._persist_risk_event(
            rule,
            {
                "protective_id": row.protective_id,
                "account_id": row.account_id,
                "contract": row.contract,
                "quote_source": "",
                "quote_ts": "",
                "reason": reason,
            },
            severity=severity,
            instance_id=row.instance_id,
        )

    def _spawn_risk_event(
        self,
        rule: str,
        detail: dict[str, Any],
        *,
        severity: RiskSeverity,
        instance_id: str | None,
    ) -> None:
        """从同步行情路径发风险事件（无事件循环时退化为仅日志）。"""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # pragma: no cover - 仅在无事件循环的同步调试路径
            return
        loop.create_task(self._persist_risk_event(rule, detail, severity=severity, instance_id=instance_id))

    def _tick_stale(self, tick: Tick) -> bool:
        """行情快照是否过期（保护单不得拿旧价格/缺失参考价直接发单）。

        生产 tick（CTP mapping / tq_stream）是 **naive 北京时间**。
        不得把 naive 时间当作 UTC（那会固定差 8 小时，所有保护单永远判过期）。
        naive 一律按容器本地时间（TZ=Asia/Shanghai）比较；aware 时间先转到
        本地时区再比较，禁止自行 +8。
        """
        try:
            ts = tick.ts
            if ts.tzinfo is not None:
                ts = to_cst(ts).replace(tzinfo=None)
            return abs((datetime.now() - ts).total_seconds()) > PROTECTIVE_TICK_MAX_AGE_SECONDS
        except (TypeError, ValueError, OverflowError):
            return True
