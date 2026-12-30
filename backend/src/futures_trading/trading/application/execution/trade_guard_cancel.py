"""交易保护撤单记录 mixin：CANCEL 尝试、阈值告警与 CRITICAL 失败兜底。

撤单**永不被 guard 阻断**；记录失败也必须继续撤单并写 CRITICAL risk/audit。
本 mixin 依赖宿主 ``TradeGuardService`` 提供的 ``_db`` / ``_now``。
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from ....common.beijing_time import trading_day_cst
from ....common.instrument_registry import get_instrument
from ....common.risk_severity import RiskSeverity
from ...infrastructure.persistence.models import (
    AccountTradeGuard,
    AuditLog,
    Order,
    RiskEvent,
    TradeOrderAttempt,
)
from .trade_guard_policy import (
    ACTION_CANCEL,
    ADVISORY_LOCK_NAMESPACE,
    AUDIT_CANCEL_RECORD_FAILED,
    DEFAULT_CONFIG,
    INCLUDED_ATTEMPT_STATUSES,
    RISK_RULE_CANCEL_FAILED,
    RISK_RULE_WARN,
    NowProvider,
    TradeGuardConfigError,
    _exchange_value,
    _json_safe,
    _ThresholdMetric,
    cancel_attempt_id,
    normalize_config,
)

logger = logging.getLogger(__name__)


class CancelGuardMixin:
    """撤单尝试记录（宿主需提供 ``_db`` / ``_now``）。"""

    _db: Any
    _now: NowProvider

    async def before_cancel(
        self,
        order_id: str,
        *,
        attempt_key: str | None = None,
        account_id: int | None = None,
        source: str = "cancel",
        actor: str = "",
        reason: str | None = None,
    ) -> str | None:
        """写撤单 PENDING 尝试并检查撤单阈值告警；**永不阻断撤单**。

        记录失败返回 None（调用方仍须继续撤单）；同时尝试写 CRITICAL
        risk_event + audit_log（同一独立短事务），失败只打 CRITICAL 日志。
        """
        try:
            return await self._before_cancel_impl(
                order_id,
                attempt_key=attempt_key,
                account_id=account_id,
                source=source,
                actor=actor,
                reason=reason,
            )
        except Exception as exc:
            logger.critical("交易保护撤单记录失败（撤单继续放行）order_id=%s: %s", order_id, exc, exc_info=True)
            await self._record_cancel_record_failure(
                order_id=order_id,
                account_id=account_id,
                attempt_id=None,
                error=f"{type(exc).__name__}: {exc}",
            )
            return None

    # ---- 撤单记录（永不阻断） ----

    async def _before_cancel_impl(
        self,
        order_id: str,
        *,
        attempt_key: str | None,
        account_id: int | None,
        source: str,
        actor: str,
        reason: str | None,
    ) -> str | None:
        now = self._now()
        trading_day = trading_day_cst(now)
        async with self._db.session() as session:
            row = (await session.execute(select(Order).where(Order.order_id == order_id))).scalar_one_or_none()
            resolved_account = (
                int(row.account_id)
                if row is not None and row.account_id is not None
                else (int(account_id) if account_id is not None else None)
            )
            if resolved_account is not None:
                await self._lock_account(session, resolved_account)
            attempt_id = cancel_attempt_id(resolved_account, attempt_key, order_id)
            existing = (
                await session.execute(
                    select(TradeOrderAttempt.attempt_id).where(TradeOrderAttempt.attempt_id == attempt_id)
                )
            ).scalar_one_or_none()
            if existing is not None:
                logger.info("交易保护撤单尝试已记录，跳过重复计数 attempt_id=%s", attempt_id)
                return None
            config = dict(DEFAULT_CONFIG)
            metrics: list[_ThresholdMetric] = []
            if resolved_account is not None:
                try:
                    guard_row = await session.get(AccountTradeGuard, resolved_account)
                    config = normalize_config(guard_row.config if guard_row is not None else None)
                except TradeGuardConfigError as exc:
                    logger.warning(
                        "交易保护配置无效，撤单阈值告警回退默认值 account_id=%s: %s",
                        resolved_account,
                        exc,
                    )
                metrics = await self._cancel_metrics(session, resolved_account, trading_day, now, config)
            contract = str(row.contract) if row is not None else None
            symbol = str(row.symbol) if row is not None else None
            exchange: str | None = None
            if row is not None:
                try:
                    exchange = _exchange_value(get_instrument(str(row.symbol)))
                except KeyError:  # 生态缺失只影响尝试表 exchange 字段
                    exchange = None
            price = Decimal(row.limit_price) if row is not None and row.limit_price is not None else None
            quantity = Decimal(row.quantity) if row is not None else None
            statement = (
                pg_insert(TradeOrderAttempt)
                .values(
                    attempt_id=attempt_id,
                    account_id=resolved_account,
                    action=ACTION_CANCEL,
                    status="PENDING",
                    trading_day=trading_day,
                    submitted_at=now,
                    updated_at=now,
                    contract=contract,
                    symbol=symbol,
                    exchange=exchange,
                    direction=str(row.direction) if row is not None else None,
                    offset=str(row.offset) if row is not None else None,
                    price_type=str(row.price_type) if row is not None else None,
                    price=price,
                    quantity=quantity,
                    order_id=order_id,
                    instance_id=str(row.instance_id) if row is not None else None,
                    source=source,
                    detail=_json_safe({"actor": actor, "reason": reason}),
                )
                .on_conflict_do_nothing(index_elements=["attempt_id"])
                .returning(TradeOrderAttempt.attempt_id)
            )
            inserted = (await session.execute(statement)).scalar_one_or_none()
            if inserted is None:
                return None
            if resolved_account is not None:
                self._add_cancel_warn_events(session, resolved_account, metrics, order_id=order_id, contract=contract)
            return attempt_id

    async def _cancel_metrics(
        self,
        session: AsyncSession,
        account_id: int,
        trading_day: Any,
        now: datetime,
        config: dict[str, int],
    ) -> list[_ThresholdMetric]:
        base = [
            TradeOrderAttempt.account_id == account_id,
            TradeOrderAttempt.action == ACTION_CANCEL,
            TradeOrderAttempt.status.in_(INCLUDED_ATTEMPT_STATUSES),
        ]
        sec_count = int(
            (
                await session.execute(
                    select(func.count())
                    .select_from(TradeOrderAttempt)
                    .where(*base, TradeOrderAttempt.submitted_at >= now - timedelta(seconds=1))
                )
            ).scalar_one()
        )
        day_count = int(
            (
                await session.execute(
                    select(func.count())
                    .select_from(TradeOrderAttempt)
                    .where(*base, TradeOrderAttempt.trading_day == trading_day)
                )
            ).scalar_one()
        )
        return [
            _ThresholdMetric(
                "cancels_per_sec",
                sec_count,
                config["cancels_per_sec_warn"],
                config["cancels_per_sec_block"],
                "CANCEL_RATE",
                "撤单频率",
                "笔/秒",
                1,
            ),
            _ThresholdMetric(
                "cancels_per_day",
                day_count,
                config["cancels_per_day_warn"],
                config["cancels_per_day_block"],
                "CANCEL_DAY",
                "当日撤单数量",
                "笔",
                None,
            ),
        ]

    def _add_cancel_warn_events(
        self,
        session: AsyncSession,
        account_id: int,
        metrics: list[_ThresholdMetric],
        *,
        order_id: str,
        contract: str | None,
    ) -> None:
        for metric in metrics:
            new_count = metric.existing + 1
            if new_count == metric.block:
                level = "block_reached"
                code = f"{metric.code_prefix}_BLOCK_REACHED"
                message = (
                    f"交易保护提示：{metric.label}已达到阻断阈值（{metric.block} {metric.unit}）；"
                    "撤单不会被阈值拒绝，仅告警"
                )
                severity = RiskSeverity.HIGH
            elif new_count >= metric.warn and metric.existing < metric.warn:
                level = "warning"
                code = f"{metric.code_prefix}_WARN"
                message = f"交易保护提示：{metric.label}达到告警阈值（{metric.warn} {metric.unit}）；撤单不会被阈值拒绝"
                severity = RiskSeverity.MEDIUM
            else:
                continue
            detail: dict[str, Any] = {
                "account_id": account_id,
                "code": code,
                "message": message,
                "event_type": "CANCEL_WARNING",
                "metric": metric.key,
                "level": level,
                "existing_count": metric.existing,
                "new_count": new_count,
                "warn": metric.warn,
                "block": metric.block,
                "order_id": order_id,
                "contract": contract,
            }
            session.add(
                RiskEvent(
                    rule=RISK_RULE_WARN,
                    severity=severity,
                    instance_id=None,
                    detail=_json_safe(detail),
                )
            )

    async def _record_cancel_record_failure(
        self,
        *,
        order_id: str | None,
        account_id: int | None,
        attempt_id: str | None,
        error: str,
    ) -> None:
        detail: dict[str, Any] = {
            "account_id": account_id,
            "order_id": order_id,
            "attempt_id": attempt_id,
            "code": "CANCEL_GUARD_RECORD_FAILED",
            "event_type": "CANCEL_RECORD_FAILED",
            "message": "交易保护：撤单计数/记录失败，撤单已放行，请人工核查",
            "error": error[:500],
        }
        try:
            async with self._db.session() as session:
                session.add(
                    RiskEvent(
                        rule=RISK_RULE_CANCEL_FAILED,
                        severity=RiskSeverity.CRITICAL,
                        instance_id=None,
                        detail=_json_safe(detail),
                    )
                )
                session.add(
                    AuditLog(
                        action=AUDIT_CANCEL_RECORD_FAILED,
                        actor="trade_guard",
                        detail=_json_safe(detail),
                    )
                )
        except (SQLAlchemyError, OSError, RuntimeError) as exc:  # 数据库故障时只能 CRITICAL 日志兜底
            logger.critical(
                "交易保护撤单记录失败 CRITICAL 事件落库失败 order_id=%s attempt_id=%s: %s",
                order_id,
                attempt_id,
                exc,
            )

    @staticmethod
    async def _lock_account(session: AsyncSession, account_id: int) -> None:
        """账号级 advisory xact lock：串行化同账号的计数+插入（短事务，不跨 CTA）。"""
        await session.execute(
            text("SELECT pg_advisory_xact_lock(:ns, :account_id)"),
            {"ns": ADVISORY_LOCK_NAMESPACE, "account_id": int(account_id)},
        )
