"""trade_gateway 成交快照/保护单收敛 mixin：成交后即时持仓快照与 sweep。

从 ``processes/trade_gateway.py`` 拆出（LF7-E）。只迁移定义，方法体逐字
保留：成交回报合并 + 节流后的即时快照、柜台持仓 Redis 投影、按权威快照
在同一事务内先 flat sweep 再按剩余持仓缩量。不定义 ``__init__``/``super()``。
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Coroutine, Iterable, Mapping
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast

from ..common.settings import settings
from ..common.types import ZERO
from ..trading.application.execution import reconciliation_service
from ..trading.application.execution.reconciliation import broker_scope_totals
from ..trading.application.risk_protection import (
    AUTO_CANCEL_SOURCE_FILL_SNAPSHOT,
    cancel_flat_armed_protectives,
    sync_armed_protective_quantities,
)
from ..trading.infrastructure.messaging.bus import MessageBus
from ..trading.infrastructure.persistence.database import database
from .trade_gateway_margin import _instance_position
from .trade_gateway_support import GatewaySession

logger = logging.getLogger(__package__ + ".trade_gateway")


class _FillSnapshotBase:
    logger: logging.Logger
    _bus: MessageBus | None
    _fill_snapshot_tasks: dict[int, asyncio.Task[None]]
    _fill_snapshot_last: dict[int, float]
    _note_snapshot_stale: Callable[..., Coroutine[Any, Any, None]]
    _cached_broker_account: Callable[..., Coroutine[Any, Any, dict[str, Any]]]
    _session_resynced: Callable[..., bool]


class FillSnapshotMixin(_FillSnapshotBase):
    async def _fill_snapshot_loop(self, sessions: dict[int, GatewaySession]) -> None:
        """订阅成交回报，成交后即时刷新该账号柜台持仓快照（INV-F10-22）。

        只做展示权威快照：与 60s 周期对账共用 Redis 键，按账号合并 +
        ``manual_close_fill_snapshot_min_interval_seconds`` 节流，确保最后一次
        成交后仍会刷新（不是简单丢事件）。慢查询在独立 task 内执行，不阻塞
        订单消费。
        """
        bus = self._bus
        if bus is None:
            return
        async for channel, payload in bus.subscribe("trade.fill"):
            if channel != "trade.fill":
                continue
            raw = payload.get("account_id")
            try:
                account_id = int(cast("int | float | str", raw))
            except (TypeError, ValueError):
                continue
            self._schedule_fill_snapshot(account_id, sessions)

    async def _on_manual_close_filled(self, account_id: int, sessions: dict[int, GatewaySession]) -> None:
        """任务解析到成交后立即调度快照（成交事件丢失时的兜底）。"""
        self._schedule_fill_snapshot(int(account_id), sessions)

    def _schedule_fill_snapshot(self, account_id: int, sessions: dict[int, GatewaySession]) -> None:
        """按账号合并即时快照：窗口内多次成交只保留一个尾部 task。"""
        existing = self._fill_snapshot_tasks.get(account_id)
        if existing is not None and not existing.done():
            return
        loop = asyncio.get_running_loop()
        self._fill_snapshot_tasks[account_id] = loop.create_task(
            self._fill_snapshot_after(account_id, sessions),
            name=f"fill-snapshot-{account_id}",
        )

    async def _fill_snapshot_after(self, account_id: int, sessions: dict[int, GatewaySession]) -> None:
        try:
            interval = max(float(settings.manual_close_fill_snapshot_min_interval_seconds), 0.0)
            last = self._fill_snapshot_last.get(account_id, 0.0)
            delay = max(0.0, interval - (time.monotonic() - last))
            if delay > 0:
                await asyncio.sleep(delay)
            self._fill_snapshot_last[account_id] = time.monotonic()
            await self._refresh_position_snapshot(account_id, sessions)
        finally:
            self._fill_snapshot_tasks.pop(account_id, None)

    async def _refresh_position_snapshot(self, account_id: int, sessions: Mapping[int, GatewaySession]) -> None:
        """实时查询柜台持仓并写 Redis；失败保留旧快照 + 风险事件。"""
        session = sessions.get(account_id)
        gateway = getattr(session, "gateway", None) if session is not None else None
        if gateway is None or not getattr(gateway, "ready", False):
            await self._note_snapshot_stale(account_id, "session_not_ready")
            return
        try:
            rows = await asyncio.to_thread(gateway.position_snapshot)
        except Exception as exc:  # noqa: BLE001 - 失败不得伪造/清空持仓
            await self._note_snapshot_stale(account_id, f"position_query: {exc}")
            return
        if not isinstance(rows, list):
            # None/非 list 不是“空持仓”；按快照失败处理，不写 Redis、不 sweep。
            await self._note_snapshot_stale(account_id, f"position_snapshot_invalid: {type(rows).__name__}")
            return
        try:
            account = await asyncio.to_thread(gateway.account_snapshot)
        except Exception:  # noqa: BLE001 - 资金快照失败时保留旧值
            account = await self._cached_broker_account(account_id)
        # 即时快照只刷新持仓，不重跑全量对账；ok 取会话当前对账状态，
        # 让前端 broker_ok 正确反映（对账失败时仍显示持仓，但不宣称一致）。
        report = SimpleNamespace(ok=bool(getattr(session, "reconciled", False)))
        try:
            await reconciliation_service.write_broker_positions(account_id, list(rows), report, account)
        except Exception as exc:  # noqa: BLE001 - Redis 失败保留旧快照
            await self._note_snapshot_stale(account_id, f"redis_write: {exc}")
        # 快照成功（rows 已拿到）后统一 sweep 归零 scope 的 ARMED
        # 保护单；Redis 写失败不影响 DB 侧安全收敛。sweep 失败只告警。
        await self._converge_protectives(
            account_id,
            rows,
            source=AUTO_CANCEL_SOURCE_FILL_SNAPSHOT,
            gateway_session=session,
        )

    async def _converge_protectives(
        self,
        account_id: int,
        rows: Iterable[Mapping[str, Any]],
        *,
        source: str,
        gateway_session: GatewaySession | None = None,
    ) -> None:
        """按成功柜台快照收敛 ARMED 保护单（失败只告警，下一轮重试）。

        仅在调用方已拿到权威持仓快照后调用；会话未就绪/查询失败绝不进来，
        因此不会把“查不到”误当 flat。先 flat sweep（scope 归零 → CANCELLED），
        再在**同一事务**内按剩余持仓缩量；顺序保证不会先缩后撤。

        ``gateway_session`` 用于策略实例口径：实例持仓来自本地 trades 投影，
        会话未完成 resync 时不可信，该策略组 deferred（不缩），下一轮再试。
        单账号路径没有会话对象，策略行同样按不可得处理。
        """
        snapshot_at = datetime.now(UTC)
        snapshot_rows = list(rows)
        scope_totals = broker_scope_totals(snapshot_rows)
        active_scopes = {key for key, total in scope_totals.items() if total > ZERO}

        async def _resolve_instance_total(instance_id: str, contract: str, direction: str) -> Decimal | None:
            if gateway_session is None or not self._session_resynced(gateway_session):
                return None
            total, _today, _yesterday = await _instance_position(instance_id, contract, direction)
            return Decimal(total)

        try:
            async with database.session() as session:
                result = await cancel_flat_armed_protectives(
                    session,
                    account_id=int(account_id),
                    active_scopes=active_scopes,
                    source=source,
                    now=snapshot_at,
                    snapshot_at=snapshot_at,
                )
                quantity_result = await sync_armed_protective_quantities(
                    session,
                    account_id=int(account_id),
                    scope_totals=scope_totals,
                    resolve_instance_total=_resolve_instance_total,
                    source=source,
                    now=snapshot_at,
                    snapshot_at=snapshot_at,
                )
        except Exception as exc:  # noqa: BLE001 - sweep 失败不得拖垮成交/对账/保护单
            self.logger.warning(
                "账号 %s 柜台持仓归零/数量收敛保护单 sweep 失败（%s，下一轮重试）: %s",
                account_id,
                source,
                exc,
            )
            return
        cancelled = result["cancelled"]
        skipped = result["skipped"]
        updated = quantity_result["updated"]
        deferred = quantity_result["deferred"]
        if cancelled:
            self.logger.info(
                "账号 %s 柜台持仓归零撤销 ARMED 保护单（%s）：cancelled=%s skipped=%s",
                account_id,
                source,
                [item["protective_id"] for item in cancelled],
                [item["protective_id"] for item in skipped],
            )
        elif skipped:
            self.logger.info(
                "账号 %s 保护单 sweep 跳过换月 scope（%s）：skipped=%s",
                account_id,
                source,
                [{"id": item["protective_id"], "reason": item["reason"]} for item in skipped],
            )
        if updated:
            self.logger.info(
                "账号 %s 部分持仓后保护单缩量（%s）：updated=%s",
                account_id,
                source,
                [
                    {
                        "id": item["protective_id"],
                        "before": item["before_quantity"],
                        "after": item["after_quantity"],
                    }
                    for item in updated
                ],
            )
        if deferred:
            self.logger.warning(
                "账号 %s 保护单数量收敛 deferred（%s）：%s",
                account_id,
                source,
                [{"id": item["protective_id"], "reason": item.get("reason")} for item in deferred],
            )
