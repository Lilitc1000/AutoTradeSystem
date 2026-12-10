"""回测参数扫描跨进程协议（API ↔ backtest_worker）。

本模块是**纯协议**（同 ``platform/validation_protocol.py`` 定位）：只依赖标准库，
定义：

- Redis key 命名（``{prefix}:backtest:scan:{jobs,req,resp}``；worker 心跳沿用
  ``{prefix}:proc:backtest_worker:hb``）；
- 请求/响应 dataclass 与 JSON 编解码；
- ``schema_version``、TTL、大小/队列/并发上限等常量。

禁止在本模块 import application/infrastructure/DB/Redis；API client、worker、
测试共用同一份协议，避免字段漂移。请求/响应都做大小与结构校验，任何异常由
调用方 fail-closed（API 503/504/413/429，worker 写错误响应），不得把缺字段/
半截 JSON 当作成功结果。请求只承载 ``raw + cost_snapshot``（实施例）：不传入
DB/Redis/CTP 凭证，沙箱凭证边界由 ``build_sandbox_command`` 保证。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

# 协议版本：API 与 worker 必须一致；不匹配一律 fail-closed（503）。
SCHEMA_VERSION = 1

# 请求 TTL 必须覆盖「排队 + 执行」全窗口：等待预算 330s、执行预算 300s。
# 响应 TTL 只需等 API 取走；取走后主动删除，TTL 仅兜底。
REQUEST_TTL_SECONDS = 1200
RESPONSE_TTL_SECONDS = 300

# 传输有界（INV-SCAN-03）：单条消息上限、队列长度、全局并发（共享沙箱槽）。
MAX_REQUEST_BYTES = 1024 * 1024
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_QUEUE_LENGTH = 8
SCAN_CONCURRENCY = 1

JOBS_SUFFIX = "backtest:scan:jobs"
REQUEST_SUFFIX = "backtest:scan:req"
RESPONSE_SUFFIX = "backtest:scan:resp"
WORKER_HEARTBEAT_SUFFIX = "proc:backtest_worker:hb"


class BacktestScanProtocolError(Exception):
    """请求/响应不满足协议（版本/结构/大小/request_id 不一致）。"""

    code = "SCAN_PROTOCOL_INVALID"


def jobs_key(prefix: str) -> str:
    return f"{prefix}:{JOBS_SUFFIX}"


def request_key(prefix: str, request_id: str) -> str:
    return f"{prefix}:{REQUEST_SUFFIX}:{request_id}"


def response_key(prefix: str, request_id: str) -> str:
    return f"{prefix}:{RESPONSE_SUFFIX}:{request_id}"


def worker_heartbeat_key(prefix: str) -> str:
    return f"{prefix}:{WORKER_HEARTBEAT_SUFFIX}"


def _json_dumps(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _raw_size(raw: str | bytes) -> int:
    return len(raw.encode("utf-8")) if isinstance(raw, str) else len(raw)


def _ensure_size(raw: str | bytes, max_bytes: int, what: str) -> None:
    size = _raw_size(raw)
    if size > max_bytes:
        raise BacktestScanProtocolError(f"{what}超过 {max_bytes} 字节上限（实际 {size}）")


def _as_mapping(raw: str | bytes) -> dict[str, Any]:
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise BacktestScanProtocolError("协议消息不是合法 JSON") from exc
    if not isinstance(payload, dict):
        raise BacktestScanProtocolError("协议消息必须是 JSON 对象")
    return payload


def _require_mapping(value: Any, name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise BacktestScanProtocolError(f"{name} 必须是 JSON 对象")
    return value


@dataclass(frozen=True)
class ScanJobRequest:
    """一次参数扫描的完整执行快照（worker 不读 DB）。

    ``raw`` 是 API 侧已完成预检/规范化的扫描请求，``cost_snapshot`` 是成本模型
    纯数据快照；worker 直接交给 ``run_sandboxed_scan``，不自行补默认值。
    """

    request_id: str
    raw: dict[str, Any]
    cost_snapshot: dict[str, Any]
    schema_version: int = SCHEMA_VERSION

    def to_payload(self) -> dict[str, Any]:
        return {
            "schema_version": int(self.schema_version),
            "request_id": self.request_id,
            "raw": self.raw,
            "cost_snapshot": self.cost_snapshot,
        }

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> ScanJobRequest:
        version = payload.get("schema_version")
        if version != SCHEMA_VERSION:
            raise BacktestScanProtocolError(
                f"协议 schema_version 不匹配（期望 {SCHEMA_VERSION}，实际 {version!r}）"
            )
        request_id = payload.get("request_id")
        if not isinstance(request_id, str) or not request_id.strip():
            raise BacktestScanProtocolError("request_id 缺失或非法")
        return cls(
            request_id=request_id,
            raw=_require_mapping(payload.get("raw"), "raw"),
            cost_snapshot=_require_mapping(
                payload.get("cost_snapshot"), "cost_snapshot"
            ),
            schema_version=version,
        )


@dataclass(frozen=True)
class ScanJobResponse:
    """worker 回传：``result`` 为扫描成功响应（与 ``build_scan_response`` 同结构），
    ``error`` 为 worker 级失败 ``{status_code, code, message, context}``。

    ``status_code`` 由 worker 给出，API client 据此映射 422/503/504，不静默降级。
    """

    request_id: str
    ok: bool
    result: dict[str, Any] | None = None
    error: dict[str, Any] | None = None
    schema_version: int = SCHEMA_VERSION

    def to_payload(self) -> dict[str, Any]:
        return {
            "schema_version": int(self.schema_version),
            "request_id": self.request_id,
            "ok": self.ok,
            "result": self.result,
            "error": self.error,
        }

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> ScanJobResponse:
        version = payload.get("schema_version")
        if version != SCHEMA_VERSION:
            raise BacktestScanProtocolError(
                f"响应 schema_version 不匹配（期望 {SCHEMA_VERSION}，实际 {version!r}）"
            )
        request_id = payload.get("request_id")
        if not isinstance(request_id, str) or not request_id.strip():
            raise BacktestScanProtocolError("响应 request_id 缺失或非法")
        ok = payload.get("ok")
        if not isinstance(ok, bool):
            raise BacktestScanProtocolError("响应 ok 必须是布尔值")
        result = payload.get("result")
        error = payload.get("error")
        if result is not None and not isinstance(result, dict):
            raise BacktestScanProtocolError("响应 result 必须是对象或 null")
        if error is not None and not isinstance(error, dict):
            raise BacktestScanProtocolError("响应 error 必须是对象或 null")
        if ok and result is None:
            raise BacktestScanProtocolError("成功响应必须包含 result")
        if not ok and error is None:
            raise BacktestScanProtocolError("失败响应必须包含 error")
        return cls(
            request_id=request_id,
            ok=ok,
            result=result,
            error=error,
            schema_version=version,
        )


def encode_request(
    request: ScanJobRequest, *, max_bytes: int = MAX_REQUEST_BYTES
) -> str:
    raw = _json_dumps(request.to_payload())
    _ensure_size(raw, max_bytes, "扫描请求")
    return raw


def decode_request(
    raw: str | bytes, *, max_bytes: int = MAX_REQUEST_BYTES
) -> ScanJobRequest:
    _ensure_size(raw, max_bytes, "扫描请求")
    return ScanJobRequest.from_payload(_as_mapping(raw))


def encode_response(
    response: ScanJobResponse, *, max_bytes: int = MAX_RESPONSE_BYTES
) -> str:
    raw = _json_dumps(response.to_payload())
    _ensure_size(raw, max_bytes, "扫描响应")
    return raw


def decode_response(
    raw: str | bytes,
    *,
    request_id: str | None = None,
    max_bytes: int = MAX_RESPONSE_BYTES,
) -> ScanJobResponse:
    _ensure_size(raw, max_bytes, "扫描响应")
    response = ScanJobResponse.from_payload(_as_mapping(raw))
    if request_id is not None and response.request_id != request_id:
        raise BacktestScanProtocolError("响应 request_id 与请求不一致")
    return response


__all__ = [
    "BacktestScanProtocolError",
    "JOBS_SUFFIX",
    "MAX_QUEUE_LENGTH",
    "MAX_REQUEST_BYTES",
    "MAX_RESPONSE_BYTES",
    "REQUEST_SUFFIX",
    "REQUEST_TTL_SECONDS",
    "RESPONSE_SUFFIX",
    "RESPONSE_TTL_SECONDS",
    "SCAN_CONCURRENCY",
    "SCHEMA_VERSION",
    "ScanJobRequest",
    "ScanJobResponse",
    "WORKER_HEARTBEAT_SUFFIX",
    "decode_request",
    "decode_response",
    "encode_request",
    "encode_response",
    "jobs_key",
    "request_key",
    "response_key",
    "worker_heartbeat_key",
]
