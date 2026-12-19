"""``StrategyRuntime`` 的换月 mixin（CODE 回测换月重放）。

从 ``strategy_runtime`` 原样搬出换月方法体：裁决缓存更新、平旧/开新两腿、
五项原子状态迁移与 CLOSE_ONLY/fail-closed 语义不变（INV-B4-1/2/5、INV-B6-2/3）。
mixin 不定义 ``__init__`` / ``super()``；依赖属性与跨 mixin 方法在
``_RollBase`` 类级声明。
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from futures_trading.common.instrument import Instrument, is_contract_of
from futures_trading.common.order_contract import Offset
from futures_trading.common.risk_severity import RiskSeverity

from .....common.contract_key import contract_key as _contract_key
from .....common.instrument_registry import get_instrument
from .....common.types import Price
from .....strategy_sdk import Bar
from ....domain.model.portfolio import Portfolio
from ....domain.model.position import Position
from ....domain.model.strategy import StrategyInstance
from ....infrastructure.backtest.backtest_broker import BacktestBroker
from ...roll import (
    ROLL_VERDICT_MAX_LAG,
    EventRollPriceAnchor,
    RollEvent,
    RollExecutionPlan,
    RollExecutor,
    RollLeg,
    RollVerdict,
)
from ..backtest.signal_pipeline import SignalOutcome, SignalPipeline
from .strategy_runtime_helpers import _aligned_contract
from .strategy_runtime_types import (
    RISK_ROLL_OLD_PRICE_RETAINED,
    RISK_ROLL_VERDICT_MISSING,
    ROLL_CLOSE_ONLY_EVENT,
    ROLL_CLOSE_ORDER_PREFIX,
    ROLL_OPEN_ORDER_PREFIX,
    RollPositionResult,
    StrategyRuntimeError,
    _LocalProtection,
)


class _RollBase:
    instance_id: str
    instance: StrategyInstance
    instruments: dict[str, Instrument]
    portfolio: Portfolio
    pipeline: SignalPipeline
    broker: BacktestBroker | None
    external_fills: bool
    _last_prices: dict[str, Price]
    _contract_symbols: dict[str, str]
    _verdict_seq: dict[str, int]
    _last_verdict: dict[str, RollVerdict]
    observations: list[dict[str, Any]]
    log: Callable[..., None]
    _apply_fills: Callable[..., None]
    _protections: list[_LocalProtection]


class RollMixin(_RollBase):
    def _update_roll_verdict(self, bar: Bar, outcomes: list[SignalOutcome]) -> None:
        """B-6：按本根已收信号 bar 的结论更新该品种裁决缓存。

        推导与内置 engine 同构：EXECUTED 平仓（信号方向与持仓反向）→ FLAT；
        EXECUTED 开仓 → HOLD(信号方向)；无 EXECUTED 回退持仓——有仓
        HOLD(持仓方向)，空仓 FLAT。缓存只存动作/方向/时点，无价格字段。
        """
        symbol = bar.symbol
        seq = self._verdict_seq.get(symbol, 0) + 1
        self._verdict_seq[symbol] = seq
        ts = bar.ts + timedelta(minutes=bar.interval_minutes)
        executed = [outcome for outcome in outcomes if outcome.status == "EXECUTED"]
        if executed:
            last = executed[-1]
            position = self._symbol_position(symbol)
            if position is not None and position.direction is not last.signal.direction:
                self._last_verdict[symbol] = RollVerdict("FLAT", None, ts, seq)
                return
            self._last_verdict[symbol] = RollVerdict("HOLD", last.signal.direction, ts, seq)
            return
        position = self._symbol_position(symbol)
        if position is not None:
            self._last_verdict[symbol] = RollVerdict("HOLD", position.direction, ts, seq)
            return
        self._last_verdict[symbol] = RollVerdict("FLAT", None, ts, seq)

    def _symbol_position(self, symbol: str) -> Position | None:
        """该品种当前的实例持仓（合约归属按 is_contract_of 判定，取第一个）。"""
        for position in self.instance.open_positions():
            if is_contract_of(symbol, position.contract):
                return position
        return None

    def roll_position(self, event: RollEvent) -> RollPositionResult:
        """按换月事件条件换月（仅 BACKTEST/BacktestBroker）。

        event: RollEvent（避免 application 反向依赖 roll 类型时用鸭子类型）。

        B-6：先读最近一根已收信号 bar 的裁决缓存——HOLD 且与持仓同向 →
        平旧开新（原子换月，零空窗）；平仓/反向/裁决缺失/超时 → 只平旧
        （CLOSE_ONLY），等下一信号 bar 重开，本轮不再重试开新。恢复持仓
        场景裁决缺失 → fail-closed + P1 风险事件。实盘 RollExecutor 不经
        此路径，保持无条件移仓（设计 §Q4）。
        """
        if self.broker is None or self.external_fills:
            return RollPositionResult()
        symbol = event.symbol
        old_contract = event.old_contract
        new_contract = event.new_contract
        anchor = EventRollPriceAnchor(
            event_old_price=event.old_price,
            event_new_price=event.new_price,
        )
        old_price = Price(anchor.old_price)
        new_price = Price(anchor.new_price)
        ts = event.ts
        # B-4（设计 §4）：成交前 dry-resolve，目标合约非法/无元数据时两腿一笔不下。
        if not new_contract or not is_contract_of(symbol, new_contract):
            raise StrategyRuntimeError(f"换月目标合约非法 {symbol}: {old_contract}->{new_contract}")
        try:
            get_instrument(symbol, contract=_aligned_contract(symbol, new_contract))
        except KeyError as exc:
            raise StrategyRuntimeError(f"换月目标合约无法解析品种元数据 {symbol} {new_contract}: {exc}") from exc
        # B-6：换月前问一次裁决（缺失/超时 fail-closed，INV-B6-3）。
        verdict = self._last_verdict.get(symbol)
        lag = self._verdict_seq.get(symbol, 0) - verdict.seq if verdict is not None else 0
        handled = 0
        close_only = False
        reason = ""
        missing_recorded = False
        old_key = _contract_key(old_contract)
        new_key = _contract_key(new_contract)
        cancel_resting = getattr(self, "_cancel_resting_for_symbol", None)
        if cancel_resting is not None:
            cancel_resting(symbol, "ROLL")
        self.broker.cancel_pending(symbol)
        for position in list(self.instance.open_positions()):
            # 归一化比较，而不是原始字符串：事件侧 CZCE 大写(TA501)、
            # 持仓/行情侧归一后小写(ta501)。只靠 is_contract_of 不够，
            # 因为它不解决 old/new 的大小写差异。
            if _contract_key(position.contract) != old_key or not is_contract_of(symbol, position.contract):
                continue
            branch_close_only = True
            branch_reason = "VERDICT_MISSING"
            if verdict is None:
                pass
            elif lag > ROLL_VERDICT_MAX_LAG:
                branch_reason = "VERDICT_STALE"
            elif verdict.action == "HOLD" and verdict.direction is position.direction:
                branch_close_only = False
                branch_reason = ""
            else:
                branch_reason = "SIGNAL_EXIT"
            qty = position.quantity
            # 换月平旧/开新两腿本身不带 stop/target；先保存旧保护单，开新腿后
            # 按旧/新合约价差平移重建，否则换月后持仓裸奔直到下一个信号/换月
            # （2026-12-16 P0：cu 空单跨多月无止损，单笔 -10.5 万）。
            old_protections = [
                protection
                for protection in self._protections
                if _contract_key(protection.contract) == old_key and protection.direction is position.direction
            ]
            stamp = f"{symbol}-{ts.strftime('%Y%m%d%H%M')}"
            close_leg = RollLeg(
                contract=position.contract,  # 持仓精确键，确保平的是同一桶
                direction=position.direction.opposite,
                offset=Offset.CLOSE,
                quantity=qty,
                price=anchor.old_price,
                order_id=f"{ROLL_CLOSE_ORDER_PREFIX}{stamp}",
                idempotency_key=f"roll-close:{stamp}",
            )
            # CLOSE_ONLY 不开新腿：价格口径不变（平旧 = 事件旧价），等下一
            # 信号 bar 以新合约重开；本轮换月不再重试开新。
            open_legs = (
                ()
                if branch_close_only
                else (
                    RollLeg(
                        # 内部身份键（小写），与后续 bar 的归一结果、持仓桶一致。
                        contract=new_key,
                        direction=position.direction,
                        offset=Offset.OPEN,
                        quantity=qty,
                        price=anchor.new_price,
                        order_id=f"{ROLL_OPEN_ORDER_PREFIX}{stamp}",
                        idempotency_key=f"roll-open:{stamp}",
                    ),
                )
            )
            plan = RollExecutionPlan(
                symbol=symbol,
                exec_ts=ts,
                close_legs=(close_leg,),
                open_legs=open_legs,
                close_only=branch_close_only,
                reason=branch_reason or None,
            )
            orders = RollExecutor.execute(plan, self.instance_id, self.broker, ts)
            self._apply_fills(orders)
            if not branch_close_only and old_protections:
                open_orders = [order for order in orders if order.offset is Offset.OPEN]
                if open_orders:
                    new_order = open_orders[0]
                    gap = anchor.new_price - anchor.old_price
                    for protection in old_protections:
                        self._protections.append(
                            _LocalProtection(
                                parent_id=str(new_order.order_id),
                                instance_id=self.instance_id,
                                contract=str(new_order.contract),
                                symbol=symbol,
                                direction=protection.direction,
                                quantity=protection.quantity,
                                kind=protection.kind,
                                trigger=(protection.trigger + gap if protection.trigger is not None else None),
                                trailing_mode=protection.trailing_mode,
                                trail_distance=protection.trail_distance,
                            )
                        )
            if branch_close_only:
                snapshot = (
                    f"verdict={verdict.action if verdict else None}/"
                    f"{verdict.direction.value if verdict and verdict.direction else None}/"
                    f"{verdict.ts.isoformat() if verdict and verdict.ts else None}"
                )
                self.log(
                    f"换月只平旧 {old_contract}->{new_contract} qty={qty} "
                    f"reason={branch_reason} old={old_price} {snapshot}",
                    "WARNING",
                    ts,
                )
                self.observations.append(
                    {
                        "rule": ROLL_CLOSE_ONLY_EVENT,
                        "severity": "INFO",
                        "detail": {
                            "symbol": symbol,
                            "old_contract": old_contract,
                            "new_contract": new_contract,
                            "reason": branch_reason,
                            "verdict_action": verdict.action if verdict else None,
                            "verdict_direction": (verdict.direction.value if verdict and verdict.direction else None),
                            "verdict_ts": (verdict.ts.isoformat() if verdict and verdict.ts else None),
                            "ts": ts.isoformat(),
                        },
                    }
                )
                if (verdict is None or lag > ROLL_VERDICT_MAX_LAG) and not missing_recorded:
                    missing_recorded = True
                    self.observations.append(
                        {
                            "rule": RISK_ROLL_VERDICT_MISSING,
                            "severity": RiskSeverity.HIGH,
                            "detail": {
                                "symbol": symbol,
                                "old_contract": old_contract,
                                "new_contract": new_contract,
                                "reason": branch_reason,
                                "ts": ts.isoformat(),
                            },
                        }
                    )
            else:
                self.log(
                    f"换月 {old_contract}->{new_contract} qty={qty} "
                    f"old={old_price} new={new_price} gap={new_price - old_price}",
                    "WARNING",
                    ts,
                )
            handled += 1
            close_only = close_only or branch_close_only
            reason = branch_reason or reason
        if handled:
            # 状态迁移只在一个点写一次：多持仓（异常场景）也不允许半更新。
            # CLOSE_ONLY 同样完整刷新 B-4 五项状态——旧合约平掉后 instruments
            # 的合约归属仍更新为新主力，供后续信号 bar 解析新合约。
            self._apply_roll_state(symbol, old_contract, new_contract, new_price, ts)
        self.portfolio.equity = self.broker.equity(self._last_prices)
        self.portfolio.update_peak()
        return RollPositionResult(
            handled=handled,
            close_only=close_only,
            reason=reason,
            verdict_action=verdict.action if verdict else None,
            verdict_direction=(
                verdict.direction.value if verdict is not None and verdict.direction is not None else None
            ),
            verdict_ts=(verdict.ts.isoformat() if verdict is not None and verdict.ts is not None else None),
        )

    def _sync_instrument(self, symbol: str, contract: str) -> Instrument:
        """把品种元数据指向指定合约（instruments 与 pipeline 共用同一对象）。

        两处若各自 new 一个 Instrument 就会分叉：``_normalize_contract`` 读
        ``instruments[symbol]``，SignalPipeline 读 ``_instruments[symbol]``，
        bar.contract 非法时 pipeline 会把归一结果二次回退到旧合约。
        """
        instrument = get_instrument(symbol, contract=_aligned_contract(symbol, contract))
        self.instruments[symbol] = instrument
        self.pipeline.register_instrument(symbol, instrument)
        return instrument

    def _has_open_contract(self, contract: str) -> bool:
        """是否存在该合约的非平仓位（大小写不敏感）。"""
        key = _contract_key(contract)
        return any(_contract_key(position.contract) == key for position in self.instance.open_positions())

    def _apply_roll_state(
        self,
        symbol: str,
        old_contract: str,
        new_contract: str,
        new_price: Price,
        ts: datetime,
    ) -> None:
        """换月两腿成交后的原子状态迁移（设计 §2，INV-B4-1/2/5）。

        5 项一次写完：① 品种合约→新合约；② pipeline 同对象同步；③ 新合约
        反查表；④ 新合约活价；⑤ 条件删除旧合约活价（旧合约仍有活仓则保留，
        否则 equity 静默漏算）。任一缺失都会让 equity 回退旧价或 CLOSE 指向
        旧合约，故禁止在这里做「部分更新」。
        """
        self._sync_instrument(symbol, new_contract)
        new_key = _contract_key(new_contract)
        self._contract_symbols[new_key] = symbol
        self._last_prices[new_key] = new_price
        old_key = _contract_key(old_contract)
        if self._has_open_contract(old_contract):
            self.log(
                f"换月后 {old_contract} 仍有持仓，保留旧合约活价 {old_key}",
                "WARNING",
                ts,
            )
            self.observations.append(
                {
                    "rule": RISK_ROLL_OLD_PRICE_RETAINED,
                    "severity": RiskSeverity.HIGH,
                    "detail": {
                        "symbol": symbol,
                        "old_contract": old_contract,
                        "new_contract": new_contract,
                        "ts": ts.isoformat(),
                    },
                }
            )
            return
        # 只删身份键一个形态（P2）：活价写入侧已全部归一，保留 raw 形态
        # 的例外会让 TA505/ta505 出现「删了一个、留了一个」的假删除。
        self._last_prices.pop(old_key, None)
