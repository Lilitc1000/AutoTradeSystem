"""``IrRuntime`` 的换月执行 mixin（回测内存实现）。

从 ``strategy_ir_runtime`` 原样搬出换月方法体，调用顺序/审计/ownership 语义不变：
事件后第一根执行 bar 先平旧、再开新、重建保护单价差并迁移 ownership
（INV-ROLL-3/10/11/20/22/23）。mixin 不定义 ``__init__``/``super()``；
依赖属性与跨 mixin 方法在 ``_IrRollBase`` 类级声明。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from decimal import ROUND_FLOOR, Decimal

from futures_trading.common.cost_contract import CloseBucket
from futures_trading.common.instrument import SHFE_LIKE_EXCHANGES, Instrument
from futures_trading.common.order_contract import Direction

from .....common.contract_key import contract_key as _contract_key
from .....common.market_data_dto import Bar
from .....common.types import ZERO, Quantity
from ....domain.roll_policy import ProtectiveSpec, RollInput, RollPolicy
from ....domain.strategy_contract import as_decimal
from ...roll import RollEvent
from .strategy_ir_helpers import _bar_close_ts, _comparable_ts
from .strategy_ir_types import IrIntent, IrOwnership, IrProtection, _Position


class _IrRollBase:
    ir: dict[str, object]
    _instruments: dict[str, Instrument]
    _execution_tf: str
    _initial_capital: Decimal
    _position_cap_per_symbol: Quantity | None
    _roll_policy: RollPolicy
    _pending_rolls: dict[str, list[RollEvent]]
    _roll_events: list[dict[str, object]]
    _ownership: dict[str, IrOwnership]
    _positions: dict[str, _Position]
    _protections: dict[str, IrProtection]
    _pending: dict[tuple[str, str], IrIntent]
    _commission_total: Decimal
    _slippage_total: Decimal
    _emit: Callable[..., None]
    _cancel: Callable[..., None]
    _execution_price: Callable[..., Decimal]
    _fill_open: Callable[..., bool]
    _fill_close: Callable[..., tuple[Decimal, Decimal] | None]
    _close_bucket: Callable[..., CloseBucket]


class IrRollMixin(_IrRollBase):
    def _apply_pending_rolls(self, bar: Bar) -> None:
        """事件后第一根执行 bar（``bar.ts > event.ts``）执行换月并迁移归属。"""
        rows = self._pending_rolls.get(bar.symbol)
        if not rows:
            return
        remaining: list[RollEvent] = []
        for event in rows:
            if _comparable_ts(event.ts) < _comparable_ts(bar.ts):
                self._execute_roll(event, bar)
            else:
                remaining.append(event)
        if remaining:
            self._pending_rolls[bar.symbol] = remaining
        else:
            self._pending_rolls.pop(bar.symbol, None)

    def _execute_roll(self, event: RollEvent, bar: Bar) -> None:
        """按 ``RollPolicy`` 平旧开新并迁移 ownership/保护单（价差迁移）。

        任何无法安全执行的场景都写明确状态（NO_POSITION/CONTRACT_MISMATCH/
        MANUAL_REQUIRED），不静默跳过（INV-ROLL-20）。保护单价差在平旧之前
        先按预期开新成交价校验；不合法则整笔换月不执行，保留旧仓/旧保护单。
        """
        row: dict[str, object] = {
            "symbol": event.symbol,
            "old_contract": event.old_contract,
            "new_contract": event.new_contract,
            "ts": event.ts.isoformat(),
            "event_ts": event.ts.isoformat(),
            "decision_ts": event.ts.isoformat(),
            "exec_bar_ts": bar.ts.isoformat(),
            "qty": "0",
            "direction": "",
            "close_qty": "0",
            "open_qty": "0",
            "close_price": None,
            "open_price": None,
            "reduced_qty": "0",
            "cost": "NOT_APPLICABLE",
            "cost_basis_source": None,
            "position_cap_source": None,
            "trigger_source": "backtest",
            "status": "NO_POSITION",
            "blocked_reasons": [],
        }
        ownership = self._ownership.get(event.symbol)
        position = self._positions.get(ownership.contract) if ownership is not None else None
        if ownership is None or position is None:
            self._roll_events.append(row)
            return
        # B-2：身份比较必须归一（common.contract_key 单一实现）——事件侧
        # CZCE 大写(TA2510)、bar/持仓侧是小写身份键(ta2510)（contract_map
        # 缺失时 bar 保留 parquet 原始标签），原始串相等比较会整笔误判
        # CONTRACT_MISMATCH 且换月不执行。
        if _contract_key(ownership.contract) != _contract_key(event.old_contract):
            row["status"] = "CONTRACT_MISMATCH"
            row["blocked_reasons"] = ["OWNERSHIP_INCONSISTENT"]
            self._roll_events.append(row)
            return

        instrument = self._instruments.get(event.symbol)
        tick_size = Decimal(instrument.tick_size) if instrument is not None else Decimal("1")
        multiplier = Decimal(instrument.multiplier) if instrument is not None else Decimal("1")
        shfe_like = instrument.exchange in SHFE_LIKE_EXCHANGES if instrument is not None else None
        is_long = ownership.direction == "LONG"
        direction = Direction.LONG if is_long else Direction.SHORT
        protection = self._protections.get(event.symbol)
        if protection is not None and (
            protection.contract != ownership.contract or protection.rule_id != ownership.rule_id
        ):
            protection = None

        protectives: list[ProtectiveSpec] = []
        if protection is not None:
            specs = (
                ("STOP_LOSS", protection.stop_price, "LTE" if is_long else "GTE"),
                ("TAKE_PROFIT", protection.take_profit_price, "GTE" if is_long else "LTE"),
            )
            for kind, trigger, trigger_when in specs:
                if trigger is None:
                    continue
                protectives.append(
                    ProtectiveSpec(
                        protective_id=f"{protection.intent_id}:{kind}",
                        kind=kind,
                        trigger_price=Decimal(trigger),
                        trigger_when=trigger_when,
                        quantity=Quantity(Decimal(position.quantity)),
                        position_direction=direction,
                        instance_id=ownership.rule_id,
                        oco_group=f"{protection.intent_id}:OCO",
                    )
                )

        # INV-ROLL-4/23：新仓受策略单品种上限余额约束。IR v1 没有显式
        # position_cap 字段，取 IR risk.max_symbol_margin_pct + 合约保证金率
        # 反推手数；取不到时明确记录来源 NOT_CONFIGURED，不静默当作有上限。
        position_cap, cap_source = self._roll_position_cap(event.symbol, bar, multiplier)
        row["position_cap_source"] = cap_source

        decision = self._roll_policy.decide(
            RollInput(
                symbol=event.symbol,
                old_contract=ownership.contract,
                new_contract=event.new_contract,
                direction=direction,
                net_qty=Quantity(Decimal(position.quantity)),
                strategy_qty=Quantity(Decimal(ownership.remaining_qty)),
                manual_qty=Quantity(ZERO),
                today_qty=Quantity(Decimal(ownership.remaining_qty)),
                yesterday_qty=Quantity(ZERO),
                position_cap_remaining=position_cap,
                protectives=tuple(protectives),
                cost_basis_price=position.avg_price,
                quote_ready=True,
                shfe_like=shfe_like,
            )
        )
        row["qty"] = str(decision.planned_qty)
        row["direction"] = ownership.direction
        row["close_qty"] = str(decision.close_qty)
        row["open_qty"] = str(decision.open_qty)
        row["reduced_qty"] = str(decision.reduced_qty)
        row["cost_basis_source"] = decision.cost_basis_source
        row["blocked_reasons"] = list(decision.blocked_reasons)
        if decision.manual_required or not decision.executable or decision.close_qty <= ZERO:
            row["status"] = decision.initial_status if decision.close_qty > ZERO else "NO_ROLLABLE_QTY"
            self._roll_events.append(row)
            return

        close_side = Direction.SHORT if is_long else Direction.LONG
        close_price = Decimal(self._execution_price(Decimal(bar.open), close_side, tick_size))
        open_price = Decimal(self._execution_price(Decimal(bar.open), direction, tick_size))
        commission_before = self._commission_total
        self._slippage_total += abs(close_price - Decimal(bar.open)) * multiplier * decision.close_qty
        migrated: dict[str, Decimal] = {}
        for plan in decision.protective_plans:
            resolved = plan.resolve(open_price, tick_size=tick_size)
            if resolved.price is None:
                # 价差不合法：不平旧、不迁移，保留旧仓与旧保护单，转人工。
                reasons = row["blocked_reasons"]
                blocked = list(reasons) if isinstance(reasons, list) else []
                blocked.append(resolved.reason or "PROTECTIVE_PRICE_INVALID")
                row["status"] = "MANUAL_REQUIRED"
                row["blocked_reasons"] = blocked
                self._roll_events.append(row)
                return
            migrated[plan.kind] = Decimal(resolved.price)

        # 移仓期间该规则本品种的意图不得执行（INV-ROLL-10）。
        for pending in list(self._pending.values()):
            if pending.symbol == event.symbol and pending.status == "PENDING":
                self._cancel(pending, "ROLL_IN_PROGRESS", _bar_close_ts(bar))

        stamp = event.ts.strftime("%Y%m%d%H%M")
        close_intent = IrIntent(
            intent_id=f"roll-close-{event.symbol}-{stamp}",
            intent_key=f"roll-close:{event.symbol}:{stamp}",
            rule_id=ownership.rule_id,
            symbol=event.symbol,
            contract=ownership.contract,
            action="CLOSE",
            direction=ownership.direction,
            quantity=decision.close_qty,
            signal_bar_close_ts=event.ts,
            signal_bar_close=Decimal(bar.open),
            signal_timeframe=self._execution_tf,
            execution_timeframe=self._execution_tf,
            execution_open_ts=bar.ts,
            reason="ROLL",
        )
        # 先平旧、后开新（INV-ROLL-3）；成交价均为执行 bar open ± 滑点。
        # 换月走专用 apply 路径：平旧不递减 remaining_qty、不释放 ownership、
        # 不写 cooldown（INV-ROLL-11，与实盘 ownership 迁移语义一致）。
        self._apply_roll_close(close_intent, close_price, multiplier, bar, ownership)
        if decision.open_qty > ZERO:
            open_intent = IrIntent(
                intent_id=f"roll-open-{event.symbol}-{stamp}",
                intent_key=f"roll-open:{event.symbol}:{stamp}",
                rule_id=ownership.rule_id,
                symbol=event.symbol,
                contract=event.new_contract,
                action="OPEN",
                direction=ownership.direction,
                quantity=decision.open_qty,
                signal_bar_close_ts=event.ts,
                signal_bar_close=Decimal(bar.open),
                signal_timeframe=self._execution_tf,
                execution_timeframe=self._execution_tf,
                execution_open_ts=bar.ts,
                reason="ROLL",
            )
            if not self._apply_roll_open(open_intent, open_price, multiplier, bar, ownership):
                # 开新被保证金拒绝：旧腿已平、新腿未建，按 ROLL_FLAT 释放归属。
                row["status"] = "MARGIN_INSUFFICIENT"
                self._release_roll_ownership(ownership, event.symbol, open_intent, bar)
                row["close_price"] = str(close_price)
                row["open_price"] = None
                row["cost"] = str(self._commission_total - commission_before)
                self._roll_events.append(row)
                return
            self._slippage_total += abs(open_price - Decimal(bar.open)) * multiplier * decision.open_qty
            if migrated:
                self._protections[event.symbol] = IrProtection(
                    rule_id=ownership.rule_id,
                    symbol=event.symbol,
                    contract=event.new_contract,
                    direction=ownership.direction,
                    quantity=decision.open_qty,
                    intent_id=open_intent.intent_id,
                    stop_price=migrated.get("STOP_LOSS"),
                    stop_kind=protection.stop_kind if protection is not None else None,
                    take_profit_price=migrated.get("TAKE_PROFIT"),
                    take_profit_kind=(protection.take_profit_kind if protection is not None else None),
                )
                self._emit(
                    "PROTECTION_MIGRATED",
                    ts=_bar_close_ts(bar),
                    bar_close_ts=_bar_close_ts(bar),
                    symbol=event.symbol,
                    rule_id=ownership.rule_id,
                    timeframe=self._execution_tf,
                    payload={
                        "old_contract": event.old_contract,
                        "new_contract": event.new_contract,
                        "new_fill_avg": str(open_price),
                        "stop_price": (str(migrated["STOP_LOSS"]) if "STOP_LOSS" in migrated else None),
                        "take_profit_price": (str(migrated["TAKE_PROFIT"]) if "TAKE_PROFIT" in migrated else None),
                    },
                    reason="保护单价差迁移",
                )
            row["status"] = "EXECUTED"
        else:
            # 超策略上限缩量到 0：旧仓全平后按设计 §9 释放 ownership
            # （release_reason=ROLL_FLAT，不是普通 FLAT）。
            self._release_roll_ownership(ownership, event.symbol, close_intent, bar)
            row["status"] = "EXECUTED"
        row["close_price"] = str(close_price)
        row["open_price"] = str(open_price) if decision.open_qty > ZERO else None
        row["cost"] = str(self._commission_total - commission_before)
        self._emit(
            "ROLL_EXECUTED",
            ts=_bar_close_ts(bar),
            bar_close_ts=_bar_close_ts(bar),
            symbol=event.symbol,
            rule_id=ownership.rule_id,
            timeframe=self._execution_tf,
            payload={
                "old_contract": event.old_contract,
                "new_contract": event.new_contract,
                "qty": str(decision.planned_qty),
                "close_qty": str(decision.close_qty),
                "open_qty": str(decision.open_qty),
                "reduced_qty": str(decision.reduced_qty),
                "close_price": str(close_price),
                "open_price": str(open_price),
            },
            reason="换月执行",
        )
        self._roll_events.append(row)

    def _apply_roll_open(
        self,
        intent: IrIntent,
        price: Decimal,
        multiplier: Decimal,
        bar: Bar,
        ownership: IrOwnership,
    ) -> bool:
        """换月开新成交：同一 ownership 行迁移到新合约（INV-ROLL-11）。

        ``remaining_qty`` = 策略组实际开新成交量（缩量时小于计划）；清
        ``closed_for_roll_qty``；**不写** cooldown，也**不发**普通
        ``OWNERSHIP_ACQUIRED``/``INTENT_EXECUTED``（由 ``ROLL_EXECUTED`` 记录）。
        """
        if not self._fill_open(intent, price, multiplier, bar):
            return False
        quantity = intent.quantity
        ownership.contract = intent.contract
        ownership.opened_qty = quantity
        ownership.remaining_qty = quantity
        # 开新成交即新仓建立日：不更新会让同日平仓被 ``_close_bucket`` 判成
        # YESTERDAY，SHFE 平今/平昨费率取反（INV-COST-5）。
        ownership.acquired_at = bar.ts
        ownership.closed_for_roll_qty = ZERO
        ownership.released_at = None
        ownership.release_reason = None
        return True

    def _apply_roll_close(
        self,
        intent: IrIntent,
        price: Decimal,
        multiplier: Decimal,
        bar: Bar,
        ownership: IrOwnership,
    ) -> None:
        """换月平旧成交：只累加 ``closed_for_roll_qty``（INV-ROLL-11）。

        **不递减** ``remaining_qty``、不释放 ownership（避免与实盘不一致的
        假 FLAT 事件），**不写** cooldown（否则换月后 N 根内策略 CLOSE 被误拦）。
        """
        quantity = min(intent.quantity, ownership.remaining_qty)
        filled = self._fill_close(intent, price, multiplier, bar, quantity, self._close_bucket(ownership, bar))
        if filled is None:
            return
        quantity, _realized = filled
        ownership.closed_for_roll_qty += quantity

    def _release_roll_ownership(self, ownership: IrOwnership, symbol: str, intent: IrIntent, bar: Bar) -> None:
        """超限缩量到 0：旧腿全平后按设计 §9 释放归属（``ROLL_FLAT``）。"""
        contract = ownership.contract
        ownership.remaining_qty = ZERO
        ownership.released_at = _bar_close_ts(bar)
        ownership.release_reason = "ROLL_FLAT"
        self._ownership.pop(symbol, None)
        self._emit(
            "OWNERSHIP_RELEASED",
            ts=_bar_close_ts(bar),
            bar_close_ts=_bar_close_ts(bar),
            symbol=symbol,
            rule_id=ownership.rule_id,
            timeframe=intent.signal_timeframe,
            intent=intent,
            payload={"release_reason": "ROLL_FLAT", "contract": contract},
            reason="换月缩量到 0 释放归属",
        )

    def _roll_position_cap(self, symbol: str, bar: Bar, multiplier: Decimal) -> tuple[Quantity | None, str]:
        """换月新仓的单品种上限余额与来源（INV-ROLL-4/23）。

        优先用调用方显式传入的实例上限；否则由 IR ``risk.max_symbol_margin_pct``
        × 初始资金 / (执行价 × 乘数 × 保证金率) 反推手数。任何输入缺失都返回
        ``None`` + ``NOT_CONFIGURED``，由 roll event 显式记录来源，不静默当作
        有上限。
        """
        if self._position_cap_per_symbol is not None:
            return self._position_cap_per_symbol, "INSTANCE_RISK_LIMITS"
        risk = self.ir.get("risk")
        pct = risk.get("max_symbol_margin_pct") if isinstance(risk, Mapping) else None
        instrument = self._instruments.get(symbol)
        margin_rate = Decimal(instrument.margin_rate) if instrument is not None else ZERO
        price = Decimal(bar.open)
        ratio = as_decimal(pct)
        if ratio is None or ratio <= ZERO or margin_rate <= ZERO or price <= ZERO or multiplier <= ZERO:
            return None, "NOT_CONFIGURED"
        per_lot = price * multiplier * margin_rate
        cap = (self._initial_capital * ratio / per_lot).to_integral_value(rounding=ROUND_FLOOR)
        return Quantity(cap), "IR_RISK_MARGIN"
