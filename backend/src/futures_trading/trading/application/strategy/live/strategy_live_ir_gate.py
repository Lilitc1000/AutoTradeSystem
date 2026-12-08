"""``IrLiveRuntime`` 的行情/交易链路门控 mixin（G-01-E3-A3）。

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
from .strategy_live_runtime_helpers import _local_naive

if TYPE_CHECKING:
    from .strategy_ir_runtime import IrIntent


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
logger = logging.getLogger(
    "futures_trading.trading.application.strategy.live.strategy_live_runtime"
)


class IrGateMixin(_IrGateBase):
    # ---- live 模式 ----
    def enable_live(self) -> None:
        """启用生产 SIM 驱动语义（预测下一根执行 bar / 严格单根窗口）。

        ``replay`` 仍走 B8-B 事件与撮合语义；只有 production SIM 驱动在
        执行 bar 到达时才把 intent 交给 trade_gateway（不在预测时刻提前下单）。
        """
        self._live = True

    @property
    def live_mode(self) -> bool:
        return self._live

    @property
    def recovering(self) -> bool:
        """恢复保护期：只允许保护性平仓，禁止新开仓。"""
        return self._recovering

    @property
    def live_block_reason(self) -> str | None:
        """行情/交易链路阻断原因码；None 表示链路可用。

        实例级（账号会话/对账）优先；否则取任一品种级行情阻断用于运行态
        展示（实际开仓门禁按 ``(symbol, contract)`` 精确判断）。
        """
        if self._live_block_reason is not None:
            return self._live_block_reason
        for reason in self._quote_blocked.values():
            return reason
        for reason in self._bar_blocked.values():
            return reason
        return None

    def quote_blocked_reason(self, symbol: str, contract: str) -> str | None:
        """该 ``(symbol, contract)`` 的行情阻断原因；None = 可用。"""
        return self._quote_blocked.get((str(symbol), str(contract)))

    def bar_source_blocked_reason(self, symbol: str) -> str | None:
        """该品种 bar 源阻断原因（CTP-C）；None = 有可用 final。"""
        return self._bar_blocked.get(str(symbol))

    def set_bar_source_blocked(
        self,
        symbol: str,
        reason: str | None,
        *,
        detail: str | None = None,
        ts: datetime | None = None,
    ) -> bool:
        """按 symbol 阻断/恢复 bar 源；返回状态是否变化（CTP-C）。

        ``reason`` 非空时只取消该品种 PENDING OPEN（CLOSE/保护保留），
        并写 ``DATA_GAP`` 事件（``reason_code=BAR_SOURCE_UNAVAILABLE``）；
        任一来源恢复并已决策 final 后由父进程清除，下一根 bar 重新评估。
        """
        key = str(symbol)
        value = reason or None
        previous = self._bar_blocked.get(key)
        event_ts = (
            _local_naive(ts) if ts is not None else (self._watermark or datetime.now())
        )
        if value is None:
            if previous is None:
                return False
            self._bar_blocked.pop(key, None)
            self._bar_blocked_detail.pop(key, None)
            self._emit(
                "DATA_GAP_RECOVERED",
                ts=event_ts,
                symbol=key,
                payload={"previous_reason": previous, "scope": "bar_source"},
                reason="bar 来源恢复，重新评估信号",
            )
            return True
        if previous == value:
            self._bar_blocked_detail[key] = detail
            return False
        self._bar_blocked[key] = value
        self._bar_blocked_detail[key] = detail
        self._cancel_pending_opens(
            value,
            event_ts,
            reason_text=detail or "该品种无可用 final bar，取消未执行的开仓意图",
            symbol=key,
        )
        self._emit(
            "DATA_GAP",
            ts=event_ts,
            symbol=key,
            severity="WARNING",
            payload={
                "reason_code": value,
                "detail": detail,
                "scope": "bar_source",
            },
            reason=detail or "该品种无可用 final bar，停止新开仓",
        )
        return True

    def set_quote_blocked(
        self,
        symbol: str,
        contract: str,
        reason: str | None,
        *,
        detail: str | None = None,
        ts: datetime | None = None,
    ) -> bool:
        """按 ``(symbol, contract)`` 阻断/恢复行情；返回状态是否变化。

        P0：单品种行情不可用只能取消同 ``(symbol, contract)`` 的 PENDING
        OPEN，不得波及其它品种；账号级对账/会话阻断仍走 ``set_live_blocked``。
        """
        key = (str(symbol), str(contract))
        value = reason or None
        previous = self._quote_blocked.get(key)
        event_ts = (
            _local_naive(ts) if ts is not None else (self._watermark or datetime.now())
        )
        if value is None:
            if previous is None:
                return False
            self._quote_blocked.pop(key, None)
            self._quote_blocked_detail.pop(key, None)
            self._emit(
                "DATA_GAP_RECOVERED",
                ts=event_ts,
                symbol=key[0],
                payload={
                    "previous_reason": previous,
                    "contract": key[1],
                    "scope": "quote",
                },
                reason="该合约行情恢复，重新评估信号",
            )
            return True
        if previous == value:
            self._quote_blocked_detail[key] = detail
            return False
        self._quote_blocked[key] = value
        self._quote_blocked_detail[key] = detail
        self._cancel_pending_opens(
            value,
            event_ts,
            reason_text=detail or "该合约行情不可用，取消未执行的开仓意图",
            symbol=key[0],
            contract=key[1],
        )
        self._emit(
            "DATA_GAP",
            ts=event_ts,
            symbol=key[0],
            severity="WARNING",
            payload={
                "reason_code": value,
                "detail": detail,
                "contract": key[1],
                "scope": "quote",
            },
            reason=detail or "该合约行情不可用，停止新开仓",
        )
        return True

    def _quote_block_reason(self, symbol: str, contract: str) -> str | None:
        """实例级优先，其次该合约行情阻断。"""
        if self._live_block_reason is not None:
            return self._live_block_reason
        return self._quote_blocked.get((str(symbol), str(contract)))

    def set_rolling_symbols(self, symbols: set[str] | frozenset[str]) -> None:
        """换月计划进行中的品种（OPEN/CLOSE 均拒绝）。

        由 ``strategy_core`` 在每根 bar 前按 DB ownership 刷新；DB 异常时
        调用方保持上一次值（fail-closed，不放行）。
        """
        self._rolling_symbols = frozenset(str(symbol) for symbol in symbols)

    def set_draining(self, draining: bool) -> None:
        """DRAINING：只允许减仓/保护，不再产生新 OPEN。

        B8-C4：进入 DRAINING 时立即取消尚未执行的 PENDING OPEN（CLOSE 保留），
        否则切换账号后旧实例仍可能把上一根信号的开仓意图发到旧账号。
        重复设置幂等，不重复写取消事件。
        """
        value = bool(draining)
        if value == self._draining:
            return
        self._draining = value
        if value:
            self._cancel_pending_opens(
                "DRAINING",
                self._watermark or datetime.now(),
                reason_text="实例进入 DRAINING，取消未执行的开仓意图（只允许减仓）",
            )

    def set_live_blocked(
        self,
        reason: str | None,
        *,
        detail: str | None = None,
        ts: datetime | None = None,
    ) -> bool:
        """行情/交易链路不可用：取消 PENDING OPEN，只保留减仓/保护。

        ``reason`` 为固定取消原因码（``QUOTE_UNAVAILABLE``/``DATA_GAP``），
        ``detail`` 是人类可读原因。返回是否发生变化（调用方据此 flush/审计）。
        恢复（``None``）只产生 ``DATA_GAP_RECOVERED``，下一根 bar 重新评估信号；
        被取消的旧 OPEN 不复活（无 TTL/不追价）。
        """
        value = reason or None
        if value == self._live_block_reason:
            return False
        previous = self._live_block_reason
        self._live_block_reason = value
        self._live_block_detail = detail
        event_ts = (
            _local_naive(ts) if ts is not None else (self._watermark or datetime.now())
        )
        if value is not None:
            self._cancel_pending_opens(
                value,
                event_ts,
                reason_text=detail or "行情/交易链路不可用，取消未执行的开仓意图",
            )
            self._emit(
                "DATA_GAP",
                ts=event_ts,
                severity="WARNING",
                payload={"reason_code": value, "detail": detail},
                reason=detail or "行情/交易链路不可用，停止新开仓",
            )
        else:
            self._emit(
                "DATA_GAP_RECOVERED",
                ts=event_ts,
                payload={"previous_reason": previous},
                reason="行情/交易链路恢复，重新评估信号",
            )
        return True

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

    def set_external_positions(self, symbols: set[str] | frozenset[str]) -> None:
        """外部/非本策略持仓品种（``adopt_external=false`` 时禁止新开仓）。"""
        self._external_positions = {str(symbol) for symbol in symbols}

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
            if isinstance(evaluate_on, list) and timeframe in [
                str(item) for item in evaluate_on
            ]:
                out.append(rule_id)
        return tuple(out)

    def _reject_bar(self, bar: Bar, reason: str) -> None:
        self._rejected_bars[reason] = self._rejected_bars.get(reason, 0) + 1
        self._last_rejected_bar = bar
