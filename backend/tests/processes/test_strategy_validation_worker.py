"""strategy_validation worker / 传输协议：队列、超时、并发、清理、隔离。

- 协议：schema_version、request_id、大小上限、key 前缀；
- worker：请求→结果→删除请求 key、坏请求 fail-closed、启动清理；
- 并发：信号量限制同时执行数（默认 2）；
- 隔离：worker/gate/client/protocol 不 import DB/CTP/交易 supervisor；
- compose 契约：validation 服务有 SYS_ADMIN 且无 env_file/DB/CTP，api 无 cap；
- 真实 bwrap：具备 bwrap 的 app/validation 容器执行最小 CODE 样例。
"""

from __future__ import annotations

import ast
import asyncio
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from futures_trading.common.settings import settings
from futures_trading.platform.validation_protocol import (
    MAX_REQUEST_BYTES,
    SCHEMA_VERSION,
    ValidationProtocolError,
    ValidationRequest,
    decode_request,
    decode_response,
    encode_request,
    jobs_key,
    processing_key,
    request_key,
    response_key,
)
from futures_trading.processes.strategy_validation import StrategyValidationWorker

REPO_ROOT = Path(__file__).resolve().parents[3]
BACKEND_SRC = REPO_ROOT / "backend" / "src" / "futures_trading"
COMPOSE = REPO_ROOT / ".devcontainer" / "docker-compose.devcontainer.yml"

CODE = (
    "from futures_trading.strategy_sdk import Strategy\n"
    "\n"
    "class S(Strategy):\n"
    "    def on_bar(self, ctx, bar):\n"
    "        if ctx.position(bar.symbol) is None:\n"
    "            ctx.open(bar.symbol, \"LONG\", lots=1)\n"
    "        else:\n"
    "            ctx.close(bar.symbol)\n"
)

PLAN = {
    "schema_version": 1,
    "source": "custom_code",
    "universe": {"mode": "symbols", "symbols": ["rb"]},
    "timeframes": {"execution": "1m", "evaluation": ["15m"]},
    "rules": [
        {
            "id": "s1",
            "name": "s1",
            "summary": "规则 s1",
            "execution": {"timeframe": "1m", "mode": "next_open"},
        }
    ],
}


def _request(request_id: str = "rid-1", *, profile: str = "minimal") -> ValidationRequest:
    return ValidationRequest(
        request_id=request_id,
        kind="CODE",
        plan=dict(PLAN),
        source_code=CODE,
        code_entrypoints={"s1": "S"},
        params_schema={},
        params={},
        sample_profile=profile,
    )


class FakeRedis:
    """够用的内存 Redis：string/list/exists/expire，语义对齐 worker/client 调用。"""

    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.lists: dict[str, list[str]] = {}
        self.ttl: dict[str, int | None] = {}
        self.deleted: list[str] = []
        self.acked = False

    async def ping(self) -> bool:
        return True

    async def get(self, key: str) -> str | None:
        return self.values.get(key)

    async def set(self, key: str, value: str, ex: int | None = None) -> bool:
        self.values[key] = str(value)
        self.ttl[key] = ex
        return True

    async def delete(self, *keys: str) -> int:
        count = 0
        for key in keys:
            self.deleted.append(key)
            if key in self.values:
                del self.values[key]
                count += 1
            if key in self.lists:
                del self.lists[key]
                count += 1
        return count

    async def exists(self, key: str) -> int:
        return 1 if key in self.values else 0

    async def llen(self, key: str) -> int:
        return len(self.lists.get(key, []))

    async def lpush(self, key: str, value: str) -> int:
        self.lists.setdefault(key, []).insert(0, str(value))
        return len(self.lists[key])

    async def lrange(self, key: str, start: int, end: int) -> list[str]:
        items = self.lists.get(key, [])
        if end == -1:
            return list(items[start:])
        return list(items[start : end + 1])

    async def lrem(self, key: str, count: int, value: str) -> int:
        items = self.lists.get(key, [])
        removed = 0
        kept = []
        for item in items:
            if item == value and (count == 0 or removed < count):
                removed += 1
                continue
            kept.append(item)
        self.lists[key] = kept
        return removed

    async def brpop(self, key: str, timeout: int = 0) -> tuple[str, str] | None:  # noqa: ARG002
        await asyncio.sleep(0.001)
        items = self.lists.get(key, [])
        if not items:
            return None
        return key, items.pop()

    async def aclose(self) -> None:
        self.acked = True


