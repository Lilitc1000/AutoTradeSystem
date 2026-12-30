"""trade_gateway 会话同步 mixin：账号 active/retained 判定与硬关闭。

从 ``processes/trade_gateway.py`` 拆出（LF7-D2）。只迁移定义，方法体逐字
保留：CTP 服务窗口门控、retained 300s 延迟回报窗口、disabled/deleted 账号
立即硬关闭、残余 intent 取消与运行态审计。``_sync_sessions`` 整体搬移，
不拆内部阶段。不定义 ``__init__``/``super()``。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable, Coroutine
from typing import Any

from ..common.errors import ValidationError
from ..common.market_data_dto import Tick
from ..common.risk_severity import RiskSeverity
from ..trading.application.account import effective_environment
from ..trading.infrastructure.ctp.ctp_session_profile import (
    ctp_session_profile_or_default,
    next_ctp_service_open,
    trade_connection_allowed,
)
from ..trading.infrastructure.ctp.field_limits import validate_ctp_config
from ..trading.infrastructure.messaging.bus import MessageBus
from ..trading.infrastructure.persistence.database import database
from .trade_gateway_helpers import INACTIVE_DRAIN_SECONDS
from .trade_gateway_support import GatewaySession, _ScopedBus

logger = logging.getLogger(__package__ + ".trade_gateway")


class _SessionSyncBase:
    logger: logging.Logger
    _runtime_snapshot: Any
    _account_environments: dict[int, str]
    _resync_pending: set[int]
    _resync_retries: dict[int, int]
    _resync_tasks: dict[int, asyncio.Task]
    _ctp_window_closed_logged: set[int]
    _active_configs: Callable[..., Coroutine[Any, Any, list[dict[str, Any]]]]
    _resync_session: Callable[..., Coroutine[Any, Any, bool]]
    _schedule_resync: Callable[..., None]
    _audit_account_runtime: Callable[..., Coroutine[Any, Any, None]]
    _persist_risk_event: Callable[..., Coroutine[Any, Any, None]]
    _record_order_projection: Callable[..., None]
    _record_overfill_event: Callable[..., None]
    _record_executor_cancel: Callable[..., Coroutine[Any, Any, None]]


class SessionSyncMixin(_SessionSyncBase):
    async def _sync_sessions(
        self,
        sessions: dict[int, GatewaySession],
        instruments: dict[str, Any],
        tick_provider: Callable[[str, int | None], Tick | None],
        bus: MessageBus,
    ) -> None:
        from ..trading.application.execution import ExecutionService, TradeGuardService  # noqa: PLC0415 - 建会话时延迟导入应用层
        from ..trading.infrastructure.ctp.adapters import CtpConfig, CtpTradeGateway  # noqa: PLC0415 - 延迟导入 CTP 适配器，避免网关顶层加载 CTP SDK

        self._runtime_snapshot = None
        try:
            configs = await self._active_configs()
        except Exception as exc:  # noqa: BLE001 - 判定失败必须保留现有会话
            # INV-MA-5：查询失败不得当成“无账号”关闭会话；下一轮（5s）重试。
            self.logger.warning("账号运行态判定失败，保留现有交易会话：%s", exc)
            return
        runtime_snapshot = self._runtime_snapshot
        active_ids = {int(item["account_id"]) for item in configs if bool(item.get("is_active", True))}
        runtime_ids = {int(item["account_id"]) for item in configs}
        retained_reasons = {int(item["account_id"]): tuple(item.get("retained_reasons") or ()) for item in configs}
        now = asyncio.get_running_loop().time()
        for account_id, session in list(sessions.items()):
            if account_id not in runtime_ids:
                # W-MA 收口：disabled owner / 已删除账号必须立即硬关闭，不能与
                # “无敞口 300s drain”共用（否则保护单在该窗口内失去执行通道）。
                hard_reason = self._hard_closed_reason(runtime_snapshot, account_id)
                if hard_reason is not None:
                    await self._hard_close_session(sessions, account_id, session, hard_reason)
                    continue
                # 无 retained 敞口：此时才开始 300s 延迟回报窗口。
                if session.active or session.retained:
                    previous_reasons = tuple(session.retained_reasons)
                    session.active = False
                    session.retained = False
                    session.retained_reasons = ()
                    session.retained_since = None
                    session.deactivated_at = now
                    self.logger.info(
                        "账号 %s 无 retained 敞口，保留旧会话 %.0fs 接收延迟回报；新订单将被拒绝",
                        account_id,
                        INACTIVE_DRAIN_SECONDS,
                    )
                    await self._audit_account_runtime(
                        account_id,
                        "account.retained_released",
                        {"reasons": list(previous_reasons), "source": "trade_gateway"},
                    )
                if now - float(session.deactivated_at or now) >= INACTIVE_DRAIN_SECONDS:
                    self.logger.info("账号 %s 延迟回报窗口结束，断开旧会话", account_id)
                    with contextlib.suppress(Exception):
                        await session.gateway.stop()
                    sessions.pop(account_id, None)
                    self._account_environments.pop(account_id, None)
                    await self._audit_account_runtime(
                        account_id,
                        "trade_gateway.session_closed",
                        {"source": "trade_gateway", "reason": "drain_complete"},
                    )
                    # P2：账号移除后清理 resync 重试/待处理状态，避免残留。
                    self._resync_pending.discard(account_id)
                    self._resync_retries.pop(account_id, None)
                    stale_task = self._resync_tasks.pop(account_id, None)
                    if stale_task is not None:
                        stale_task.cancel()
                continue
            if account_id in active_ids:
                if not session.active or session.retained:
                    session.active = True
                    session.retained = False
                    session.retained_reasons = ()
                    session.retained_since = None
                    session.deactivated_at = None
                    # 停用期间柜台可能发生成交/撤单；重新激活必须作废旧
                    # 对账结论并重新做三类查询，不得复用 resync_complete=True。
                    session.reconciled = False
                    session.resync_complete = False
                    session.resync_failed_since = None
                    self.logger.info("账号 %s 重新激活，作废旧对账结论并重新发起柜台同步", account_id)
            else:
                reasons = retained_reasons.get(account_id, ())
                if session.active or not session.retained:
                    session.active = False
                    session.retained = True
                    session.retained_since = now
                    session.deactivated_at = None
                    # retained 期间柜台可能继续产生成交/撤单，必须保持对账有效。
                    self.logger.info(
                        "账号 %s 转为 retained（%s）：保留会话执行减仓/保护/对账，拒绝新开仓",
                        account_id,
                        ",".join(reasons) or "UNKNOWN",
                    )
                    await self._audit_account_runtime(
                        account_id,
                        "account.retained",
                        {"reasons": list(reasons), "source": "trade_gateway"},
                    )
                session.retained_reasons = reasons
            # 同步失败/作废后无进行中任务时，由周期同步重新发起；
            # 不得永久停在 resync_complete=False 而让保护单一直延后。
            if not session.resync_complete and account_id not in self._resync_tasks:
                self.logger.warning("账号 %s 重启同步未完成且无进行中任务，重新发起 resync", account_id)
                self._schedule_resync(account_id, sessions, delay=0)
        for item in configs:
            account_id = int(item["account_id"])
            self._account_environments[account_id] = effective_environment(item.get("environment"))
            # SIMNOW_7X24 账号只在 CTP 服务窗口（16:00–次日 09:00）内
            # 建连；STANDARD 走通用交易宽窗口（工作日 08:55–15:16、夜盘
            # 20:55–次日 02:35）。窗口外不启动、也不重连交易 worker：已有
            # 会话主动 stop，否则适配器 supervisor 会持续重建并刷 4097；
            # 窗口开启后由本循环（5s 周期）自动恢复。
            profile = ctp_session_profile_or_default(item.get("ctp_session_profile"))
            if not trade_connection_allowed(profile):
                stale_session = sessions.pop(account_id) if account_id in sessions else None
                if stale_session is not None:
                    with contextlib.suppress(Exception):
                        await stale_session.gateway.stop()
                    await self._audit_account_runtime(
                        account_id,
                        "trade_gateway.session_closed",
                        {"source": "trade_gateway", "reason": "ctp_window_closed", "profile": profile.value},
                    )
                    self._account_environments.pop(account_id, None)
                    self._resync_pending.discard(account_id)
                    self._resync_retries.pop(account_id, None)
                    stale_task = self._resync_tasks.pop(account_id, None)
                    if stale_task is not None:
                        stale_task.cancel()
                if account_id not in self._ctp_window_closed_logged:
                    self._ctp_window_closed_logged.add(account_id)
                    self.logger.info(
                        "账号 %s 不在交易连接窗口（profile=%s）：%s；下次窗口开启 %s",
                        account_id,
                        profile.value,
                        (
                            "已停止交易 worker，等待窗口自动恢复"
                            if stale_session is not None
                            else "不启动/不重连交易 worker"
                        ),
                        next_ctp_service_open(profile).strftime("%Y-%m-%d %H:%M"),
                    )
                continue
            self._ctp_window_closed_logged.discard(account_id)
            if account_id in sessions:
                continue
            config_values = {
                key: item[key]
                for key in (
                    "broker_id",
                    "user_id",
                    "password",
                    "app_id",
                    "auth_code",
                    "md_front",
                    "trade_front",
                )
            }
            try:
                ctp_config = CtpConfig(
                    **config_values,
                    flow_dir=f"/tmp/futures_ctp/{account_id}",
                )
                # F-115：CtpConfig 构造期不再统一校验（md 路径字段不同），
                # 交易路径在此显式按 td 全字段校验历史账号。
                validate_ctp_config(ctp_config, mode="td")
            except ValidationError as exc:
                # F-115：历史非法账号（超长字段）跳过单账号，不拖垮其他账号，
                # 更不进入 worker 重建循环；等用户编辑修正后自动恢复。
                self.logger.error("交易账号 %s 配置非法，跳过连接：%s", account_id, exc)
                continue
            scoped = _ScopedBus(bus, account_id)

            # 一个进程内多账号共享记录写点，必须补 account_id（M8/账号隔离
            # 读链路按账号隔离的前提；先保证新订单行带账号）。
            # 用具名闭包而非 lambda：默认参数在定义时绑定当前账号，
            # 同时可标注类型（mypy 无法推断带默认参数的 lambda）。
            def _record_sink(record: dict[str, Any], aid: int = account_id) -> None:
                self._record_order_projection({**record, "account_id": aid})

            # worker 重启/断线重连：立即 fail-closed 并触发柜台三类查询修复
            # （复用同一 _resync_session 入口）。
            def _on_session_reset(aid: int = account_id, table: dict[int, GatewaySession] = sessions) -> None:
                self._schedule_resync(aid, table)

            gateway = CtpTradeGateway(
                ctp_config,
                scoped,
                instruments,
                record_sink=_record_sink,
                on_session_reset=_on_session_reset,
            )
            try:
                await gateway.start()
            except Exception as exc:  # noqa: BLE001 - 单账号失败不拖垮其它账号
                self.logger.error("交易账号 %s 连接失败: %s", account_id, exc)
                with contextlib.suppress(Exception):
                    await gateway.stop()
                continue
            is_active = account_id in active_ids
            session = GatewaySession(
                account_id=account_id,
                owner_id=item.get("owner_id"),
                user_id=str(item.get("user_id", "")),
                gateway=gateway,
                executor=ExecutionService(
                    gateway,
                    tick_provider,
                    instruments,
                    overfill_sink=self._record_overfill_event,
                    # INV-F10-24：执行器自身追价撤单必须与用户/外部撤单可辨识，
                    # 人工平仓 runner 据此决定零成交 CANCELLED 是否允许重试。
                    cancel_marker=self._record_executor_cancel,
                    # 真实 CTP 出口统一注入交易保护（DB 权威，短事务，不跨 CTP 持锁）。
                    trade_guard=TradeGuardService(db=database),
                ),
                active=is_active,
                retained=not is_active,
                retained_reasons=retained_reasons.get(account_id, ()) if not is_active else (),
                retained_since=now if not is_active else None,
                # 会话代数尚未对齐：首次同步完成前 Router 一律拒绝新单
                epoch=0,
            )
            sessions[account_id] = session
            await self._audit_account_runtime(
                account_id,
                "trade_gateway.session_connected",
                {"source": "trade_gateway", "active": is_active, "retained": not is_active},
            )
            # 网关进程重启也属于「重启」：首次连接同样先查柜台
            # （ReqQryOrder+ReqQryTrade+ReqQryInvestorPosition）、应用订单/成交
            # 快照，再对账；否则停机期间的外部成交永远补不进本地。
            if not await self._resync_session(session, sessions=sessions):
                # 失败不永久停在 False；由 _resync_tasks/周期同步退避重试。
                self._schedule_resync(account_id, sessions, delay=2.0)
            self.logger.info(
                "交易出口已连接账号 %s（owner=%s，user=%s，reconciled=%s）",
                account_id,
                session.owner_id,
                session.user_id,
                session.reconciled,
            )

    @staticmethod
    def _hard_closed_reason(runtime_snapshot: Any, account_id: int) -> str | None:
        """账号已禁用/删除 → 返回硬关闭原因；否则 None（走 300s drain）。"""
        if runtime_snapshot is None:
            return None
        if int(account_id) in runtime_snapshot.disabled_ids:
            return "OWNER_DISABLED"
        if int(account_id) not in runtime_snapshot.known_ids:
            return "ACCOUNT_DELETED"
        return None

    async def _hard_close_session(
        self,
        sessions: dict[int, GatewaySession],
        account_id: int,
        session: GatewaySession,
        reason: str,
    ) -> None:
        """立即关闭 disabled/deleted 账号的 retained 会话（不等 300s drain）。

        retained 不再成立时保护单/减仓必须马上失去执行通道并显式告警；同时取消
        该账号残余活动 intent，避免账号恢复后旧 intent 被执行。
        """
        self.logger.error(
            "账号 %s 运行态=%s：retained 不再成立，立即关闭交易会话（不进入 drain）",
            account_id,
            reason,
        )
        await self._cancel_account_pending(account_id)
        with contextlib.suppress(Exception):
            await session.gateway.stop()
        sessions.pop(account_id, None)
        self._account_environments.pop(account_id, None)
        self._resync_pending.discard(account_id)
        self._resync_retries.pop(account_id, None)
        stale_task = self._resync_tasks.pop(account_id, None)
        if stale_task is not None:
            stale_task.cancel()
        await self._persist_risk_event(
            "ACCOUNT_RETAINED_HARD_CLOSED",
            {"account_id": account_id, "reason": reason, "source": "trade_gateway"},
            severity=RiskSeverity.HIGH,
        )
        await self._audit_account_runtime(
            account_id,
            "account.hard_closed",
            {"reason": reason, "source": "trade_gateway"},
        )

    async def _cancel_account_pending(self, account_id: int) -> None:
        """取消该账号残余活动 intent；失败只告警（巡检兜底）。"""
        from ..trading.application.strategy.intent import CANCEL_ACCOUNT_INACTIVE, cancel_intents_for_account_in_session

        try:
            async with database.session() as db_session:
                await cancel_intents_for_account_in_session(
                    db_session,
                    account_id,
                    reason=f"{CANCEL_ACCOUNT_INACTIVE}（账号已禁用/删除）",
                    actor="trade_gateway",
                )
        except Exception as exc:  # noqa: BLE001 - 强制关闭已生效，intent 交巡检
            self.logger.warning("账号 %s 硬关闭时取消 intent 失败（巡检兜底）：%s", account_id, exc)
