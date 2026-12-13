"""CODE/IR 运行时共用的外部平仓成交处理（ownership 只减不增）。

两个运行时（``LiveIntentBook`` 与 ``IrLiveRuntime``）对无 intent/order 映射的
手工单/保护单平仓成交采用相同去重与事件语义；差异（绑定账号、执行周期、
IR ownership 释放时间戳）通过 mixin 钩子注入。
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from decimal import Decimal

from .....common.types import ZERO
from .strategy_ir_types import IrOwnership
from .strategy_live_runtime_types import (
    OwnershipView,
    _ExternalCloseLedger,
    _OwnershipState,
)


class _ExternalCloseFillsBase:
    _external_close: _ExternalCloseLedger
    _released_ownership: list[OwnershipView]
    _emit: Callable[..., None]

    def _external_close_binding(self) -> tuple[int | None, str]:
        """返回 ``(绑定账号, 执行周期)``；由各运行时 mixin 实现。"""
        raise NotImplementedError

    def _external_close_ownership(self, key: str) -> _OwnershipState | IrOwnership | None:
        """按 symbol 取活动 ownership；由各运行时 mixin 实现。"""
        raise NotImplementedError

    def _drop_external_close_ownership(self, key: str) -> None:
        """释放 ownership；由各运行时 mixin 实现。"""
        raise NotImplementedError


class ExternalCloseFillsMixin(_ExternalCloseFillsBase):
    def apply_external_close_fill(
        self,
        symbol: str,
        quantity: Decimal,
        *,
        ts: datetime,
        order_id: str,
        filled_quantity: Decimal | None = None,
        trade_id: str | None = None,
        account_id: int | None = None,
    ) -> bool:
        """外部/手工平仓成交按 symbol 减少归属（调用方据此 flush）。

        只减不增：无归属或非正数量直接返回 ``False``；成交大于剩余归属时截断
        到剩余量；部分平仓写 ``OWNERSHIP_REDUCED``，平到 0 以 ``FLAT`` 释放。
        去重优先按 ``filled_quantity`` + ``order_id``，缺失时按 ``trade_id``
        或 ``order_id``；``account_id`` 与绑定账号不一致/缺失时一律拒绝。
        """
        bound, timeframe = self._external_close_binding()
        if bound is not None:
            if account_id is None:
                return False
            try:
                if int(account_id) != int(bound):
                    return False
            except (TypeError, ValueError):
                return False
        ownership = self._external_close_ownership(str(symbol))
        qty = Decimal(quantity)
        if ownership is None or qty <= ZERO:
            return False
        delta = self._external_close.next_delta(
            order_id=order_id,
            quantity=qty,
            filled_quantity=filled_quantity,
            trade_id=trade_id,
        )
        if delta <= ZERO:
            return False
        previous = ownership.remaining_qty
        applied = min(delta, previous)
        if applied <= ZERO:
            return False
        ownership.remaining_qty = previous - applied
        if ownership.remaining_qty > ZERO:
            self._emit(
                "OWNERSHIP_REDUCED",
                ts=ts,
                bar_close_ts=ts,
                symbol=str(symbol),
                rule_id=ownership.rule_id,
                timeframe=timeframe,
                payload={
                    "contract": ownership.contract,
                    "external": True,
                    "order_id": order_id,
                    "trade_id": trade_id,
                    "quantity": str(applied),
                    "remaining_before": str(previous),
                    "remaining_after": str(ownership.remaining_qty),
                },
                reason="外部/手工平仓成交，减少归属",
            )
            return True
        ownership.remaining_qty = ZERO
        if isinstance(ownership, IrOwnership):
            ownership.released_at = ts
            ownership.release_reason = "FLAT"
        self._released_ownership.append(
            OwnershipView(
                symbol=str(symbol),
                contract=ownership.contract,
                rule_id=ownership.rule_id,
                direction=ownership.direction,
                opened_qty=ownership.opened_qty,
                remaining_qty=ZERO,
                acquired_at=ownership.acquired_at,
            )
        )
        self._drop_external_close_ownership(str(symbol))
        self._emit(
            "OWNERSHIP_RELEASED",
            ts=ts,
            bar_close_ts=ts,
            symbol=str(symbol),
            rule_id=ownership.rule_id,
            timeframe=timeframe,
            payload={
                "release_reason": "FLAT",
                "contract": ownership.contract,
                "external": True,
                "order_id": order_id,
                "trade_id": trade_id,
                "quantity": str(applied),
                "remaining_before": str(previous),
                "remaining_after": str(ZERO),
            },
            reason="外部/手工平仓成交平到 0，释放归属",
        )
        return True
