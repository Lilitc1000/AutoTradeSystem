"""trade_gateway 启动预检与对账状态存储用例。

由 ``test_trade_gateway.py`` 按场景拆出；仅移动定义与 import，
测试函数体/断言/parametrize/fixture 语义不变。
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest

from futures_trading.processes import trade_gateway as tg_module
from futures_trading.processes import trade_gateway_helpers as tg_helpers
from futures_trading.processes import trade_gateway_session_resync as tg_resync
from futures_trading.processes.trade_gateway import TradeGateway
from futures_trading.trading.application.execution import reconcile_status_store as reconcile_status_store_module
from futures_trading.trading.infrastructure.persistence.database import Database

from ._outbox_gateway_support import patch_gateway_db


async def test_write_reconcile_status_uses_per_account_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """状态写 trade:reconcile:<account_id>，不再用全局单键覆盖。"""
    written: dict[str, str] = {}
    reconcile_status_store_module.reset_reconcile_status_state()

    class _FakeRedis:
        async def set(self, key: str, value: str, ex: int | None = None) -> None:
            written[key] = value
            assert ex == 120

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr(reconcile_status_store_module.redis_async, "from_url", lambda *_a, **_k: _FakeRedis())

    class _Report:
        ok = False

        def to_dict(self) -> dict[str, Any]:
            return {
                "ok": False,
                "checked_at": "2026-11-04T10:00:00+08:00",
                "position_diffs": ["A"],
                "order_diffs": [],
                "trade_diffs": [],
            }

    await reconcile_status_store_module.write_reconcile_status(_Report(), account_id=7)
    await reconcile_status_store_module.write_reconcile_status(None, "柜台查询失败 ErrorID=9", account_id=8)
    assert reconcile_status_store_module.reconcile_key(7) in written
    assert reconcile_status_store_module.reconcile_block_key(7) in written
    assert written[reconcile_status_store_module.reconcile_block_key(7)] == "1"
    assert reconcile_status_store_module.reconcile_key(8) in written
    assert written[reconcile_status_store_module.reconcile_block_key(8)] == "1"
    assert reconcile_status_store_module.RECONCILE_KEY not in written  # 不再写全局单键
    assert "ErrorID=9" in written[reconcile_status_store_module.reconcile_key(8)]

    # 新字段：分类 + 重试元数据（旧字段仍保留）
    payload_7 = json.loads(written[reconcile_status_store_module.reconcile_key(7)])
    assert payload_7["status"] == "error"
    assert payload_7["error_class"] == "BROKER_DIFF"
    assert payload_7["last_sync_at"]
    assert payload_7["last_success_at"] is None
    assert payload_7["retry_count"] == 1
    # 周期对账失败 → 下一轮 60s，不是默认 2s。
    checked = datetime.fromisoformat(payload_7["checked_at"])
    next_retry = datetime.fromisoformat(payload_7["next_retry_at"])
    assert (next_retry - checked).total_seconds() == 60
    assert payload_7["block"] is True
    assert payload_7["external_orders"] is None
    assert payload_7["external_trades"] is None
    assert payload_7["backfill_stats"] is None
    payload_8 = json.loads(written[reconcile_status_store_module.reconcile_key(8)])
    assert payload_8["error_class"] == "QUERY_UNAVAILABLE"
    assert payload_8["retry_count"] == 1


async def test_write_reconcile_status_records_backfill_and_success_meta(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """补账统计进 payload；成功后 retry_count 清零并写 last_success_at。"""
    written: dict[str, str] = {}
    reconcile_status_store_module.reset_reconcile_status_state()

    class _FakeRedis:
        async def set(self, key: str, value: str, ex: int | None = None) -> None:
            written[key] = value
            assert ex == 120

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr(reconcile_status_store_module.redis_async, "from_url", lambda *_a, **_k: _FakeRedis())

    class _FailedReport:
        def to_dict(self) -> dict[str, Any]:
            return {
                "ok": False,
                "checked_at": "2026-11-14T02:00:00+00:00",
                "position_diffs": [],
                "order_diffs": ["柜台活动委托本地不存在"],
                "trade_diffs": [],
            }

    class _OkReport:
        def to_dict(self) -> dict[str, Any]:
            return {
                "ok": True,
                "checked_at": "2026-11-14T02:01:00+00:00",
                "position_diffs": [],
                "order_diffs": [],
                "trade_diffs": [],
                "warnings": [],
            }

    await reconcile_status_store_module.write_reconcile_status(_FailedReport(), account_id=7)
    failed = json.loads(written[reconcile_status_store_module.reconcile_key(7)])
    assert failed["error_class"] == "BROKER_DIFF"
    assert failed["retry_count"] == 1
    failed_checked = datetime.fromisoformat(failed["checked_at"])
    failed_next = datetime.fromisoformat(failed["next_retry_at"])
    assert (failed_next - failed_checked).total_seconds() == 60
    assert failed["block"] is True

    stats = {
        "orders": 2,
        "external_orders": 1,
        "trades": 1,
        "external_trades": 1,
        "duplicates": 0,
        "skipped": 0,
    }
    await reconcile_status_store_module.write_reconcile_status(_OkReport(), account_id=7, backfill_stats=stats)
    recovered = json.loads(written[reconcile_status_store_module.reconcile_key(7)])
    assert recovered["ok"] is True
    assert recovered["status"] == "ready"
    assert recovered["error_class"] == "EXTERNAL_BACKFILL"
    assert recovered["retry_count"] == 0
    assert recovered["next_retry_at"] is None
    assert recovered["last_success_at"] == "2026-11-14T02:01:00+00:00"
    assert recovered["external_orders"] == 1
    assert recovered["external_trades"] == 1
    assert recovered["backfill_stats"] == stats


async def test_write_reconcile_status_redis_failure_keeps_pending_then_flushes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Redis 写失败记 pending dirty；恢复后下一轮立即补写，不留旧 ok=true。"""
    from redis.exceptions import ConnectionError as RedisConnectionError

    reconcile_status_store_module.reset_reconcile_status_state()
    written: dict[str, str] = {}
    calls = {"set": 0}

    class _FlakyRedis:
        async def set(self, key: str, value: str, ex: int | None = None) -> None:
            assert ex == 120
            calls["set"] += 1
            if calls["set"] == 1:
                raise RedisConnectionError("redis down")
            written[key] = value

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr(reconcile_status_store_module.redis_async, "from_url", lambda *_a, **_k: _FlakyRedis())
    # 第一次写失败：不抛异常，payload 进 pending。
    await reconcile_status_store_module.write_reconcile_status(None, "柜台查询失败", account_id=7)
    assert 7 in reconcile_status_store_module._RECONCILE_PENDING
    assert written == {}

    # Redis 恢复后由下一轮对账/预检开头 flush：立即补写，不等 60s。
    await reconcile_status_store_module.flush_pending_reconcile_status()
    assert 7 not in reconcile_status_store_module._RECONCILE_PENDING
    payload = json.loads(written[reconcile_status_store_module.reconcile_key(7)])
    assert payload["ok"] is False
    assert payload["block"] is True
    assert payload["error_class"] == "QUERY_UNAVAILABLE"
    assert written[reconcile_status_store_module.reconcile_block_key(7)] == "1"


