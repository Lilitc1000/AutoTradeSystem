"""策略 dry-run 跨进程协议（API ↔ strategy_validation worker）。

本模块是**纯协议**（同 ``platform/sandbox_protocol.py`` 定位）：只依赖标准库，定义：

- Redis key 命名（``{prefix}:validation:*``，worker 心跳沿用
  ``{prefix}:proc:strategy_validation:hb``）；
- 请求/响应 dataclass 与 JSON 编解码；
- ``schema_version``、TTL、大小/队列/并发上限等常量。

禁止在本模块 import application/infrastructure/DB/Redis；API、client、worker、
测试共用同一份协议，避免字段漂移。请求/响应都做大小与结构校验，任何异常由
调用方 fail-closed（API 503/504/413，worker 写错误响应），不得把缺字段/半截
JSON 当作 PASS。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

# 协议版本：API 与 worker 必须一致；不匹配一律 fail-closed（503）。
SCHEMA_VERSION = 1

# 请求/响应 key 短 TTL（设计 §6.2）；处理完由 worker/API 主动删除，TTL 只兜底。
REQUEST_TTL_SECONDS = 60
RESPONSE_TTL_SECONDS = 90

# 传输有界（设计 §5.5/INV-B2-22）：单条消息上限、队列长度、全局并发。
MAX_REQUEST_BYTES = 512 * 1024
MAX_RESPONSE_BYTES = 512 * 1024
MAX_QUEUE_LENGTH = 16
DEFAULT_CONCURRENCY = 2

SAMPLE_PROFILES: tuple[str, ...] = ("default", "minimal")

JOBS_SUFFIX = "validation:jobs"
PROCESSING_SUFFIX = "validation:processing"
REQUEST_SUFFIX = "validation:req"
RESPONSE_SUFFIX = "validation:resp"
WORKER_HEARTBEAT_SUFFIX = "proc:strategy_validation:hb"


class ValidationProtocolError(Exception):
    """请求/响应不满足协议（版本/结构/大小/request_id 不一致）。"""

    code = "VALIDATION_PROTOCOL_INVALID"


def jobs_key(prefix: str) -> str:
    return f"{prefix}:{JOBS_SUFFIX}"


def processing_key(prefix: str) -> str:
    return f"{prefix}:{PROCESSING_SUFFIX}"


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
        raise ValidationProtocolError(f"{what}超过 {max_bytes} 字节上限（实际 {size}）")


def _as_mapping(raw: str | bytes) -> dict[str, Any]:
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise ValidationProtocolError("协议消息不是合法 JSON") from exc
    if not isinstance(payload, dict):
        raise ValidationProtocolError("协议消息必须是 JSON 对象")
    return payload


def _optional_dict(value: Any, name: str) -> dict[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValidationProtocolError(f"{name} 必须是 JSON 对象或 null")
    return value


@dataclass(frozen=True)
class ValidationRequest:
    """一次 dry-run 的完整请求快照（不含 strategy_id/版本号，worker 不读 DB）。"""

    request_id: str
    kind: str
    instance_id: str = "dry-run"
    plan: dict[str, Any] | None = None
    ir: dict[str, Any] | None = None
    source_code: str | None = None
    code_entrypoints: dict[str, str] | None = None
    params_schema: dict[str, Any] | None = None
    params: dict[str, Any] | None = None
    runtime_config: dict[str, Any] | None = None
    expected_plan_hash: str | None = None
    expected_compiled_hash: str | None = None
    expected_code_hash: str | None = None
    account_id: int | None = None
    initial_capital: str = "1000000"
    risk_per_trade_pct: str = "0.01"
    sample_profile: str = "default"
    schema_version: int = SCHEMA_VERSION

    def to_payload(self) -> dict[str, Any]:
        return {
            "schema_version": int(self.schema_version),
            "request_id": self.request_id,
            "kind": self.kind,
            "instance_id": self.instance_id,
            "plan": self.plan,
            "ir": self.ir,
            "source_code": self.source_code,
            "code_entrypoints": self.code_entrypoints,
            "params_schema": self.params_schema,
            "params": self.params,
            "runtime_config": self.runtime_config,
            "expected_plan_hash": self.expected_plan_hash,
            "expected_compiled_hash": self.expected_compiled_hash,
            "expected_code_hash": self.expected_code_hash,
            "account_id": self.account_id,
            "initial_capital": self.initial_capital,
            "risk_per_trade_pct": self.risk_per_trade_pct,
            "sample_profile": self.sample_profile,
        }

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> ValidationRequest:
        version = payload.get("schema_version")
        if version != SCHEMA_VERSION:
            raise ValidationProtocolError(
                f"协议 schema_version 不匹配（期望 {SCHEMA_VERSION}，实际 {version!r}）"
            )
        request_id = payload.get("request_id")
        if not isinstance(request_id, str) or not request_id.strip():
            raise ValidationProtocolError("request_id 缺失或非法")
        kind = payload.get("kind")
        if not isinstance(kind, str) or not kind.strip():
            raise ValidationProtocolError("kind 缺失或非法")
        instance_id = payload.get("instance_id", "dry-run")
        if not isinstance(instance_id, str) or not instance_id:
            raise ValidationProtocolError("instance_id 缺失或非法")
        sample_profile = payload.get("sample_profile", "default")
        if sample_profile not in SAMPLE_PROFILES:
            raise ValidationProtocolError(
                f"sample_profile 非法（只允许 {', '.join(SAMPLE_PROFILES)}）"
            )
        source_code = payload.get("source_code")
        if source_code is not None and not isinstance(source_code, str):
            raise ValidationProtocolError("source_code 必须是字符串或 null")
        entrypoints = payload.get("code_entrypoints")
        if entrypoints is not None:
            if not isinstance(entrypoints, dict) or not all(
                isinstance(key, str) and isinstance(value, str)
                for key, value in entrypoints.items()
            ):
                raise ValidationProtocolError("code_entrypoints 必须是字符串映射")
            entrypoints = {str(key): str(value) for key, value in entrypoints.items()}
        account_id = payload.get("account_id")
        if account_id is not None and not isinstance(account_id, int):
            raise ValidationProtocolError("account_id 必须是整数或 null")
        for name in ("expected_plan_hash", "expected_compiled_hash", "expected_code_hash"):
            value = payload.get(name)
            if value is not None and not isinstance(value, str):
                raise ValidationProtocolError(f"{name} 必须是字符串或 null")
        initial_capital = payload.get("initial_capital", "1000000")
        risk_per_trade_pct = payload.get("risk_per_trade_pct", "0.01")
        if not isinstance(initial_capital, str) or not isinstance(
            risk_per_trade_pct, str
        ):
            raise ValidationProtocolError("资金/风险参数必须序列化为字符串")
        return cls(
            request_id=request_id,
            kind=kind,
            instance_id=instance_id,
            plan=_optional_dict(payload.get("plan"), "plan"),
            ir=_optional_dict(payload.get("ir"), "ir"),
            source_code=source_code,
            code_entrypoints=entrypoints,
            params_schema=_optional_dict(payload.get("params_schema"), "params_schema"),
            params=_optional_dict(payload.get("params"), "params"),
            runtime_config=_optional_dict(payload.get("runtime_config"), "runtime_config"),
            expected_plan_hash=payload.get("expected_plan_hash"),
            expected_compiled_hash=payload.get("expected_compiled_hash"),
            expected_code_hash=payload.get("expected_code_hash"),
            account_id=account_id,
            initial_capital=initial_capital,
            risk_per_trade_pct=risk_per_trade_pct,
            sample_profile=sample_profile,
            schema_version=version,
        )


@dataclass(frozen=True)
class ValidationResponse:
    """worker 回传：``result`` 为 dry-run 结构化结果，``error`` 为 worker 级失败。"""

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
    def from_payload(cls, payload: dict[str, Any]) -> ValidationResponse:
        version = payload.get("schema_version")
        if version != SCHEMA_VERSION:
            raise ValidationProtocolError(
                f"响应 schema_version 不匹配（期望 {SCHEMA_VERSION}，实际 {version!r}）"
            )
        request_id = payload.get("request_id")
        if not isinstance(request_id, str) or not request_id.strip():
            raise ValidationProtocolError("响应 request_id 缺失或非法")
        ok = payload.get("ok")
        if not isinstance(ok, bool):
            raise ValidationProtocolError("响应 ok 必须是布尔值")
        result = payload.get("result")
        error = payload.get("error")
        if result is not None and not isinstance(result, dict):
            raise ValidationProtocolError("响应 result 必须是对象或 null")
        if error is not None and not isinstance(error, dict):
            raise ValidationProtocolError("响应 error 必须是对象或 null")
        if result is None and error is None:
            raise ValidationProtocolError("响应必须包含 result 或 error")
        if result is not None and error is not None:
            raise ValidationProtocolError("响应不能同时包含 result 与 error")
        return cls(
            request_id=request_id,
            ok=ok,
            result=result,
            error=error,
            schema_version=version,
        )


def encode_request(
    request: ValidationRequest, *, max_bytes: int = MAX_REQUEST_BYTES
) -> str:
    raw = _json_dumps(request.to_payload())
    _ensure_size(raw, max_bytes, "dry-run 请求")
    return raw


def decode_request(
    raw: str | bytes, *, max_bytes: int = MAX_REQUEST_BYTES
) -> ValidationRequest:
    _ensure_size(raw, max_bytes, "dry-run 请求")
    return ValidationRequest.from_payload(_as_mapping(raw))


def encode_response(
    response: ValidationResponse, *, max_bytes: int = MAX_RESPONSE_BYTES
) -> str:
    raw = _json_dumps(response.to_payload())
    _ensure_size(raw, max_bytes, "dry-run 响应")
    return raw


def decode_response(
    raw: str | bytes,
    *,
    request_id: str | None = None,
    max_bytes: int = MAX_RESPONSE_BYTES,
) -> ValidationResponse:
    _ensure_size(raw, max_bytes, "dry-run 响应")
    response = ValidationResponse.from_payload(_as_mapping(raw))
    if request_id is not None and response.request_id != request_id:
        raise ValidationProtocolError("响应 request_id 与请求不一致")
    return response


__all__ = [
    "DEFAULT_CONCURRENCY",
    "MAX_QUEUE_LENGTH",
    "MAX_REQUEST_BYTES",
    "MAX_RESPONSE_BYTES",
    "REQUEST_TTL_SECONDS",
    "RESPONSE_TTL_SECONDS",
    "SAMPLE_PROFILES",
    "SCHEMA_VERSION",
    "ValidationProtocolError",
    "ValidationRequest",
    "ValidationResponse",
    "decode_request",
    "decode_response",
    "encode_request",
    "encode_response",
    "jobs_key",
    "processing_key",
    "request_key",
    "response_key",
    "worker_heartbeat_key",
]