# ---------------------------------------------------------------- 协议


def test_request_round_trip_has_schema_and_keys() -> None:
    raw = encode_request(_request())
    decoded = decode_request(raw)
    assert decoded.schema_version == SCHEMA_VERSION
    assert decoded.request_id == "rid-1"
    assert decoded.kind == "CODE"
    assert jobs_key("autotrade") == "autotrade:validation:jobs"
    assert request_key("autotrade", "x") == "autotrade:validation:req:x"
    assert response_key("autotrade", "x") == "autotrade:validation:resp:x"


def test_request_schema_mismatch_is_rejected() -> None:
    payload = _request().to_payload()
    payload["schema_version"] = SCHEMA_VERSION + 1
    with pytest.raises(ValidationProtocolError):
        decode_request(__import__("json").dumps(payload))


def test_request_over_size_is_rejected() -> None:
    with pytest.raises(ValidationProtocolError):
        decode_request("x" * (MAX_REQUEST_BYTES + 1))


def test_response_request_id_must_match() -> None:
    from futures_trading.platform.validation_protocol import (
        ValidationResponse,
        encode_response,
    )

    raw = encode_response(
        ValidationResponse(request_id="other", ok=True, result={"ok": True})
    )
    with pytest.raises(ValidationProtocolError):
        decode_response(raw, request_id="rid-1")


# ---------------------------------------------------------------- worker


async def test_worker_writes_response_and_deletes_request() -> None:
    redis = FakeRedis()
    request = _request("rid-ok")

    async def _runner(**_kwargs: Any):
        return SimpleNamespace(ok=True, to_dict=lambda: {"ok": True, "verdict": "PASS"})

    redis.values[request_key("autotrade", "rid-ok")] = encode_request(request)
    worker = StrategyValidationWorker(runner=_runner)

    await worker.process_request("rid-ok", redis=redis)

    resp_raw = redis.values.get(response_key("autotrade", "rid-ok"))
    assert resp_raw is not None
    response = decode_response(resp_raw, request_id="rid-ok")
    assert response.ok is True
    assert request_key("autotrade", "rid-ok") not in redis.values
    assert redis.ttl[response_key("autotrade", "rid-ok")] == (
        settings.validation_response_ttl_seconds
    )


async def test_worker_malformed_request_returns_error_and_never_runs() -> None:
    redis = FakeRedis()
    redis.values[request_key("autotrade", "bad")] = "{not-json"
    called = False

    async def _runner(**_kwargs: Any):
        nonlocal called
        called = True

    worker = StrategyValidationWorker(runner=_runner)
    await worker.process_request("bad", redis=redis)

    response = decode_response(
        redis.values[response_key("autotrade", "bad")], request_id="bad"
    )
    assert response.ok is False
    assert response.error is not None
    assert response.error["code"] == "STRATEGY_DRY_RUN_UNAVAILABLE"
    assert called is False
    assert request_key("autotrade", "bad") not in redis.values


async def test_worker_runner_exception_is_explicit_error() -> None:
    redis = FakeRedis()
    redis.values[request_key("autotrade", "boom")] = encode_request(_request("boom"))

    async def _runner(**_kwargs: Any):
        raise RuntimeError("boom")

    worker = StrategyValidationWorker(runner=_runner)
    await worker.process_request("boom", redis=redis)

    response = decode_response(
        redis.values[response_key("autotrade", "boom")], request_id="boom"
    )
    assert response.ok is False
    assert response.error is not None
    assert response.error["code"] == "STRATEGY_DRY_RUN_UNAVAILABLE"


async def test_worker_startup_cleanup_removes_jobs_without_request() -> None:
    redis = FakeRedis()
    prefix = settings.redis_key_prefix
    redis.lists[jobs_key(prefix)] = ["missing", "present"]
    redis.values[request_key(prefix, "present")] = encode_request(_request("present"))
    worker = StrategyValidationWorker()

    await worker._startup_cleanup(redis)

    assert redis.lists[jobs_key(prefix)] == ["present"]
    assert processing_key(prefix) not in redis.values


