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

from ..common.trading_calendar import is_holiday_margin_day
from ..trading.application.strategy.backtest.backtest_service import (
    BacktestJobSpec,
    _run_rolling_job,
    _run_strategy_job,
)
from ..trading.application.strategy.backtest.scan import (
    ScanRequestError,
    execute_scan,
    prepare_scan,
)
from ..trading.domain.service.cost_model import cost_model_from_snapshot

# 沙箱回传失败明细有界：全候选失败时最多前 N 条，其余仅标记截断，
# 防止单条 JSONL 超过父进程响应上限。
_MAX_ERROR_FAILURES = 20


def _scan_error_payload(exc: ScanRequestError) -> dict[str, Any]:
    """把 `ScanRequestError` 转成结构化错误（父进程据此重建同一 code/context）。

    ``status_code``/``code``/``message``/``context`` 原样保留；仅当 ``failures``
    列过长时截断到 ``_MAX_ERROR_FAILURES`` 条并标记 ``failures_truncated``。
    """
    context = dict(exc.context)
    failures = context.get("failures")
    if isinstance(failures, list) and len(failures) > _MAX_ERROR_FAILURES:
        context["failures"] = failures[:_MAX_ERROR_FAILURES]
        context["failures_total"] = len(failures)
        context["failures_truncated"] = True
    return {
        "status_code": int(exc.status_code),
        "code": exc.code,
        "message": exc.message,
        "context": context,
    }


def _send(payload: dict[str, Any]) -> None:
    _PROTOCOL.write(json.dumps(payload, ensure_ascii=False, default=str) + "\n")
    _PROTOCOL.flush()


def _report_payload(report: Any) -> dict[str, Any]:
    return cast(dict[str, Any], report.to_dict(include_equity=True, include_trades=True))


def _cost_model(request: dict[str, Any]) -> Any:
    snapshot = request.get("cost_snapshot")
    # 父进程冻结的纯数据快照；缺失即 fail-closed（BacktestBroker 拒绝旧默认）。
    return (
        cost_model_from_snapshot(snapshot, holiday_margin_day=is_holiday_margin_day)
        if isinstance(snapshot, dict)
        else None
    )


def _run_scan(request: dict[str, Any]) -> dict[str, Any]:
    """CODE 参数扫描：沙箱内循环候选，父进程只接收结果行。"""
    plan, data = prepare_scan(request)
    total = max(len(plan.candidates), 1)
    done = 0

    def _progress(candidate: Any) -> None:
        del candidate
        nonlocal done
        done += 1
        _send({"type": "progress", "pct": min(100, done * 100 // total)})

    result = execute_scan(plan, data, _cost_model(request), on_start=_progress)
    result["strategy_id"] = request.get("strategy_id")
    result["strategy_version"] = request.get("strategy_version")
    return result


def main() -> None:
    raw = json.loads(sys.stdin.readline())
    run_id = str(raw["run_id"])
    is_scan = False
    try:
        request = dict(raw["request"])
        is_scan = bool(request.get("scan"))
        if is_scan:
            _send({"type": "scan_result", "result": _run_scan(request)})
            return
        spec = BacktestJobSpec.from_dict(request)
        spec.validate()
        if spec.universe_policy is not None:
            # auto_turnover CODE：沙箱只读挂载，逐日 artifact 经 JSONL 回传父进程落盘。
            report = _run_rolling_job(
                run_id,
                spec,
                cost_model=_cost_model(request),
                progress_callback=lambda pct: _send({"type": "progress", "pct": int(pct)}),
                cancel_check=lambda: False,
                artifact_sink=lambda payload: _send({"type": "universe_artifact", "payload": payload}),
            )
        else:
            report = _run_strategy_job(
                run_id,
                spec,
                cost_model=_cost_model(request),
                progress_callback=lambda pct: _send({"type": "progress", "pct": int(pct)}),
                cancel_check=lambda: False,
            )
        _send({"type": "report", "report": _report_payload(report)})
    except ScanRequestError as exc:
        # 扫描预检/全部候选失败：回传结构化错误，父进程重建 code/status/context。
        _send(
            {
                "type": "error",
                "error": _scan_error_payload(exc) if is_scan else f"{type(exc).__name__}: {exc}",
            }
        )
    except Exception as exc:  # noqa: BLE001 - 协议兜底：任何异常都回报 error，不让 worker 静默退出
        _send({"type": "error", "error": f"{type(exc).__name__}: {exc}"})


_PROTOCOL = os.fdopen(os.dup(1), "w", encoding="utf-8", buffering=1)
_DEVNULL = os.open(os.devnull, os.O_WRONLY)
os.dup2(_DEVNULL, 1)
os.dup2(_DEVNULL, 2)
sys.stdout = open(os.devnull, "w")  # noqa: SIM115 - 重定向 stdio 的句柄必须随 worker 进程存活，不单独 close
sys.stderr = sys.stdout


if __name__ == "__main__":
    with contextlib.suppress(Exception):
        main()
