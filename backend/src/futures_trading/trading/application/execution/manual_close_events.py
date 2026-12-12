"""``ManualCloseRunner`` 的限频/审计/风控 mixin（async + DB）。

从 ``manual_close_runner`` 原样搬出方法体：审计与风险事件写入失败只记录、
不拖垮主流程（BLE001 语义不变）；限频窗口按任务+原因计算。mixin 不定义
``__init__`` / ``super()``；依赖属性与跨 mixin 方法在 ``_ManualCloseRunnerBase``
类级声明。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy.exc import SQLAlchemyError

from futures_trading.common.risk_severity import RiskSeverity

from ...infrastructure.persistence.models import AuditLog, RiskEvent
from .manual_close_runner_types import AUDIT_THROTTLE_SECONDS, _ManualCloseRunnerBase


class EventsMixin(_ManualCloseRunnerBase):
    def _throttled(self, key: tuple[int, str], now: datetime) -> bool:
        stamp = now.timestamp()
        previous = self._audit_at.get(key)
        if previous is not None and stamp - previous < AUDIT_THROTTLE_SECONDS:
            return False
        self._audit_at[key] = stamp
        return True

    async def _audit(self, action: str, detail: dict[str, Any]) -> None:
        try:
            async with self._db().session() as session:
                session.add(AuditLog(action=action, actor=self._lease_owner, detail=detail))
                await session.flush()
        except SQLAlchemyError as exc:
            self._logger.error("人工平仓审计写入失败 action=%s: %s", action, exc)

    async def _persist_risk(self, rule: str, detail: dict[str, Any], *, severity: RiskSeverity) -> None:
        try:
            async with self._db().session() as session:
                session.add(
                    RiskEvent(
                        rule=rule,
                        severity=severity,
                        instance_id="manual-close",
                        detail=detail,
                    )
                )
                await session.flush()
        except SQLAlchemyError as exc:
            self._logger.error("人工平仓风险事件写入失败 rule=%s: %s", rule, exc)