async def test_worker_semaphore_limits_concurrency() -> None:
    redis = FakeRedis()
    total = 4
    for index in range(total):
        rid = f"rid-{index}"
        redis.lists.setdefault(jobs_key(settings.redis_key_prefix), []).append(rid)
        redis.values[request_key(settings.redis_key_prefix, rid)] = encode_request(
            _request(rid)
        )
    active = 0
    max_active = 0
    release = asyncio.Event()
    two_started = asyncio.Event()

    async def _runner(**_kwargs: Any):
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        if active >= 2:
            two_started.set()
        await release.wait()
        active -= 1
        return SimpleNamespace(ok=True, to_dict=lambda: {"ok": True})

    worker = StrategyValidationWorker(runner=_runner)
    worker._redis = redis
    run_task = asyncio.create_task(worker._run())
    await asyncio.wait_for(two_started.wait(), timeout=2)
    await asyncio.sleep(0.05)
    assert max_active == 2
    release.set()
    for _ in range(200):
        if len(
            [
                key
                for key in redis.values
                if ":validation:resp:" in key
            ]
        ) == total:
            break
        await asyncio.sleep(0.01)
    worker._stop.set()
    await asyncio.wait_for(run_task, timeout=5)
    assert max_active <= 2


# ---------------------------------------------------------------- 隔离/部署契约


def _imported_modules(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.add(node.module)
    return modules


@pytest.mark.parametrize(
    "path",
    [
        BACKEND_SRC / "processes" / "strategy_validation.py",
        BACKEND_SRC / "platform" / "validation_protocol.py",
        BACKEND_SRC / "trading" / "infrastructure" / "validation_client.py",
        BACKEND_SRC / "trading" / "application" / "strategy" / "dry_run" / "gate.py",
    ],
)
def test_validation_modules_do_not_import_db_ctp_or_supervisor(path: Path) -> None:
    forbidden_tokens = (
        "infrastructure.persistence",
        "infrastructure.ctp",
        "trade_gateway",
        "strategy_core",
        "application.strategy.intent",
        "application.strategy.live.strategy_live_store",
    )
    modules = _imported_modules(path)
    for module in modules:
        assert not any(token in module for token in forbidden_tokens), (
            f"{path.name} import {module}"
        )


def _service_block(text: str, name: str) -> str:
    marker = f"\n  {name}:\n"
    start = text.index(marker)
    rest = text[start + len(marker) :]
    end = len(rest)
    for line in rest.splitlines(keepends=True):
        if line.startswith("  ") and not line.startswith("    ") and line.rstrip().endswith(":"):
            end = rest.index(line)
            break
    return rest[:end]


def _config_lines(block: str) -> str:
    return "\n".join(
        line for line in block.splitlines() if not line.lstrip().startswith("#")
    )


def test_compose_validation_has_caps_but_no_db_or_ctp() -> None:
    text = COMPOSE.read_text(encoding="utf-8")
    block = _config_lines(_service_block(text, "strategy_validation"))
    assert "SYS_ADMIN" in block
    assert "seccomp=unconfined" in block
    assert "REDIS_URL=redis://validation:" in block
    assert "DATABASE_URL" not in block
    assert "CTP_" not in block
    assert "TTS_" not in block
    assert "env_file" not in block
    assert "\n    ports:" not in block
    assert "futures_trading.processes.strategy_validation" in block


def test_compose_api_has_validation_url_without_caps() -> None:
    text = COMPOSE.read_text(encoding="utf-8")
    block = _config_lines(_service_block(text, "api_dashboard"))
    assert "VALIDATION_REDIS_URL=redis://validation:" in block
    assert "SYS_ADMIN" not in block
    assert "seccomp=unconfined" not in block


# ---------------------------------------------------------------- 真实 bwrap

REQUIRES_BWRAP = pytest.mark.skipif(
    shutil.which("bwrap") is None, reason="环境无 bwrap"
)


@REQUIRES_BWRAP
async def test_worker_real_bwrap_minimal_code_roundtrip() -> None:
    redis = FakeRedis()
    request = _request("rid-bwrap", profile="minimal")
    redis.values[request_key(settings.redis_key_prefix, "rid-bwrap")] = encode_request(
        request
    )
    worker = StrategyValidationWorker()

    await worker.process_request("rid-bwrap", redis=redis)

    response = decode_response(
        redis.values[response_key(settings.redis_key_prefix, "rid-bwrap")],
        request_id="rid-bwrap",
    )
    assert response.ok is True, response.result
    result = response.result or {}
    assert result["layers"]["sandbox"]["ok"] is True
    assert result["sample"]["profile"] == "minimal"
