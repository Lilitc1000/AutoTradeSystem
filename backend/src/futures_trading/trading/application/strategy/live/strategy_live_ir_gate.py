"""``IrLiveRuntime`` 的行情/交易链路门控 mixin。

DRAINING / live block / quote 与 bar source 阻断、换月与外部持仓门控。
方法体逐字搬自原 ``IrLiveRuntime``。``_IrGateBase`` 只声明运行时属性/方法
的静态类型（类体仅注解，不产生运行期成员），不改变 MRO 与 ``super()``。
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime
from typing import TYPE_CHECKING

from .....common.market_data_dto import Bar
from .strategy_live_gate_common import LiveGateCommonMixin

if TYPE_CHECKING:
    from .strategy_ir_types import IrIntent


class _IrGateBase:
    instance_id: str
    _live_block_reason: str | None
    _live_block_detail: str | None
    _quote_blocked: dict[tuple[str, str], str]
    _quote_blocked_detail: dict[tuple[str, str], str | None]
    _bar_blocked: dict[str, str]
    _bar_blocked_detail: dict[str, str | None]
    _draining: bool
    _recovering: bool
    _pending: dict[tuple[str, str], IrIntent]
    _watermark: datetime | None
    _rolling_symbols: frozenset[str]
    _external_positions: set[str]
    _rejected_bars: dict[str, int]
    _last_rejected_bar: Bar | None
    _rules: dict[str, dict[str, object]]
    _emit: Callable[..., None]
    _cancel: Callable[..., None]
    on_signal_bar: Callable[[Bar, str], None]


# 保持与原 facade 同名 logger，日志路由/格式不因拆分变化。
logger = logging.getLogger("futures_trading.trading.application.strategy.live.strategy_live_runtime")


class IrGateMixin(LiveGateCommonMixin, _IrGateBase):
    # ---- live 模式 ----
    def enable_live(self) -> None:
        """启用生产 SIM 驱动语义（预测下一根执行 bar / 严格单根窗口）。

        ``replay`` 仍走回测事件与撮合语义；只有 production SIM 驱动在
        执行 bar 到达时才把 intent 交给 trade_gateway（不在预测时刻提前下单）。
        """
        self._live = True

    def _cancel_pending_opens(
        self,
        reason: str,
        event_ts: datetime,
        *,
        reason_text: str | None = None,
        symbol: str | None = None,
        contract: str | None = None,
    ) -> None:
        """取消 PENDING OPEN；CLOSE/保护意图保留（设计 §6.3）。

        ``symbol/contract`` 非空时只取消该合约的开仓意图（行情 per 合约
        阻断）；账号级阻断不传，取消全部。
        """
        for intent in list(self._pending.values()):
            if intent.action != "OPEN" or intent.status != "PENDING":
                continue
            if symbol is not None and intent.symbol != symbol:
                continue
            if contract is not None and intent.contract != contract:
                continue
            self._cancel(intent, reason, event_ts)
        if reason_text is not None:
            logger.info(
                "实例 %s 取消未执行 OPEN：%s（%s）",
                self.instance_id,
                reason,
                reason_text,
            )

    def _cancel_pending_open_scope(
        self,
        reason: str,
        event_ts: datetime,
        *,
        reason_text: str | None = None,
        symbol: str | None = None,
        contract: str | None = None,
    ) -> None:
        self._cancel_pending_opens(
            reason,
            event_ts,
            reason_text=reason_text,
            symbol=symbol,
            contract=contract,
        )

    @property
    def rule_ids(self) -> tuple[str, ...]:
        return tuple(self._rules)

    async def evaluate_signal_bar(self, bar: Bar, rule_id: str) -> None:
        """生产 SIM 评估入口；IR 在父进程同步求值（无用户代码）。"""
        self.on_signal_bar(bar, rule_id)

    async def start_code_sandbox(self) -> None:
        """IR 无用户代码，不需要沙箱（supervisor 统一调用同一接口）。"""

    async def stop_code_sandbox(self) -> None:
        """IR 无沙箱资源。"""

    @property
    def sandbox_active(self) -> bool:
        return False

    def rules_for_timeframe(self, timeframe: str) -> tuple[str, ...]:
        """该周期需要评估的规则 id（调用方仍按 symbol 由 on_signal_bar 过滤）。"""
        out: list[str] = []
        for rule_id, rule in self._rules.items():
            if not bool(rule.get("enabled", True)):
                continue
            evaluate_on = rule.get("evaluate_on")
            if isinstance(evaluate_on, list) and timeframe in [str(item) for item in evaluate_on]:
                out.append(rule_id)
        return tuple(out)

    def _reject_bar(self, bar: Bar, reason: str) -> None:
        self._rejected_bars[reason] = self._rejected_bars.get(reason, 0) + 1
        self._last_rejected_bar = bar
