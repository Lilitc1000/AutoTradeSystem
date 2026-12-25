"""strategy_core 信号→订单 mixin：执行窗口交单、订单/成交回执、迟到成交。

从 ``processes/strategy_core.py`` 拆出（LF5-C）。只迁移定义，方法体逐字
保留：SHFE 平仓今昨拆分、ownership 预占与 outbox 同事务落库；订单状态/
成交回填与终态推进；未知 order_id 的平仓归属扣减与账号 fail-closed 拒绝。
不定义 ``__init__``/``super()``。
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Callable, Coroutine, Mapping
from datetime import datetime
from decimal import Decimal
from typing import Any

from ..common.risk_severity import RiskSeverity
from ..trading.application.execution.broker_position_snapshot import (
    SNAPSHOT_OK,
    read_broker_positions,
)
from ..trading.application.execution.projections import DerivedPosition
from ..trading.application.strategy import record_audit, record_risk_event
from ..trading.application.strategy.live.strategy_live_bar_payload import (
    _decimal,
    _int_or_none,
    _is_close_fill,
    _symbol_from_contract,
)
from ..trading.application.strategy.live.strategy_live_execution import (
    STATUS_CANCELLED,
    STATUS_FILLED,
    STATUS_PARTIAL,
    STATUS_REJECTED,
    build_order_payload,
    is_shfe_like_contract,
    parse_order_status,
    split_close_plans_for_intent,
)
from ..trading.application.strategy.live.strategy_live_flush import (
    ACTIVE_CLOSE_CONFLICT,
    ACTIVE_INTENT_CONFLICT,
    record_live_intent_skipped,
)
from ..trading.application.strategy.live.strategy_live_outbox_plan import (
    LiveOutboxPlan,
    _build_live_outbox_legs,
    _ownership_reservations,
)
from ..trading.application.strategy.live.strategy_live_runtime import LiveIntent
from ..trading.application.strategy.live.strategy_live_service import LiveInstance
from ..trading.infrastructure.messaging.bus import MessageBus
from .strategy_core_helpers import intent_key_for_signal
from .strategy_core_types import LiveRuntime


class _StrategyOrdersBase:
    logger: logging.Logger
    _flush_live: Callable[..., Coroutine[Any, Any, set[str]]]


class StrategyOrdersMixin(_StrategyOrdersBase):
    async def _apply_resting_cancels(self, runtime: LiveRuntime, live: LiveInstance) -> None:
        """把运行时 cancel_requested_at 的 resting 请求写为 CANCEL outbox。

        - 目标订单行不存在（尚未 dispatch）时保留活动，下一根 bar 重试；
        - 目标已终态/可撤量 0 时跳过，由订单回报/恢复收敛，绝不伪造终态；
        - ``enqueue_cancel`` 对在途撤单幂等返回既有行，重复调用安全。
        """
        getter = getattr(runtime, "resting_cancel_requests", None)
        requests = tuple(getter()) if callable(getter) else ()
        if not requests or live.account_id is None:
            return
        import uuid

        from ..trading.application.execution import CancelTargetUnavailableError, enqueue_cancel
        from ..trading.application.strategy.live import strategy_live_flush
        from ..trading.application.strategy.live.strategy_live_recovery import split_order_ids

        async with strategy_live_flush.database.session() as session:
            for intent in requests:
                # 滚动名单撤单必须写 UNIVERSE_* 原因（设计 §6）；其余保持既有 TTL/ACTION_CANCEL 语义。
                request_reason = getattr(intent, "cancel_request_reason", None)
                if intent.ttl_remaining == 0:
                    reason = "RESTING_TTL_EXPIRED"
                elif isinstance(request_reason, str) and request_reason.startswith("UNIVERSE_"):
                    reason = request_reason
                else:
                    reason = "ACTION_CANCEL"
                for order_id in split_order_ids(intent.order_ids):
                    try:
                        await enqueue_cancel(
                            session,
                            outbox_id=str(uuid.uuid4()),
                            target_order_id=order_id,
                            account_id=int(live.account_id),
                            actor="system",
                            reason=reason,
                        )
                    except CancelTargetUnavailableError:
                        # 订单尚未落到 orders 投影或已终态：保持 intent 活动，
                        # 下单回报/恢复会给出权威终态；下一 bar 再重试。
                        continue

    async def _publish_live_intents(
        self,
        runtime: LiveRuntime,
        live: LiveInstance,
        handed: tuple[LiveIntent, ...],
        limit_price: Decimal,
        *,
        skipped: set[str] | None = None,
    ) -> None:
        """把执行窗口交出的 intent 转成报单：SHFE 平仓先拆今昨，再写 outbox。

        - 非 SHFE 平仓/开仓：一条 payload；
        - SHFE/INE 平仓：读柜台持仓快照，按今昨拆 ``CLOSE_YESTERDAY`` +
          ``CLOSE_TODAY``；快照不可用/可平量不足时 **取消 intent 且不下单**
          （不发固定 ``CLOSE``，避免柜台按持仓不足拒单/误平昨仓）；
        - ``skipped`` 是上一次 flush 因活动唯一索引冲突未落库的 intent：
          **取消执行并写审计，绝不 attach/发单**（DB 无行时发单会导致
          成交无法回写）；风险事件由 ``persist_intents`` 同事务记录；
        - 硬切：同一事务内预占 ownership、写 intent 与
          ``order_outbox(source=STRATEGY)``，提交后**不** publish，由
          dispatcher 投递；skipped/占位冲突的 intent 不写 outbox。
        """
        now = datetime.now()
        payloads: list[tuple[dict[str, object], str]] = []
        snapshot_loaded = False
        positions: list[DerivedPosition] = []
        snapshot_state = ""
        for intent in handed:
            # 执行层（报单前）第二道滚动名单门禁：信号层被绕过/边界切换/迟到 intent
            # 一律不得发 OPEN 报单；CLOSE/保护单不受影响。
            if intent.action == "OPEN":
                checker = getattr(runtime, "universe_open_denial_current", None)
                denial = checker(intent.symbol) if callable(checker) else None
                if denial is not None:
                    runtime.cancel_execution(intent.intent_key, denial, ts=now)
                    continue
            # resting LIMIT 必须使用用户限价（不是执行 bar open / CTP 追价）；
            # 普通 next_open/保护单仍按既有统一 limit_price 口径。
            order_limit = (
                intent.limit_price
                if intent.order_kind == "RESTING_LIMIT" and intent.limit_price is not None
                else limit_price
            )
            if intent.action != "CLOSE" or not is_shfe_like_contract(intent.symbol, intent.contract):
                payloads.append(
                    (
                        build_order_payload(
                            intent,
                            account_id=live.account_id,
                            limit_price=order_limit,
                        ),
                        intent.intent_key,
                    )
                )
                continue
            if not snapshot_loaded:
                snapshot = await read_broker_positions(live.account_id)
                positions = list(snapshot.positions)
                snapshot_state = snapshot.state
                snapshot_loaded = True
            if snapshot_state != SNAPSHOT_OK:
                runtime.cancel_execution(
                    intent.intent_key,
                    f"CLOSE_POSITION_SNAPSHOT_{snapshot_state.upper()}",
                    ts=now,
                )
                continue
            plans = split_close_plans_for_intent(intent, positions, is_shfe=True)
            if not plans:
                runtime.cancel_execution(
                    intent.intent_key,
                    "CLOSE_POSITION_INSUFFICIENT",
                    ts=now,
                )
                continue
            for plan in plans:
                payloads.append(
                    (
                        build_order_payload(
                            intent,
                            account_id=live.account_id,
                            limit_price=order_limit,
                            offset=plan.offset,
                            quantity=plan.quantity,
                        ),
                        intent.intent_key,
                    )
                )
        # 先落库确认哪些 intent 被活动唯一索引跳过（DB 已有同键活动行）。
        # 这些 intent 在 DB 里不存在，attach/发单会造成成交无法回写，必须剔除。
        blocked = set(skipped or ())
        if blocked:
            actions = {intent.intent_key: intent.action for intent in runtime.intents}
            actions.update({intent.intent_key: intent.action for intent in handed})
            for intent_key in sorted(blocked):
                reason = ACTIVE_CLOSE_CONFLICT if actions.get(intent_key) == "CLOSE" else ACTIVE_INTENT_CONFLICT
                runtime.cancel_execution(intent_key, reason, ts=now)
                await record_live_intent_skipped(live, intent_key, reason)
            payloads = [(payload, intent_key) for payload, intent_key in payloads if intent_key not in blocked]
        # C5 P0：剩余 OPEN 必须先按 DB 活动 ownership（account+symbol）原子
        # 占位，冲突的 intent 直接取消、不报单——否则两个实例的成交会争用
        # uq_strategy_ownership_active，后到者柜台有仓但 ownership 缺失。
        #
        # 硬切：ownership 预占、intent 落库、outbox 入队与
        # 状态/ownership/progress 落库必须在**同一事务**完成，提交后不 publish。
        await self._flush_live(
            runtime,
            live,
            outbox=LiveOutboxPlan(
                legs=_build_live_outbox_legs(payloads),
                reservations=_ownership_reservations(payloads, handed, live),
            ),
        )

    async def _consume_live_order_status(
        self,
        runtime: LiveRuntime,
        live: LiveInstance,
        bus: MessageBus,
    ) -> None:
        """订阅订单状态与成交：按 order_id/signal_id 回写 intent 与 ownership。

        - ``trade.order.status``：ERROR→只标记对应订单腿 REJECTED（多腿由
          runtime 按 ``_OrderLegs`` 收敛）；无 order_id 的 ERROR 不累计、
          不终结，EXECUTING→UNKNOWN 等 ``trade.fill``/对账/超时；
          PARTIAL/FILLED→按累计量回填；CANCELLED→回填已成交部分后终结；
          撤单回执没有 ``instance_id``，按本地已登记的 ``order_id`` 精确
          匹配（不猜）。
        - ``trade.fill``：订单累计成交量（``filled_quantity``）按 order_id
          回填；FILLED/CANCELLED/REJECTED 终态推进 intent，迟到成交不丢。
        """
        async for channel, payload in bus.subscribe("trade.order.status", "trade.fill"):
            instance_id = str(payload.get("instance_id") or "")
            # 手动单等未登记 order_id 的平仓成交不带本实例 id；只放行平仓用于
            # 释放归属，其它实例成交与外部开仓不接管。
            if (
                instance_id
                and instance_id != live.instance_id
                and not (channel == "trade.fill" and instance_id == "manual" and _is_close_fill(payload))
            ):
                continue
            now = datetime.now()
            if channel == "trade.fill":
                changed = await self._apply_trade_fill(runtime, live, dict(payload), now)
            else:
                changed = self._apply_order_status(runtime, live, dict(payload), now)
            # 终态后的迟到成交：runtime 已按 order_id 去重回填 ownership，
            # 这里落审计/风险（drain 后清空，重复回执不会重复写）。
            await self._record_late_fills(runtime, live)
            if changed:
                await self._flush_live(runtime, live)

    async def _record_late_fills(self, runtime: LiveRuntime, live: LiveInstance) -> None:
        """把迟到成交回填写入 audit + risk（开放格式，调用方去重由 runtime 保证）。"""
        drain = getattr(runtime, "drain_late_fills", None)
        if drain is None:
            return
        for item in drain():
            detail = {
                "intent_key": item.intent_key,
                "order_id": item.order_id,
                "action": item.action,
                "symbol": item.symbol,
                "delta": str(item.delta),
                "cumulative": str(item.cumulative),
                "ts": item.ts.isoformat(),
                "instance_id": live.instance_id,
                "account_id": live.account_id,
            }
            with contextlib.suppress(Exception):
                await record_audit("strategy.late_fill_applied", "system", detail)
            with contextlib.suppress(Exception):
                await record_risk_event(
                    "LATE_FILL_AFTER_INTENT_TERMINAL",
                    RiskSeverity.HIGH,
                    live.instance_id,
                    detail,
                )

    def _apply_order_status(
        self,
        runtime: LiveRuntime,
        live: LiveInstance,
        payload: dict[str, object],
        now: datetime,
    ) -> bool:
        """``trade.order.status`` 回执 → intent 状态/成交。返回是否有变化。"""
        ack = parse_order_status(payload)
        if ack is None:
            return False
        intent_key = (runtime.order_intent_key(ack.order_id) if ack.order_id else None) or intent_key_for_signal(
            runtime, ack.signal_id
        )
        if intent_key is None:
            # 撤单回执不带 instance_id/signal_id：属于其它实例时静默跳过。
            if payload.get("instance_id") or ack.signal_id:
                self.logger.warning(
                    "忽略无法匹配 intent 的订单状态 instance=%s order_id=%s signal_id=%s status=%s",
                    live.instance_id,
                    ack.order_id,
                    ack.signal_id,
                    ack.status,
                )
            return False
        if ack.is_reject:
            # C2-P0：ERROR 只标记该腿终态，由 runtime 按 _OrderLegs 收敛；
            # 不能直接 apply_execution_reject 终结整个 intent——SHFE 平仓
            # 可能一腿报错、另一腿在途/成交。无 order_id 时无法确认是哪条
            # 腿（重启前订单/撤单回报），不累计成交，EXECUTING→UNKNOWN
            # 等 trade.fill/对账/超时，避免重复平仓。
            reason = ack.error_code or ack.message or "ORDER_REJECTED"
            runtime.apply_order_terminal(
                intent_key,
                status=STATUS_REJECTED,
                cumulative=ack.filled if ack.order_id else Decimal("0"),
                ts=now,
                order_id=ack.order_id,
                reason=reason,
            )
            return True
        if ack.status in {STATUS_FILLED, STATUS_PARTIAL}:
            if ack.filled <= 0 and ack.status == STATUS_FILLED:
                # 缺少累计成交量的 FILLED 不虚构成交；留待 trade.fill/超时处理。
                self.logger.warning(
                    "FILLED 回执缺少 filled，保持原状态 instance=%s order_id=%s signal_id=%s",
                    live.instance_id,
                    ack.order_id,
                    ack.signal_id,
                )
                return False
            # 单腿 FILLED 不等于整个 intent 完成（SHFE 平仓可能拆两腿）；
            # 是否终结由 runtime 按聚合累计量判断。
            if ack.order_id:
                runtime.apply_order_fill(
                    intent_key,
                    order_id=ack.order_id,
                    cumulative=ack.filled,
                    ts=now,
                    complete=False,
                )
            else:
                # C2：无 order_id 的状态回执不得按 intent 累计成交；只把
                # EXECUTING 标 UNKNOWN，等待 trade.fill 或对账确认。
                runtime.apply_order_terminal(
                    intent_key,
                    status=ack.status,
                    cumulative=Decimal("0"),
                    ts=now,
                    order_id=None,
                )
            return True
        if ack.status == STATUS_CANCELLED:
            runtime.apply_order_terminal(
                intent_key,
                status=STATUS_CANCELLED,
                cumulative=ack.filled,
                ts=now,
                order_id=ack.order_id,
            )
            return True
        return False

    async def _apply_trade_fill(
        self,
        runtime: LiveRuntime,
        live: LiveInstance,
        payload: dict[str, object],
        now: datetime,
    ) -> bool:
        """``trade.fill`` → 按订单累计成交量回填；未知 order_id 不猜。

        例外：手动/外部平仓成交没有本实例登记的 order_id，按 symbol 扣减归属
        （平到 0 释放）；未知开仓不接管，避免把别人的持仓算到自己头上。
        """
        order_id = str(payload.get("order_id") or "").strip()
        if not order_id:
            return False
        intent_key = runtime.order_intent_key(order_id)
        if intent_key is None:
            if await self._apply_external_close_fill(runtime, live, payload, order_id, now):
                return True
            self.logger.warning(
                "忽略未登记订单的成交 instance=%s order_id=%s（重启前订单由对账处理）",
                live.instance_id,
                order_id,
            )
            return False
        status = str(payload.get("status") or "").upper()
        cumulative = _decimal(payload.get("filled_quantity")) or Decimal("0")
        if status in {STATUS_FILLED, STATUS_CANCELLED, STATUS_REJECTED}:
            runtime.apply_order_terminal(
                intent_key,
                status=status,
                cumulative=cumulative,
                ts=now,
                order_id=order_id,
            )
            return True
        runtime.apply_order_fill(
            intent_key,
            order_id=order_id,
            cumulative=cumulative,
            ts=now,
            complete=False,
        )
        return True

    async def _apply_external_close_fill(
        self,
        runtime: LiveRuntime,
        live: LiveInstance,
        payload: Mapping[str, object],
        order_id: str,
        now: datetime,
    ) -> bool:
        """未知 order_id 的平仓成交 → runtime 按 symbol 扣减归属。

        payload 必须带 ``offset=CLOSE*``；品种优先取 ``symbol``，缺失时从
        ``contract`` 去数字派生（rb2701→rb），**不得直接用合约当品种**。
        ``account_id`` 缺失或与实例绑定不一致时 fail-closed：不释放归属，
        写 ``audit_log`` + ``RiskEvent``（多账号共用全局 trade.fill，不能把
        别人的手动平仓算到本实例头上）。数量/累计量/成交号原样交给 runtime，
        由它按 ``order_id`` 累计量去重，重复/累计回执只应用增量。
        """
        if not _is_close_fill(payload):
            return False
        account_id = _int_or_none(payload.get("account_id"))
        if live.account_id is None or account_id is None:
            await self._reject_external_close_fill(
                live,
                payload,
                order_id,
                reason="ACCOUNT_MISSING",
                account_id=account_id,
            )
            return False
        if account_id != int(live.account_id):
            await self._reject_external_close_fill(
                live,
                payload,
                order_id,
                reason="ACCOUNT_MISMATCH",
                account_id=account_id,
            )
            return False
        symbol = str(payload.get("symbol") or "").strip()
        if not symbol:
            symbol = _symbol_from_contract(payload.get("contract"))
        quantity = _decimal(payload.get("quantity"))
        if not symbol or quantity is None or quantity <= Decimal("0"):
            return False
        changed = runtime.apply_external_close_fill(
            symbol,
            quantity,
            ts=now,
            order_id=order_id,
            filled_quantity=_decimal(payload.get("filled_quantity")),
            trade_id=str(payload.get("trade_id") or "") or None,
            account_id=account_id,
        )
        if changed:
            self.logger.info(
                "外部平仓成交已扣减归属 instance=%s order_id=%s symbol=%s quantity=%s",
                live.instance_id,
                order_id,
                symbol,
                quantity,
            )
        return changed

    async def _reject_external_close_fill(
        self,
        live: LiveInstance,
        payload: Mapping[str, object],
        order_id: str,
        *,
        reason: str,
        account_id: int | None,
    ) -> None:
        """外部平仓因账号不可信被拒绝：写审计 + 风险事件（fail-closed）。"""
        detail = {
            "instance_id": live.instance_id,
            "expected_account_id": live.account_id,
            "actual_account_id": account_id,
            "order_id": order_id,
            "trade_id": payload.get("trade_id"),
            "contract": payload.get("contract"),
            "symbol": payload.get("symbol"),
            "offset": payload.get("offset"),
            "quantity": payload.get("quantity"),
            "filled_quantity": payload.get("filled_quantity"),
            "reason": reason,
        }
        # 审计/风险写失败不能反向放行；释放已在上层 fail-closed 拒绝。
        with contextlib.suppress(Exception):
            await record_audit("strategy.external_close_rejected", "system", detail)
        with contextlib.suppress(Exception):
            await record_risk_event(
                f"EXTERNAL_CLOSE_{reason}",
                RiskSeverity.HIGH,
                live.instance_id,
                detail,
            )
