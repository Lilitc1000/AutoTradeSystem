"""strategy_core 持久化/状态 mixin：flush 编排、Redis 当前态、恢复与监控。

从 ``processes/strategy_core.py`` 拆出（LF5-C）。只迁移定义，方法体逐字
保留：落库/outbox 同事务委托 application；DRAINING/ack 超时/恢复复核与
Redis 心跳；outbox 终态回灌 intent；ownership↔柜台一致性检查。
不定义 ``__init__``/``super()``。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable, Coroutine
from datetime import datetime
from typing import Any

from ..trading.application.strategy import (
    DRAINING_STATUS,
    get_instance_status,
    heartbeat,
    log_message,
    record_audit,
)
from ..trading.application.strategy.intent import (
    CANCEL_OUTBOX_NOT_DELIVERED,
    converge_intents_for_terminal_outbox_in_session,
)
from ..trading.application.strategy.live.strategy_live_flush import (
    flush_live,
    write_live_runtime_state,
)
from ..trading.application.strategy.live.strategy_live_outbox_plan import LiveOutboxPlan
from ..trading.application.strategy.live.strategy_live_recovery import (
    evaluate_ownership_consistency,
    recover_instance_intents,
    recovery_audit_payload,
)
from ..trading.application.strategy.live.strategy_live_service import LiveInstance
from ..trading.infrastructure.persistence.database import database
from .strategy_core_helpers import intent_key_for_signal
from .strategy_core_types import (
    LIVE_ACTIVE_STATUSES,
    LIVE_ORDER_ACK_TIMEOUT_SECONDS,
    LIVE_RECOVERY_RETRY_SECONDS,
    LIVE_STATE_HEARTBEAT_SECONDS,
    LiveRuntime,
    logger,
)


class _StrategyStateBase:
    logger: logging.Logger
    stopped: bool
    _live_flush_locks: dict[str, asyncio.Lock]
    _live_status: dict[str, str]
    _live_retained_only: dict[str, bool]
    _watch_live_bar_sources: Callable[..., Coroutine[Any, Any, None]]


class StrategyStateMixin(_StrategyStateBase):
    async def _recovery_ownership_diffs(self, live: LiveInstance) -> list[str]:
        """重启恢复必须与柜台持仓一致（SIM/LIVE 同一口径，C5 P0）。

        不能因为非 LIVE 就跳过：2026-11-18 C5 事故中 SIM 下柜台 2 手、
        ownership 只有 1 条，重启审计仍报 ``ownership_diffs=[]``。SIM 同样
        读本账号柜台快照，快照不可用/查询失败/数量差异都返回差异
        （fail-closed → 保持只减仓，由 monitor 周期复核）。
        """
        try:
            async with database.session() as session:
                return await evaluate_ownership_consistency(
                    session,
                    instance_id=live.instance_id,
                    account_id=live.account_id,
                )
        except Exception as exc:  # noqa: BLE001 - 恢复对账失败必须只减仓
            logger.warning("实例 %s 恢复 ownership 对账失败：%s", live.instance_id, exc)
            return [f"RECOVERY_CHECK_FAILED:{exc}"]

    def _drop_flush_lock(self, instance_id: str, *, owned: bool, lock: asyncio.Lock) -> None:
        """身份校验：只删除本任务创建且仍是最新引用的锁。

        旧 task 结束时同实例可能已被新 task 接管并写入新锁；按实例 id 直接
        pop 会删掉新锁，破坏并发 flush 串行化。
        """
        if owned and self._live_flush_locks.get(instance_id) is lock:
            self._live_flush_locks.pop(instance_id, None)

    async def _monitor_live(self, runtime: LiveRuntime, live: LiveInstance) -> None:
        """DRAINING 门控、订单 ack 超时、恢复重试与 Redis 心跳（无 bar 也续 TTL）。"""
        loop = asyncio.get_running_loop()
        last_recovery_check = loop.time() - LIVE_RECOVERY_RETRY_SECONDS
        last_state_refresh = -LIVE_STATE_HEARTBEAT_SECONDS
        last_draining: bool | None = None
        while not self.stopped:
            status = await get_instance_status(live.instance_id)
            if status not in LIVE_ACTIVE_STATUSES:
                return
            self._live_status[live.instance_id] = status
            draining = status == DRAINING_STATUS or self._live_retained_only.get(live.instance_id, False)
            drainage_changed = draining != last_draining
            last_draining = draining
            runtime.set_draining(draining)
            expired = runtime.expire_order_acks(datetime.now(), LIVE_ORDER_ACK_TIMEOUT_SECONDS)
            if expired or drainage_changed:
                # DRAINING 进入时 set_draining 会取消 PENDING OPEN，必须立即
                # 落库终态/事件，不能等下一根 bar。
                await self._flush_live(runtime, live)
                apply_resting_cancels = getattr(self, "_apply_resting_cancels", None)
                if apply_resting_cancels is not None:
                    await apply_resting_cancels(runtime, live)
            now = loop.time()
            if runtime.recovering and now - last_recovery_check >= LIVE_RECOVERY_RETRY_SECONDS:
                last_recovery_check = now
                await self._retry_live_recovery(runtime, live)
            if now - last_state_refresh >= LIVE_STATE_HEARTBEAT_SECONDS:
                last_state_refresh = now
                # INV-O2-8：outbox 终态回灌 intent；收敛后立即 flush（终态/
                # 事件落库 + 占位释放），不等下一根 bar。
                if await self._converge_live_outbox_terminal(runtime, live):
                    await self._flush_live(runtime, live)
                snapshot = runtime.export_snapshot()
                await self._write_live_runtime_state(runtime, live, snapshot)
                with contextlib.suppress(Exception):
                    await heartbeat(live.instance_id)
            # CTP-C：LIVE 无任何 final 超过 N 个执行周期 → 暂停该品种新 OPEN。
            await self._watch_live_bar_sources(runtime, live)
            # B-02 P2b：TTL 到期后若订单投影尚未就绪/当日最后一根 bar 已过，
            # 仍由 5s 监控循环周期性重试写 CANCEL outbox；不能依赖下一根 bar。
            apply_resting_cancels = getattr(self, "_apply_resting_cancels", None)
            if apply_resting_cancels is not None:
                with contextlib.suppress(Exception):
                    await apply_resting_cancels(runtime, live)
            # C 批：exit-only 释放判据（INV-RU-10）逐轮检查；可释放则事务更新订阅并原地丢弃状态。
            release = getattr(self, "_release_exit_only", None)
            if callable(release):
                with contextlib.suppress(Exception):
                    await release(runtime, live)
            await asyncio.sleep(5)

    async def _converge_live_outbox_terminal(self, runtime: LiveRuntime, live: LiveInstance) -> list[dict[str, object]]:
        """outbox 进入 ``EXPIRED/REJECTED/DEAD`` 时收敛 intent（INV-O2-8）。

        - 仅当 intent 无 ``order_ids`` 且 orders 表无对应行时收敛为
          ``CANCELLED/OUTBOX_NOT_DELIVERED``（同事务写 audit + P1 risk）；
          已有订单的 intent 绝不改成 CANCELLED（交给订单投影/恢复收敛）；
        - DB 异常只告警，下一轮重试；不得据此取消/复活 intent（fail-closed）；
        - 收敛后由调用方 flush：``persist_ownership`` 按“无活动 OPEN intent”
          释放占位（§22.6）。
        """
        try:
            async with database.session() as session:
                converged = await converge_intents_for_terminal_outbox_in_session(
                    session, instance_id=live.instance_id, account_id=live.account_id
                )
        except Exception as exc:  # noqa: BLE001 - 下一轮重试，不得拖垮监控
            logger.warning(
                "实例 %s outbox 终态回灌 intent 失败（下轮重试）：%s",
                live.instance_id,
                exc,
            )
            return []
        if not converged:
            return []
        now = datetime.now()
        for item in converged:
            intent_key = intent_key_for_signal(runtime, str(item["intent_id"]))
            runtime.cancel_execution(intent_key, CANCEL_OUTBOX_NOT_DELIVERED, ts=now)
        logger.warning(
            "实例 %s 策略单未送达，已收敛 %d 条 intent（OUTBOX_NOT_DELIVERED）",
            live.instance_id,
            len(converged),
        )
        with contextlib.suppress(Exception):
            await log_message(
                live.instance_id,
                f"策略单未送达/被拒绝：已取消 {len(converged)} 条 intent",
                "WARNING",
            )
        return converged

    async def _retry_live_recovery(self, runtime: LiveRuntime, live: LiveInstance) -> None:
        """恢复保护期周期复核：订单收敛 + ownership/柜台一致才解除。

        SIM/LIVE 同一口径（C5 P0）：快照不可用或数量不一致时保持恢复保护期
        （只减仓），本函数每 30s 复核，绝不放行新开仓。
        失败不解除、也不新开仓；成功只写一次审计（``RECOVERY_COMPLETED``
        事件由 runtime 产生）。
        """
        try:
            universe = live.universe
            removed_symbols = (
                frozenset(universe.pending_removed)
                if universe is not None and universe.pending_status == "PENDING"
                else frozenset()
            )
            block_all = bool(universe.block_now) if universe is not None else False
            async with database.session() as session:
                report = await recover_instance_intents(
                    session,
                    instance_id=live.instance_id,
                    account_id=live.account_id,
                    universe_removed=removed_symbols,
                    universe_block_all=block_all,
                )
            diffs = await self._recovery_ownership_diffs(live)
        except Exception as exc:  # noqa: BLE001 - 恢复复核失败保持只减仓
            logger.warning("实例 %s 恢复复核失败，继续只减仓：%s", live.instance_id, exc)
            return
        if not report.can_trade or diffs:
            return
        runtime.complete_recovery()
        await self._flush_live(runtime, live)
        with contextlib.suppress(Exception):
            await record_audit(
                "strategy.recovery_completed",
                "system",
                recovery_audit_payload(live.instance_id, report, ownership_diffs=diffs),
            )
        with contextlib.suppress(Exception):
            await log_message(live.instance_id, "重启恢复完成：订单与柜台对账一致，恢复开仓", "INFO")

    async def _flush_live(
        self,
        runtime: LiveRuntime,
        live: LiveInstance,
        *,
        outbox: LiveOutboxPlan | None = None,
    ) -> set[str]:
        """落库/outbox 同事务编排委托 application。

        锁注册表与实例状态留在进程，显式注入；单事务/回滚语义见
        ``strategy_live_flush.flush_live``。
        """
        return await flush_live(
            runtime,
            live,
            outbox=outbox,
            locks=self._live_flush_locks,
            status=self._live_status.get(live.instance_id, "RUNNING"),
        )

    async def _write_live_runtime_state(self, runtime: LiveRuntime, live: LiveInstance, snapshot: object) -> None:
        """Redis 当前态刷新委托 application；status 取进程权威状态。"""
        await write_live_runtime_state(
            runtime,
            live,
            snapshot,
            status=self._live_status.get(live.instance_id, "RUNNING"),
        )