async def test_rewrite_reconcile_schedule_clears_next_retry_for_immediate_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """resync 立即重跑（pending）时 next_retry_at 置空，retry_count 不重复增加。"""
    reconcile_status_store_module.reset_reconcile_status_state()
    written: dict[str, str] = {}

    class _FakeRedis:
        async def set(self, key: str, value: str, ex: int | None = None) -> None:
            assert ex == 120
            written[key] = value

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr(reconcile_status_store_module.redis_async, "from_url", lambda *_a, **_k: _FakeRedis())
    await reconcile_status_store_module.write_reconcile_status(None, "柜台查询失败", account_id=7)
    before = json.loads(written[reconcile_status_store_module.reconcile_key(7)])
    assert before["next_retry_at"] is not None
    assert before["retry_count"] == 1

    await reconcile_status_store_module.rewrite_reconcile_schedule(7, retry_delay_seconds=None)
    after = json.loads(written[reconcile_status_store_module.reconcile_key(7)])
    assert after["next_retry_at"] is None
    assert after["retry_count"] == 1
    assert after["error_class"] == "QUERY_UNAVAILABLE"
    assert after["block"] is True


async def test_write_preflight_status_pending_delete_flushes_after_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """预检恢复需要删除全局 degraded；删除失败进 pending，恢复后补删。"""
    reconcile_status_store_module.reset_reconcile_status_state()
    data: dict[str, str] = {reconcile_status_store_module.RECONCILE_KEY: "{}"}
    calls = {"delete": 0}

    class _FlakyRedis:
        async def set(self, key: str, value: str, ex: int | None = None) -> None:
            assert ex == 120
            data[key] = value

        async def delete(self, *keys: str) -> None:
            calls["delete"] += 1
            if calls["delete"] == 1:
                from redis.exceptions import ConnectionError as RedisConnectionError

                raise RedisConnectionError("redis down")
            for key in keys:
                data.pop(key, None)

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr(reconcile_status_store_module.redis_async, "from_url", lambda *_a, **_k: _FlakyRedis())
    await reconcile_status_store_module.write_preflight_status(
        reconcile_status_store_module.StartupPreflight(ok=True, checked_at=datetime.now(UTC))
    )
    assert None in reconcile_status_store_module._RECONCILE_PENDING
    await reconcile_status_store_module.flush_pending_reconcile_status()
    assert None not in reconcile_status_store_module._RECONCILE_PENDING
    assert reconcile_status_store_module.RECONCILE_KEY not in data


