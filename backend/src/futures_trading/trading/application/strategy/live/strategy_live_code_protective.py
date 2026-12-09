"""``CodeLiveRuntime`` 的 ``PROTECTIVE_UPDATE`` 父进程执行 mixin（G-01-E3-A7）。"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from datetime import datetime
from typing import TYPE_CHECKING

from futures_trading.common.risk_severity import RiskSeverity

from .....common.errors import ValidationError
from .....common.market_data_dto import Bar
from ... import risk_protection as protective_service
from .strategy_live_runtime_types import _TF_BY_MINUTES

if TYPE_CHECKING:
    from .strategy_live_intent_book import LiveIntentBook
    from .strategy_live_runtime_helpers import _SignalRequest
    from .strategy_live_runtime_types import LiveRuntimeSpec


logger = logging.getLogger(
    "futures_trading.trading.application.strategy.live.strategy_live_runtime"
)


class _CodeProtectiveBase:
    spec: LiveRuntimeSpec
    _book: LiveIntentBook
    _execution_tf: str
    _emit: Callable[..., None]


class CodeProtectiveMixin(_CodeProtectiveBase):
    async def _handle_protective_updates(
        self,
        requests: Sequence[_SignalRequest],
        symbol: str,
        rule_id: str,
        bar: Bar,
        close_ts: datetime,
    ) -> None:
        """R-08：父进程执行 ``PROTECTIVE_UPDATE``（实例/账号/合约由 spec 注入）。

        单个动作失败只写 ``INTENT_REJECTED`` + RiskEvent（独立事务、60s 节流），
        不抛异常拖垮整根 bar；同 bar 其它动作继续由 ``_handle_requests`` 处理。
        """
        tf = _TF_BY_MINUTES.get(bar.interval_minutes) or self._execution_tf
        account_id = self.spec.account_id
        ownership = self._book.ownership_for(symbol)
        current_symbol = str(symbol or "").strip()
        for request in requests:
            error_code: str
            error_reason: str
            severity = RiskSeverity.HIGH
            protective_id: str | None = None
            # P2：策略传入的 symbol 必须与当前 bar 品种一致；父进程绝不
            # 静默忽略它去更新当前 bar 品种的保护单。
            requested_symbol = str(request.symbol or "").strip()
            if request.error:
                error_code = "PROTECTIVE_UPDATE_INVALID"
                error_reason = request.error
            elif not requested_symbol or (
                requested_symbol.lower() != current_symbol.lower()
            ):
                error_code = "PROTECTIVE_SYMBOL_MISMATCH"
                error_reason = (
                    f"保护单更新品种 {requested_symbol or request.symbol!r} 与当前 bar "
                    f"品种 {current_symbol!r} 不一致，拒绝更新"
                )
            elif account_id is None:
                error_code = "PROTECTIVE_STRATEGY_UPDATE_NO_ACCOUNT"
                error_reason = "策略实例未绑定交易账号，拒绝更新保护单"
            elif ownership is None or not ownership.contract:
                error_code = "NO_POSITION"
                error_reason = "策略实例没有该品种的活动归属，拒绝更新保护单"
            else:
                try:
                    await protective_service.update_strategy_protective_order(
                        instance_id=self.spec.instance_id,
                        account_id=int(account_id),
                        contract=ownership.contract,
                        symbol=symbol,
                        kind=request.kind or "",
                        trigger_price=request.trigger_price,
                        quantity=request.quantity,
                        reason=request.reason,
                    )
                    continue
                except protective_service.ProtectiveError as exc:
                    error_code = exc.code
                    error_reason = exc.message
                    raw_id = exc.context.get("protective_id")
                    protective_id = str(raw_id) if raw_id is not None else None
                    if exc.code == protective_service.PROTECTIVE_STRATEGY_IDENTITY_MISMATCH:
                        severity = RiskSeverity.CRITICAL
                except ValidationError as exc:
                    error_code = "PROTECTIVE_UPDATE_INVALID"
                    error_reason = str(exc)
                except Exception as exc:  # noqa: BLE001 - 单动作失败不拖垮整根 bar
                    logger.warning(
                        "策略 %s 更新保护单失败（%s/%s）：%s",
                        self.spec.instance_id,
                        symbol,
                        request.kind,
                        exc,
                    )
                    error_code = "PROTECTIVE_UPDATE_FAILED"
                    error_reason = f"{type(exc).__name__}: {exc}"[:200]
            self._emit(
                "INTENT_REJECTED",
                ts=close_ts,
                bar_close_ts=close_ts,
                symbol=symbol,
                rule_id=rule_id,
                timeframe=tf,
                severity="WARNING",
                payload={
                    "action": "PROTECTIVE_UPDATE",
                    "error_code": error_code,
                    "kind": request.kind,
                },
                reason=error_reason,
            )
            await protective_service.record_strategy_protective_update_rejection(
                instance_id=self.spec.instance_id,
                account_id=int(account_id) if account_id is not None else None,
                reason_code=error_code,
                symbol=requested_symbol or current_symbol,
                kind=request.kind or "",
                contract=ownership.contract if ownership is not None else None,
                protective_id=protective_id,
                severity=severity,
            )

