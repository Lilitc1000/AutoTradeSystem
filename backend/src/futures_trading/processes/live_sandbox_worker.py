"""CODE 策略沙箱 worker：每实例 bwrap 内执行用户代码，JSONL 协议。

安全边界（bwrap/rlimit 见 ``platform/sandbox.py``；旧 ``strategy_worker`` 已删除）：

- 只接收代码/参数/历史 bar/只读持仓与订单快照，不接收凭证、DB/Redis/CTP
  socket；父进程独占所有 IO 与交易出口；
- 用户代码只允许 SDK（``open/close/cancel/set_phase/set_reason``）与只读
  API；命中私有属性（``ctx._runtime`` 等）返回 ``private_access=true``，由
  父进程终止实例（INV-SDK-04）；
- 单根 bar 的用户代码异常只影响当前 ``(symbol, rule)``，返回 ``error`` 字段，
  不中断 worker/supervisor；死循环/超时由父进程 watchdog 终止 worker。

协议（stdin → 父进程）：
- init: ``code/entrypoints/params/state/symbols/evaluation_timeframes/history``
- bar: ``rule_id/symbol/bar/context``（context 为父进程只读快照）
- stop: 优雅退出

输出：``ready`` / ``result`` / ``error``。真实 fd1 只供协议，用户 print 被
捕获成日志，避免破坏 JSONL（同旧 worker 约定）。
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from futures_trading.common.order_contract import Direction

from ..common.instrument_registry import get_instrument
from ..common.market_data_dto import Bar as DomainBar
from ..platform.sandbox_protocol import bar_from_payload
from ..strategy_sdk import (
    Bar,
    CodeContext,
    IndicatorValue,
    InstrumentView,
    IntentAction,
    MembershipView,
    OrderView,
    PositionView,
    SdkPrivateAccessError,
    Strategy,
    load_code_entrypoints,
    validate_strategy_code,
)
from ..trading.domain.strategy_contract import timeframe_minutes
from ..trading.domain.strategy_ir.indicators import SUPPORTED_INDICATORS, compute_indicator


def _static_membership(symbols: Sequence[str]) -> MembershipView:
    """static 默认：active=本 worker 的订阅/PLAN 品种，无 exit-only/staged。"""
    return MembershipView(active=frozenset(str(symbol) for symbol in symbols))


def _static_instruments(symbols: Sequence[str]) -> dict[str, InstrumentView]:
    """static 默认元数据：只读当前品种目录，缺失仅跳过（不伪造/不阻断启动）。"""
    result: dict[str, InstrumentView] = {}
    for symbol in symbols:
        try:
            instrument = get_instrument(str(symbol))
        except KeyError:
            continue
        result[str(symbol)] = InstrumentView(
            symbol=instrument.symbol,
            name=instrument.name,
            exchange=instrument.exchange.value,
            multiplier=instrument.multiplier,
            tick_size=instrument.tick_size,
            margin_rate=instrument.margin_rate,
        )
    return result


class _Capture(io.TextIOBase):
    """捕获用户 print；单事件有上限，防止日志打爆管道。"""

    def __init__(self) -> None:
        self._buffer = ""
        self._lines: list[str] = []
        self._truncated = False

    def write(self, text: str) -> int:
        self._buffer += text
        while "\n" in self._buffer:
            line, self._buffer = self._buffer.split("\n", 1)
            self._push(line)
        if len(self._buffer) > 8192:
            self._push(self._buffer[:8192])
            self._buffer = ""
        return len(text)

    def flush(self) -> None:
        return None

    def drain(self) -> list[tuple[str, str]]:
        if self._buffer:
            self._push(self._buffer)
            self._buffer = ""
        lines, self._lines = self._lines, []
        if self._truncated:
            lines.append("[sandbox] 用户输出过多，后续已截断")
            self._truncated = False
        return [("INFO", line) for line in lines]

    def _push(self, line: str) -> None:
        if len(self._lines) >= 100:
            self._truncated = True
            return
        self._lines.append(line[:2000])


class _WorkerAccess:
    """CodeContext 在 worker 内的只读访问适配器（数据均来自父进程快照）。"""

    def __init__(
        self,
        worker: LiveCodeWorker,
        symbol: str,
        rule_id: str,
        context: Mapping[str, object],
    ) -> None:
        self._worker = worker
        self._symbol = symbol
        self._rule_id = rule_id
        self._context = context

    @property
    def instance_id(self) -> str:
        return self._worker.instance_id

    def _minutes(self, timeframe: str) -> int:
        if timeframe not in self._worker.evaluation_timeframes:
            raise ValueError(f"周期 {timeframe!r} 不在评估周期内")
        return timeframe_minutes(timeframe)

    def bars(self, symbol: str, timeframe: str, n: int) -> list[Bar]:
        if symbol not in self._worker.symbols:
            raise ValueError(f"品种 {symbol!r} 不在 PLAN universe")
        minutes = self._minutes(timeframe)
        bars = self._worker.closed.get((symbol, minutes), [])
        return list(bars[-n:]) if n > 0 else []

    def history(self, symbol: str, minutes: int, n: int) -> list[Bar]:
        bars = self._worker.closed.get((symbol, minutes), [])
        return list(bars[-n:]) if n > 0 else []

    def indicator(
        self,
        name: str,
        symbol: str,
        timeframe: str,
        params: Mapping[str, object],
    ) -> IndicatorValue | None:
        if name not in SUPPORTED_INDICATORS:
            raise ValueError(f"不支持的指标 {name!r}")
        if symbol not in self._worker.symbols:
            raise ValueError(f"品种 {symbol!r} 不在 PLAN universe")
        minutes = self._minutes(timeframe)
        bars = self._worker.closed.get((symbol, minutes), [])
        if not bars:
            return None
        params_key = tuple(sorted((str(k), str(v)) for k, v in params.items()))
        key = (symbol, timeframe, name, params_key)
        close_ts = bars[-1].ts + timedelta(minutes=minutes)
        cached = self._worker.indicator_cache.get(key)
        if cached is not None and cached.bar_close_ts == close_ts:
            return cached
        state = self._worker.indicator_states.setdefault(key, {})
        value = compute_indicator(name, params, bars, state)
        if value is None:
            return None
        previous = self._worker.indicator_prev.get(key)
        result = IndicatorValue(value=value, prev=previous, bar_close_ts=close_ts)
        self._worker.indicator_prev[key] = value
        self._worker.indicator_cache[key] = result
        return result

    def position(self, symbol: str) -> PositionView | None:
        if symbol not in self._worker.symbols:
            raise ValueError(f"品种 {symbol!r} 不在 PLAN universe")
        for item in self._positions():
            if item.symbol == symbol:
                return item
        return None

    def positions(self) -> list[PositionView]:
        return self._positions()

    def _positions(self) -> list[PositionView]:
        raw = self._context.get("positions")
        result: list[PositionView] = []
        if not isinstance(raw, list):
            return result
        for item in raw:
            if not isinstance(item, dict):
                continue
            try:
                result.append(
                    PositionView(
                        symbol=str(item["symbol"]),
                        contract=str(item.get("contract") or ""),
                        direction=Direction(str(item.get("direction") or "LONG")),
                        quantity=Decimal(str(item.get("quantity") or "0")),
                        avg_price=Decimal(str(item.get("avg_price") or "0")),
                        ownership_rule=(
                            str(item["ownership_rule"]) if item.get("ownership_rule") is not None else None
                        ),
                    )
                )
            except (KeyError, ValueError):
                continue
        return result

    def orders(self) -> list[OrderView]:
        raw = self._context.get("orders")
        result: list[OrderView] = []
        if not isinstance(raw, list):
            return result
        for item in raw:
            if not isinstance(item, dict):
                continue
            try:
                result.append(
                    OrderView(
                        intent_id=str(item["intent_id"]),
                        intent_key=str(item.get("intent_key") or ""),
                        symbol=str(item["symbol"]),
                        action=str(item.get("action") or ""),
                        direction=str(item.get("direction") or ""),
                        quantity=Decimal(str(item.get("quantity") or "0")),
                        status=str(item.get("status") or ""),
                        reason=(str(item["reason"]) if item.get("reason") is not None else None),
                    )
                )
            except (KeyError, ValueError):
                continue
        return result

    # ---- 滚动名单/品种元数据（父进程 payload 优先；缺省 static 默认） ----

    def membership(self) -> MembershipView:
        raw = self._context.get("universe")
        if isinstance(raw, Mapping):
            return MembershipView.from_payload(raw, fallback_active=self._worker.symbols)
        return self._worker.membership

    def instruments(self) -> dict[str, InstrumentView]:
        raw = self._context.get("instruments")
        if isinstance(raw, Mapping):
            parsed: dict[str, InstrumentView] = {}
            for symbol, payload in raw.items():
                if not isinstance(payload, Mapping):
                    continue
                try:
                    parsed[str(symbol)] = InstrumentView.from_payload(payload)
                except (KeyError, TypeError, ValueError):
                    continue
            return parsed
        return self._worker.instruments

    def instrument(self, symbol: str) -> InstrumentView | None:
        return self.instruments().get(str(symbol))

    def state(self, symbol: str | None) -> Mapping[str, object]:
        if symbol is not None and symbol != self._symbol:
            raise ValueError("SDK 不能跨品种读取 state")
        return dict(self._worker.states.get((self._symbol, self._rule_id), {}))

    def set_phase(self, value: str, symbol: str) -> None:
        if symbol != self._symbol:
            raise ValueError("SDK 不能跨品种写 phase")
        self._worker.states.setdefault((self._symbol, self._rule_id), {})["phase"] = value

    def set_reason(self, value: str, symbol: str) -> None:
        if symbol != self._symbol:
            raise ValueError("SDK 不能跨品种写 reason")
        self._worker.states.setdefault((self._symbol, self._rule_id), {})["reason"] = value

    def log(self, message: str, level: str = "INFO") -> None:
        self._worker.logs.append((str(level), str(message)[:2000]))

    def save_state(self, state: Mapping[str, object]) -> None:
        self._worker.states[(self._symbol, self._rule_id)] = dict(state)

    @property
    def equity(self) -> Decimal:
        return Decimal(str(self._context.get("equity") or "0"))

    @property
    def available_margin(self) -> Decimal:
        return Decimal(str(self._context.get("available_margin") or "0"))


class LiveCodeWorker:
    """单实例 CODE worker 的可测试实现；main() 只做 stdin/stdout 协议包装。"""

    def __init__(self, init: Mapping[str, object]) -> None:
        self.instance_id = str(init.get("instance_id") or "")
        code = init.get("code")
        if not isinstance(code, str) or not code.strip():
            raise ValueError("CODE 沙箱缺少策略源码")
        raw_entrypoints = init.get("entrypoints")
        if not isinstance(raw_entrypoints, dict) or not raw_entrypoints:
            raise ValueError("CODE 沙箱缺少 code.entrypoints")
        self.entrypoints: dict[str, str] = {str(key): str(value) for key, value in raw_entrypoints.items()}
        # 保存与父进程一致的双重校验（静态 + 入口存在）。
        validate_strategy_code(code)
        self.instances: dict[str, Strategy] = load_code_entrypoints(code, self.entrypoints)
        raw_params = init.get("params")
        self.params: dict[str, object] = dict(raw_params) if isinstance(raw_params, dict) else {}
        raw_symbols = init.get("symbols")
        self.symbols = [str(item) for item in raw_symbols] if isinstance(raw_symbols, list) else []
        raw_universe = init.get("universe")
        if isinstance(raw_universe, Mapping):
            self.membership = MembershipView.from_payload(raw_universe, fallback_active=self.symbols)
        else:
            self.membership = _static_membership(self.symbols)
        raw_instruments = init.get("instruments")
        if isinstance(raw_instruments, Mapping):
            parsed_instruments: dict[str, InstrumentView] = {}
            for symbol, payload in raw_instruments.items():
                if not isinstance(payload, Mapping):
                    continue
                try:
                    parsed_instruments[str(symbol)] = InstrumentView.from_payload(payload)
                except (KeyError, TypeError, ValueError):
                    continue
            self.instruments = parsed_instruments
        else:
            self.instruments = _static_instruments(self.symbols)
        raw_tfs = init.get("evaluation_timeframes")
        self.evaluation_timeframes = [str(item) for item in raw_tfs] if isinstance(raw_tfs, list) else []
        self.states: dict[tuple[str, str], dict[str, object]] = {}
        raw_state = init.get("state")
        if isinstance(raw_state, dict):
            for key, value in raw_state.items():
                if not isinstance(value, dict):
                    continue
                symbol, _, rule_id = str(key).partition("|")
                if symbol and rule_id:
                    self.states[(symbol, rule_id)] = dict(value)
        self.started: set[tuple[str, str]] = set()
        self.closed: dict[tuple[str, int], list[Bar]] = {}
        self.indicator_states: dict[tuple[str, str, str, tuple[tuple[str, str], ...]], dict[str, object]] = {}
        self.indicator_prev: dict[tuple[str, str, str, tuple[tuple[str, str], ...]], Decimal] = {}
        self.indicator_cache: dict[tuple[str, str, str, tuple[tuple[str, str], ...]], IndicatorValue] = {}
        self.logs: list[tuple[str, str]] = []
        history = init.get("history")
        if isinstance(history, list):
            for item in history:
                if not isinstance(item, dict):
                    continue
                symbol = str(item.get("symbol") or "")
                timeframe = str(item.get("timeframe") or "")
                if not symbol or timeframe not in self.evaluation_timeframes:
                    continue
                minutes = timeframe_minutes(timeframe)
                target = self.closed.setdefault((symbol, minutes), [])
                for raw in item.get("bars") or []:
                    if isinstance(raw, dict):
                        target.append(bar_from_payload(raw))

    def _append_bar(self, symbol: str, bar: DomainBar) -> None:
        target = self.closed.setdefault((symbol, bar.interval_minutes), [])
        if target and bar.ts <= target[-1].ts:
            return
        target.append(bar)

    def handle_bar(self, message: Mapping[str, object]) -> dict[str, object]:
        rule_id = str(message.get("rule_id") or "")
        symbol = str(message.get("symbol") or "")
        raw_bar = message.get("bar")
        raw_context = message.get("context")
        context = dict(raw_context) if isinstance(raw_context, dict) else {}
        if rule_id not in self.entrypoints:
            return _result(rule_id, symbol, error=f"未知 rule_id {rule_id!r}")
        if symbol not in self.symbols:
            return _result(rule_id, symbol, error=f"品种 {symbol!r} 不在 PLAN universe")
        if not isinstance(raw_bar, dict):
            return _result(rule_id, symbol, error="缺少 bar payload")
        try:
            bar = bar_from_payload(raw_bar)
        except (KeyError, TypeError, ValueError) as exc:
            return _result(rule_id, symbol, error=f"bar payload 非法：{exc}")
        self._append_bar(symbol, bar)
        state = self.states.setdefault((symbol, rule_id), {})
        ctx = CodeContext(
            runtime=_WorkerAccess(self, symbol, rule_id, context),
            bar=bar,
            params=self.params,
            state=state,
            recovering=bool(context.get("recovering", False)),
            now=datetime.now(),
        )
        private_access = False
        error: str | None = None
        try:
            entrypoint = self.instances[rule_id]
            if (symbol, rule_id) not in self.started:
                self.started.add((symbol, rule_id))
                entrypoint.on_start(ctx)
            entrypoint.on_bar(ctx, bar)
        except SdkPrivateAccessError as exc:
            private_access = True
            error = str(exc)
        except Exception as exc:  # noqa: BLE001 - 用户代码异常只影响本 (symbol,rule)
            error = f"{type(exc).__name__}: {exc}"
        logs = self.drain_logs()
        actions = [_action_payload(action) for action in ctx.actions]
        state = self.states.get((symbol, rule_id), {})
        return _result(
            rule_id,
            symbol,
            actions=actions if error is None else [],
            logs=logs,
            state=state,
            phase=_text(state.get("phase")),
            reason=_text(state.get("reason")),
            error=error,
            private_access=private_access,
        )

    def handle_stop(self) -> dict[str, object]:
        """停止钩子：对已启动入口调用 ``on_stop``（无新 bar 时用最近 bar）。"""
        errors: list[str] = []
        for symbol, rule_id in sorted(self.started):
            bars: list[Bar] | None = None
            for timeframe in self.evaluation_timeframes:
                candidate = self.closed.get((symbol, timeframe_minutes(timeframe)))
                if candidate and (bars is None or candidate[-1].ts > bars[-1].ts):
                    bars = candidate
            if not bars:
                continue
            ctx = CodeContext(
                runtime=_WorkerAccess(self, symbol, rule_id, {}),
                bar=bars[-1],
                params=self.params,
                state=self.states.get((symbol, rule_id), {}),
                recovering=False,
                now=datetime.now(),
            )
            try:
                self.instances[rule_id].on_stop(ctx)
            except SdkPrivateAccessError as exc:
                errors.append(str(exc))
            except Exception as exc:  # noqa: BLE001 - 停止钩子失败不阻断退出
                errors.append(f"{type(exc).__name__}: {exc}")
        return {"type": "result", "stopped": True, "error": "; ".join(errors) or None}

    def drain_logs(self) -> list[dict[str, str]]:
        """取出用户 stdout/stderr 与 SDK 日志（取后清空，供父进程落库）。"""
        logs = self._drain_user_output()
        pending, self.logs = self.logs, []
        return [
            *logs,
            *[{"level": level, "message": message} for level, message in pending],
        ]

    def _drain_user_output(self) -> list[dict[str, str]]:
        stdout = globals().get("_STDOUT")
        stderr = globals().get("_STDERR")
        out = stdout.drain() if isinstance(stdout, _Capture) else []
        err = stderr.drain() if isinstance(stderr, _Capture) else []
        return [
            *[{"level": level, "message": message} for level, message in out],
            *[{"level": "ERROR", "message": message} for _level, message in err],
        ]


def _text(value: object) -> str | None:
    if value is None:
        return None
    text = str(value)
    return text if text else None


def _action_payload(action: IntentAction) -> dict[str, object]:
    payload: dict[str, object] = {
        "action": action.action,
        "symbol": action.symbol,
        "direction": action.direction,
        "reason": action.reason,
        "lots": action.lots,
        "stop_loss": str(action.stop_loss) if action.stop_loss is not None else None,
        "take_profit": (str(action.take_profit) if action.take_profit is not None else None),
        "intent_id": action.intent_id,
        # R-08：策略更新自身保护单的声明字段；实例/账号/合约由父进程注入。
        "kind": action.kind,
        "trigger_price": (str(action.trigger_price) if action.trigger_price is not None else None),
        "quantity": action.quantity,
        # 参数非法的声明动作仍回传原因，父进程只拒绝该条，不清空整批。
        "error": action.error,
    }
    # B-02 P1：resting LIMIT 字段按需透传；普通 OPEN/CLOSE 的 payload 形状保持
    # 保持原形状，避免改动既有 worker 协议与旧测试；LIVE 父进程会显式拒绝 resting。
    if action.limit_price is not None:
        payload["limit_price"] = str(action.limit_price)
    if action.ttl_bars is not None:
        payload["ttl_bars"] = action.ttl_bars
    if action.client_order_id is not None:
        payload["client_order_id"] = action.client_order_id
    return payload


def _result(
    rule_id: str,
    symbol: str,
    *,
    actions: Sequence[dict[str, object]] | None = None,
    logs: Sequence[dict[str, str]] | None = None,
    state: Mapping[str, object] | None = None,
    phase: str | None = None,
    reason: str | None = None,
    error: str | None = None,
    private_access: bool = False,
) -> dict[str, object]:
    return {
        "type": "result",
        "rule_id": rule_id,
        "symbol": symbol,
        "actions": list(actions or []),
        "logs": list(logs or []),
        "state": json.loads(json.dumps(dict(state or {}), default=str)),
        "phase": phase,
        "reason": reason,
        "error": error,
        "private_access": private_access,
    }


_PROTOCOL: Any = None
_STDOUT: _Capture | None = None
_STDERR: _Capture | None = None


def _send(payload: dict[str, object]) -> None:
    if _PROTOCOL is None:
        raise RuntimeError("沙箱协议尚未初始化（只能由 main() 调用）")
    _PROTOCOL.write(json.dumps(payload, ensure_ascii=False, default=str) + "\n")
    _PROTOCOL.flush()


def _setup_protocol() -> None:
    """必须在用户代码接管 stdout 前复制协议 fd（仅 __main__ 调用）。"""
    global _PROTOCOL, _STDOUT, _STDERR
    _PROTOCOL = os.fdopen(os.dup(1), "w", encoding="utf-8", buffering=1)
    devnull = os.open(os.devnull, os.O_WRONLY)
    os.dup2(devnull, 1)
    os.dup2(devnull, 2)
    _STDOUT = _Capture()
    _STDERR = _Capture()
    sys.stdout = _STDOUT
    sys.stderr = _STDERR


def main() -> None:
    _setup_protocol()
    init_line = sys.stdin.readline()
    if not init_line:
        _send({"type": "error", "error": "缺少 init 消息"})
        return
    try:
        init = json.loads(init_line)
        if not isinstance(init, dict):
            raise ValueError("init 必须是 JSON 对象")
        worker = LiveCodeWorker(init)
    except Exception as exc:  # noqa: BLE001 - 初始化失败返回父进程处理
        _send({"type": "error", "error": f"{type(exc).__name__}: {exc}"})
        return
    _send(
        {
            "type": "ready",
            "instance_id": worker.instance_id,
            "entrypoints": list(worker.entrypoints),
            "logs": worker.drain_logs(),
        }
    )
    for line in sys.stdin:
        try:
            message = json.loads(line)
            if not isinstance(message, dict):
                raise ValueError("消息必须是 JSON 对象")
            kind = message.get("type")
            if kind == "stop":
                _send(worker.handle_stop())
                return
            if kind == "bar":
                _send(worker.handle_bar(message))
            else:
                _send({"type": "error", "error": f"未知消息类型 {kind!r}"})
        except Exception as exc:  # noqa: BLE001 - 单条消息失败不杀 worker
            _send({"type": "error", "error": f"{type(exc).__name__}: {exc}"})
    with contextlib.suppress(Exception):
        sys.stdin.close()


if __name__ == "__main__":
    main()
