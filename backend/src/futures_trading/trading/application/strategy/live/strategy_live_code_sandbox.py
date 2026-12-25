"""``CodeLiveRuntime`` 的 CODE bwrap 沙箱驱动 mixin。"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING

from .....common.market_data_dto import Bar
from .....platform.sandbox import SandboxError, SandboxLimits, SandboxProcess
from .....platform.sandbox_protocol import bar_to_payload
from .....strategy_sdk import CodeContext, SdkPrivateAccessError, Strategy, load_code_entrypoints
from ....domain.strategy_contract import StrategyContractViolation
from .strategy_live_runtime_helpers import _local_bar, _signal_request, _SignalRequest
from .strategy_live_runtime_types import _TF_BY_MINUTES, LIVE_KIND_CODE, LiveRuntimeSpec

LIVE_CODE_EVENT_TIMEOUT_SECONDS = 15.0
LIVE_CODE_START_TIMEOUT_SECONDS = 20.0
LIVE_CODE_SANDBOX_LIMITS = SandboxLimits()
LIVE_CODE_WORKER_MODULE = "futures_trading.processes.live_sandbox_worker"

if TYPE_CHECKING:
    from .strategy_live_intent_book import LiveIntentBook


logger = logging.getLogger("futures_trading.trading.application.strategy.live.strategy_live_runtime")


class _CodeSandboxBase:
    spec: LiveRuntimeSpec
    _sandbox: SandboxProcess | None
    _sandbox_timeout: float
    _entrypoints: dict[str, Strategy] | None
    _states: dict[tuple[str, str], dict[str, object]]
    _bars: dict[tuple[str, str], list[Bar]]
    _evaluation_tfs: list[str]
    _params: dict[str, object]
    _symbols: list[str]
    _book: LiveIntentBook
    _recovering: bool
    _draining: bool
    _external_positions: set[str]
    _logs: list[tuple[str, str, datetime]]
    _emit: Callable[..., None]
    _accept_signal_bar: Callable[..., bool]
    _state_error: Callable[..., None]
    _handle_requests: Callable[..., None]
    _context: Callable[..., CodeContext]

    async def _handle_protective_updates(
        self,
        requests: Sequence[_SignalRequest],
        symbol: str,
        rule_id: str,
        bar: Bar,
        close_ts: datetime,
    ) -> None:
        raise NotImplementedError

    on_signal_bar: Callable[..., None]


class CodeSandboxMixin(_CodeSandboxBase):
    def _ensure_entrypoints(self) -> dict[str, Strategy]:
        """同步 replay 路径惰性加载用户代码（生产 SIM 不调用）。"""
        if self._entrypoints is None:
            if self.spec.code is None:
                raise StrategyContractViolation(
                    "CODE_INVALID",
                    "CODE 运行时缺少策略源码",
                    instance_id=self.spec.instance_id,
                )
            self._entrypoints = load_code_entrypoints(
                self.spec.code,
                self.spec.code_entrypoints,
            )
        return self._entrypoints

    def _call_entrypoint(
        self,
        rule_id: str,
        symbol: str,
        bar: Bar,
        close_ts: datetime,
    ) -> None:
        entrypoint = self._ensure_entrypoints().get(rule_id)
        if entrypoint is None:
            return
        ctx = self._context(rule_id, symbol, bar)
        try:
            entrypoint.on_bar(ctx, bar)
        except SdkPrivateAccessError:
            raise
        except Exception as exc:  # noqa: BLE001 - 单 (symbol,rule) 异常不阻断其他品种
            self._state_error(symbol, rule_id, bar, exc)
            return
        requests = [
            _SignalRequest(
                action=action.action,
                direction=action.direction,
                reason=action.reason,
                intent_id=action.intent_id,
                lots=action.lots,
                stop_loss=action.stop_loss,
                take_profit=action.take_profit,
                kind=action.kind,
                trigger_price=action.trigger_price,
                quantity=(Decimal(action.quantity) if action.quantity is not None else None),
                symbol=action.symbol,
                error=action.error,
                limit_price=action.limit_price,
                ttl_bars=action.ttl_bars,
                client_order_id=action.client_order_id,
            )
            for action in ctx.actions
        ]
        # 同步 replay/受控路径不落 DB：显式拒绝保护单更新，绝不静默丢弃；
        # 生产 SIM 由 ``evaluate_signal_bar`` 的沙箱结果路径正确 await 执行。
        protective = [request for request in requests if request.action == "PROTECTIVE_UPDATE"]
        for request in protective:
            self._emit(
                "INTENT_REJECTED",
                ts=close_ts,
                bar_close_ts=close_ts,
                symbol=symbol,
                rule_id=rule_id,
                timeframe=_TF_BY_MINUTES.get(bar.interval_minutes),
                severity="WARNING",
                payload={
                    "action": "PROTECTIVE_UPDATE",
                    "error_code": "PROTECTIVE_UPDATE_UNAVAILABLE",
                    "kind": request.kind,
                },
                reason="同步 replay 路径不支持保护单更新（生产走沙箱父进程落库）",
            )
        requests = [request for request in requests if request.action != "PROTECTIVE_UPDATE"]
        self._handle_requests(requests, symbol, rule_id, bar, close_ts)

    # ---- CODE 沙箱 ----
    async def start_code_sandbox(self) -> None:
        """启动每实例 bwrap worker；失败 fail-closed，绝不在父进程执行用户代码。"""
        if self.spec.kind != LIVE_KIND_CODE or self._sandbox is not None:
            return
        sandbox = SandboxProcess(
            instance_id=self.spec.instance_id,
            limits=LIVE_CODE_SANDBOX_LIMITS,
            event_timeout_seconds=self._sandbox_timeout,
            # 只允许显式 live CODE worker，不存在旧 worker 默认值。
            worker_module=LIVE_CODE_WORKER_MODULE,
            data_dir=None,
        )
        try:
            await sandbox.start(self._sandbox_init_payload())
            ready = await sandbox.next_message(timeout=LIVE_CODE_START_TIMEOUT_SECONDS)
        except Exception as exc:
            await sandbox.close()
            if isinstance(exc, SandboxError):
                raise
            raise SandboxError(f"CODE 沙箱启动失败：{exc}") from exc
        if ready.get("type") == "error":
            await sandbox.close()
            raise SandboxError(f"CODE 沙箱初始化失败：{ready.get('error')}")
        self._sandbox = sandbox

    async def stop_code_sandbox(self) -> None:
        sandbox, self._sandbox = self._sandbox, None
        if sandbox is None:
            return
        try:
            await sandbox.stop()
        except Exception:  # noqa: BLE001 - 停止失败不拖垮实例退出
            await sandbox.close()

    @property
    def sandbox_active(self) -> bool:
        return self._sandbox is not None

    def _sandbox_init_payload(self) -> dict[str, object]:
        if self.spec.code is None:
            raise StrategyContractViolation(
                "CODE_INVALID", "CODE 运行时缺少策略源码", instance_id=self.spec.instance_id
            )
        state = {f"{symbol}|{rule_id}": dict(payload) for (symbol, rule_id), payload in self._states.items()}
        history = [
            {
                "symbol": symbol,
                "timeframe": timeframe,
                "bars": [bar_to_payload(bar) for bar in items],
            }
            for (symbol, timeframe), items in self._bars.items()
            if timeframe in self._evaluation_tfs
        ]
        payload: dict[str, object] = {
            "instance_id": self.spec.instance_id,
            "code": self.spec.code,
            "entrypoints": dict(self.spec.code_entrypoints),
            "params": dict(self._params),
            "state": state,
            "symbols": list(self._symbols),
            "evaluation_timeframes": list(self._evaluation_tfs),
            "history": history,
        }
        # C 批：auto 的只读 membership/instruments 快照随 init 下发（static 语义等价旧默认）。
        membership = getattr(self, "gate_membership", None)
        instruments = getattr(self, "gate_instruments", None)
        if callable(membership):
            payload["universe"] = membership().to_payload()
        if callable(instruments):
            payload["instruments"] = {symbol: view.to_payload() for symbol, view in instruments().items()}
        return payload

    async def evaluate_signal_bar(self, bar: Bar, rule_id: str) -> None:
        """生产 SIM：沙箱存在时在 bwrap worker 内执行；否则走父进程 replay 路径。"""
        bar = _local_bar(bar)
        if self._sandbox is None:
            self.on_signal_bar(bar, rule_id)
            return
        if not self._accept_signal_bar(bar, rule_id):
            return
        symbol = bar.symbol
        close_ts = bar.ts + timedelta(minutes=bar.interval_minutes)
        try:
            result = await asyncio.wait_for(
                self._sandbox.request(
                    {
                        "type": "bar",
                        "rule_id": rule_id,
                        "symbol": symbol,
                        "bar": bar_to_payload(bar),
                        "context": self._worker_context(symbol, rule_id),
                    }
                ),
                timeout=self._sandbox_timeout,
            )
        except TimeoutError as exc:
            await self.stop_code_sandbox()
            raise SandboxError(
                f"CODE 沙箱执行 {symbol}/{rule_id} 超时 {self._sandbox_timeout:.0f}s，已终止 worker"
            ) from exc
        except SandboxError:
            await self.stop_code_sandbox()
            raise
        await self._apply_worker_result(rule_id, symbol, bar, close_ts, result)

    def _worker_context(self, symbol: str, rule_id: str) -> dict[str, object]:
        state = self._states.get((symbol, rule_id), {})
        positions = [
            {
                "symbol": owned_symbol,
                "contract": owned.contract,
                "direction": owned.direction,
                "quantity": str(owned.remaining_qty),
                "avg_price": "0",
                "ownership_rule": owned.rule_id,
            }
            for owned_symbol, owned in self._book.ownership_view.items()
        ]
        orders = [
            {
                "intent_id": intent.intent_id,
                "intent_key": intent.intent_key,
                "symbol": intent.symbol,
                "action": intent.action,
                "direction": intent.direction,
                "quantity": str(intent.quantity),
                "status": intent.status,
                "reason": intent.reason,
            }
            for intent in self._book.pending_intents
        ]
        context: dict[str, object] = {
            "positions": positions,
            "orders": orders,
            "state": dict(state),
            "phase": state.get("phase"),
            "reason": state.get("reason"),
            "data_gap": bool(state.get("data_gap", False)),
            "recovering": self._recovering,
            "draining": self._draining,
            "external": symbol in self._external_positions,
            "equity": str(self.spec.initial_capital),
            "available_margin": str(self.spec.initial_capital),
        }
        membership = getattr(self, "gate_membership", None)
        instruments = getattr(self, "gate_instruments", None)
        if callable(membership):
            context["universe"] = membership().to_payload()
        if callable(instruments):
            context["instruments"] = {symbol: view.to_payload() for symbol, view in instruments().items()}
        return context

    async def _apply_worker_result(
        self,
        rule_id: str,
        symbol: str,
        bar: Bar,
        close_ts: datetime,
        result: Mapping[str, object],
    ) -> None:
        state = self._states.setdefault((symbol, rule_id), {})
        worker_state = result.get("state")
        if isinstance(worker_state, dict):
            for key, value in worker_state.items():
                if key in {
                    "last_bars",
                    "data_gap",
                    "machine_state",
                    "error_state",
                    "phase",
                    "reason",
                }:
                    continue
                state[str(key)] = value
        logs = result.get("logs")
        if isinstance(logs, list):
            for item in logs:
                if isinstance(item, dict):
                    self._logs.append(
                        (
                            str(item.get("level") or "INFO"),
                            str(item.get("message") or ""),
                            datetime.now(),
                        )
                    )
        if bool(result.get("private_access")):
            raise SdkPrivateAccessError(str(result.get("error") or "运行时命中私有属性访问"))
        phase = result.get("phase")
        if isinstance(phase, str):
            previous = state.get("phase")
            state["phase"] = phase
            if previous != phase:
                self._emit(
                    "PHASE_CHANGED",
                    ts=close_ts,
                    bar_close_ts=close_ts,
                    symbol=symbol,
                    rule_id=rule_id,
                    timeframe=_TF_BY_MINUTES.get(bar.interval_minutes),
                    payload={"from": previous, "to": phase},
                    reason=str(result.get("reason") or "") or None,
                )
        reason = result.get("reason")
        if isinstance(reason, str):
            state["reason"] = reason
        error = result.get("error")
        if isinstance(error, str) and error:
            self._state_error(symbol, rule_id, bar, RuntimeError(error))
            return
        raw_actions = result.get("actions")
        requests: list[_SignalRequest] = []
        if isinstance(raw_actions, list):
            for item in raw_actions:
                if not isinstance(item, dict):
                    continue
                requests.append(_signal_request(item))
        protective = [request for request in requests if request.action == "PROTECTIVE_UPDATE"]
        if protective:
            await self._handle_protective_updates(protective, symbol, rule_id, bar, close_ts)
        other = [request for request in requests if request.action != "PROTECTIVE_UPDATE"]
        self._handle_requests(other, symbol, rule_id, bar, close_ts)
