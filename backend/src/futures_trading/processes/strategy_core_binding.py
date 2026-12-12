"""strategy_core 运行期账号绑定 mixin：执行窗口前校验绑定账号未离线。

从 ``processes/strategy_core.py`` 拆出（LF5-C）。只迁移定义，方法体逐字
保留：绑定账号既非 active 也无 retained 敞口时，写 P0 审计/风险事件、
停止实例并向上抛 ``AccountBindingChanged``，阻止旧持仓策略被新账号继续驱动。
不定义 ``__init__``/``super()``。
"""

from __future__ import annotations

import logging

from ..common.risk_severity import RiskSeverity
from ..trading.application.strategy import (
    log_message,
    record_audit,
    record_risk_event,
    set_instance_status,
)
from ..trading.application.strategy.live.strategy_live_account_binding import (
    AccountBindingChanged,
    ensure_runtime_account,
)
from .strategy_core_types import ACCOUNT_BINDING_CHANGED_RULE


class _StrategyBindingBase:
    logger: logging.Logger


class StrategyBindingMixin(_StrategyBindingBase):
    async def _ensure_account_unchanged(
        self,
        instance_id: str,
        owner_id: int | None,
        runtime_account_id: int | None,
    ) -> None:
        """绑定账号离线（既非 active 也无 retained 敞口）→ 停止实例并写 P0。"""
        try:
            await ensure_runtime_account(
                instance_id=instance_id,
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
            await record_risk_event(ACCOUNT_BINDING_CHANGED_RULE, RiskSeverity.CRITICAL, instance_id, detail)
            await set_instance_status(instance_id, "STOPPED", str(exc))
            raise