def test_missing_schema_columns_lists_every_absence() -> None:
    existing = {
        "orders": {"id", "order_id"},
        "trades": set(),
        "trade_accounts": {"id", "owner_id"},
    }
    missing = tg_helpers._missing_schema_columns(existing)
    assert "orders.account_id" in missing
    assert "trades.order_pk" in missing
    assert "trade_accounts.user_id" in missing
    assert "trade_accounts.id" not in missing
    assert "trade_guard_event_acks.user_id" in missing
    assert "trade_guard_event_acks.acknowledged_at" in missing
    assert "contract_masters.contract" in missing
    assert "contract_masters.expire_date" in missing


async def test_startup_preflight_classifies_db_and_redis_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DB/Redis 异常分别归类；DB 不可用时不误报 schema 差异。"""
    from redis.exceptions import ConnectionError as RedisConnectionError
    from sqlalchemy.exc import OperationalError

    async def _db_down() -> None:
        raise OperationalError("SELECT 1", {}, Exception("connection refused"))

    async def _schema_ok() -> None:
        return None

    async def _redis_down() -> None:
        raise RedisConnectionError("redis down")

    monkeypatch.setattr(tg_helpers, "_preflight_database", _db_down)
    monkeypatch.setattr(tg_helpers, "_preflight_schema", _schema_ok)
    monkeypatch.setattr(tg_helpers, "_preflight_redis", _redis_down)
    result = await tg_helpers._run_startup_preflight()
    assert result.ok is False
    classes = [cls for cls, _ in result.failures]
    assert classes == [
        tg_module.ReconcileFailureClass.LOCAL_DB,
        tg_module.ReconcileFailureClass.LOCAL_REDIS,
    ]


async def test_startup_preflight_marks_schema_mismatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """缺列失败 → SCHEMA_MISMATCH（不是笼统 UNKNOWN/QUERY）。"""

    async def _ok() -> None:
        return None

    async def _schema_missing() -> None:
        raise tg_helpers.SchemaMismatchError("本地库关键列缺失：orders.account_id")

    monkeypatch.setattr(tg_helpers, "_preflight_database", _ok)
    monkeypatch.setattr(tg_helpers, "_preflight_schema", _schema_missing)
    monkeypatch.setattr(tg_helpers, "_preflight_redis", _ok)
    result = await tg_helpers._run_startup_preflight()
    assert result.ok is False
    assert result.failures[0][0] is tg_module.ReconcileFailureClass.SCHEMA_MISMATCH


async def test_schema_preflight_detects_missing_column_on_real_db(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """真实 PG：create_all 后预检通过；注入缺失列即 fail-closed。"""
    patch_gateway_db(monkeypatch, db)
    await tg_helpers._preflight_schema()
    monkeypatch.setitem(tg_helpers.REQUIRED_SCHEMA_COLUMNS, "orders", ("id", "missing_column"))
    with pytest.raises(tg_helpers.SchemaMismatchError, match="orders.missing_column"):
        await tg_helpers._preflight_schema()


async def test_wait_for_preflight_retries_until_recovered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """预检失败不退出：degraded 重试 10/20/30s，恢复后返回 True 才建 CTP 会话。"""
    gateway = TradeGateway([], dry_run=True)
    calls = {"count": 0}
    captured: list[tuple[reconcile_status_store_module.StartupPreflight, dict[str, Any]]] = []
    failures_left = 3

    async def _flaky() -> reconcile_status_store_module.StartupPreflight:
        calls["count"] += 1
        if calls["count"] <= failures_left:
            return reconcile_status_store_module.StartupPreflight(
                ok=False,
                checked_at=datetime.now(UTC),
                failures=(
                    (
                        tg_module.ReconcileFailureClass.LOCAL_REDIS,
                        "Redis ping 失败: redis down",
                    ),
                ),
            )
        return reconcile_status_store_module.StartupPreflight(ok=True, checked_at=datetime.now(UTC))

    async def _capture(
        result: reconcile_status_store_module.StartupPreflight,
        *,
        retry_delay_seconds: float | None = None,
    ) -> None:
        captured.append((result, {"retry_delay_seconds": retry_delay_seconds}))

    async def _fast_wait(awaitable: Any, timeout: float) -> Any:  # noqa: ARG001 - 替换等待函数的假实现需对齐真实签名，awaitable 参数未被使用
        # 不让测试真的等 10/20/30s；delay 计算仍走真实路径。
        close = getattr(awaitable, "close", None)
        if callable(close):
            close()
        raise TimeoutError

    monkeypatch.setattr(tg_resync, "_run_startup_preflight", _flaky)
    monkeypatch.setattr(reconcile_status_store_module, "write_preflight_status", _capture)
    monkeypatch.setattr(tg_resync.asyncio, "wait_for", _fast_wait)
    try:
        recovered = await gateway._wait_for_preflight()
    finally:
        gateway._quote_redis.close()
    assert recovered is True
    assert calls["count"] == 4
    assert gateway._preflight_ok is True
    assert [status.ok for status, _kwargs in captured] == [False, False, False, True]
    # 失败重试间隔必须是 10/20/30s，与真实 sleep 一致。
    delays = [kwargs["retry_delay_seconds"] for status, kwargs in captured if not status.ok]
    assert delays == [10, 20, 30]


async def test_write_preflight_status_writes_degraded_global_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """预检失败写全局 degraded + block；恢复后删除全局键。"""
    data: dict[str, str] = {}
    reconcile_status_store_module.reset_reconcile_status_state()

    class _FakeRedis:
        async def set(self, key: str, value: str, ex: int | None = None) -> None:
            assert ex == 120
            data[key] = value
            assert ex == 120

        async def delete(self, *keys: str) -> None:
            for key in keys:
                data.pop(key, None)

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr(reconcile_status_store_module.redis_async, "from_url", lambda *_a, **_k: _FakeRedis())
    failed = reconcile_status_store_module.StartupPreflight(
        ok=False,
        checked_at=datetime.now(UTC),
        failures=(
            (
                tg_module.ReconcileFailureClass.SCHEMA_MISMATCH,
                "schema 检查失败：orders.account_id 缺失",
            ),
        ),
    )
    await reconcile_status_store_module.write_preflight_status(failed)
    payload = json.loads(data[reconcile_status_store_module.RECONCILE_KEY])
    assert payload["ok"] is False
    assert payload["status"] == "degraded"
    assert payload["error_class"] == "SCHEMA_MISMATCH"
    assert payload["retry_count"] == 1
    assert payload["block"] is True
    assert payload["last_success_at"] is None
    assert payload["failures"][0]["error_class"] == "SCHEMA_MISMATCH"
    checked = datetime.fromisoformat(payload["checked_at"])
    next_retry = datetime.fromisoformat(payload["next_retry_at"])
    # 默认预检退避 10s（真实 _wait_for_preflight 传 10/20/30）。
    assert (next_retry - checked).total_seconds() == 10
    assert data[reconcile_status_store_module.RECONCILE_BLOCK_KEY] == "1"

    await reconcile_status_store_module.write_preflight_status(
        reconcile_status_store_module.StartupPreflight(ok=True, checked_at=datetime.now(UTC))
    )
    assert reconcile_status_store_module.RECONCILE_KEY not in data
    assert reconcile_status_store_module.RECONCILE_BLOCK_KEY not in data
