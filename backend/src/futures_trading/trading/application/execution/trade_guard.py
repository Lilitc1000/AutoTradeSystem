"""交易保护运行时门禁（TradeGuardService）：报单决策、尝试记账、阻断证据。

职责：
- 在真实 ``OrderPort.submit`` 前读取配置/控制/确认，执行最终 ``OrderCommand``
  校验与阈值/重复判定；
- 短事务内（账号 advisory lock）写 PENDING 尝试，提交后由 ExecutionService
  回写 SUBMITTED/UNKNOWN；不跨 CTP 调用持锁；
- 阻断/告警写 ``risk_events``（撤单记录见 ``trade_guard_cancel``，永不阻断）。

边界：不调用 CTP、不修改 orders；API 管理操作在 ``trade_guard_admin``。
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from ....common.account_environment import ENVIRONMENT_SIM
from ....common.beijing_time import trading_day_cst
from ....common.order_dto import OrderCommand
from ....common.risk_severity import RiskSeverity
from ...infrastructure.persistence.database import database as default_database
from ...infrastructure.persistence.models import (
    AccountTradeGuard,
    RiskEvent,
    TradeAccount,
    TradeControl,
    TradeOrderAttempt,
)
from ..account import effective_environment
from .contract_master import load_contract_master, validate_contract_master, validate_open_limits
from .trade_guard_cancel import CancelGuardMixin
from .trade_guard_policy import (
    ACTION_CANCEL,
    ACTION_ORDER,
    INCLUDED_ATTEMPT_STATUSES,
    MODE_ACTIVE,
    MODE_HALT_ALL,
    MODE_SUSPEND_OPEN,
    RISK_RULE_BLOCK,
    RISK_RULE_WARN,
    NowProvider,
    TradeGuardBlocked,
    TradeGuardConfigError,
    _exchange_value,
    _json_safe,
    _OrderDecision,
    _ThresholdMetric,
    effective_mode,
    infer_order_source,
    normalize_config,
    order_attempt_id,
    order_id_for_command,
    validate_instruction,
)

logger = logging.getLogger(__name__)


class TradeGuardService(CancelGuardMixin):
    """真实出口前的交易保护门禁（DB 权威；每次报单/撤单前读取）。"""

    def __init__(self, db: Any | None = None, now_provider: NowProvider | None = None) -> None:
        self._db = db or default_database
        self._now: NowProvider = now_provider or (lambda: datetime.now(UTC))

    # ---- 对外门禁接口 ----

    async def before_order(self, command: OrderCommand, *, attempt_key: str | None = None) -> str:
        """真实提交前校验 + 写 PENDING 尝试；被拒绝抛 TradeGuardBlocked（不调用 adapter）。"""
        now = self._now()
        try:
            async with self._db.session() as session:
                decision = await self._evaluate_order(
                    session, command, precheck=False, attempt_key=attempt_key, now=now
                )
        except TradeGuardBlocked:
            raise
        except Exception as exc:
            logger.exception("交易保护校验异常，fail-closed 拒绝报单: %s", exc)
            await self._record_unavailable(command, exc, stage="execution")
            raise TradeGuardBlocked(
                "TRADE_GUARD_UNAVAILABLE",
                "交易保护：校验暂不可用，已拒绝本次报单",
                http_status=409,
                context={"error_type": type(exc).__name__},
            ) from exc
        if decision.blocked is not None:
            raise decision.blocked
        if decision.attempt_id is None:  # pragma: no cover - 防御：成功路径必有 attempt_id
            raise TradeGuardBlocked("TRADE_GUARD_UNAVAILABLE", "交易保护：未记录报单尝试，已拒绝本次报单")
        return decision.attempt_id

    async def precheck_order(self, command: OrderCommand, *, attempt_key: str | None = None) -> None:
        """手动 API 快速预检：与出口共用同一决策，但不写 attempt/不计阈值。"""
        now = self._now()
        try:
            async with self._db.session() as session:
                decision = await self._evaluate_order(session, command, precheck=True, attempt_key=attempt_key, now=now)
        except TradeGuardBlocked:
            raise
        except Exception as exc:
            logger.exception("交易保护预检异常，fail-closed 拒绝: %s", exc)
            await self._record_unavailable(command, exc, stage="precheck")
            raise TradeGuardBlocked(
                "TRADE_GUARD_UNAVAILABLE",
                "交易保护：校验暂不可用，已拒绝本次报单",
                http_status=409,
                context={"error_type": type(exc).__name__},
            ) from exc
        if decision.blocked is not None:
            raise decision.blocked

    async def mark_submitted(self, attempt_id: str, *, action: str = ACTION_ORDER) -> None:
        """adapter 已受理/已交给柜台：PENDING → SUBMITTED（失败不抛，行仍保守计数）。"""
        await self._mark_attempt(attempt_id, "SUBMITTED", error=None, action=action)

    async def mark_unknown(self, attempt_id: str, *, error: str = "", action: str = ACTION_ORDER) -> None:
        """adapter 调用异常、结果未知：PENDING → UNKNOWN（保持保守计数）。"""
        await self._mark_attempt(attempt_id, "UNKNOWN", error=error, action=action)

    # ---- 报单决策（预检/出口共用） ----

    async def _evaluate_order(
        self,
        session: AsyncSession,
        command: OrderCommand,
        *,
        precheck: bool,
        attempt_key: str | None,
        now: datetime,
    ) -> _OrderDecision:
        stage = "precheck" if precheck else "execution"
        account_id = int(command.account_id) if command.account_id is not None else None
        if not precheck and account_id is not None:
            await self._lock_account(session, account_id)
        if account_id is None:
            return self._block_response(
                session,
                command,
                TradeGuardBlocked("ACCOUNT_REQUIRED", "交易保护：报单缺少交易账号，已拒绝", http_status=409),
                account_id=None,
                stage=stage,
            )
        attempt_id = order_attempt_id(command, attempt_key)
        if not precheck:
            existing = (
                await session.execute(
                    select(TradeOrderAttempt.attempt_id).where(TradeOrderAttempt.attempt_id == attempt_id)
                )
            ).scalar_one_or_none()
            if existing is not None:
                blocked = TradeGuardBlocked(
                    "DUPLICATE_ORDER_ATTEMPT",
                    "交易保护：同一报单幂等键已存在提交/在途记录，已拒绝重复报单",
                    http_status=409,
                    context={"attempt_id": attempt_id, "order_id": order_id_for_command(command)},
                )
                return self._block_response(session, command, blocked, account_id=account_id, stage=stage)
        account = await session.get(TradeAccount, account_id)
        if account is None:
            return self._block_response(
                session,
                command,
                TradeGuardBlocked(
                    "ACCOUNT_NOT_FOUND",
                    f"交易保护：交易账号 {account_id} 不存在，已拒绝报单",
                    http_status=409,
                    context={"account_id": account_id},
                ),
                account_id=account_id,
                stage=stage,
            )
        guard_row = await session.get(AccountTradeGuard, account_id)
        global_row = await session.get(TradeControl, "GLOBAL")
        account_row = await session.get(TradeControl, f"ACCOUNT:{account_id}")
        global_mode = global_row.mode if global_row is not None else MODE_ACTIVE
        account_mode = account_row.mode if account_row is not None else MODE_ACTIVE
        try:
            eff_mode = effective_mode(global_mode, account_mode)
        except ValueError:
            return self._block_response(
                session,
                command,
                TradeGuardBlocked(
                    "TRADE_GUARD_CONTROL_INVALID",
                    "交易保护：控制状态异常，已拒绝报单",
                    http_status=409,
                    context={"global_mode": global_mode, "account_mode": account_mode},
                ),
                account_id=account_id,
                stage=stage,
            )
        if eff_mode == MODE_HALT_ALL:
            return self._block_response(
                session,
                command,
                TradeGuardBlocked(
                    "TRADE_GUARD_HALT_ALL",
                    "交易保护：全部报单已暂停（HALT_ALL），仅允许撤单",
                    http_status=409,
                    context={
                        "effective_mode": eff_mode,
                        "global_mode": global_mode,
                        "account_mode": account_mode,
                    },
                ),
                account_id=account_id,
                stage=stage,
            )
        if eff_mode == MODE_SUSPEND_OPEN and str(command.offset) == "OPEN":
            return self._block_response(
                session,
                command,
                TradeGuardBlocked(
                    "TRADE_GUARD_SUSPEND_OPEN",
                    "交易保护：已暂停新开仓（SUSPEND_OPEN），平仓/减仓与撤单仍允许",
                    http_status=409,
                    context={
                        "effective_mode": eff_mode,
                        "global_mode": global_mode,
                        "account_mode": account_mode,
                    },
                ),
                account_id=account_id,
                stage=stage,
            )
        environment = effective_environment(account.environment)
        approved = bool(guard_row.programmatic_approved) if guard_row is not None else False
        # 程序化实盘确认只约束“新开仓”；平仓/减仓（含保护单触发）不被该确认阻断。
        if environment != ENVIRONMENT_SIM and not approved and str(command.offset) == "OPEN":
            return self._block_response(
                session,
                command,
                TradeGuardBlocked(
                    "LIVE_PROGRAMMATIC_APPROVAL_REQUIRED",
                    "交易保护：LIVE 账号尚未完成程序化实盘确认，禁止新开仓报单",
                    http_status=409,
                    context={"environment": environment, "account_id": account_id},
                ),
                account_id=account_id,
                stage=stage,
            )
        try:
            config = normalize_config(guard_row.config if guard_row is not None else None)
        except TradeGuardConfigError as exc:
            return self._block_response(
                session,
                command,
                TradeGuardBlocked(
                    "TRADE_GUARD_CONFIG_INVALID",
                    f"交易保护：配置无效（{exc}），已拒绝本次报单",
                    http_status=409,
                    context={"account_id": account_id},
                ),
                account_id=account_id,
                stage=stage,
            )
        try:
            instrument = validate_instruction(command, config)
            trading_day = trading_day_cst(now)
            master = await load_contract_master(session, str(instrument.symbol), str(command.contract))
            validate_contract_master(
                master,
                contract=str(command.contract),
                trading_day=trading_day,
                quantity=Decimal(command.quantity),
                price_type=str(command.price_type),
                limit_price=Decimal(command.limit_price) if command.limit_price is not None else None,
            )
        except TradeGuardBlocked as exc:
            return self._block_response(session, command, exc, account_id=account_id, stage=stage)

        # 开仓限额只约束 OPEN；平仓/减仓与撤单不拦截。
        open_limit_missing: list[str] = []
        if str(command.offset) == "OPEN" and master is not None:
            # 当日累计口径：同账号+同合约+同交易日、action=ORDER、offset=OPEN 且
            # 已占用额度的尝试（PENDING/SUBMITTED/UNKNOWN；不含 NOT_SENT/未提交）。
            # 预检不写 attempt，因此同一请求不会重复累计；真实出口在同一事务内
            # 完成累计校验与 PENDING 记账（账号 advisory lock 串行化）。
            used_today = Decimal(
                (
                    await session.execute(
                        select(func.coalesce(func.sum(TradeOrderAttempt.quantity), 0)).where(
                            TradeOrderAttempt.account_id == account_id,
                            TradeOrderAttempt.action == ACTION_ORDER,
                            TradeOrderAttempt.status.in_(INCLUDED_ATTEMPT_STATUSES),
                            TradeOrderAttempt.offset == "OPEN",
                            TradeOrderAttempt.contract == str(command.contract),
                            TradeOrderAttempt.trading_day == trading_day,
                        )
                    )
                ).scalar_one()
            )
            try:
                # 单笔口径按“最终指令”price_type：LIMIT 用 open_max_limit；MARKET 用
                # open_max_market。带行情的 MARKET 会被执行器转成 LIMIT 追价后再到真实
                # 出口（届时按 LIMIT 口径）；无行情时 MARKET 原样提交，按市价口径。
                open_limit_missing = validate_open_limits(
                    master,
                    contract=str(command.contract),
                    price_type=str(command.price_type),
                    quantity=Decimal(command.quantity),
                    used_today=used_today,
                )
            except TradeGuardBlocked as exc:
                return self._block_response(session, command, exc, account_id=account_id, stage=stage)
            if open_limit_missing:
                # 缺失字段不拒绝，但必须可观测：预检/出口均告警；真实出口另写入
                # attempt.detail.open_limit_missing 便于审计（预检不写 attempt）。
                logger.warning(
                    "交易保护：合约 %s 主数据缺少开仓限额字段 %s（account=%s, price_type=%s），"
                    "跳过对应校验、不拒绝本次 OPEN 报单",
                    command.contract,
                    ",".join(open_limit_missing),
                    account_id,
                    command.price_type,
                )

        metrics = await self._order_metrics(session, command, account_id, trading_day, now, config)
        for metric in metrics:
            new_count = metric.existing + 1
            if new_count > metric.block:
                blocked = TradeGuardBlocked(
                    f"{metric.code_prefix}_BLOCKED",
                    self._order_block_message(metric),
                    http_status=409,
                    context=self._metric_context(metric, new_count),
                )
                return self._block_response(session, command, blocked, account_id=account_id, stage=stage)
        if not precheck:
            try:
                price = Decimal(command.limit_price) if command.limit_price is not None else None
                statement = (
                    pg_insert(TradeOrderAttempt)
                    .values(
                        attempt_id=attempt_id,
                        account_id=account_id,
                        action=ACTION_ORDER,
                        status="PENDING",
                        trading_day=trading_day,
                        submitted_at=now,
                        updated_at=now,
                        contract=str(command.contract),
                        symbol=instrument.symbol,
                        exchange=_exchange_value(instrument),
                        direction=str(command.direction),
                        offset=str(command.offset),
                        price_type=str(command.price_type),
                        price=price,
                        quantity=Decimal(command.quantity),
                        order_id=order_id_for_command(command),
                        instance_id=command.instance_id,
                        source=infer_order_source(command),
                        detail=_json_safe(
                            {
                                "signal_id": command.signal_id,
                                "round_id": command.round_id,
                                "idempotency_key": command.idempotency_key,
                                "attempt_key": attempt_key,
                                "precheck": False,
                                "open_limit_missing": open_limit_missing,
                            }
                        ),
                    )
                    .on_conflict_do_nothing(index_elements=["attempt_id"])
                    .returning(TradeOrderAttempt.attempt_id)
                )
                inserted = (await session.execute(statement)).scalar_one_or_none()
            except Exception:
                raise
            if inserted is None:
                blocked = TradeGuardBlocked(
                    "DUPLICATE_ORDER_ATTEMPT",
                    "交易保护：同一报单幂等键已存在提交/在途记录，已拒绝重复报单",
                    http_status=409,
                    context={"attempt_id": attempt_id, "order_id": order_id_for_command(command)},
                )
                return self._block_response(session, command, blocked, account_id=account_id, stage=stage)
            self._add_order_warn_events(session, command, account_id, metrics)
        return _OrderDecision(attempt_id=attempt_id)

    async def _order_metrics(
        self,
        session: AsyncSession,
        command: OrderCommand,
        account_id: int,
        trading_day: Any,
        now: datetime,
        config: dict[str, int],
    ) -> list[_ThresholdMetric]:
        base = [
            TradeOrderAttempt.account_id == account_id,
            TradeOrderAttempt.action == ACTION_ORDER,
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
        window = int(config["duplicate_window_seconds"])
        price = Decimal(command.limit_price) if command.limit_price is not None else None
        price_condition = TradeOrderAttempt.price.is_(None) if price is None else TradeOrderAttempt.price == price
        dup_count = int(
            (
                await session.execute(
                    select(func.count())
                    .select_from(TradeOrderAttempt)
                    .where(
                        *base,
                        TradeOrderAttempt.submitted_at >= now - timedelta(seconds=window),
                        TradeOrderAttempt.contract == str(command.contract),
                        TradeOrderAttempt.direction == str(command.direction),
                        TradeOrderAttempt.quantity == Decimal(command.quantity),
                        TradeOrderAttempt.price_type == str(command.price_type),
                        price_condition,
                    )
                )
            ).scalar_one()
        )
        signature = {
            "contract": str(command.contract),
            "direction": str(command.direction),
            "quantity": str(Decimal(command.quantity)),
            "price_type": str(command.price_type),
            "price": str(price) if price is not None else None,
        }
        return [
            _ThresholdMetric(
                "orders_per_sec",
                sec_count,
                config["orders_per_sec_warn"],
                config["orders_per_sec_block"],
                "ORDER_RATE",
                "报单频率",
                "笔/秒",
                1,
            ),
            _ThresholdMetric(
                "orders_per_day",
                day_count,
                config["orders_per_day_warn"],
                config["orders_per_day_block"],
                "ORDER_DAY",
                "当日报单数量",
                "笔",
                None,
            ),
            _ThresholdMetric(
                "duplicate_orders",
                dup_count,
                config["duplicate_warn"],
                config["duplicate_block"],
                "DUPLICATE_ORDER",
                "重复报单次数",
                "次",
                window,
                signature,
            ),
        ]

    @staticmethod
    def _order_block_message(metric: _ThresholdMetric) -> str:
        if metric.key == "duplicate_orders":
            return f"交易保护：{metric.window_seconds} 秒内重复报单次数超过上限（{metric.block} 次），本次已拒绝"
        if metric.key == "orders_per_sec":
            return f"交易保护：报单频率超过每秒上限（{metric.block} 笔/秒），本次已拒绝"
        return f"交易保护：当日报单数量超过日上限（{metric.block} 笔），本次已拒绝"

    @staticmethod
    def _metric_context(metric: _ThresholdMetric, new_count: int) -> dict[str, Any]:
        context: dict[str, Any] = {
            "metric": metric.key,
            "existing_count": metric.existing,
            "new_count": new_count,
            "warn": metric.warn,
            "block": metric.block,
        }
        if metric.window_seconds is not None:
            context["window_seconds"] = metric.window_seconds
        if metric.signature is not None:
            context["signature"] = metric.signature
        return context

    def _add_order_warn_events(
        self,
        session: AsyncSession,
        command: OrderCommand,
        account_id: int,
        metrics: list[_ThresholdMetric],
    ) -> None:
        for metric in metrics:
            new_count = metric.existing + 1
            if new_count == metric.block:
                level = "block_reached"
                code = f"{metric.code_prefix}_BLOCK_REACHED"
                message = f"交易保护提示：{metric.label}已达到阻断阈值（{metric.block} {metric.unit}），下一笔将被拒绝"
                severity = RiskSeverity.HIGH
            elif new_count >= metric.warn and metric.existing < metric.warn:
                level = "warning"
                code = f"{metric.code_prefix}_WARN"
                message = f"交易保护提示：{metric.label}达到告警阈值（{metric.warn} {metric.unit}）"
                severity = RiskSeverity.MEDIUM
            else:
                continue
            detail: dict[str, Any] = {
                "account_id": account_id,
                "code": code,
                "message": message,
                "event_type": "THRESHOLD_WARNING",
                "metric": metric.key,
                "level": level,
                "existing_count": metric.existing,
                "new_count": new_count,
                "warn": metric.warn,
                "block": metric.block,
                "contract": str(command.contract),
                "direction": str(command.direction),
                "offset": str(command.offset),
                "quantity": str(Decimal(command.quantity)),
                "price_type": str(command.price_type),
                "limit_price": (str(Decimal(command.limit_price)) if command.limit_price is not None else None),
                "order_id": order_id_for_command(command),
                "instance_id": command.instance_id,
                "source": infer_order_source(command),
            }
            if metric.window_seconds is not None:
                detail["window_seconds"] = metric.window_seconds
            if metric.signature is not None:
                detail["signature"] = metric.signature
            session.add(
                RiskEvent(
                    rule=RISK_RULE_WARN,
                    severity=severity,
                    instance_id=command.instance_id,
                    detail=_json_safe(detail),
                )
            )

    def _block_response(
        self,
        session: AsyncSession,
        command: OrderCommand,
        blocked: TradeGuardBlocked,
        *,
        account_id: int | None,
        stage: str,
    ) -> _OrderDecision:
        detail: dict[str, Any] = {
            "account_id": account_id,
            "code": blocked.code,
            "message": blocked.message,
            "event_type": "ORDER_BLOCKED",
            "stage": stage,
            "contract": str(command.contract),
            "symbol": str(command.symbol),
            "direction": str(command.direction),
            "offset": str(command.offset),
            "quantity": str(command.quantity),
            "price_type": str(command.price_type),
            "limit_price": str(command.limit_price) if command.limit_price is not None else None,
            "order_id": order_id_for_command(command),
            "instance_id": command.instance_id,
            "context": _json_safe(blocked.context),
        }
        session.add(
            RiskEvent(
                rule=RISK_RULE_BLOCK,
                severity=RiskSeverity.HIGH,
                instance_id=command.instance_id,
                detail=_json_safe(detail),
            )
        )
        return _OrderDecision(blocked=blocked)

    async def _record_unavailable(self, command: OrderCommand, exc: Exception, *, stage: str) -> None:
        detail: dict[str, Any] = {
            "account_id": (int(command.account_id) if command.account_id is not None else None),
            "code": "TRADE_GUARD_UNAVAILABLE",
            "message": "交易保护：校验暂不可用，已拒绝本次报单",
            "event_type": "ORDER_BLOCKED",
            "stage": stage,
            "contract": str(command.contract),
            "symbol": str(command.symbol),
            "order_id": order_id_for_command(command),
            "error": f"{type(exc).__name__}: {exc}"[:500],
        }
        try:
            async with self._db.session() as session:
                session.add(
                    RiskEvent(
                        rule=RISK_RULE_BLOCK,
                        severity=RiskSeverity.HIGH,
                        instance_id=command.instance_id,
                        detail=_json_safe(detail),
                    )
                )
        except SQLAlchemyError as inner:  # 保护失败事件落库失败只能打日志（已 fail-closed 拒绝）
            logger.error("交易保护不可用风险事件落库失败: %s", inner)

    # ---- 状态更新与失败告警 ----

    async def _mark_attempt(
        self,
        attempt_id: str,
        status: str,
        *,
        error: str | None,
        action: str,
    ) -> None:
        now = self._now()
        try:
            async with self._db.session() as session:
                await session.execute(
                    update(TradeOrderAttempt)
                    .where(
                        TradeOrderAttempt.attempt_id == attempt_id,
                        TradeOrderAttempt.status == "PENDING",
                    )
                    .values(
                        status=status,
                        updated_at=now,
                        last_error=(error[:1000] if error else None),
                    )
                )
        except Exception as exc:
            logger.critical(
                "交易保护尝试状态更新失败 attempt_id=%s status=%s: %s",
                attempt_id,
                status,
                exc,
                exc_info=True,
            )
            if action == ACTION_CANCEL:
                await self._record_cancel_record_failure(
                    order_id=None,
                    account_id=None,
                    attempt_id=attempt_id,
                    error=f"更新 {status} 失败: {exc}",
                )
