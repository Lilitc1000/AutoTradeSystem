"""沙箱内用户策略回测 worker：只读行情数据，无 DB/Redis/网络。

父进程 backtest_worker 负责领取任务、进度/取消和结果落库；本进程只做
确定性回测计算，通过 JSONL stdout 回传 progress/report/error。
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
from typing import Any, cast

from ..trading.application.backtest_service import BacktestJobSpec, _run_strategy_job


def _send(payload: dict[str, Any]) -> None:
    _PROTOCOL.write(json.dumps(payload, ensure_ascii=False, default=str) + "\n")
    _PROTOCOL.flush()


def _report_payload(report: Any) -> dict[str, Any]:
    return cast(dict[str, Any], report.to_dict(include_equity=True, include_trades=True))


def main() -> None:
    raw = json.loads(sys.stdin.readline())
    run_id = str(raw["run_id"])
    try:
        spec = BacktestJobSpec.from_dict(dict(raw["request"]))
        spec.validate()
        report = _run_strategy_job(
            run_id,
            spec,
            progress_callback=lambda pct: _send({"type": "progress", "pct": int(pct)}),
            cancel_check=lambda: False,
        )
        _send({"type": "report", "report": _report_payload(report)})
    except Exception as exc:  # noqa: BLE001 - 父进程落失败状态
        _send({"type": "error", "error": f"{type(exc).__name__}: {exc}"})


_PROTOCOL = os.fdopen(os.dup(1), "w", encoding="utf-8", buffering=1)
_DEVNULL = os.open(os.devnull, os.O_WRONLY)
os.dup2(_DEVNULL, 1)
os.dup2(_DEVNULL, 2)
sys.stdout = open(os.devnull, "w")  # noqa: SIM115 - 生命周期随进程
sys.stderr = sys.stdout


if __name__ == "__main__":
    with contextlib.suppress(Exception):
        main()
