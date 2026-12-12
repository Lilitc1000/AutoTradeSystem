"""trade_gateway 对账/结算循环 mixin：定时对账、日终快照与 resync 门控。

从 ``processes/trade_gateway.py`` 拆出（LF7-C）。只迁移定义，方法体逐字
保留：进程级/会话级对账与结算快照（equity=Balance）、柜台快照资金摘要、
epoch/resync_complete 门控与等待风险事件。不定义 ``__init__``/``super()``。
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Callable, Coroutine, Mapping
from datetime import datetime
from decimal import Decimal
from typing import Any, cast

import redis.asyncio as redis_async

from ..common.beijing_time import CST, now_cst
from ..common.risk_severity import RiskSeverity
from ..common.settings import settings
from ..trading.application.execution import reconcile_status_store, reconciliation_service
from ..trading.application.execution.reconciliation import broker_position
from ..trading.application.settlement import (
    SettlementPosition,
    build_document,
    import_settlement,
    should_snapshot,
)
from ..trading.infrastructure.persistence.database import database
from .trade_gateway_helpers import (
    MANUAL_CLOSE_SNAPSHOT_STALE,
    PROTECTIVE_LOG_INTERVAL_SECONDS,
    RESYNC_STALL_ALERT_SECONDS,
    _broker_snapshot_fresh,
)
from .trade_gateway_support import GatewaySession

logger = logging.getLogger(__package__ + ".trade_gateway")


class _ReconcileBase:
    logger: logging.Logger
    _stopping: bool
    _reconciled: bool
    _settlement_day: str | None
    _snapshot_stale_at: dict[int, float]
    _resync_retries: dict[int, int]
    _converge_protectives: Callable[..., Coroutine[Any, Any, Any]]
    _persist_risk_event: Callable[..., Coroutine[Any, Any, None]]


class ReconcileMixin(_ReconcileBase):
    async def _reconcile_loop(self, gateway: object, *, account_id: int | None = None) -> None:
        while not self._stopping:
            await asyncio.sleep(reconcile_status_store.RECONCILE_PERIOD_SECONDS)
            self._reconciled = await reconciliation_service.reconcile_once(
                gateway,
                account_id=account_id,
                logger=self.logger,
                converge_protectives=self._converge_protectives,
                database=database,
            )

    async def _settlement_once(
        self,
        gateway: object,
        *,
        force: bool = False,
        now: datetime | None = None,
        account_id: int,
    ) -> dict[str, object]:
        """抓一次 CTP 日终持仓/权益，写结算快照（每日一次）。"""
        now = now or now_cst()
        if not force and not should_snapshot(now):
            return {"ok": False, "reason": "before 15:30"}
        day_key = now.date().isoformat()
        if not force and self._settlement_day == day_key:
            return {"ok": True, "reason": "already_snapshotted", "date": day_key}
        snapshot = await cast("Any", gateway).reconciliation_snapshot()
        positions = [
            SettlementPosition(
                contract=row.contract,
                direction=row.direction,
                quantity=row.quantity,
            )
            for row in (broker_position(item) for item in snapshot["positions"])
            if row.quantity > 0
        ]
        equity = await asyncio.to_thread(cast("Any", gateway).balance_snapshot)
        result = await import_settlement(
            date=datetime(now.year, now.month, now.day, tzinfo=CST),
            source=f"ctp:{account_id}"[:32],
            account_id=account_id,
            positions=positions,
            equity=Decimal(str(equity)),
            document=build_document(
                positions=positions,
                equity=Decimal(str(equity)),
                parse_status="snapshot_only",
            ),
        )
        self._settlement_day = day_key
        self.logger.info(
            "日终结算快照 %s：持仓 %d，ok=%s",
            day_key,
            len(positions),
            result["ok"],
        )
        return result

    async def _settlement_loop(self, gateway: object, *, account_id: int) -> None:
        while not self._stopping:
            try:
                await self._settlement_once(gateway, account_id=account_id)
            except Exception as exc:  # noqa: BLE001 - 快照失败不阻断交易
                self.logger.warning("日终结算快照失败: %s", exc)
            await asyncio.sleep(60)

    async def _reconcile_session(
        self,
        session: GatewaySession,
        *,
        from_resync: bool = False,
        backfill_stats: Mapping[str, int] | None = None,
    ) -> None:
        """会话级对账薄壳：主体在 application.execution.reconciliation_service。

        epoch/阻断/reconciled/日志节流语义由 service 保持；本方法只负责把
        processes 的会话、logger、保护单收敛回调与 database 注入 service。
        """
        reconciled = await reconciliation_service.reconcile_session(
            session,
            logger=self.logger,
            converge_protectives=self._converge_protectives,
            database=database,
            from_resync=from_resync,
            backfill_stats=backfill_stats,
        )
        # 与原实现一致：早退（resync 未完成/epoch 失效）不更新进程级 _reconciled。
        if reconciled is not None:
            self._reconciled = reconciled

    async def _reconcile_all_loop(self, sessions: dict[int, GatewaySession]) -> None:
        while not self._stopping:
            await asyncio.sleep(reconcile_status_store.RECONCILE_PERIOD_SECONDS)
            self._reconciled = await reconciliation_service.reconcile_all(
                sessions,
                reconcile_session_fn=self._reconcile_session,
            )

    async def _settlement_session(self, session: GatewaySession) -> None:
        now = now_cst()
        if not should_snapshot(now):
            return
        day_key = now.date().isoformat()
        if session.settlement_day == day_key:
            return
        snapshot = await session.gateway.reconciliation_snapshot()
        positions = [
            SettlementPosition(
                contract=row.contract,
                direction=row.direction,
                quantity=row.quantity,
            )
            for row in (broker_position(item) for item in snapshot["positions"])
            if row.quantity > 0
        ]
        equity = await asyncio.to_thread(session.gateway.balance_snapshot)
        result = await import_settlement(
            date=datetime(now.year, now.month, now.day, tzinfo=CST),
            source=f"ctp:{session.account_id}"[:32],
            account_id=session.account_id,
            positions=positions,
            equity=Decimal(str(equity)),
            document=build_document(
                positions=positions,
                equity=Decimal(str(equity)),
                parse_status="snapshot_only",
            ),
        )
        session.settlement_day = day_key
        self.logger.info(
            "账号 %s 日终结算快照 %s：持仓 %d，ok=%s",
            session.account_id,
            day_key,
            len(positions),
            result["ok"],
        )

    async def _settlement_all_loop(self, sessions: dict[int, GatewaySession]) -> None:
        while not self._stopping:
            for session in list(sessions.values()):
                # INV-MA-12：retained 会话照常做日终快照，不因切换跳过。
                if not session.active and not session.retained:
                    continue
                try:
                    await self._settlement_session(session)
                except Exception as exc:  # noqa: BLE001 - 单账号日终快照失败只告警，不拖垮结算轮询循环
                    self.logger.warning("账号 %s 日终快照失败: %s", session.account_id, exc)
            await asyncio.sleep(60)

    async def _cached_broker_account(self, account_id: int) -> dict[str, Any]:
        """读取旧快照中的资金摘要，避免即时刷新把资金字段覆盖成空。"""
        client = redis_async.from_url(settings.redis_url, decode_responses=True)
        try:
            raw = await client.get(f"{reconciliation_service.BROKER_POSITIONS_KEY}:{account_id}")
            if not raw:
                return {}
            payload = json.loads(raw)
            if not isinstance(payload, dict):
                return {}
            # RC-D P1：陈旧快照不参与偏差判断（避免旧资金摘要冒充柜台现值）。
            if not _broker_snapshot_fresh(payload.get("checked_at")):
                return {}
            account = payload.get("account")
            return dict(account) if isinstance(account, dict) else {}
        except Exception:  # noqa: BLE001 - 资金摘要不可得时降级为空
            return {}
        finally:
            await client.aclose()

    def _session_resynced(self, session: GatewaySession) -> bool:
        """会话代数已对齐且重连同步已完成（保护单可使用本地投影）。"""
        gateway = session.gateway
        gateway_epoch = getattr(gateway, "session_epoch", None)
        if gateway_epoch is not None and int(session.epoch) != int(gateway_epoch):
            return False
        return bool(getattr(session, "resync_complete", False))

    async def _note_resync_wait(self, session: GatewaySession, row: Any) -> None:
        """保护单等待 resync：日志限频；超过阈值写 P0 风险事件（P1）。"""
        now = time.monotonic()
        if now >= session.next_resync_wait_log_at:
            session.next_resync_wait_log_at = now + PROTECTIVE_LOG_INTERVAL_SECONDS
            self.logger.info(
                "保护单 %s 等待会话同步完成（instance=%s），本轮延后",
                row.protective_id,
                row.instance_id,
            )
        failed_since = session.resync_failed_since
        if failed_since is None or now - failed_since < RESYNC_STALL_ALERT_SECONDS:
            return
        if now < session.resync_stall_alert_at:
            return
        session.resync_stall_alert_at = now + RESYNC_STALL_ALERT_SECONDS
        self.logger.error(
            "账号 %s 重启同步持续失败 %.0fs，保护单 %s 一直被延后（剩余仓位无保护）",
            session.account_id,
            now - failed_since,
            row.protective_id,
        )
        await self._persist_risk_event(
            "RESYNC_STALLED",
            {
                "account_id": session.account_id,
                "protective_id": row.protective_id,
                "stalled_seconds": round(now - failed_since, 0),
                "retries": self._resync_retries.get(session.account_id, 0),
            },
            severity=RiskSeverity.CRITICAL,
            instance_id=row.instance_id,
        )

    async def _note_snapshot_stale(self, account_id: int, reason: str) -> None:
        now = time.monotonic()
        last = self._snapshot_stale_at.get(account_id, 0.0)
        if now - last < PROTECTIVE_LOG_INTERVAL_SECONDS:
            return
        self._snapshot_stale_at[account_id] = now
        self.logger.warning("账号 %s 成交后即时持仓快照失败，保留旧快照: %s", account_id, reason)
        await self._persist_risk_event(
            MANUAL_CLOSE_SNAPSHOT_STALE,
            {"account_id": account_id, "reason": reason},
            severity=RiskSeverity.MEDIUM,
        )
