"""strategy_core：策略引擎进程。

默认 `--from-db`：作为 supervisor 从 PG 加载活动 StrategyInstance，
加载用户策略代码/state/持仓，预热历史后订阅 Redis md.bar.*；
崩溃由 compose 重启后自动恢复（只恢复，不要求用户重配）。

无 `--from-db` 时保留旧的 ShadowEngine CLI 调试链路。
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
from datetime import UTC, datetime
from decimal import Decimal

import redis.asyncio as redis

from ..common.errors import ValidationError
from ..common.instrument_registry import get_instrument
from ..common.settings import settings
from ..common.types import Price, Quantity
from ..sandbox import SandboxError, SandboxProcess
from ..sandbox_protocol import bar_to_payload
from ..trading.application.account_service import AccountService
from ..trading.application.day_roll import rollover_daily_pnl
from ..trading.application.dtos import Bar
from ..trading.application.pending_signal_service import (
    RISK_PENDING_STORE_UNAVAILABLE,
    apply_pending_ops,
    cancel_inactive_pending,
    expire_pending,
    load_instrument_gap_limits,
    load_pending_for_instance,
    mark_pending_executed,
)
from ..trading.application.shadow import ShadowConfig, ShadowEngine
from ..trading.application.strategy_runtime import (
    HISTORY_LIMIT,
    RISK_PENDING_ACCOUNT_MISMATCH,
    StrategyRuntimeError,
    _minutes,
)
from ..trading.application.strategy_service import (
    get_active_instances,
    get_instance_status,
    heartbeat,
    list_permission_revoked_owners,
    load_runtime_payload,
    log_message,
    record_audit,
    record_risk_event,
    save_state,
    set_instance_status,
    stop_instances_by_owner,
)
from ..trading.domain.model.order import Direction, Offset
from ..trading.infrastructure.messaging.bus import MessageBus
from ..trading.infrastructure.messaging.bus_order_port import BusOrderPort, command_to_payload
from ..trading.infrastructure.parquet_store import load_bars
from .base import ProcessBase

# P0 运行期账号绑定：运行中每 5 秒（或每次下单前）校验激活账号未变化。
ACCOUNT_CHECK_INTERVAL_SECONDS = 5.0
ACCOUNT_BINDING_CHANGED_RULE = "STRATEGY_ACCOUNT_BINDING_CHANGED"
# F-82 A1-6b：用户 state 保存失败不得阻断已落库 PENDING 的订单发布，
# 否则 PENDING 会卡在 EXECUTING 且订单未发（意图丢失）。
PENDING_STATE_SAVE_FAILED = "PENDING_STATE_SAVE_FAILED"
# F-82 A1-6c：过期/失权 PENDING 的巡检周期。状态判定以 DB 为准，重启后
# supervisor 启动即跑一轮，不依赖内存定时器（D-82-10 / INV-82-12）。
PENDING_MAINTENANCE_INTERVAL_SECONDS = 30.0


class NoActiveAccountError(RuntimeError):
    """非 SHADOW 实例启动时没有激活交易账号（fail-closed：拒绝启动）。"""


class AccountBindingChanged(RuntimeError):
    """运行中激活交易账号变化：停止实例，禁止跨账号发单。"""

    def __init__(
        self,
        instance_id: str,
        bound_account_id: int | None,
        current_account_id: int | None,
    ) -> None:
        self.instance_id = instance_id
        self.bound_account_id = bound_account_id
        self.current_account_id = current_account_id
        super().__init__(
            f"策略实例 {instance_id} 运行期账号已变化"
            f"（启动绑定 {bound_account_id} → 当前激活 {current_account_id}），已停止实例"
        )


async def resolve_runtime_account(
    *, instance_id: str, owner_id: int | None, mode: str
) -> int | None:
    """启动时解析一次实例运行期账号（P0）。

    - SHADOW 不绑定交易账号，返回 None；
    - 非 SHADOW 必须有激活账号，否则抛 NoActiveAccountError（拒绝启动）；
    - 返回的账号写入运行期状态，运行中不再每批重新解析。
    """
    if str(mode).upper() == "SHADOW":
        return None
    account_id = (
        await AccountService().get_active_id(owner_id=int(owner_id))
        if owner_id is not None
        else None
    )
    if account_id is None:
        raise NoActiveAccountError(
            f"策略实例 {instance_id} 所属用户没有激活交易账号，拒绝启动非 SHADOW 实例"
        )
    return int(account_id)


async def ensure_runtime_account(
    *, instance_id: str, owner_id: int | None, runtime_account_id: int | None
) -> int | None:
    """运行期校验激活账号未变化；变化抛 AccountBindingChanged。"""
    current = (
        await AccountService().get_active_id(owner_id=int(owner_id))
        if owner_id is not None
        else None
    )
    if current != runtime_account_id:
        raise AccountBindingChanged(instance_id, runtime_account_id, current)
    return current


def _payload_to_bar(payload: dict) -> Bar:
    # F-82：三态透传。缺字段/非 bool → None（fail-closed 非终态），
    # 不能默认 True，否则旧发布端的 forming bar 会被当成定稿驱动决策。
    raw_final = payload.get("final")
    return Bar(
        symbol=str(payload["symbol"]),
        interval_minutes=int(payload["interval_minutes"]),
        ts=datetime.fromisoformat(str(payload["ts"])),
        open=Price(Decimal(str(payload["open"]))),
        high=Price(Decimal(str(payload["high"]))),
        low=Price(Decimal(str(payload["low"]))),
        close=Price(Decimal(str(payload["close"]))),
        volume=Quantity(Decimal(str(payload["volume"]))),
        open_interest=Quantity(Decimal(str(payload.get("open_interest", 0)))),
        contract=str(payload.get("contract", "")),
        final=raw_final if isinstance(raw_final, bool) else None,
    )


async def _heartbeat() -> None:
    """Redis 心跳（healthz 监控用，与 ProcessBase 同款 key/TTL）+ 内存采样。"""
    client = redis.from_url(settings.redis_url, decode_responses=True)
    key = f"{settings.redis_key_prefix}:proc:strategy_core:hb"
    mem_key = f"{settings.redis_key_prefix}:proc:strategy_core:mem"
    try:
        while True:
            await client.set(key, datetime.now(UTC).isoformat(), ex=15)
            rss = ProcessBase._rss_kb()
            if rss is not None:
                await client.set(mem_key, rss, ex=15)
            await asyncio.sleep(5)
    finally:
        await client.aclose()


class StrategyCore(ProcessBase):
    name = "strategy_core"

    async def _run(self) -> None:
        self.logger.info("策略引擎就绪（调试/空跑模式）")
        while not self.stopped:
            await asyncio.sleep(1)


class StrategySupervisor(ProcessBase):
    """从 PG 加载全部活动策略实例，每个实例一个 bwrap 沙箱 worker。"""

    name = "strategy_core"

    async def _rollover_loop(self) -> None:
        while not self.stopped:
            try:
                result = await rollover_daily_pnl()
                if result["rolled"]:
                    self.logger.info("日切完成：%s 个实例写入 DailyPnl", result["rolled"])
                if result.get("ambiguous"):
                    # P1-5：跨账号歧义实例已在日切侧停止 + 写 P0 风险事件，
                    # 不再只是“跳过写但运行期继续清零”。
                    self.logger.error(
                        "日切账号歧义实例已停止（P0）：%s",
                        ", ".join(result["ambiguous"]),
                    )
            except Exception as exc:  # noqa: BLE001 - 日切失败不杀 supervisor
                self.logger.warning("日切失败，60 秒后重试: %s", exc)
            await asyncio.sleep(60)

    async def _pending_maintenance_loop(self) -> None:
        """周期清理过期/失权 PENDING（A1-6c）；单次失败不杀 supervisor。"""
        while not self.stopped:
            try:
                await self._maintain_pending()
            except Exception as exc:  # noqa: BLE001 - 维护失败不拖垮实例调度
                self.logger.warning(
                    "PENDING 维护失败，%.0fs 后重试: %s",
                    PENDING_MAINTENANCE_INTERVAL_SECONDS,
                    exc,
                )
            await asyncio.sleep(PENDING_MAINTENANCE_INTERVAL_SECONDS)

    async def _maintain_pending(self) -> None:
        """把超期 PENDING 置 EXPIRED、失权/停机实例的 PENDING 置 CANCELLED。"""
        expired = await expire_pending()
        if expired:
            self.logger.info("PENDING 过期清理：%s 条", len(expired))
        cancelled = await cancel_inactive_pending()
        if cancelled:
            self.logger.warning(
                "PENDING 取消（实例停止/用户禁用/实盘撤销/账号失效）：%s 条", len(cancelled)
            )

    async def _run(self) -> None:
        self.logger.info("策略 supervisor 就绪（--from-db，多实例）")
        rollover_task = asyncio.create_task(self._rollover_loop(), name="day-roll")
        pending_task = asyncio.create_task(
            self._pending_maintenance_loop(), name="pending-maintenance"
        )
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
            with contextlib.suppress(asyncio.CancelledError):
                await rollover_task
            pending_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await pending_task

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
            except Exception as exc:  # noqa: BLE001 - 单 owner 隔离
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
        except AccountBindingChanged as exc:
            # P0：账号已切换，实例已置 STOPPED 并写审计/风险事件；
            # 不进入 RECOVERING 重试，避免自动用新账号重启旧持仓策略。
            self.logger.error("策略实例 %s 因激活账号变更已停止：%s", instance_id, exc)
            failures.pop(instance_id, None)
            retry_at.pop(instance_id, None)
            return
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 单实例隔离
            count = failures.get(instance_id, 0) + 1
            failures[instance_id] = count
            delay = min(30.0, 2.0 * (2 ** min(count, 4)))
            retry_at[instance_id] = asyncio.get_running_loop().time() + delay
            if isinstance(exc, StrategyRuntimeError):
                self.logger.error("策略实例 %s 运行异常: %s", instance_id, exc)
            else:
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

    async def _run_instance(self, instance_id: str) -> None:
        payload = await load_runtime_payload(instance_id)
        if payload is None:
            return
        status = str(payload.get("status", "STOPPED"))
        if status not in {"STARTING", "RECOVERING", "RUNNING"}:
            return
        mode = str(payload.get("mode", "SHADOW"))
        owner_id = payload.get("owner_id")
        # P0：启动时解析一次账号并写运行期状态；运行中不再每批 get_active_id。
        try:
            runtime_account_id = await resolve_runtime_account(
                instance_id=instance_id, owner_id=owner_id, mode=mode
            )
        except NoActiveAccountError as exc:
            self.logger.error("%s", exc)
            await log_message(instance_id, str(exc), "ERROR")
            await record_audit(
                "strategy.no_active_account",
                "system",
                {"instance_id": instance_id, "owner_id": owner_id, "mode": mode},
            )
            await set_instance_status(instance_id, "STOPPED", str(exc))
            return
        if runtime_account_id is not None:
            # W2-02/P0：实盘/仿真实例只恢复该账号的成交/持仓，A/B 不合并。
            filtered = await load_runtime_payload(instance_id, account_id=runtime_account_id)
            if filtered is None:
                return
            payload = filtered
        payload["runtime_account_id"] = runtime_account_id
        recovering = status in {"RECOVERING", "RUNNING"}

        # F-82 A1-6c：启动前先清理过期/失权 PENDING（重启窗口内不得执行旧意图）。
        # 以 DB 状态为起点，不依赖内存定时器；失败向上抛 → RECOVERING（fail-closed）。
        await expire_pending(instance_id=instance_id)
        await cancel_inactive_pending(instance_id=instance_id)

        # F-82 A1-6b / INV-82-13：PENDING 的权威状态在 DB；读取失败向上抛，
        # 实例进入 RECOVERING，绝不以空 PENDING 启动（fail-closed）。
        pending_rows = await load_pending_for_instance(
            instance_id, account_id=runtime_account_id
        )
        gap_limits = await load_instrument_gap_limits(
            [str(item.get("symbol", "")) for item in payload.get("subscriptions") or []]
        )

        bars_payload: list[dict[str, object]] = []
        for item in payload.get("subscriptions") or []:
            symbol = str(item["symbol"])
            interval = str(item["interval"])
            bars = load_bars(symbol, interval)
            if bars:
                bars_payload.append(
                    {
                        "symbol": symbol,
                        "interval": interval,
                        "interval_minutes": _minutes(interval),
                        "bars": [bar_to_payload(bar) for bar in bars[-HISTORY_LIMIT:]],
                    }
                )
            else:
                await log_message(instance_id, f"无历史行情预热：{symbol} {interval}", "WARNING")

        sandbox = SandboxProcess(instance_id=instance_id)
        bus = MessageBus()
        tasks: list[asyncio.Task] = []
        try:
            await sandbox.start(
                {
                    "instance_id": instance_id,
                    "strategy_code": str(payload.get("code", "")),
                    "params": dict(payload.get("params") or {}),
                    "subscriptions": list(payload.get("subscriptions") or []),
                    "mode": str(payload.get("mode", "SHADOW")),
                    "capital_slice": str(payload.get("capital_slice", "1000000")),
                    "slice_peak": str(payload.get("slice_peak", "1000000")),
                    "daily_pnl": str(payload.get("daily_pnl", "0")),
                    "state": dict(payload.get("state") or {}),
                    "positions": list(payload.get("positions") or []),
                    "recovering": recovering,
                    "bars": bars_payload,
                    "pending": pending_rows,
                    "gap_limits": gap_limits,
                    "account_id": runtime_account_id,
                }
            )
            tasks = [
                asyncio.create_task(
                    self._consume_worker(
                        sandbox,
                        instance_id,
                        bus,
                        recovering,
                        owner_id=owner_id,
                        mode=mode,
                        runtime_account_id=runtime_account_id,
                        strategy_version_pk=payload.get("strategy_version_pk"),
                    ),
                    name=f"worker-{instance_id}",
                ),
                asyncio.create_task(
                    self._consume_bars(sandbox, instance_id, payload),
                    name=f"bars-{instance_id}",
                ),
                asyncio.create_task(
                    self._monitor(sandbox, instance_id),
                    name=f"monitor-{instance_id}",
                ),
                asyncio.create_task(
                    self._watchdog(sandbox),
                    name=f"watchdog-{instance_id}",
                ),
            ]
            if str(payload.get("mode", "SHADOW")).upper() != "SHADOW":
                tasks.append(
                    asyncio.create_task(
                        self._consume_fills(sandbox, instance_id, bus),
                        name=f"fills-{instance_id}",
                    )
                )
            done, _pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task_error = task.exception()
                if task_error is not None:
                    raise task_error
        finally:
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            await sandbox.stop()
            await sandbox.close()
            await bus.close()

    async def _ensure_account_unchanged(
        self,
        instance_id: str,
        owner_id: int | None,
        runtime_account_id: int | None,
    ) -> None:
        """P0：激活账号变化 → 写审计/P0 风险事件并停止实例，禁止跨账号发单。"""
        try:
            await ensure_runtime_account(
                instance_id=instance_id,
                owner_id=owner_id,
                runtime_account_id=runtime_account_id,
            )
        except AccountBindingChanged as exc:
            detail = {
                "instance_id": instance_id,
                "owner_id": owner_id,
                "bound_account_id": runtime_account_id,
                "current_account_id": exc.current_account_id,
            }
            self.logger.error("%s", exc)
            await log_message(instance_id, str(exc), "ERROR")
            await record_audit("strategy.account_binding_changed", "system", detail)
            await record_risk_event(
                ACCOUNT_BINDING_CHANGED_RULE, "P0", instance_id, detail
            )
            await set_instance_status(instance_id, "STOPPED", str(exc))
            raise

    async def _consume_worker(
        self,
        sandbox: SandboxProcess,
        instance_id: str,
        bus: MessageBus,
        recovering: bool,
        *,
        owner_id: int | None,
        mode: str,
        runtime_account_id: int | None,
        strategy_version_pk: int | None = None,
    ) -> None:
        shadow = mode.upper() == "SHADOW"
        # 负值确保首条消息做一次基线校验（loop.time() 起点不保证 > 5s）。
        last_account_check = -ACCOUNT_CHECK_INTERVAL_SECONDS
        async for message in sandbox.messages():
            kind = str(message.get("type", ""))
            if kind == "error":
                raise SandboxError(str(message.get("error", "sandbox worker error")))
            orders = list(message.get("orders") or [])
            pending_ops = list(message.get("pending_ops") or [])
            if not shadow:
                loop_time = asyncio.get_running_loop().time()
                # 下单前必须校验；空闲时也周期巡检，账号切换后立即停实例。
                if orders or loop_time - last_account_check >= ACCOUNT_CHECK_INTERVAL_SECONDS:
                    last_account_check = loop_time
                    await self._ensure_account_unchanged(
                        instance_id, owner_id, runtime_account_id
                    )
            # F-82 A1-6b / INV-82-11：PENDING 状态必须先 DB 提交成功，
            # 之后才允许 publish 订单；失败则不下单，实例 RECOVERING。
            transitions: list[dict] = []
            if pending_ops:
                try:
                    transitions = await apply_pending_ops(
                        instance_id,
                        [dict(op) for op in pending_ops],
                        owner_id=owner_id,
                        account_id=runtime_account_id,
                        strategy_version_pk=strategy_version_pk,
                    )
                except Exception as exc:  # noqa: BLE001 - fail-closed：不发布订单
                    detail = {"instance_id": instance_id, "error": str(exc)}
                    self.logger.error("实例 %s PENDING 落库失败，拒绝发布订单：%s", instance_id, exc)
                    with contextlib.suppress(Exception):
                        await record_risk_event(
                            RISK_PENDING_STORE_UNAVAILABLE,
                            "P1",
                            instance_id,
                            detail,
                        )
                    with contextlib.suppress(Exception):
                        await set_instance_status(instance_id, "RECOVERING", str(exc))
                    with contextlib.suppress(Exception):
                        await record_audit(
                            "strategy.pending_store_unavailable", "system", detail
                        )
                    raise
            if "state" in message:
                last_bar_ts = (
                    datetime.fromisoformat(str(message["last_bar_ts"]))
                    if message.get("last_bar_ts")
                    else None
                )
                try:
                    await save_state(
                        instance_id,
                        dict(message.get("state") or {}),
                        last_bar_ts,
                        daily_pnl=Decimal(str(message.get("daily_pnl", "0"))),
                    )
                except ValidationError:
                    # 实例已删除：不再发单/继续消费（fail-closed）。
                    self.logger.info("实例 %s 已删除，停止保存最终状态", instance_id)
                    return
                except Exception as exc:  # noqa: BLE001 - 不阻断 PENDING 订单发布
                    detail = {"instance_id": instance_id, "error": str(exc)}
                    self.logger.warning(
                        "实例 %s 状态保存失败（继续发布已落库 PENDING 订单）：%s",
                        instance_id,
                        exc,
                    )
                    with contextlib.suppress(Exception):
                        await record_risk_event(
                            PENDING_STATE_SAVE_FAILED, "P1", instance_id, detail
                        )
                    with contextlib.suppress(Exception):
                        await record_audit(
                            "strategy.pending_state_save_failed", "system", detail
                        )
            rejected_order_ids = {
                str(order_id)
                for item in transitions
                if not item.get("applied")
                for order_id in item.get("order_ids") or []
            }
            # INV-82-15：PENDING 订单账号必须来自快照，且与运行期绑定一致；
            # 禁止用运行期账号覆盖（否则停机换账号后会把 A 的意图用 B 下单）。
            pending_order_accounts: dict[str, int | None] = {}
            for item in transitions:
                if not item.get("applied"):
                    continue
                for order_id in item.get("order_ids") or []:
                    pending_order_accounts[str(order_id)] = item.get("account_id")
            for order in orders:
                payload = dict(order)
                order_id = str(payload.get("order_id") or "")
                if order_id in rejected_order_ids:
                    self.logger.warning(
                        "实例 %s PENDING 已被状态机处理，丢弃重复订单 %s",
                        instance_id,
                        payload.get("order_id"),
                    )
                    continue
                if order_id in pending_order_accounts:
                    pending_account_id = pending_order_accounts[order_id]
                    if pending_account_id != runtime_account_id:
                        mismatch_detail: dict[str, object] = {
                            "instance_id": instance_id,
                            "order_id": order_id,
                            "pending_account_id": pending_account_id,
                            "runtime_account_id": runtime_account_id,
                        }
                        self.logger.error(
                            "实例 %s PENDING 订单账号不一致，拒绝发布 %s",
                            instance_id,
                            order_id,
                        )
                        with contextlib.suppress(Exception):
                            await record_risk_event(
                                RISK_PENDING_ACCOUNT_MISMATCH,
                                "P1",
                                instance_id,
                                mismatch_detail,
                            )
                        with contextlib.suppress(Exception):
                            await record_audit(
                                "strategy.pending_account_mismatch",
                                "system",
                                mismatch_detail,
                            )
                        continue
                    if not shadow:
                        payload["account_id"] = pending_account_id
                elif not shadow:
                    if runtime_account_id is None:
                        raise AccountBindingChanged(instance_id, None, None)
                    # 普通信号订单：只用启动时绑定的账号。
                    payload["account_id"] = runtime_account_id
                await bus.publish_order_command(payload)
            if transitions:
                # publish 成功后 EXECUTING → EXECUTED；失败仅告警，DB 停在
                # EXECUTING 交重启对账（设计失败路径表）。
                try:
                    await mark_pending_executed(transitions)
                except Exception as exc:  # noqa: BLE001 - 订单已发，不能回滚
                    self.logger.warning(
                        "实例 %s PENDING EXECUTED 落库失败（订单已发）：%s", instance_id, exc
                    )
            for log in message.get("logs") or []:
                ts = datetime.fromisoformat(str(log["ts"])) if log.get("ts") else None
                await log_message(
                    instance_id,
                    str(log.get("message", "")),
                    str(log.get("level", "INFO")),
                    ts,
                )
            for outcome in message.get("outcomes") or []:
                await bus.publish_outcome(dict(outcome))
            # F-82：缺 final / final 冲突等观测事件只在 worker 内收集，
            # 由父进程统一落 risk_events（沙箱无 DB 凭证）。
            for observation in message.get("observations") or []:
                await record_risk_event(
                    str(observation.get("rule") or "STRATEGY_BAR_PROTOCOL"),
                    str(observation.get("severity") or "P1"),
                    instance_id,
                    dict(observation.get("detail") or {}),
                )
            if kind == "ready":
                if recovering:
                    await log_message(
                        instance_id,
                        "检测到中断，已恢复持仓/状态/历史并进入保护模式",
                        "WARNING",
                    )
                    await record_audit(
                        "strategy.recover",
                        "system",
                        {"instance_id": instance_id, "last_bar_ts": message.get("last_bar_ts")},
                    )
                await set_instance_status(instance_id, "RUNNING")
                self.logger.info("策略实例 %s 已在沙箱运行（恢复=%s）", instance_id, recovering)

    async def _consume_bars(
        self, sandbox: SandboxProcess, instance_id: str, payload: dict
    ) -> None:
        subscriptions = {
            (str(item["symbol"]), _minutes(str(item["interval"])))
            for item in payload.get("subscriptions") or []
        }
        symbols = sorted({symbol for symbol, _ in subscriptions})
        last_hb = 0.0
        loop = asyncio.get_running_loop()
        bus = MessageBus()
        try:
            async for _channel, raw in bus.subscribe(*[f"md.bar.{s}" for s in symbols]):
                try:
                    bar = _payload_to_bar(raw)
                except (KeyError, ValueError, ArithmeticError):
                    continue
                if (bar.symbol, bar.interval_minutes) not in subscriptions:
                    continue
                await sandbox.send({"type": "bar", "payload": bar_to_payload(bar)})
                now = loop.time()
                if now - last_hb > 10:
                    last_hb = now
                    await heartbeat(instance_id)
        finally:
            await bus.close()

    async def _consume_fills(self, sandbox: SandboxProcess, instance_id: str, bus: MessageBus) -> None:
        async for _channel, payload in bus.subscribe("trade.fill"):
            if str(payload.get("instance_id", "")) != instance_id:
                continue
            await sandbox.send({"type": "fill", "payload": dict(payload)})

    async def _monitor(self, sandbox: SandboxProcess, instance_id: str) -> None:
        while not self.stopped:
            status = await get_instance_status(instance_id)
            if status not in {"STARTING", "RECOVERING", "RUNNING"}:
                await sandbox.stop()
                return
            await asyncio.sleep(5)

    async def _watchdog(self, sandbox: SandboxProcess) -> None:
        while not self.stopped:
            sandbox.ensure_healthy()
            await asyncio.sleep(2)


async def run_shadow(symbols: list[str], config: ShadowConfig, mode: str = "shadow") -> None:
    """影子模式（虚拟成交）或 SIM 模式（SimNow 真实成交）。

    SIM 模式差异：
    - order_port = CtpTradeGateway（真实报单，成交由柜台异步回报）
    - engine.external_fills=True：on_bar 不做同步撮合
    - 订阅 trade.fill：把柜台成交应用到持仓（apply_fill）
    """
    instruments = {s: get_instrument(s) for s in symbols}
    # M3-e2b：sim 模式不再自持 CTP 连接——指令经 Redis trade.order 发往
    # trade_gateway（单一交易出口）。避免与出口进程双 td 连接撞 SimNow
    # 并发限制，且策略崩溃不再影响挂单/持仓状态（7×24 分层）。
    bus_port: BusOrderPort | None = None
    if mode == "sim":
        bus_port = BusOrderPort()
    engine = ShadowEngine(config, instruments, order_port=bus_port, external_fills=(mode == "sim"))
    bus = MessageBus()
    print(f"[strategy_core] {mode} 实例 {config.instance_id} 就绪，订阅 {len(symbols)} 个品种", flush=True)
    bar_count = 0
    outcome_count = 0
    heartbeat_task = asyncio.create_task(_heartbeat())
    fill_task = asyncio.create_task(_consume_fills(engine, bus)) if mode == "sim" else None
    drain_task = (
        asyncio.create_task(_drain_orders(bus_port, bus)) if bus_port is not None else None
    )
    try:
        async for _channel, payload in bus.subscribe(*[f"md.bar.{s}" for s in symbols]):
            bar = _payload_to_bar(payload)
            # F-82：legacy 影子/SIM 链路同样只对 final 决策；缺 final 按非终态跳过。
            if bar.final is not True:
                if bar.final is None:
                    print(
                        f"[strategy_core] 忽略缺 final 的 bar：{bar.symbol} {bar.ts}",
                        flush=True,
                    )
                continue
            results = engine.on_bar(bar)
            bar_count += 1
            for outcome in results:
                outcome_count += 1
                await bus.publish_outcome(
                    {
                        "instance_id": outcome.signal.instance_id,
                        "symbol": outcome.signal.symbol,
                        "direction": str(outcome.signal.direction),
                        "status": outcome.status,
                        "reason": outcome.reason,
                        "lots": outcome.lots,
                        "binding_layer": outcome.binding_layer,
                        "order_id": outcome.order_id,
                        "ts": bar.ts.isoformat(),
                    }
                )
                print(
                    f"[strategy_core] {outcome.status:9} {outcome.signal.symbol} "
                    f"lots={outcome.lots} {outcome.reason or ''}",
                    flush=True,
                )
            # SIM 模式：按柜台资金快照更新权益（持仓由 fill 消费协程应用）
            # M3-e2b：CtpAccount 依赖本地 gateway——已移除；
            # 权益更新改由 trade_gateway 的资金回报/DB 侧提供（TODO: M3-e3）

            if bar_count % 50 == 0:
                print(
                    f"[strategy_core] 已处理 {bar_count} 根 bar，信号 {outcome_count} 个，"
                    f"权益 {engine.portfolio.equity}",
                    flush=True,
                )
    finally:
        heartbeat_task.cancel()
        if fill_task is not None:
            fill_task.cancel()
        if drain_task is not None:
            drain_task.cancel()
        await bus.close()


async def _consume_fills(engine: ShadowEngine, bus: MessageBus) -> None:
    """SIM 模式：消费 trade.fill（trade_gateway 广播）→ 应用到持仓。

    M3-e2b：订单状态在 trade_gateway 侧（本地无 gateway.query）——直接
    用 fill payload 还原成轻量订单对象（字段与 adapters._on_trade 发布
    的一致）。
    """
    async for _channel, payload in bus.subscribe("trade.fill"):
        order_id = str(payload.get("order_id", ""))
        order = _fill_payload_to_order(payload)
        if order is not None:
            engine.apply_fill(order)
            print(f"[strategy_core] 成交应用 {order_id} {order.status}", flush=True)


class _FillOrder:
    """成交回报还原的轻量订单（仅 _apply_fills 需要的字段）。

    M1：``filled_quantity`` 字段语义在这里是**本笔**成交量（payload
    ``quantity``），``avg_fill_price`` 是**本笔**成交价（payload ``price``）。
    订单累计量在 payload ``filled_quantity``，不可用于持仓增减。
    """

    def __init__(self, payload: dict[str, object]) -> None:
        self.contract = str(payload.get("contract", ""))
        self.symbol = "".join(ch for ch in self.contract if not ch.isdigit())
        self.direction = Direction(str(payload.get("direction", "LONG")))
        self.offset = Offset(str(payload.get("offset", "OPEN")))
        self.filled_quantity = int(
            Decimal(str(payload.get("quantity") or payload.get("filled_quantity", "0")))
        )
        price = payload.get("price") or payload.get("avg_fill_price")
        self.avg_fill_price = Decimal(str(price)) if price else None
        self.status = str(payload.get("status", ""))
        # P1-2：trade_id 用于策略侧幂等（重复回报不重复加仓/计盈亏）。
        self.trade_id = str(payload.get("trade_id") or "").strip() or None


def _fill_payload_to_order(payload: dict[str, object]) -> _FillOrder | None:
    try:
        return _FillOrder(payload)
    except (ValueError, ArithmeticError):
        return None


async def _drain_orders(bus_port: BusOrderPort, bus: MessageBus) -> None:
    """把待发指令发布到 trade.order（由 trade_gateway 执行）。"""
    while True:
        try:
            for command in bus_port.drain():
                await bus.publish_order_command(command_to_payload(command))
                print(
                    f"[strategy_core] 指令已发 {command.contract} "
                    f"{command.direction} {command.offset} {command.quantity}",
                    flush=True,
                )
        except Exception as exc:  # noqa: BLE001 - 发布失败不杀死主循环
            print(f"[strategy_core] 指令发布失败: {exc}", flush=True)
        await asyncio.sleep(0.1)


def main() -> None:
    parser = argparse.ArgumentParser(description="策略引擎（shadow 影子 / sim SimNow 真实成交）")
    parser.add_argument("--symbols", default="rb")
    parser.add_argument("--instance-id", default="shadow-1")
    parser.add_argument("--mode", default="shadow", choices=["shadow", "sim"])
    parser.add_argument("--risk-per-trade-pct", default="0.01")
    parser.add_argument("--params", default="{}", help='JSON，如 {"fast_window":5,"slow_window":30}')
    parser.add_argument("--from-db", action="store_true", help="从 PG 加载活动策略实例（supervisor）")
    args = parser.parse_args()

    if args.from_db:
        StrategySupervisor().run()
        return

    config = ShadowConfig(
        instance_id=args.instance_id,
        params=json.loads(args.params),
        risk_per_trade_pct=Decimal(args.risk_per_trade_pct),
    )
    asyncio.run(run_shadow([s.strip() for s in args.symbols.split(",") if s.strip()], config, args.mode))


if __name__ == "__main__":
    main()
