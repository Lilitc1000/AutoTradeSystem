"""沙箱内策略 worker：单实例、无 DB/Redis/CTP 凭证，JSONL stdin/stdout。

协议（stdin → 父 supervisor）：
- init: 代码/参数/订阅/持仓/历史 bars
- bar: 实时 bar
- fill: 成交回报
- stop: 优雅退出

输出：
- ready / event: orders、logs、outcomes、state、last_bar_ts、daily_pnl、
  pending_ops（PENDING create/transition，父进程先落库后 publish）
- error: 初始化或运行异常

init 额外字段：pending（父进程从 DB 加载的 ACTIVE PENDING 镜像）与
gap_limits（品种级跳空阈值）。沙箱无 DB，PENDING 的权威状态由父进程写。

用户 print 会被捕获成日志；真实 fd1 只供协议，避免用户输出破坏 JSONL。
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
from decimal import Decimal
from typing import Any

from ..sandbox_protocol import FillOrder, bar_from_payload
from ..trading.application.dtos import Bar
from ..trading.application.strategy_runtime import HISTORY_LIMIT, StrategyRuntime
from ..trading.infrastructure.messaging.bus_order_port import command_to_payload


class _Capture(io.TextIOBase):
    """捕获用户 print；限制单事件输出量，防止日志把管道打爆。"""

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

    def drain(self) -> list[str]:
        if self._buffer:
            self._push(self._buffer)
            self._buffer = ""
        lines, self._lines = self._lines, []
        if self._truncated:
            lines.append("[sandbox] 用户输出过多，后续已截断")
            self._truncated = False
        return lines

    def _push(self, line: str) -> None:
        if len(self._lines) >= 100:
            self._truncated = True
            return
        self._lines.append(line[:2000])


def _jsonable(value: Any) -> Any:
    return json.loads(json.dumps(value, default=str))


def _send(payload: dict[str, Any]) -> None:
    _PROTOCOL.write(json.dumps(payload, ensure_ascii=False, default=str) + "\n")
    _PROTOCOL.flush()


def _outcome_payload(outcome: Any) -> dict[str, Any]:
    return {
        "instance_id": outcome.signal.instance_id,
        "symbol": outcome.signal.symbol,
        "direction": str(outcome.signal.direction),
        "status": outcome.status,
        "reason": outcome.reason,
        "lots": outcome.lots,
        "binding_layer": outcome.binding_layer,
        "order_id": outcome.order_id,
        "atr_source": outcome.atr_source,
        "ts": outcome.signal.ts.isoformat(),
    }


def _drain_user_output(runtime: StrategyRuntime, out: _Capture, err: _Capture) -> None:
    for line in out.drain():
        runtime.log(line, "INFO")
    for line in err.drain():
        runtime.log(line, "ERROR")


def _event(runtime: StrategyRuntime, outcomes: list[Any], kind: str = "event") -> None:
    _drain_user_output(runtime, _STDOUT, _STDERR)
    logs = [
        {"level": level, "message": message, "ts": ts.isoformat()}
        for level, message, ts in runtime.pop_logs()
    ]
    _send(
        {
            "type": kind,
            "orders": [command_to_payload(command) for command in runtime.drain_orders()],
            "logs": logs,
            "outcomes": [_outcome_payload(outcome) for outcome in outcomes],
            # F-82：水位随 state 持久化；用户 state 覆盖不影响保留键。
            "state": _jsonable(runtime.export_state()),
            "observations": runtime.drain_observations(),
            "pending_ops": runtime.drain_pending_ops(),
            "last_bar_ts": runtime.last_bar_ts.isoformat() if runtime.last_bar_ts else None,
            "daily_pnl": str(runtime.instance.daily_pnl),
        }
    )


def _fail(exc: BaseException) -> None:
    _send({"type": "error", "error": f"{type(exc).__name__}: {exc}"})


def main() -> None:
    init_line = sys.stdin.readline()
    if not init_line:
        _fail(RuntimeError("缺少 init 消息"))
        return
    init = json.loads(init_line)
    runtime: StrategyRuntime | None = None
    try:
        runtime = StrategyRuntime(
            instance_id=str(init["instance_id"]),
            strategy_code=str(init.get("strategy_code", "")),
            params=dict(init.get("params") or {}),
            subscriptions=list(init.get("subscriptions") or []),
            mode=str(init.get("mode", "SIM")),
            capital_slice=Decimal(str(init.get("capital_slice", "1000000"))),
            slice_peak=Decimal(str(init.get("slice_peak", "1000000"))),
            daily_pnl=Decimal(str(init.get("daily_pnl", "0"))),
            state=dict(init.get("state") or {}),
            recovering=bool(init.get("recovering", False)),
            pending=list(init.get("pending") or []),
            gap_limits=dict(init.get("gap_limits") or {}),
            runtime_account_id=(
                int(init["account_id"]) if init.get("account_id") is not None else None
            ),
            draining=bool(init.get("draining", False)),
        )
        bars: dict[tuple[str, int], list[Bar]] = {}
        for item in init.get("bars") or []:
            symbol = str(item.get("symbol", ""))
            interval = str(item.get("interval", ""))
            if not symbol or not interval:
                continue
            minutes = int(item.get("interval_minutes") or _minutes(interval))
            bars[(symbol, minutes)] = [
                bar_from_payload(raw) for raw in (item.get("bars") or [])[-HISTORY_LIMIT:]
            ]
        runtime.preload(bars)
        runtime.restore_positions(init.get("positions") or [])
        if bool(init.get("recovering", False)):
            outcomes = runtime.recover()
        else:
            runtime.start()
            outcomes = []
        _drain_user_output(runtime, _STDOUT, _STDERR)
        logs = [
            {"level": level, "message": message, "ts": ts.isoformat()}
            for level, message, ts in runtime.pop_logs()
        ]
        _send(
            {
                "type": "ready",
                "orders": [command_to_payload(command) for command in runtime.drain_orders()],
                "logs": logs,
                "outcomes": [_outcome_payload(outcome) for outcome in outcomes],
                "state": _jsonable(runtime.export_state()),
                "observations": runtime.drain_observations(),
                "pending_ops": runtime.drain_pending_ops(),
                "last_bar_ts": runtime.last_bar_ts.isoformat() if runtime.last_bar_ts else None,
                "daily_pnl": str(runtime.instance.daily_pnl),
            }
        )
        for line in sys.stdin:
            message = json.loads(line)
            kind = message.get("type")
            if kind == "stop":
                runtime.stop()
                _event(runtime, [])
                return
            if kind == "bar":
                outcomes = runtime.on_bar(bar_from_payload(dict(message["payload"])))
                _event(runtime, outcomes)
            elif kind == "fill":
                runtime.apply_fill(FillOrder(dict(message["payload"])))
                _event(runtime, [])
    except Exception as exc:  # noqa: BLE001 - 转给父进程做恢复
        _fail(exc)
        if runtime is not None:
            _drain_user_output(runtime, _STDOUT, _STDERR)
            with contextlib.suppress(Exception):
                _event(runtime, [])
    finally:
        with contextlib.suppress(Exception):
            sys.stdin.close()


def _minutes(interval: str) -> int:
    if interval == "day":
        return 1440
    if interval.endswith("h"):
        return int(interval[:-1]) * 60
    return int(interval.removesuffix("m"))


# 协议 fd 必须在用户代码接管 stdout 前复制；用户 print 进 capture，真实 fd1 只走协议。
_PROTOCOL = os.fdopen(os.dup(1), "w", encoding="utf-8", buffering=1)
_DEVNULL = os.open(os.devnull, os.O_WRONLY)
os.dup2(_DEVNULL, 1)
os.dup2(_DEVNULL, 2)
_STDOUT = _Capture()
_STDERR = _Capture()
sys.stdout = _STDOUT
sys.stderr = _STDERR


if __name__ == "__main__":
    main()
