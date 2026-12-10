"""扫描投递编排：成功透传与失败码映射（INV-SCAN-08）。"""

from __future__ import annotations

from typing import Any

import pytest

from futures_trading.trading.application.strategy.backtest import scan_dispatch
from futures_trading.trading.application.strategy.backtest.scan import (
    ScanRequestError,
)
from futures_trading.trading.infrastructure.backtest.scan_client import (
    ScanBusy,
    ScanExecutionFailed,
    ScanProtocol,
    ScanTimeout,
    ScanTooLarge,
    ScanUnavailable,
)

pytestmark = pytest.mark.asyncio

_RAW = {"symbols": ["rb"]}
_COST = {"profiles": []}


class _FakeClient:
    def __init__(self, *, result: dict[str, Any] | None = None, error: Exception | None = None):
        self.result = result or {}
        self.error = error

    async def submit(self, raw: object, cost_snapshot: object) -> dict[str, Any]:
        del raw, cost_snapshot
        if self.error is not None:
            raise self.error
        return self.result


async def test_submit_scan_returns_result() -> None:
    result = {"candidate_count": 1, "results": [{"candidate_index": 0}]}
    assert (
        await scan_dispatch.submit_scan(_RAW, _COST, client=_FakeClient(result=result))
        == result
    )


@pytest.mark.parametrize(
    ("error", "status", "code"),
    [
        (ScanTooLarge("太大"), 413, "SCAN_TOO_LARGE"),
        (ScanBusy("队列满"), 429, "SCAN_BUSY"),
        (ScanTimeout("超时"), 504, "SCAN_TIMEOUT"),
        (ScanProtocol("协议坏"), 503, "SCAN_PROTOCOL_INVALID"),
        (ScanUnavailable("未启动"), 503, "SCAN_UNAVAILABLE"),
    ],
)
async def test_transport_errors_map_to_explicit_status(
    error: Exception, status: int, code: str
) -> None:
    with pytest.raises(ScanRequestError) as exc:
        await scan_dispatch.submit_scan(_RAW, _COST, client=_FakeClient(error=error))
    assert exc.value.status_code == status
    assert exc.value.code == code


async def test_worker_failure_keeps_status_and_failures_context() -> None:
    error = ScanExecutionFailed(
        422,
        "SCAN_ALL_CANDIDATES_FAILED",
        "全部候选失败",
        context={"candidate_count": 2, "failures": [{"candidate_index": 0}]},
    )
    with pytest.raises(ScanRequestError) as exc:
        await scan_dispatch.submit_scan(_RAW, _COST, client=_FakeClient(error=error))
    assert exc.value.status_code == 422
    assert exc.value.code == "SCAN_ALL_CANDIDATES_FAILED"
    assert exc.value.context["failures"] == [{"candidate_index": 0}]


async def test_exec_timeout_from_worker_maps_to_504() -> None:
    error = ScanExecutionFailed(504, "SCAN_EXEC_TIMEOUT", "扫描执行超时")
    with pytest.raises(ScanRequestError) as exc:
        await scan_dispatch.submit_scan(_RAW, _COST, client=_FakeClient(error=error))
    assert exc.value.status_code == 504
    assert exc.value.code == "SCAN_EXEC_TIMEOUT"


async def test_unexpected_error_is_fail_closed_503() -> None:
    with pytest.raises(ScanRequestError) as exc:
        await scan_dispatch.submit_scan(
            _RAW, _COST, client=_FakeClient(error=RuntimeError("boom"))
        )
    assert exc.value.status_code == 503
    assert exc.value.code == "SCAN_UNAVAILABLE"


async def test_default_client_factory_is_used(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    async def _submit(self: object, raw: object, cost_snapshot: object) -> dict[str, Any]:
        del self
        captured["raw"] = raw
        captured["cost"] = cost_snapshot
        return {"ok": True}

    monkeypatch.setattr(_FakeClient, "submit", _submit)
    monkeypatch.setattr(
        scan_dispatch, "default_scan_client", lambda: _FakeClient()
    )
    assert await scan_dispatch.submit_scan(_RAW, _COST) == {"ok": True}
    assert captured["raw"] == _RAW
