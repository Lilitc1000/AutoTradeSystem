"""``StrategyRuntime`` 的 PENDING 镜像与执行 mixin（CODE 回测/影子）。

从 ``strategy_runtime`` 原样搬出 PENDING 方法体，幂等/合并/替代/过期/跳空
判定语义不变（INV-82-8/15/16、D-82-8/9/10/11）。mixin 不定义 ``__init__`` /
``super()``；依赖属性与跨 mixin 方法在 ``_PendingBase`` 类级声明。
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from futures_trading.common.instrument import Instrument, is_contract_of
from futures_trading.common.order_contract import Direction, PriceType
from futures_trading.common.risk_severity import RiskSeverity

from .....common.contract_key import contract_key as _contract_key
from .....common.types import ZERO, Price
from .....strategy_sdk import Bar
from ....domain.model.portfolio import Portfolio
from ....domain.model.signal import Signal
from ....infrastructure.trading_sessions import is_tradable
from ..backtest.signal_pipeline import SignalOutcome, SignalPipeline
from .strategy_runtime_helpers import (
    _comparable_ts,
    _is_close_intent,
    _positive_decimal,
    _wilder_atr14,
)
from .strategy_runtime_types import (
    DEFAULT_GAP_ATR_MULT,
    DEFAULT_GAP_PCT,
    PENDING_EXPIRY_DAYS,
    PENDING_GAP_PARAM_KEY,
    RISK_PENDING_ACCOUNT_MISMATCH,
    RISK_PENDING_CONTRACT_INVALID,
    RISK_PENDING_DRAINING_OPEN,
    RISK_PENDING_EXPIRED,
    RISK_PENDING_GAP_EXCEEDED,
    RISK_PENDING_GAP_UNVERIFIABLE,
    RISK_PENDING_MERGED,
    RISK_PENDING_REJECTED,
    RISK_PENDING_STOP_INVALID,
    RISK_PENDING_SUPERSEDED,
    _PendingSignal,
)


class _PendingBase:
    instance_id: str
    pending: dict[str, _PendingSignal]
    _pending_ops: list[dict[str, Any]]
    _executed_pending_this_bar: list[tuple[str, Direction]]
    params: dict[str, Any]
    instruments: dict[str, Instrument]
    gap_limits: dict[str, dict[str, Any]]
    draining: bool
    runtime_account_id: int | None
    bars: dict[tuple[str, int], list[Bar]]
    observations: list[dict[str, Any]]
    portfolio: Portfolio
    pipeline: SignalPipeline
    risk_per_trade_pct: Decimal
    stop_multiplier: Decimal
    order_price_type: PriceType
    log: Callable[..., None]
    _atr: Callable[[str, int], Decimal]


class PendingMixin(_PendingBase):
    # ---- PENDING（F-82 A1-6b）----

    def _order_contract(self, signal: Signal, bar: Bar) -> str:
        """信号对应的可下单合约（bar 来源合约优先，否则注册表主力）。"""
        if is_contract_of(signal.symbol, bar.contract):
            return _contract_key(bar.contract)
        instrument = self.instruments.get(signal.symbol)
        return _contract_key(instrument.contract) if instrument is not None else _contract_key(bar.contract)

    def _is_tradable_moment(self, symbol: str, bar: Bar) -> bool:
        """信号 bar 定稿时刻是否可下单（§1A.5：半开区间、naive 本地时间）。"""
        moment = _comparable_ts(bar.ts) + timedelta(minutes=bar.interval_minutes)
        return is_tradable(symbol, moment)

    def _park_signal(self, bar: Bar, signal: Signal, contract: str) -> None:
        """final 且不可交易 → 冻结为 PENDING（不调 pipeline、不下单）。

        6c 多 PENDING 语义（INV-82-16）：
        - 同实例同品种同合约同向：保留最早一条，新信号只留观测（D-82-8 A）；
        - 反向：旧 PENDING 置 ``SUPERSEDED``，新记录独立插入，净敞口意图唯一；
        - 换月（不同 contract）：不合并，新合约独立挂起（旧合约执行时再作废）。

        新快照必须**先校验**（close 有效）：坏 bar 不得先作废旧意图再丢弃
        新意图，否则会凭空丢失净敞口。
        """
        signal_bar_close = Decimal(bar.close)
        if not signal_bar_close.is_finite() or signal_bar_close <= ZERO:
            self.log(
                f"不可交易信号价格无效，未挂起 {signal.symbol} close={bar.close}",
                "ERROR",
                bar.ts,
            )
            return
        if any(item.signal_id == signal.signal_id for item in self.pending.values()):
            detail = {
                "symbol": signal.symbol,
                "contract": contract,
                "direction": signal.direction.value,
                "signal_id": signal.signal_id,
                "ts": signal.ts.isoformat(),
                "rule": "同一 signal_id 重复挂起，忽略",
            }
            self.observations.append({"rule": RISK_PENDING_MERGED, "severity": RiskSeverity.MEDIUM, "detail": detail})
            self.log(
                f"重复 PENDING 信号已忽略 {signal.symbol} {contract} signal_id={signal.signal_id}",
                "WARNING",
                bar.ts,
            )
            return
        same_direction = [
            item
            for item in self.pending.values()
            if item.symbol == signal.symbol
            and item.contract == contract
            and item.direction is signal.direction
            and item.status == "PENDING"
        ]
        if same_direction:
            kept = min(
                same_direction,
                key=lambda item: (_comparable_ts(item.signal_ts), item.pending_id),
            )
            detail = {
                "symbol": signal.symbol,
                "contract": contract,
                "direction": signal.direction.value,
                "signal_id": signal.signal_id,
                "ts": signal.ts.isoformat(),
                "kept_pending_id": kept.pending_id,
                "kept_signal_id": kept.signal_id,
                "rule": "同向同合约合并，保留最早",
            }
            self.observations.append({"rule": RISK_PENDING_MERGED, "severity": RiskSeverity.MEDIUM, "detail": detail})
            self.log(
                f"同向 PENDING 已存在，合并忽略新信号 {signal.symbol} {contract} "
                f"{signal.direction.value} ts={signal.ts.isoformat()} "
                f"kept={kept.pending_id}",
                "WARNING",
                bar.ts,
            )
            return
        # 反向替代：旧 PENDING 在同一父进程事务内先 SUPERSEDED，再插入新记录。
        for item in list(self.pending.values()):
            if (
                item.symbol == signal.symbol
                and item.contract == contract
                and item.direction is not signal.direction
                and item.status == "PENDING"
            ):
                self.pending.pop(item.pending_id, None)
                self._pending_ops.append(
                    {
                        "op": "transition",
                        "pending_id": item.pending_id,
                        "status": "SUPERSEDED",
                        "reason": f"反向新信号替代 signal_id={signal.signal_id}",
                        "risk_rule": RISK_PENDING_SUPERSEDED,
                        "risk": {
                            "rule": RISK_PENDING_SUPERSEDED,
                            "severity": RiskSeverity.MEDIUM,
                            "detail": {
                                "pending_id": item.pending_id,
                                "signal_id": item.signal_id,
                                "symbol": item.symbol,
                                "contract": item.contract,
                                "direction": item.direction.value,
                                "new_signal_id": signal.signal_id,
                                "new_direction": signal.direction.value,
                            },
                        },
                    }
                )
                self.log(
                    f"反向信号替代旧 PENDING {item.pending_id} → {signal.signal_id}",
                    "INFO",
                    bar.ts,
                )
        gap_atr_mult, gap_pct = self._gap_thresholds(signal.symbol)
        atr14 = _wilder_atr14(self.bars.get((signal.symbol, bar.interval_minutes), []))
        now = datetime.now()
        pending = _PendingSignal(
            pending_id=f"pnd-{uuid.uuid4().hex[:24]}",
            signal_id=signal.signal_id,
            signal_reason=signal.reason,
            symbol=signal.symbol,
            contract=contract,
            interval_minutes=bar.interval_minutes,
            direction=signal.direction,
            signal_ts=_comparable_ts(signal.ts),
            signal_bar_close=signal_bar_close,
            atr14_at_signal=atr14,
            gap_atr_mult=gap_atr_mult,
            gap_pct=gap_pct,
            stop_loss=signal.stop_loss,
            take_profit=signal.take_profit,
            trailing_mode=signal.trailing_mode,
            trail_distance=signal.trail_distance,
            close_lots=signal.close_lots,
            intent_hint=self._net_intent(signal.direction, signal.symbol, contract, signal_bar_close),
            # INV-82-15：沙箱镜像必须带上运行期账号，否则同进程下一根
            # final 执行时 None != runtime_account_id 会被误判为跨账号。
            account_id=self.runtime_account_id,
            # 6c / D-82-10：与父进程落库口径一致的自然日兜底上限。
            created_at=now,
            expires_at=now + timedelta(days=PENDING_EXPIRY_DAYS),
        )
        self.pending[pending.pending_id] = pending
        self._pending_ops.append({"op": "create", "pending": pending.payload()})
        self.log(
            f"不可交易时段信号转 PENDING {pending.symbol} {pending.contract} "
            f"{pending.direction.value} pending={pending.pending_id} "
            f"atr14={pending.atr14_at_signal} expires_at={pending.expires_at}",
            "INFO",
            bar.ts,
        )

    def _gap_thresholds(self, symbol: str) -> tuple[Decimal, Decimal]:
        """gap 阈值优先级：策略参数 > 品种 gap_limits > 全局默认（§1A.7）。"""
        atr_mult: Decimal | None = None
        pct: Decimal | None = None
        raw = self.params.get(PENDING_GAP_PARAM_KEY)
        if isinstance(raw, Mapping):
            atr_mult = _positive_decimal(raw.get("atr_mult"))
            pct = _positive_decimal(raw.get("pct"))
        limits = self.gap_limits.get(symbol) or {}
        if atr_mult is None:
            atr_mult = _positive_decimal(limits.get("atr_mult"))
        if pct is None:
            pct = _positive_decimal(limits.get("pct"))
        return (
            atr_mult if atr_mult is not None else DEFAULT_GAP_ATR_MULT,
            pct if pct is not None else DEFAULT_GAP_PCT,
        )

    def _net_intent(self, direction: Direction, symbol: str, contract: str, price: Decimal) -> str:
        """创建时组合净敞口预判（仅观测；执行时重算）。"""
        net = self.portfolio.net_direction(symbol, {contract: Price(price)})
        if net is None:
            return "OPEN"
        return "CLOSE" if net is not direction else "UNKNOWN"

    def _execute_pending(self, bar: Bar) -> list[SignalOutcome]:
        """下一根 final bar 到达时执行该品种周期最早的 PENDING。

        6c：同合约最多一条活动意图（唯一索引）；换月后可能出现新旧合约各
        一条。本根 bar 对失效/过期/跨账号的候选一律作废，再尝试执行下一条
        仍有效的候选，保证旧合约不会永久阻塞新合约。
        """
        candidates = [
            item
            for item in self.pending.values()
            if item.status == "PENDING" and item.symbol == bar.symbol and item.interval_minutes == bar.interval_minutes
        ]
        if not candidates:
            return []
        candidates.sort(key=lambda item: (_comparable_ts(item.signal_ts), item.pending_id))
        if _comparable_ts(bar.ts) <= _comparable_ts(candidates[0].signal_ts):
            return []
        moment = _comparable_ts(bar.ts) + timedelta(minutes=bar.interval_minutes)
        if not is_tradable(bar.symbol, moment):
            # 本根 bar 的定稿时刻仍不可交易：保持 PENDING 等下一根（不永久挂起）。
            return []
        outcomes: list[SignalOutcome] = []
        for pending in candidates:
            if _comparable_ts(bar.ts) <= _comparable_ts(pending.signal_ts):
                break
            if self._pending_expired(pending):
                self._expire_pending(pending)
                continue
            if self.draining and not _is_close_intent(pending.intent_hint):
                # 切换时 OPEN/UNKNOWN PENDING 应已被取消；残留记录不得执行。
                self._discard_pending(
                    pending,
                    first_price=None,
                    gap_mode=None,
                    gap_abs=None,
                    gap_ratio=None,
                    risk_rule=RISK_PENDING_DRAINING_OPEN,
                    reason="实例 DRAINING，不执行开仓/加仓意图",
                    detail={
                        "pending_id": pending.pending_id,
                        "signal_id": pending.signal_id,
                        "symbol": pending.symbol,
                        "contract": pending.contract,
                        "direction": pending.direction.value,
                        "intent_hint": pending.intent_hint,
                    },
                )
                continue
            # INV-82-15：快照账号必须与运行期绑定账号一致（停机换账号后重启）。
            # 不一致 → 不下单、写风险事件。
            if pending.account_id != self.runtime_account_id:
                self._discard_pending(
                    pending,
                    first_price=None,
                    gap_mode=None,
                    gap_abs=None,
                    gap_ratio=None,
                    risk_rule=RISK_PENDING_ACCOUNT_MISMATCH,
                    reason="PENDING 快照账号与运行期绑定账号不一致，拒绝跨账号执行",
                    detail={
                        "pending_id": pending.pending_id,
                        "signal_id": pending.signal_id,
                        "symbol": pending.symbol,
                        "contract": pending.contract,
                        "direction": pending.direction.value,
                        "pending_account_id": pending.account_id,
                        "runtime_account_id": self.runtime_account_id,
                    },
                )
                continue
            # 换月：执行 bar 的当前合约已不是创建时快照的合约 → 作废不追单。
            if not is_contract_of(pending.symbol, pending.contract) or (
                bar.contract and pending.contract and _contract_key(bar.contract) != _contract_key(pending.contract)
            ):
                self._discard_pending(
                    pending,
                    first_price=None,
                    gap_mode=None,
                    gap_abs=None,
                    gap_ratio=None,
                    risk_rule=RISK_PENDING_CONTRACT_INVALID,
                    reason="PENDING 合约已失效/换月，不自动追单",
                    detail={
                        "pending_id": pending.pending_id,
                        "signal_id": pending.signal_id,
                        "symbol": pending.symbol,
                        "contract": pending.contract,
                        "direction": pending.direction.value,
                        "bar_contract": bar.contract,
                    },
                )
                continue
            first_price = Decimal(bar.open)
            if not first_price.is_finite() or first_price <= ZERO:
                self.log(
                    f"PENDING 首价无效，保持挂起 {pending.symbol} open={bar.open}",
                    "WARNING",
                    bar.ts,
                )
                return outcomes
            outcome = self._execute_pending_signal(pending, bar, first_price)
            if outcome is not None:
                outcomes.append(outcome)
                return outcomes
        return outcomes

    def _pending_expired(self, pending: _PendingSignal) -> bool:
        """6c / D-82-10：镜像带 expires_at 且已到期 → 不执行。"""
        if pending.expires_at is None:
            return False
        return datetime.now() >= _comparable_ts(pending.expires_at)

    def _expire_pending(self, pending: _PendingSignal) -> None:
        """沙箱侧过期作废：父进程按 DB 状态机落 EXPIRED + 风险事件。"""
        self.pending.pop(pending.pending_id, None)
        self._pending_ops.append(
            {
                "op": "transition",
                "pending_id": pending.pending_id,
                "status": "EXPIRED",
                "reason": "超过 expires_at 未获得可执行首价，不执行（D-82-10）",
                "risk_rule": RISK_PENDING_EXPIRED,
                "risk": {
                    "rule": RISK_PENDING_EXPIRED,
                    "severity": RiskSeverity.MEDIUM,
                    "detail": {
                        "pending_id": pending.pending_id,
                        "signal_id": pending.signal_id,
                        "symbol": pending.symbol,
                        "contract": pending.contract,
                        "direction": pending.direction.value,
                        "expires_at": (pending.expires_at.isoformat() if pending.expires_at is not None else None),
                    },
                },
            }
        )
        self.log(
            f"{RISK_PENDING_EXPIRED}：PENDING 已过期 pending={pending.pending_id}",
            "WARNING",
        )

    def _execute_pending_signal(self, pending: _PendingSignal, bar: Bar, first_price: Decimal) -> SignalOutcome | None:
        gap_mode, gap_abs, gap_ratio, threshold, exceeded = self._gap_decision(pending, first_price)
        intent = self._net_intent(pending.direction, pending.symbol, pending.contract, first_price)
        detail = {
            "pending_id": pending.pending_id,
            "signal_id": pending.signal_id,
            "symbol": pending.symbol,
            "contract": pending.contract,
            "direction": pending.direction.value,
            "signal_ts": pending.signal_ts.isoformat(),
            "signal_bar_close": str(pending.signal_bar_close),
            "first_price": str(first_price),
            "atr14_at_signal": (str(pending.atr14_at_signal) if pending.atr14_at_signal is not None else None),
            "gap_abs": str(gap_abs),
            "gap_ratio": str(gap_ratio),
            "gap_mode": gap_mode,
            "threshold": str(threshold),
            "intent": intent,
        }
        # W-MA-D：执行时重算净敞口；DRAINING 下若已变为开仓/加仓则作废。
        if self.draining and intent != "CLOSE":
            self._discard_pending(
                pending,
                first_price=first_price,
                gap_mode=gap_mode,
                gap_abs=gap_abs,
                gap_ratio=gap_ratio,
                risk_rule=RISK_PENDING_DRAINING_OPEN,
                reason="实例 DRAINING，执行时重算意图非减仓",
                detail=detail,
            )
            return None
        # D-82-9 A：实际裁决为平仓时豁免 gap（风控优先，避免该平不平）。
        if intent != "CLOSE" and exceeded:
            rule = RISK_PENDING_GAP_UNVERIFIABLE if gap_mode == "UNVERIFIABLE" else RISK_PENDING_GAP_EXCEEDED
            reason = (
                "首价/信号价不可用于 gap 判定"
                if gap_mode == "UNVERIFIABLE"
                else f"gap 超阈值 {gap_mode}={threshold}，不重试"
            )
            self._discard_pending(
                pending,
                first_price=first_price,
                gap_mode=gap_mode,
                gap_abs=gap_abs,
                gap_ratio=gap_ratio,
                risk_rule=rule,
                reason=reason,
                detail=detail,
            )
            return None
        if intent != "CLOSE" and not self._stop_valid(pending, first_price):
            detail = {**detail, "stop_loss": str(pending.stop_loss)}
            self._discard_pending(
                pending,
                first_price=first_price,
                gap_mode=gap_mode,
                gap_abs=gap_abs,
                gap_ratio=gap_ratio,
                risk_rule=RISK_PENDING_STOP_INVALID,
                reason="止损价位于首价错误一侧（跳空后止损失效）",
                detail=detail,
            )
            return None

        signal = Signal(
            instance_id=self.instance_id,
            symbol=pending.symbol,
            direction=pending.direction,
            ts=pending.signal_ts,
            reason=pending.signal_reason,
            stop_loss=pending.stop_loss,
            take_profit=pending.take_profit,
            trailing_mode=pending.trailing_mode,
            trail_distance=pending.trail_distance,
            close_lots=pending.close_lots,
        )
        atr = pending.atr14_at_signal
        atr_source = "SNAPSHOT"
        if atr is None or atr <= ZERO:
            # 快照不可得（PCT 模式）：用执行时 ATR 参与 sizing，绝不参与 gap 判定。
            atr = self._atr(pending.symbol, pending.interval_minutes)
            atr_source = "EXECUTION"
        outcome = self.pipeline.process(
            signal,
            self.portfolio,
            {bar.symbol: bar},
            risk_per_trade_pct=self.risk_per_trade_pct,
            stop_multiplier=self.stop_multiplier,
            atr=atr,
            price_type=self.order_price_type,
            price=first_price,
            signal_id=pending.signal_id,
        )
        outcome = replace(outcome, atr_source=atr_source)
        self.pending.pop(pending.pending_id, None)
        if outcome.status == "EXECUTED":
            order_ids = [item for item in (outcome.order_id or "").split(",") if item]
            self._pending_ops.append(
                {
                    "op": "transition",
                    "pending_id": pending.pending_id,
                    "status": "EXECUTING",
                    "first_price": str(first_price),
                    "gap_abs": str(gap_abs),
                    "gap_ratio": str(gap_ratio),
                    "gap_mode": gap_mode,
                    "order_ids": order_ids,
                    "reason": outcome.reason,
                }
            )
            self._executed_pending_this_bar.append((pending.contract, pending.direction))
        else:
            self._pending_ops.append(
                {
                    "op": "transition",
                    "pending_id": pending.pending_id,
                    "status": "REJECTED",
                    "first_price": str(first_price),
                    "gap_abs": str(gap_abs),
                    "gap_ratio": str(gap_ratio),
                    "gap_mode": gap_mode,
                    "reason": f"{outcome.status}: {outcome.reason}",
                    "risk_rule": RISK_PENDING_REJECTED,
                    "risk": {
                        "rule": RISK_PENDING_REJECTED,
                        "severity": RiskSeverity.MEDIUM,
                        "detail": {
                            "pending_id": pending.pending_id,
                            "signal_id": pending.signal_id,
                            "symbol": pending.symbol,
                            "contract": pending.contract,
                            "direction": pending.direction.value,
                            "outcome": outcome.status,
                            "reason": outcome.reason,
                            "first_price": str(first_price),
                        },
                    },
                }
            )
        return outcome

    def _gap_decision(
        self, pending: _PendingSignal, first_price: Decimal
    ) -> tuple[str, Decimal, Decimal, Decimal, bool]:
        """返回 (mode, gap_abs, gap_ratio, threshold, exceeded)。

        严格大于才拒绝；等于阈值放行（§1A.7）。ATR 快照可用只用 ATR；
        否则 PCT fallback；两者都不可判定 → UNVERIFIABLE + exceeded。
        """
        gap_abs = abs(first_price - pending.signal_bar_close)
        close = pending.signal_bar_close
        gap_ratio = gap_abs / close if close > ZERO else Decimal("0")
        atr = pending.atr14_at_signal
        if atr is not None and atr > ZERO:
            threshold = pending.gap_atr_mult * atr
            return ("ATR", gap_abs, gap_ratio, threshold, gap_abs > threshold)
        # 正常创建/落库路径已拒绝 signal_bar_close<=0（_park_signal /
        # normalize_snapshot），这里仅防御人工/历史脏数据；保留 fail-closed
        # 分支，绝不在不可判定时放行下单（INV-82-10）。
        if close <= ZERO or first_price <= ZERO:
            return ("UNVERIFIABLE", gap_abs, gap_ratio, pending.gap_pct, True)
        return ("PCT", gap_abs, gap_ratio, pending.gap_pct, gap_ratio > pending.gap_pct)

    def _stop_valid(self, pending: _PendingSignal, first_price: Decimal) -> bool:
        """跳空后止损必须仍在首价的保护侧（§1A.7 末）。"""
        if pending.stop_loss is None:
            return True
        if pending.direction is Direction.LONG:
            return pending.stop_loss < first_price
        return pending.stop_loss > first_price

    def _discard_pending(
        self,
        pending: _PendingSignal,
        *,
        first_price: Decimal | None,
        gap_mode: str | None,
        gap_abs: Decimal | None,
        gap_ratio: Decimal | None,
        risk_rule: str,
        reason: str,
        detail: dict[str, Any],
    ) -> None:
        """PENDING 作废：不下单、不重试（D-82-11），父进程写风险事件。"""
        self.pending.pop(pending.pending_id, None)
        self._pending_ops.append(
            {
                "op": "transition",
                "pending_id": pending.pending_id,
                "status": "DISCARDED",
                "first_price": str(first_price) if first_price is not None else None,
                "gap_abs": str(gap_abs) if gap_abs is not None else None,
                "gap_ratio": str(gap_ratio) if gap_ratio is not None else None,
                "gap_mode": gap_mode,
                "reason": reason,
                "risk_rule": risk_rule,
                "risk": {"rule": risk_rule, "severity": RiskSeverity.HIGH, "detail": detail},
            }
        )
        self.log(f"{risk_rule}：{reason} pending={pending.pending_id}", "WARNING")
