"""回测扫描跨进程协议：编解码/版本/大小/字段白名单（INV-SCAN-04/07）。"""

from __future__ import annotations

import json

import pytest

from futures_trading.platform.backtest_scan_protocol import (
    SCHEMA_VERSION,
    BacktestScanProtocolError,
    ScanJobRequest,
    ScanJobResponse,
    decode_request,
    decode_response,
    encode_request,
    encode_response,
    jobs_key,
    request_key,
    response_key,
    worker_heartbeat_key,
)

_RAW = {
    "symbols": ["rb"],
    "signal_intervals": ["day"],
    "execution_interval": "day",
    "strategy_code": "class Demo:\n    pass\n",
    "grid": {"fast_window": [5, 10]},
}
_COST = {"profiles": [{"symbol": "rb", "commission": "1"}]}


def test_keys_share_backtest_scan_namespace() -> None:
    assert jobs_key("autotrade") == "autotrade:backtest:scan:jobs"
    assert request_key("autotrade", "r1") == "autotrade:backtest:scan:req:r1"
    assert response_key("autotrade", "r1") == "autotrade:backtest:scan:resp:r1"
    assert worker_heartbeat_key("autotrade") == "autotrade:proc:backtest_worker:hb"


def test_request_roundtrip_preserves_raw_and_cost_snapshot() -> None:
    request = ScanJobRequest(request_id="r1", raw=_RAW, cost_snapshot=_COST)
    decoded = decode_request(encode_request(request))
    assert decoded == request


def test_request_payload_only_carries_raw_and_cost_snapshot() -> None:
    payload = ScanJobRequest(
        request_id="r1", raw=_RAW, cost_snapshot=_COST
    ).to_payload()
    assert set(payload) == {"schema_version", "request_id", "raw", "cost_snapshot"}
    dumped = json.dumps(payload)
    for secret_key in ("DATABASE_URL", "REDIS_URL", "CTP_", "PASSWORD", "AUTH_CODE"):
        assert secret_key not in dumped


def test_request_rejects_schema_version_mismatch() -> None:
    payload = ScanJobRequest(
        request_id="r1", raw=_RAW, cost_snapshot=_COST
    ).to_payload()
    payload["schema_version"] = SCHEMA_VERSION + 1
    with pytest.raises(BacktestScanProtocolError, match="schema_version"):
        ScanJobRequest.from_payload(payload)


def test_decode_request_rejects_non_object() -> None:
    with pytest.raises(BacktestScanProtocolError, match="JSON 对象"):
        decode_request(json.dumps([1, 2, 3]))


def test_decode_request_rejects_missing_raw() -> None:
    payload = {"schema_version": SCHEMA_VERSION, "request_id": "r1"}
    with pytest.raises(BacktestScanProtocolError, match="raw"):
        decode_request(json.dumps(payload))


def test_encode_request_rejects_oversize() -> None:
    request = ScanJobRequest(
        request_id="r1",
        raw={"blob": "x" * 4096},
        cost_snapshot=_COST,
    )
    with pytest.raises(BacktestScanProtocolError, match="字节上限"):
        encode_request(request, max_bytes=256)


def test_response_roundtrip_result() -> None:
    response = ScanJobResponse(
        request_id="r1", ok=True, result={"candidate_count": 1}
    )
    assert decode_response(encode_response(response)) == response


def test_response_roundtrip_error() -> None:
    response = ScanJobResponse(
        request_id="r1",
        ok=False,
        error={
            "status_code": 422,
            "code": "SCAN_ALL_CANDIDATES_FAILED",
            "message": "全部失败",
            "context": {"failures": [{"candidate_index": 0}]},
        },
    )
    assert decode_response(encode_response(response)) == response


def test_response_requires_error_when_not_ok() -> None:
    with pytest.raises(BacktestScanProtocolError, match="error"):
        decode_response(
            json.dumps(
                {
                    "schema_version": SCHEMA_VERSION,
                    "request_id": "r1",
                    "ok": False,
                }
            )
        )


def test_response_request_id_mismatch_is_rejected() -> None:
    raw = encode_response(ScanJobResponse(request_id="r1", ok=True, result={}))
    with pytest.raises(BacktestScanProtocolError, match="request_id"):
        decode_response(raw, request_id="other")


def test_response_schema_version_mismatch_is_rejected() -> None:
    raw = json.dumps(
        {
            "schema_version": SCHEMA_VERSION + 1,
            "request_id": "r1",
            "ok": True,
            "result": {},
        }
    )
    with pytest.raises(BacktestScanProtocolError, match="schema_version"):
        decode_response(raw)
