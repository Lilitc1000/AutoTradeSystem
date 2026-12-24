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


def _protection_price_to_raw(price: Decimal | None, bar: Bar, raw_bar: Bar | None) -> Decimal | None:
    """把信号 bar 复权空间的绝对保护价换算回真实价（P0，2026-12-16）。

    CODE 信号 bar 是后复权序列，执行/撮合是真实价；绝对 stop/target 若直接
    透传，会在换月前历史段整体错位。ratio 用 adj_factor 还原；difference
    用同根 bar 的 adj/raw 收盘差平移；none/无 raw_bar 原样返回。
    """
    if price is None or raw_bar is None or not bar.adj:
        return price
    factor = Decimal(bar.adj_factor)
    if factor != Decimal("1"):
        return price / factor
    return price - (Decimal(bar.close) - Decimal(raw_bar.close))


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
    _protections: list[Any]
    _queue_resting_actions: Callable[..., None]


class SignalMixin(_SignalBase):
    def _call_strategy(
        self,
        bar: Bar,
        *,
        suppress: Iterable[tuple[str, Direction]] = (),
        park_untradable: bool = True,
        raw_bar: Bar | None = None,
    ) -> list[SignalOutcome]:
        """调用策略并逐条处理信号；批量分配模式下仅收集动作，不立即报单。"""
        ctx = self._context(bar)
        try:
            self.strategy.on_bar(ctx, bar)
        except Exception as exc:
            raise StrategyRuntimeError(f"on_bar 异常：{type(exc).__name__}: {exc}") from exc
        deferred = getattr(self, "_defer_actions", None)
        if deferred is not None:
            deferred.append((bar, raw_bar, list(ctx.actions), tuple(suppress), park_untradable))
            return []
        return self._apply_actions(
            ctx.actions,
            bar,
            raw_bar=raw_bar,
            suppress=suppress,
            park_untradable=park_untradable,
        )

    def _apply_actions(
        self,
        actions: Iterable[IntentAction],
        bar: Bar,
        *,
        raw_bar: Bar | None = None,
        suppress: Iterable[tuple[str, Direction]] = (),
        park_untradable: bool = True,
    ) -> list[SignalOutcome]:
        """把一/多条 SDK 动作转成信号并逐条进入 SignalPipeline。"""
        action_list = list(actions)
        suppressed = list(suppress)
        outcomes: list[SignalOutcome] = []
        for signal in self._signals_from_actions(action_list, bar, raw_bar=raw_bar):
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
        # B-02 P1：OPEN_LIMIT / CANCEL_ORDER 不进普通 Signal 管线；入队后由
        # on_bar（broker.on_bar 之后）/ on_signal_bar 的 flush 统一提交 LIMIT 单。
        self._queue_resting_actions(action_list, bar, raw_bar=raw_bar)
        return outcomes

    def _signals_from_actions(
        self,
        actions: list[IntentAction],
        bar: Bar,
        *,
        raw_bar: Bar | None = None,
    ) -> list[Signal]:
        """SDK 声明动作 → 回测 Signal。

        ``lots=正整数`` 透传为固定手数（与实盘 FIXED 一致，不再按 ATR/风险
        预算重算）；``lots="risk"`` 沿用既有 ``SignalPipeline`` 仓位口径
        （ATR × stop_multiplier）。``stop_loss`` / ``take_profit`` 继续透传为
        成交后的本地保护单。恢复模式只允许平仓。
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
                        lots=(
                            action.lots if isinstance(action.lots, int) and not isinstance(action.lots, bool) else None
                        ),
                        stop_loss=_protection_price_to_raw(action.stop_loss, bar, raw_bar),
                        take_profit=_protection_price_to_raw(action.take_profit, bar, raw_bar),
                        trailing_mode="NONE",
                    )
                )
            elif action.action == "CLOSE":
                position = self.position(action.symbol)
                if position is None or position.is_flat:
                    continue
                if action.error or (action.quantity is not None and action.quantity <= 0):
                    self.log(
                        f"回测忽略非法平仓动作 {action.symbol}: {action.error or action.quantity}",
                        "WARNING",
                        bar.ts,
                    )
                    continue
                direction = position.direction.opposite
                signals.append(
                    Signal(
                        instance_id=self.instance_id,
                        symbol=action.symbol,
                        direction=direction,
                        ts=bar.ts,
                        reason=action.reason or f"user-{direction.value.lower()}",
                        close_lots=action.quantity,
                    )
                )
            elif action.action == "CANCEL":
                self._cancel_pending_action(action, bar)
            elif action.action == "PROTECTIVE_UPDATE":
                # 回测本地保护单与实盘父进程 DB 路径不同源，但语义一致：按
                # instance/symbol/kind 定位已 ARMED 的保护单，改触发价/数量。
                # 复权信号 bar 的 trigger_price 必须先换算回真实价（与 open 的
                # stop/target 同口径），否则 1R 保本/移损在换月前历史段错位。
                if action.error:
                    self.log(
                        f"回测拒绝保护单更新 {action.symbol}: {action.error}",
                        "WARNING",
                        bar.ts,
                    )
                    continue
                matches = [
                    protection
                    for protection in self._protections
                    if protection.symbol == action.symbol and protection.kind == action.kind
                ]
                if not matches:
                    self.log(
                        f"回测保护单更新未找到匹配 {action.symbol} {action.kind or ''}".strip(),
                        "WARNING",
                        bar.ts,
                    )
                    continue
                trigger = _protection_price_to_raw(action.trigger_price, bar, raw_bar)
                for protection in matches:
                    if trigger is not None:
                        protection.trigger = trigger
                    if action.quantity is not None:
                        protection.quantity = Decimal(action.quantity)
                self.log(
                    f"回测保护单更新 {action.kind} {action.symbol} trigger={trigger} qty={action.quantity}",
                    "INFO",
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
