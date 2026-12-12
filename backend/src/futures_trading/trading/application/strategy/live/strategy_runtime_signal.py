"""``StrategyRuntime`` 的 SDK 动作→信号 mixin（CODE 回测内核）。

从 ``strategy_runtime`` 原样搬出：调用用户 ``on_bar``、把声明式动作转成
``Signal`` 并逐条处理（PENDING 挂起/抑制/DRAINING 过滤），以及 ``cancel``。
处理顺序与抑制语义不变（§1A.6 步骤 14、W-MA-D）。mixin 不定义 ``__init__`` /
``super()``；依赖属性与跨 mixin 方法在 ``_SignalBase`` 类级声明。
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from decimal import Decimal
from typing import Any

from futures_trading.common.order_contract import Direction

from .....strategy_sdk import Bar, CodeContext, IntentAction
from ....domain.model.portfolio import Portfolio
from ....domain.model.signal import Signal
from ....domain.model.strategy import StrategyInstance
from ..backtest.signal_pipeline import SignalOutcome, SignalPipeline
from .strategy_runtime_types import StrategyRuntimeError, _PendingSignal


class _SignalBase:
    instance_id: str
    instance: StrategyInstance
    strategy: Any
    pending: dict[str, _PendingSignal]
    _pending_ops: list[dict[str, Any]]
    _executed_pending_this_bar: list[tuple[str, Direction]]
    draining: bool
    recovering: bool
    portfolio: Portfolio
    pipeline: SignalPipeline
    risk_per_trade_pct: Decimal
    stop_multiplier: Decimal
    order_price_type: Any
    log: Callable[..., None]
    position: Callable[[str], Any]
    _context: Callable[[Bar], CodeContext]
    _order_contract: Callable[[Signal, Bar], str]
    _net_intent: Callable[[Direction, str, str, Decimal], str]
    _is_tradable_moment: Callable[[str, Bar], bool]
    _park_signal: Callable[[Bar, Signal, str], None]
    _atr: Callable[[str, int], Decimal]


class SignalMixin(_SignalBase):
    def _call_strategy(
        self,
        bar: Bar,
        *,
        suppress: Iterable[tuple[str, Direction]] = (),
        park_untradable: bool = True,
    ) -> list[SignalOutcome]:
        """调用策略并逐条处理信号。

        - ``park_untradable``：final 时刻不可交易时冻结为 PENDING（A1-6b）；
          回测多周期（``on_signal_bar``）传 False，保持既有撮合语义。
        - ``suppress``：本根 bar 刚执行过的 (contract, direction)，对应新信号
          标记 IGNORED，避免「在途未成交 + 本地持仓为空」双开（§1A.6 步骤 14）。
        """
        ctx = self._context(bar)
        try:
            self.strategy.on_bar(ctx, bar)
        except Exception as exc:
            raise StrategyRuntimeError(f"on_bar 异常：{type(exc).__name__}: {exc}") from exc
        suppressed = list(suppress)
        outcomes: list[SignalOutcome] = []
        for signal in self._signals_from_actions(ctx.actions, bar):
            contract = self._order_contract(signal, bar)
            if any(
                signal.direction is direction and contract == pending_contract
                for pending_contract, direction in suppressed
            ):
                outcomes.append(SignalOutcome(signal, "IGNORED", "PENDING_ALREADY_EXECUTED"))
                continue
            if self.draining:
                # W-MA-D/INV-MA-11：DRAINING 只允许平仓，不 park 新 PENDING。
                intent = self._net_intent(signal.direction, signal.symbol, contract, Decimal(bar.close))
                if intent != "CLOSE":
                    self.log(
                        f"DRAINING 实例忽略新开仓/加仓信号 {signal.symbol} {contract} "
                        f"direction={signal.direction.value} intent={intent}",
                        "WARNING",
                        bar.ts,
                    )
                    outcomes.append(SignalOutcome(signal, "IGNORED", "DRAINING_NO_NEW_OPEN"))
                    continue
            if park_untradable and not self._is_tradable_moment(signal.symbol, bar):
                self._park_signal(bar, signal, contract)
                continue
            atr = self._atr(signal.symbol, bar.interval_minutes)
            outcome = self.pipeline.process(
                signal,
                self.portfolio,
                {bar.symbol: bar},
                risk_per_trade_pct=self.risk_per_trade_pct,
                stop_multiplier=self.stop_multiplier,
                atr=atr,
                price_type=self.order_price_type,
            )
            outcomes.append(outcome)
        return outcomes

    def _signals_from_actions(self, actions: list[IntentAction], bar: Bar) -> list[Signal]:
        """SDK 声明动作 → 回测 Signal。

        回测沿用既有 ``SignalPipeline`` 仓位/风控口径（ATR × stop_multiplier）；
        ``lots`` 不直接改写手数，``stop_loss`` /
        ``take_profit`` 继续透传为成交后的本地保护单。恢复模式只允许平仓。
        """
        signals: list[Signal] = []
        for action in actions:
            if action.action == "OPEN":
                if action.error:
                    self.log(
                        f"回测忽略非法开仓动作 {action.symbol}: {action.error}",
                        "WARNING",
                        bar.ts,
                    )
                    continue
                direction = Direction(str(action.direction))
                if self.recovering:
                    self.log(
                        f"恢复模式忽略 {action.symbol} {direction.value} 信号",
                        "WARNING",
                        bar.ts,
                    )
                    continue
                signals.append(
                    Signal(
                        instance_id=self.instance_id,
                        symbol=action.symbol,
                        direction=direction,
                        ts=bar.ts,
                        reason=action.reason or f"user-{direction.value.lower()}",
                        stop_loss=action.stop_loss,
                        take_profit=action.take_profit,
                        trailing_mode="NONE",
                    )
                )
            elif action.action == "CLOSE":
                position = self.position(action.symbol)
                if position is None or position.is_flat:
                    continue
                direction = position.direction.opposite
                signals.append(
                    Signal(
                        instance_id=self.instance_id,
                        symbol=action.symbol,
                        direction=direction,
                        ts=bar.ts,
                        reason=action.reason or f"user-{direction.value.lower()}",
                    )
                )
            elif action.action == "CANCEL":
                self._cancel_pending_action(action, bar)
            elif action.action == "PROTECTIVE_UPDATE":
                # 回测本地保护单不支持策略侧改价/改量（与实盘父进程 DB 路径
                # 不同源）；显式留日志，不静默伪装成功。
                self.log(
                    f"回测不支持策略更新保护单，忽略 {action.symbol} {action.kind or ''}".strip(),
                    "WARNING",
                    bar.ts,
                )
        return signals

    def _cancel_pending_action(self, action: IntentAction, bar: Bar) -> None:
        """SDK ``cancel``：回测/影子镜像内只取消本品种 PENDING 信号。

        回测多周期引擎不 park（下一根执行 bar 直接撮合），通常无 PENDING；
        SIM 影子路径若仍挂起，这里按 ``intent_id`` 精确匹配并置 CANCELLED。
        """
        targets = [
            pending
            for pending in self.pending.values()
            if pending.status == "PENDING"
            and pending.symbol == action.symbol
            and (action.intent_id is None or action.intent_id in {pending.pending_id, pending.signal_id})
        ]
        if not targets:
            self.log(
                f"回测内无可取消的 PENDING intent：{action.symbol}",
                "WARNING",
                bar.ts,
            )
            return
        for pending in targets:
            self.pending.pop(pending.pending_id, None)
            self._pending_ops.append(
                {
                    "op": "transition",
                    "pending_id": pending.pending_id,
                    "status": "CANCELLED",
                    "reason": action.reason or "ACTION_CANCEL",
                }
            )
        self.log(
            f"回测取消 PENDING {action.symbol} x{len(targets)}",
            "INFO",
            bar.ts,
        )
