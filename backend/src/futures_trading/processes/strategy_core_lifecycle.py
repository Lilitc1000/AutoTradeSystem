"""strategy_core 启动/生命周期 mixin：supervisor 主循环、实例守卫、live 主循环。

从 ``processes/strategy_core.py`` 拆出（LF5-C）。只迁移定义，方法体逐字
保留：权限巡检→加载活动实例→单实例任务；live 启动门禁与恢复保护期；
CODE bwrap 启动/停止与实例退出清理。不定义 ``__init__``/``super()``。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Callable, Coroutine
from dataclasses import replace
from typing import Any

from ..common.errors import ValidationError
from ..common.market_data_dto import Bar
from ..common.risk_severity import RiskSeverity
from ..strategy_sdk import SdkPrivateAccessError
from ..trading.application.settlement import rollover_daily_pnl
from ..trading.application.strategy import (
    DRAINING_STATUS,
    append_state_event,
    get_active_instances,
    list_permission_revoked_owners,
    load_runtime_payload,
    log_message,
    record_audit,
    record_risk_event,
    set_instance_status,
    stop_instances_by_owner,
)
from ..trading.application.strategy.live.strategy_live_account_binding import (
    AccountBindingChanged,
    NoActiveAccountError,
    resolve_runtime_account,
)
from ..trading.application.strategy.live.strategy_live_bar_source import LiveBarSelector
from ..trading.application.strategy.live.strategy_live_gate import evaluate_live_gate
from ..trading.application.strategy.live.strategy_live_recovery import (
    AUDIT_INTENT_RECOVERY,
    AUDIT_RECOVERY_CONSISTENCY,
    recover_instance_intents,
    recovery_audit_payload,
)
from ..trading.application.strategy.live.strategy_live_runtime import (
    LiveRollAdjuster,
    create_live_runtime,
)
from ..trading.application.strategy.live.strategy_live_service import (
    LIVE_DISABLED_CODE,
    LIVE_DISABLED_MESSAGE,
    LiveInstance,
    load_live_instance,
)
from ..trading.application.strategy.live.strategy_live_store import load_runtime_snapshot
from ..trading.application.strategy.live.strategy_runtime_state import delete_runtime_state
from ..trading.domain.strategy_contract import StrategyContractViolation
from ..trading.infrastructure.messaging.bus import MessageBus
from ..trading.infrastructure.persistence.database import database
from .strategy_core_types import (
    HISTORY_STALE_LOG_INTERVAL_SECONDS,
    LIVE_ACTIVE_STATUSES,
    HistoryStaleError,
    LiveRuntime,
)


class _StrategyLifecycleBase:
    logger: logging.Logger
    stopped: bool
    _live_flush_locks: dict[str, asyncio.Lock]
    _live_status: dict[str, str]
    _live_retained_only: dict[str, bool]
    _live_history_stale_log: dict[str, tuple[str, float]]
    _live_bar_selectors: dict[str, LiveBarSelector]
    _live_roll_adjusters: dict[str, dict[str, LiveRollAdjuster]]
    _assert_live_history_fresh: Callable[[LiveInstance], Coroutine[Any, Any, None]]
    _load_live_history: Callable[[LiveInstance], dict[tuple[str, str], list[Bar]]]
    _prepare_live_roll_adjustment: Callable[[LiveInstance, dict[tuple[str, str], list[Bar]]], None]
    _recovery_ownership_diffs: Callable[[LiveInstance], Coroutine[Any, Any, list[str]]]
    _flush_live: Callable[..., Coroutine[Any, Any, set[str]]]
    _consume_live_bars: Callable[..., Coroutine[Any, Any, None]]
    _consume_live_order_status: Callable[..., Coroutine[Any, Any, None]]
    _monitor_live: Callable[..., Coroutine[Any, Any, None]]
    _drop_flush_lock: Callable[..., None]
    _live_universe_signatures: dict[str, tuple[object, ...] | None]
    _live_universe_restart_budget: dict[str, int]
    _run_universe_coordinator: Callable[[], Coroutine[Any, Any, None]]
    _universe_signature: Callable[[str], Coroutine[Any, Any, tuple[object, ...] | None]]
    _universe_needs_restart: Callable[[tuple[object, ...] | None, tuple[object, ...] | None], bool]
    _load_live_history_with_failures: Callable[[LiveInstance], tuple[dict[tuple[str, str], list[Bar]], set[str]]]
    _prepare_live_universe: Callable[
        [LiveInstance, dict[tuple[str, str], list[Bar]], set[str]],
        Coroutine[Any, Any, tuple[LiveInstance, dict[tuple[str, str], list[Bar]]]],
    ]
    _prepare_auto_live_start: Callable[
        [LiveInstance],
        Coroutine[Any, Any, tuple[LiveInstance, dict[tuple[str, str], list[Bar]]]],
    ]
    _apply_resting_cancels: Callable[..., Coroutine[Any, Any, None]]


class StrategyLifecycleMixin(_StrategyLifecycleBase):
    async def _rollover_loop(self) -> None:
        while not self.stopped:
            try:
                result = await rollover_daily_pnl()
                if result["rolled"]:
                    self.logger.info("日切完成：%s 个实例写入 DailyPnl", result["rolled"])
                if result.get("ambiguous"):
                    # 跨账号歧义实例已在日切侧停止 + 写 P0 风险事件，
                    # 不再只是“跳过写但运行期继续清零”。
                    self.logger.error(
                        "日切账号歧义实例已停止（P0）：%s",
                        ", ".join(result["ambiguous"]),
                    )
            except Exception as exc:  # noqa: BLE001 - 日切失败不杀 supervisor
                self.logger.warning("日切失败，60 秒后重试: %s", exc)
            await asyncio.sleep(60)

    async def _run(self) -> None:
        self.logger.info("策略 supervisor 就绪（--from-db，多实例）")
        rollover_task = asyncio.create_task(self._rollover_loop(), name="day-roll")
        universe_task = asyncio.create_task(self._run_universe_coordinator(), name="universe-coordinator")
        tasks: dict[str, asyncio.Task] = {}
        failures: dict[str, int] = {}
        retry_at: dict[str, float] = {}
        loop = asyncio.get_running_loop()
        try:
            while not self.stopped:
                # F-87：先巡检权限（DB 直改兜底），再加载活动实例；同轮即可
                # 取消失权实例任务，无需额外调度器。
                try:
                    await self._enforce_active_permissions()
                except Exception as exc:  # noqa: BLE001 - 巡检失败不杀 supervisor
                    self.logger.warning("活动实例权限巡检失败：%s", exc)
                active = await get_active_instances()
                active_ids = {str(row["instance_id"]) for row in active}
                for instance_id, task in list(tasks.items()):
                    if instance_id not in active_ids:
                        task.cancel()
                        tasks.pop(instance_id, None)
                        failures.pop(instance_id, None)
                        retry_at.pop(instance_id, None)
                        self._live_history_stale_log.pop(instance_id, None)
                        self._live_universe_signatures.pop(instance_id, None)
                        self._live_universe_restart_budget.pop(instance_id, None)
                # C 批：检测 pending/block 签名变化 → 取消旧任务（优雅 flush 后在 finally 退出），
                # 下一轮从 DB 重载 runtime_config + universe state（预置新符号/解除预置）。
                for instance_id in active_ids:
                    existing = tasks.get(instance_id)
                    try:
                        signature = await self._universe_signature(instance_id)
                    except Exception:
                        self.logger.exception("实例 %s 跟踪名单签名读取失败（本轮不触发重启）", instance_id)
                        signature = None
                    recorded = self._live_universe_signatures.get(instance_id)
                    if recorded is not None and recorded == signature:
                        self._live_universe_restart_budget.pop(instance_id, None)
                    if (
                        existing is not None
                        and not existing.done()
                        and recorded is not None
                        and self._universe_needs_restart(recorded, signature)
                    ):
                        budget = self._live_universe_restart_budget.get(instance_id, 0)
                        if budget < 6:
                            self._live_universe_restart_budget[instance_id] = budget + 1
                            self.logger.info(
                                "实例 %s 跟踪名单预置/阻断状态变化，重启任务以重新加载名单与订阅（第 %d 次）",
                                instance_id,
                                budget + 1,
                            )
                            existing.cancel()
                            tasks.pop(instance_id, None)
                            failures.pop(instance_id, None)
                            retry_at.pop(instance_id, None)
                            # 等旧任务优雅 flush/退出（上限 10s）再重建，避免同实例双 runtime 并发写。
                            with contextlib.suppress(Exception):
                                await asyncio.wait({existing}, timeout=10.0)
                    self._live_universe_signatures[instance_id] = signature
                for instance_id in active_ids:
                    existing = tasks.get(instance_id)
                    if existing is not None:
                        if existing.done():
                            tasks.pop(instance_id, None)
                        continue
                    if loop.time() < retry_at.get(instance_id, 0):
                        continue
                    tasks[instance_id] = asyncio.create_task(
                        self._run_instance_guarded(instance_id, failures, retry_at),
                        name=f"instance-{instance_id}",
                    )
                await asyncio.sleep(2)
        finally:
            for task in tasks.values():
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks.values(), return_exceptions=True)
            rollover_task.cancel()
            universe_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await rollover_task
            with contextlib.suppress(asyncio.CancelledError):
                await universe_task

    async def _enforce_active_permissions(self) -> None:
        """F-87 巡检：活动实例 owner 失权（含 DB 直改）→ 走唯一写点停实例。

        每 2s 轮询一次，单条 JOIN 查询；``stop_instances_by_owner`` 幂等，
        已 STOPPED 的实例不会重复写审计（INV-87-5）。
        """
        revoked = await list_permission_revoked_owners()
        for item in revoked:
            # 单个 owner 失败不得阻断同轮其他 owner；下一轮 2s 后重试。
            try:
                stopped = await stop_instances_by_owner(
                    item["owner_id"],
                    reason=str(item["reason"]),
                    last_error=str(item["reason"]),
                    live_only=bool(item["live_only"]),
                    actor="system",
                )
            except Exception as exc:  # noqa: BLE001 - 单个 owner 权限巡检失败只记日志，不影响其它 owner
                self.logger.error(
                    "权限巡检停止实例失败 owner=%s reason=%s: %s",
                    item["owner_id"],
                    item["reason"],
                    exc,
                )
                continue
            if stopped:
                self.logger.warning(
                    "权限巡检停止实例 owner=%s reason=%s instances=%s",
                    item["owner_id"],
                    item["reason"],
                    ",".join(stopped),
                )

    async def _run_instance_guarded(
        self,
        instance_id: str,
        failures: dict[str, int],
        retry_at: dict[str, float],
    ) -> None:
        """单实例任务兜底：异常置 RECOVERING + 退避，不拖垮其它实例。"""
        try:
            await self._run_instance(instance_id)
            failures.pop(instance_id, None)
            retry_at.pop(instance_id, None)
            self._live_history_stale_log.pop(instance_id, None)
        except AccountBindingChanged as exc:
            # P0：实例绑定账号已离线，实例已置 STOPPED 并写审计/风险事件；
            # 不进入 RECOVERING 重试，避免自动用新账号重启旧持仓策略。
            self.logger.error("策略实例 %s 因绑定账号离线已停止：%s", instance_id, exc)
            failures.pop(instance_id, None)
            retry_at.pop(instance_id, None)
            self._live_history_stale_log.pop(instance_id, None)
            return
        except asyncio.CancelledError:
            raise
        except HistoryStaleError as exc:
            # 历史 dirty 未修复一致：保持 RECOVERING 并按现有退避重试；
            # 不打印完整堆栈，也不清 dirty/伪装 RUNNING。
            count = failures.get(instance_id, 0) + 1
            failures[instance_id] = count
            delay = min(30.0, 2.0 * (2 ** min(count, 4)))
            retry_at[instance_id] = asyncio.get_running_loop().time() + delay
            self._log_history_stale(instance_id, exc, delay)
            with contextlib.suppress(Exception):
                await set_instance_status(instance_id, "RECOVERING", str(exc))
        except Exception as exc:
            count = failures.get(instance_id, 0) + 1
            failures[instance_id] = count
            delay = min(30.0, 2.0 * (2 ** min(count, 4)))
            retry_at[instance_id] = asyncio.get_running_loop().time() + delay
            self._live_history_stale_log.pop(instance_id, None)
            self.logger.exception("策略实例 %s 未处理异常: %s", instance_id, exc)
            with contextlib.suppress(Exception):
                await set_instance_status(instance_id, "RECOVERING", str(exc))
            with contextlib.suppress(Exception):
                await record_audit(
                    "strategy.crash",
                    "system",
                    {"instance_id": instance_id, "error": str(exc)},
                )
            self.logger.warning("策略实例 %s 将在 %.1fs 后重试", instance_id, delay)

    def _log_history_stale(self, instance_id: str, exc: HistoryStaleError, delay: float) -> None:
        """历史新鲜度门禁 WARNING：同原因限频，原因变化立即输出。"""
        message = str(exc)
        now = time.monotonic()
        previous = self._live_history_stale_log.get(instance_id)
        if previous is not None and previous[0] == message and now - previous[1] < HISTORY_STALE_LOG_INTERVAL_SECONDS:
            return
        self._live_history_stale_log[instance_id] = (message, now)
        self.logger.warning(
            "策略实例 %s 启动被历史新鲜度门禁拦截（%.1fs 后重试）：%s",
            instance_id,
            delay,
            message,
        )

    async def _stop_private_access(
        self,
        live: LiveInstance,
        detail: str,
        *,
        owner_id: object = None,
    ) -> None:
        """SDK 运行时命中私有访问：终止实例并留事件/审计（不自动重启）。"""
        payload = {
            "instance_id": live.instance_id,
            "owner_id": owner_id,
            "account_id": live.account_id,
            "reason_code": "SDK_PRIVATE_ACCESS",
            "reason": detail,
        }
        self.logger.error("策略实例 %s 命中 SDK 私有访问，终止：%s", live.instance_id, detail)
        with contextlib.suppress(Exception):
            await log_message(live.instance_id, f"SDK 私有访问，实例已停止：{detail}", "ERROR")
        with contextlib.suppress(Exception):
            await record_audit("strategy.sdk_private_access", "system", payload)
        with contextlib.suppress(Exception):
            await record_risk_event("SDK_PRIVATE_ACCESS", RiskSeverity.CRITICAL, live.instance_id, payload)
        with contextlib.suppress(Exception):
            await append_state_event(
                live.instance_id,
                "STATE_INVALID",
                severity="ERROR",
                account_id=live.account_id,
                payload={"error": "SDK_PRIVATE_ACCESS"},
                reason=detail[:200],
            )
        with contextlib.suppress(Exception):
            await set_instance_status(live.instance_id, "STOPPED", detail)
        with contextlib.suppress(Exception):
            await delete_runtime_state(live.instance_id)

    async def _reject_live_instance(
        self,
        instance_id: str,
        code: str,
        message: str,
        payload: dict[str, object],
    ) -> None:
        """新 live 路径 fail-closed：停止实例并写审计/风险事件，不启动旧运行时。"""
        detail = {
            "instance_id": instance_id,
            "owner_id": payload.get("owner_id"),
            "runtime_kind": payload.get("runtime_kind"),
            "execution_environment": payload.get("execution_environment"),
            "reason_code": code,
            "reason": message,
        }
        self.logger.error("%s：%s", instance_id, message)
        with contextlib.suppress(Exception):
            await log_message(instance_id, message, "ERROR")
        with contextlib.suppress(Exception):
            await record_audit("strategy.live_rejected", "system", detail)
        with contextlib.suppress(Exception):
            await record_risk_event(code, RiskSeverity.HIGH, instance_id, detail)
        with contextlib.suppress(Exception):
            await set_instance_status(instance_id, "STOPPED", message)

    async def _run_live_instance(self, instance_id: str, payload: dict[str, object]) -> None:
        """IR/CODE 生产入口（LEGACY 不会进入本函数）。"""
        environment = str(payload.get("execution_environment") or "").upper()
        owner_id = payload.get("owner_id")
        raw_account_id = payload.get("account_id")
        bound_account_id = raw_account_id if isinstance(raw_account_id, int) else None
        try:
            runtime_account_id = await resolve_runtime_account(
                instance_id=instance_id, bound_account_id=bound_account_id
            )
        except NoActiveAccountError as exc:
            await self._reject_live_instance(instance_id, "NO_ACTIVE_ACCOUNT", str(exc), payload)
            return
        try:
            live = await load_live_instance(instance_id)
        except (StrategyContractViolation, ValidationError) as exc:
            code = str(getattr(exc, "code", "LIVE_INSTANCE_INVALID"))
            await self._reject_live_instance(instance_id, code, str(exc), payload)
            return
        if live is None:
            return
        if live.account_id != runtime_account_id:
            await self._reject_live_instance(
                instance_id,
                "ACCOUNT_BINDING_CHANGED",
                "实例绑定账号与运行期账号不一致，拒绝启动",
                payload,
            )
            return
        if live.status not in LIVE_ACTIVE_STATUSES:
            return
        # SIM/LIVE 共用同一 runtime/OrderCommand/trade_gateway，只在
        # 启动门禁与执行前门禁按账号环境分开关；LIVE 任何一项不满足都
        # fail-closed（不降级 SIM、不回退旧运行时）。
        gate = await evaluate_live_gate(live)
        if not gate.allowed:
            await self._reject_live_instance(
                instance_id,
                gate.reason_code or LIVE_DISABLED_CODE,
                gate.reason or LIVE_DISABLED_MESSAGE,
                {**payload, **gate.detail, "gate": "startup"},
            )
            return
        if environment and environment != gate.environment:
            await self._reject_live_instance(
                instance_id,
                "EXECUTION_ENV_MISMATCH",
                "实例启动快照环境与绑定账号实际环境不一致，拒绝启动",
                {
                    **payload,
                    **gate.detail,
                    "payload_environment": environment,
                },
            )
            return
        live = replace(live, environment=gate.environment)
        raw_positions = payload.get("positions")
        external_positions = (
            {str(item["symbol"]) for item in raw_positions if isinstance(item, dict) and item.get("symbol")}
            if isinstance(raw_positions, list)
            else set()
        )
        await self._run_live_loop(
            live,
            owner_id=owner_id,
            external_positions=external_positions,
            retained_only=gate.retained_only,
        )

    async def _run_live_loop(
        self,
        live: LiveInstance,
        *,
        owner_id: object = None,
        external_positions: set[str] | None = None,
        retained_only: bool = False,
    ) -> None:
        """单实例 live 主循环：bar → runtime → 落库 → trade.order → 回执。

        SIM/LIVE 共用本循环；环境差异只在 ``strategy_live_gate`` 的启动/
        执行前门禁。``retained_only``（绑定账号已非 active）或恢复对账
        未完成时进入只减仓模式。
        """
        bus = MessageBus()
        tasks: list[asyncio.Task] = []
        runtime: LiveRuntime | None = None
        # C2：记录本任务是否创建了 flush 锁。旧任务结束时若同实例已被新任务
        # 接管（新锁已写入），finally 不得按实例 id 直接 pop 删掉新锁。
        owned_flush_lock = live.instance_id not in self._live_flush_locks
        flush_lock = self._live_flush_locks.setdefault(live.instance_id, asyncio.Lock())
        self._live_status[live.instance_id] = live.status
        self._live_retained_only[live.instance_id] = retained_only
        try:
            # 启动预热磁盘派生历史前先做新鲜度门禁；未修复一致直接抛
            # HistoryStaleError，不加载历史、不创建 runtime、不进入 RUNNING。
            if live.universe is None:
                # static：保持既有整实例 fail-closed 新鲜度门禁与加载路径。
                await self._assert_live_history_fresh(live)
                history = self._load_live_history(live)
            else:
                # auto：既有成员数据失败→blocked（只减仓）；staged 失败→仅 defer 该 symbol；
                # 成功则 cutoff 前确认 staged（cutoff 后未确认 → 抛错不进入 RUNNING）。
                live, history = await self._prepare_auto_live_start(live)
            self._prepare_live_roll_adjustment(live, history)
            runtime = create_live_runtime(live.spec, bars=history, universe=live.universe)
            runtime.enable_live()
            runtime.set_external_positions(external_positions or set())
            runtime.seed_history(history)
            # 恢复取消：新 runtime 的 intents 为空（restore_snapshot 不复活 PENDING），
            # 真实取消由下面的 recover_instance_intents 完成：按 gate 把已移除品种的
            # PENDING/resting OPEN 取消理由记为 UNIVERSE_REMOVED（全局 blocked 记
            # UNIVERSE_ENTRY_BLOCKED），CLOSE/保护 intent 不受影响。
            live_universe = live.universe
            universe_removed = (
                frozenset(live_universe.pending_removed)
                if live_universe is not None and live_universe.pending_status == "PENDING"
                else frozenset()
            )
            universe_block_all = bool(live_universe.block_now) if live_universe is not None else False
            # 先收敛活动 intent（PENDING 不复活；EXECUTING/UNKNOWN
            # 查订单/撤单/收敛），再加载状态/ownership；恢复保护期由
            # 对账结论决定，不无条件解除。
            async with database.session() as session:
                recovery = await recover_instance_intents(
                    session,
                    instance_id=live.instance_id,
                    account_id=live.account_id,
                    universe_removed=universe_removed,
                    universe_block_all=universe_block_all,
                )
                snapshot = await load_runtime_snapshot(
                    session,
                    instance_id=live.instance_id,
                    kind=live.spec.kind,
                    account_id=live.account_id,
                )
            runtime.restore_snapshot(snapshot)
            diffs = await self._recovery_ownership_diffs(live)
            can_trade = recovery.can_trade and not diffs
            with contextlib.suppress(Exception):
                await record_audit(
                    AUDIT_INTENT_RECOVERY,
                    "system",
                    recovery_audit_payload(live.instance_id, recovery, ownership_diffs=diffs),
                )
            if diffs:
                with contextlib.suppress(Exception):
                    await record_audit(
                        AUDIT_RECOVERY_CONSISTENCY,
                        "system",
                        {
                            "instance_id": live.instance_id,
                            "account_id": live.account_id,
                            "environment": live.environment,
                            "diffs": list(diffs),
                        },
                    )
                with contextlib.suppress(Exception):
                    await log_message(
                        live.instance_id,
                        "重启恢复：ownership 与柜台持仓不一致，仅允许减仓/保护",
                        "WARNING",
                    )
            if can_trade:
                # 启动阶段已用历史闭合 bar 预热、并从 DB 恢复状态/ownership/
                # 水位；不重放历史信号（会重复开仓），此处结束恢复保护期。
                runtime.complete_recovery()
            elif runtime.recovering:
                with contextlib.suppress(Exception):
                    await log_message(
                        live.instance_id,
                        "重启恢复：存在未收敛订单或柜台不一致，保持只减仓",
                        "WARNING",
                    )
            if live.status == DRAINING_STATUS or retained_only:
                runtime.set_draining(True)
            if live.spec.kind == "CODE":
                # CODE 必须在每实例 bwrap worker 内执行；启动失败
                # fail-closed（抛 SandboxUnavailable/SandboxError → supervisor 退避重试），
                # 绝不在父进程补执行用户代码。
                await runtime.start_code_sandbox()
            await self._flush_live(runtime, live)
            if live.universe is not None:
                # 预取消的 resting OPEN 立即写 CANCEL outbox；CLOSE/保护订单不受影响。
                with contextlib.suppress(Exception):
                    await self._apply_resting_cancels(runtime, live)
            self.logger.info(
                "策略实例 %s 进入 live runtime（%s/%s，品种=%s）",
                live.instance_id,
                live.spec.kind,
                live.environment,
                ",".join(live.symbols),
            )
            with contextlib.suppress(Exception):
                await log_message(
                    live.instance_id,
                    f"已加载 {live.spec.kind} live runtime（{live.environment}），等待闭合 bar",
                    "INFO",
                )
            with contextlib.suppress(Exception):
                await record_audit(
                    "strategy.live_started",
                    "system",
                    {
                        "instance_id": live.instance_id,
                        "owner_id": owner_id,
                        "runtime_kind": live.spec.kind,
                        "environment": live.environment,
                        "symbols": list(live.symbols),
                        "last_event_seq": snapshot.last_event_seq,
                    },
                )
            with contextlib.suppress(Exception):
                await set_instance_status(live.instance_id, "RUNNING")
            tasks = [
                asyncio.create_task(
                    self._consume_live_bars(runtime, live, bus),
                    name=f"live-bars-{live.instance_id}",
                ),
                asyncio.create_task(
                    self._consume_live_order_status(runtime, live, bus),
                    name=f"live-status-{live.instance_id}",
                ),
                asyncio.create_task(
                    self._monitor_live(runtime, live),
                    name=f"live-monitor-{live.instance_id}",
                ),
            ]
            done, _pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task_error = task.exception()
                if task_error is not None:
                    if isinstance(task_error, SdkPrivateAccessError):
                        # INV-SDK-04：运行时命中私有属性访问 → 终止实例，
                        # 不进入 RECOVERING 自动重启（用户代码需重写）。
                        await self._stop_private_access(live, str(task_error), owner_id=owner_id)
                        return
                    raise task_error
        except asyncio.CancelledError:
            # 预置触发优雅重启：先 flush 当前状态/ownership/outbox 再退出，下一任务从 DB 重载。
            if runtime is not None:
                with contextlib.suppress(Exception):
                    await self._flush_live(runtime, live)
            raise
        finally:
            if runtime is not None:
                await runtime.stop_code_sandbox()
            # 实例退出（停止/崩溃/respawn）清理当前态缓存；重启后由
            # 下一次 flush 从 DB 快照回填，不产生交易事件。
            with contextlib.suppress(Exception):
                await delete_runtime_state(live.instance_id)
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            self._drop_flush_lock(live.instance_id, owned=owned_flush_lock, lock=flush_lock)
            self._live_status.pop(live.instance_id, None)
            self._live_retained_only.pop(live.instance_id, None)
            self._live_bar_selectors.pop(live.instance_id, None)
            self._live_roll_adjusters.pop(live.instance_id, None)
            await bus.close()

    async def _run_instance(self, instance_id: str) -> None:
        payload = await load_runtime_payload(instance_id)
        if payload is None:
            return
        status = str(payload.get("status", "STOPPED"))
        if status not in LIVE_ACTIVE_STATUSES:
            return
        runtime_kind = str(payload.get("runtime_kind") or "").strip().upper()
        if runtime_kind in {"IR", "CODE"}:
            # IR/CODE 一律走新 live 运行时；旧 sandbox 不再承接。
            await self._run_live_instance(instance_id, payload)
            return
        # LEGACY / NULL（迁移前历史行）一律只读；旧 sandbox supervisor
        # 已删除，不得回退旧运行时，也不得加载旧 pending。
        await self._reject_live_instance(
            instance_id,
            "LEGACY_STRATEGY_RETIRED",
            "历史策略实例只读，不能启动；请迁移为 IR/CODE 版本与实例",
            payload,
        )
