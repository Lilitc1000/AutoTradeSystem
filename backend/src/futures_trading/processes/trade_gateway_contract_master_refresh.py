"""trade_gateway 后台刷新 CTP 合约主数据（从 session_resync 拆出）。

resync 完成后按账号单飞刷新主数据，不阻塞 resync_complete / 保护单恢复；
任务内写库前与事务提交前复核 epoch/session 身份，失败只告警并保留旧数据。

成功写库经 ``upsert_contract_masters(source=CTP)`` 自动记录本次返回合约的
``last_seen_ctp_at``，并执行到期日降级；单账号快照缺席不降级其他合约。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

from sqlalchemy.exc import SQLAlchemyError

from ..trading.application.execution.contract_master import (
    SOURCE_CTP,
    parse_ctp_instrument_row,
    upsert_contract_masters,
)
from ..trading.infrastructure.persistence.database import database
from .trade_gateway_support import GatewaySession


class _ContractRefreshStale(Exception):
    """后台合约主数据刷新在写库前/提交前复核发现会话已变化。"""


class _GuardedContractDatabase:
    """包一层 DB 会话：upsert 写入前与 commit 前再次复核 epoch/会话身份。

    后台刷新不能在 upsert 完成后再由调用方复核——旧快照一旦提交就可能覆盖
    新会话数据。因此复核放进事务边界：不再当前则抛异常回滚、放弃本次写入。
    """

    def __init__(self, db: Any, still_current: Callable[[], bool]) -> None:
        self._db = db
        self._still_current = still_current

    @asynccontextmanager
    async def session(self) -> AsyncIterator[Any]:
        if not self._still_current():
            raise _ContractRefreshStale
        session_factory = getattr(self._db, "session_factory", None)
        if session_factory is None:
            # 仅提供 session() 的测试/注入替身：写前与“提交前”复核仍生效
            # （yield 后抛异常会让原 session 上下文回滚）。
            async with self._db.session() as db_session:
                if not self._still_current():
                    raise _ContractRefreshStale
                yield db_session
                if not self._still_current():
                    raise _ContractRefreshStale
            return
        async with session_factory() as db_session:
            try:
                yield db_session
                if not self._still_current():
                    raise _ContractRefreshStale
                await db_session.commit()
            except BaseException:
                await db_session.rollback()
                raise


class ContractMasterRefreshMixin:
    """后台合约主数据刷新 mixin；由 SessionResyncMixin 组合使用。"""

    logger: logging.Logger
    _stop: asyncio.Event
    _stopping: bool
    _contract_refresh_tasks: dict[int, asyncio.Task[None]]
    _contract_refresh_owners: dict[int, tuple[GatewaySession, int]]

    def _cancel_contract_refresh(self, account_id: int) -> None:
        """取消指定账号的后台合约刷新任务（会话替换/重连/关闭时）。"""
        task = self._contract_refresh_tasks.pop(account_id, None)
        self._contract_refresh_owners.pop(account_id, None)
        if task is not None and not task.done():
            task.cancel()

    def _schedule_contract_refresh(
        self,
        session: GatewaySession,
        *,
        sessions: dict[int, GatewaySession] | None = None,
    ) -> asyncio.Task[None] | None:
        """resync 完成后排后台合约主数据刷新（每账号单飞，不阻塞保护单恢复）。

        - 同一 session/epoch 已在刷新：复用现有任务，不重复 ReqQryInstrument；
        - 旧 session/旧 epoch 仍在跑：取消后为新会话重建任务；
        - gateway 无 ``instrument_snapshot``：无需刷新。
        """
        if self._stopping or self._stop.is_set():
            return None
        gateway = session.gateway
        if not callable(getattr(gateway, "instrument_snapshot", None)):
            return None
        account_id = int(session.account_id)
        target_epoch = int(getattr(gateway, "session_epoch", getattr(session, "epoch", 0)))
        existing = self._contract_refresh_tasks.get(account_id)
        if existing is not None and not existing.done():
            owner = self._contract_refresh_owners.get(account_id)
            if owner is not None and owner[0] is session and owner[1] == target_epoch:
                return existing
            existing.cancel()
        self._contract_refresh_tasks.pop(account_id, None)
        self._contract_refresh_owners.pop(account_id, None)
        task = asyncio.create_task(
            self._run_contract_refresh(session, target_epoch=target_epoch, sessions=sessions),
            name=f"contract-refresh-{account_id}",
        )
        self._contract_refresh_tasks[account_id] = task
        self._contract_refresh_owners[account_id] = (session, target_epoch)

        def _on_contract_refresh_done(t: asyncio.Task[None], aid: int = account_id) -> None:
            self._contract_refresh_done(aid, t)

        task.add_done_callback(_on_contract_refresh_done)
        return task

    def _contract_refresh_done(self, account_id: int, task: asyncio.Task[None]) -> None:
        """后台刷新收尾：清理引用并消费任务异常，避免未处理任务异常噪音。"""
        if self._contract_refresh_tasks.get(account_id) is task:
            self._contract_refresh_tasks.pop(account_id, None)
            self._contract_refresh_owners.pop(account_id, None)
        if task.cancelled():
            return
        try:
            exc = task.exception()
        except asyncio.CancelledError:  # pragma: no cover - 读取前被取消
            return
        if exc is not None:
            self.logger.warning(
                "账号 %s 合约主数据后台刷新任务异常（保留旧主数据，不阻断交易）: %s",
                account_id,
                exc,
            )

    async def _run_contract_refresh(
        self,
        session: GatewaySession,
        *,
        target_epoch: int | None = None,
        sessions: dict[int, GatewaySession] | None = None,
    ) -> None:
        """后台刷新 CTP 合约主数据；失败只告警、保留旧数据。

        快照解析后写库前复核一次，upsert 事务内（写前与 commit 前）再复核；
        epoch 推进、session 被替换或网关停止即放弃本次 upsert。
        """
        snapshot = getattr(session.gateway, "instrument_snapshot", None)
        if not callable(snapshot):
            return
        gateway = session.gateway
        account_id = int(session.account_id)
        epoch = (
            int(getattr(gateway, "session_epoch", getattr(session, "epoch", 0)))
            if target_epoch is None
            else int(target_epoch)
        )

        def _still_current() -> bool:
            """epoch 未推进、仍是同一 gateway/session、且网关未停止。"""
            if self._stopping or self._stop.is_set():
                return False
            if int(getattr(gateway, "session_epoch", epoch)) != epoch:
                return False
            if getattr(session, "gateway", gateway) is not gateway:
                return False
            return sessions is None or sessions.get(account_id) is session

        def _skip_if_stale(stage: str) -> bool:
            if _still_current():
                return False
            self.logger.info(
                "账号 %s 合约主数据后台刷新已过期（%s，epoch=%s→%s），跳过写入",
                account_id,
                stage,
                epoch,
                getattr(gateway, "session_epoch", "?"),
            )
            return True

        try:
            if _skip_if_stale("获取快照前"):
                return
            rows = await asyncio.to_thread(snapshot)
            if _skip_if_stale("获取快照后"):
                return
            records = [
                record
                for row in rows
                if isinstance(row, dict) and (record := parse_ctp_instrument_row(row)) is not None
            ]
            if not records:
                self.logger.warning("账号 %s 柜台合约主数据为空，保留旧主数据", account_id)
                return
            if _skip_if_stale("写库前"):
                return
            count = await upsert_contract_masters(
                _GuardedContractDatabase(database, _still_current),
                records,
                source=SOURCE_CTP,
            )
            self.logger.info("账号 %s 柜台合约主数据刷新：%d 条（source=%s）", account_id, count, SOURCE_CTP)
            return
        except _ContractRefreshStale:
            self.logger.info(
                "账号 %s 合约主数据后台刷新在写库期间会话已变化（epoch=%s→%s），已放弃 upsert",
                account_id,
                epoch,
                getattr(gateway, "session_epoch", "?"),
            )
            return
        except (OSError, RuntimeError, SQLAlchemyError, TypeError, ValueError) as exc:
            self.logger.warning(
                "账号 %s 柜台合约主数据刷新失败（保留旧主数据，不阻断交易）: %s",
                account_id,
                exc,
            )
            return
