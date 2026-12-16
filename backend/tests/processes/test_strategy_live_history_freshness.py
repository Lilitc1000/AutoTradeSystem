"""strategy_core：启动预热历史前的派生新鲜度门禁。

覆盖：无 dirty/无关 dirty/已一致允许；相关 1m/派生 dirty 真实不一致 fail-closed
且不加载历史；Redis/校验异常 fail-closed；_run_instance_guarded 捕获后保持
RECOVERING、只打限频 WARNING、不打印堆栈/不伪装 RUNNING。全部使用 fake
Redis/loader，不连真实 Redis/DB/CTP。
"""

from __future__ import annotations

import json
import logging
import threading
from dataclasses import replace
from datetime import datetime
from typing import Any

import pandas as pd
import pytest

from futures_trading.common.settings import settings
from futures_trading.processes import derived_repair, strategy_core
from futures_trading.processes import strategy_core_bars as core_bars
from futures_trading.processes import strategy_core_lifecycle as core_lifecycle
from futures_trading.processes.derived_bucket_consistency import entries_consistency_issues
from futures_trading.processes.derived_consistency import DERIVED_INTERVALS
from futures_trading.processes.strategy_core_types import HistoryStaleError
from futures_trading.trading.application.strategy.live.strategy_live_service import LiveInstance
from futures_trading.trading.infrastructure.market_data.bar_aggregation import bucket_start

from ._derived_consistency_frames import (
    bucket_derived_frame,
    bucket_loaders,
    bucket_one_minute_frame,
)
from ._strategy_live_core_support import _live

pytestmark = pytest.mark.asyncio

FIXED_NOW = datetime(2026, 11, 6, 15, 30)
LATE_TS = "2026-11-06T10:14:00"


def _dirty_key(symbol: str) -> str:
    return f"{settings.redis_key_prefix}:md:derived_dirty:{symbol}"


def _dirty_entry(symbol: str, late_interval: str, late_ts: str = LATE_TS) -> dict[str, str]:
    return {
        "symbol": symbol,
        "late_interval": late_interval,
        "late_ts": late_ts,
        "created_at": "2026-11-06T15:01:00",
    }


class _StrictReaderRedis:
    """最小严格读取替身：scan_iter/get/close，可注入 scan/read 异常。"""

    def __init__(
        self,
        values: dict[object, object] | None = None,
        *,
        scan_error: Exception | None = None,
        read_error: Exception | None = None,
    ) -> None:
        self.values = dict(values or {})
        self.scan_error = scan_error
        self.read_error = read_error
        self.closed = False

    def scan_iter(self, match: str) -> object:
        assert match.endswith(":md:derived_dirty:*")
        if self.scan_error is not None:
            raise self.scan_error
        return iter(list(self.values))

    def get(self, key: object) -> object:
        if self.read_error is not None:
            raise self.read_error
        return self.values.get(key)

    def close(self) -> None:
        self.closed = True


class _ConsistencyChecker:
    """用真实 entries_consistency_issues + 共享 loader/固定 now，记录调用。"""

    def __init__(
        self,
        *,
        mismatch_intervals: tuple[str, ...] = (),
        now: datetime | None = None,
    ) -> None:
        one = bucket_one_minute_frame()
        derived = bucket_derived_frame(one)
        if mismatch_intervals:
            late_moment = datetime(2026, 11, 6, 10, 14)
            mask = pd.Series(False, index=derived.index)
            for interval in mismatch_intervals:
                target = pd.Timestamp(bucket_start(late_moment, DERIVED_INTERVALS[interval]))
                mask |= (derived["interval"] == interval) & (derived["ts"] == target)
            derived.loc[mask, "close"] = derived.loc[mask, "close"] + 5.0
        self.loader, self.range_loader = bucket_loaders(one, derived)
        self.now = now or FIXED_NOW
        self.calls: list[tuple[str, list[dict[str, Any]]]] = []
        self.allowed_calls: list[list[str] | None] = []

    def __call__(
        self,
        symbol: str,
        entries: list[dict[str, Any]],
        *,
        allowed_intervals: Any | None = None,
        now: datetime | None = None,
    ) -> list[str]:
        assert now is not None
        self.calls.append((symbol, [dict(entry) for entry in entries]))
        self.allowed_calls.append(
            None if allowed_intervals is None else sorted(str(value) for value in allowed_intervals)
        )
        return entries_consistency_issues(
            symbol,
            entries,
            loader=self.loader,
            range_loader=self.range_loader,
            now=self.now,
            allowed_intervals=allowed_intervals,
        )


def _patch_strict_reader(monkeypatch: pytest.MonkeyPatch, client: _StrictReaderRedis) -> None:
    """让门禁经严格读 helper 读取 fake Redis（同时覆盖真实严格读实现）。"""

    def read() -> list[dict[str, Any]]:
        return derived_repair.read_dirty_entries_strict(client)

    monkeypatch.setattr(core_bars, "read_dirty_entries_strict", read)


async def test_no_dirty_allows_start(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _StrictReaderRedis()
    _patch_strict_reader(monkeypatch, client)
    checker = _ConsistencyChecker()
    monkeypatch.setattr(core_bars, "entries_consistency_issues", checker)

    await strategy_core.StrategySupervisor()._assert_live_history_fresh(_live())

    assert checker.calls == []


@pytest.mark.parametrize(
    ("interval", "late_ts"),
    [("1m", LATE_TS), ("15m", LATE_TS)],
)
async def test_relevant_unfixed_dirty_blocks_start_and_skips_history_load(
    monkeypatch: pytest.MonkeyPatch,
    interval: str,
    late_ts: str,
) -> None:
    client = _StrictReaderRedis({_dirty_key("rb"): json.dumps([_dirty_entry("rb", interval, late_ts)])})
    _patch_strict_reader(monkeypatch, client)
    checker = _ConsistencyChecker(mismatch_intervals=("15m",))
    monkeypatch.setattr(core_bars, "entries_consistency_issues", checker)
    supervisor = strategy_core.StrategySupervisor()
    history_loads: list[LiveInstance] = []
    runtime_creations: list[object] = []

    async def fake_delete(_instance_id: str) -> None:
        return None

    async def fake_load_history(live_instance: LiveInstance) -> dict[tuple[str, str], list[object]]:
        history_loads.append(live_instance)
        return {}

    def fake_create_runtime(*_args: object, **_kwargs: object) -> object:
        runtime_creations.append(object())
        raise AssertionError("有未修复 dirty 时不得创建 runtime")

    monkeypatch.setattr(core_lifecycle, "delete_runtime_state", fake_delete)
    monkeypatch.setattr(supervisor, "_load_live_history", fake_load_history)
    monkeypatch.setattr(core_lifecycle, "create_live_runtime", fake_create_runtime)

    with pytest.raises(HistoryStaleError) as info:
        await supervisor._run_live_loop(_live())

    message = str(info.value)
    assert "symbol=rb" in message
    assert "15m" in message
    assert "首个不一致" in message
    assert "15m" in message.split("首个不一致", 1)[1]
    assert history_loads == []
    assert runtime_creations == []
    assert checker.calls and checker.calls[0][0] == "rb"


async def test_unrelated_symbol_or_interval_dirty_allows_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _StrictReaderRedis(
        {
            _dirty_key("i"): json.dumps([_dirty_entry("i", "1m")]),
            _dirty_key("rb"): json.dumps([_dirty_entry("rb", "30m")]),
        }
    )
    _patch_strict_reader(monkeypatch, client)

    def forbidden(*_args: object, **_kwargs: object) -> list[str]:
        raise AssertionError("无关 symbol/interval 的 dirty 不应触发一致性校验")

    monkeypatch.setattr(core_bars, "entries_consistency_issues", forbidden)

    await strategy_core.StrategySupervisor()._assert_live_history_fresh(_live())


async def test_consistent_dirty_allows_start(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _StrictReaderRedis({_dirty_key("rb"): json.dumps([_dirty_entry("rb", "15m")])})
    _patch_strict_reader(monkeypatch, client)
    checker = _ConsistencyChecker()
    monkeypatch.setattr(core_bars, "entries_consistency_issues", checker)

    await strategy_core.StrategySupervisor()._assert_live_history_fresh(_live())

    assert [symbol for symbol, _entries in checker.calls] == ["rb"]


@pytest.mark.parametrize("error_kind", ["scan", "read"])
async def test_redis_read_failure_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
    error_kind: str,
) -> None:
    client = _StrictReaderRedis(
        {_dirty_key("rb"): "[]"} if error_kind == "read" else {},
        scan_error=OSError("redis scan down") if error_kind == "scan" else None,
        read_error=OSError("redis read down") if error_kind == "read" else None,
    )
    _patch_strict_reader(monkeypatch, client)
    checker = _ConsistencyChecker()
    monkeypatch.setattr(core_bars, "entries_consistency_issues", checker)

    with pytest.raises(HistoryStaleError, match="读取历史脏标记失败"):
        await strategy_core.StrategySupervisor()._assert_live_history_fresh(_live())

    assert checker.calls == []


async def test_consistency_exception_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _StrictReaderRedis({_dirty_key("rb"): json.dumps([_dirty_entry("rb", "1m")])})
    _patch_strict_reader(monkeypatch, client)

    def boom(*_args: object, **_kwargs: object) -> list[str]:
        raise RuntimeError("parquet unreadable")

    monkeypatch.setattr(core_bars, "entries_consistency_issues", boom)

    with pytest.raises(HistoryStaleError, match="一致性校验异常") as info:
        await strategy_core.StrategySupervisor()._assert_live_history_fresh(_live())

    assert "symbol=rb" in str(info.value)
    assert "parquet unreadable" in str(info.value)


async def test_strict_reader_raises_on_redis_or_corrupt_value() -> None:
    with pytest.raises(OSError):
        derived_repair.read_dirty_entries_strict(_StrictReaderRedis(scan_error=OSError("scan down")))
    with pytest.raises(OSError):
        derived_repair.read_dirty_entries_strict(
            _StrictReaderRedis({_dirty_key("rb"): "[]"}, read_error=OSError("read down"))
        )
    with pytest.raises(ValueError, match="解析失败"):
        derived_repair.read_dirty_entries_strict(_StrictReaderRedis({_dirty_key("rb"): "{bad"}))
    with pytest.raises(ValueError, match="格式异常"):
        derived_repair.read_dirty_entries_strict(_StrictReaderRedis({_dirty_key("rb"): json.dumps({"symbol": "rb"})}))


async def test_guarded_stale_sets_recovering_warns_throttled_no_stack(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    statuses: list[tuple[str, str, str | None]] = []

    async def fake_status(instance_id: str, status: str, error: str | None = None) -> None:
        statuses.append((instance_id, status, error))

    monkeypatch.setattr(core_lifecycle, "set_instance_status", fake_status)
    supervisor = strategy_core.StrategySupervisor()
    messages = ["历史派生尚未修复一致，拒绝启动预热（symbol=rb timeframe=15m 首个不一致：rb: 15m 桶 close 不一致）"]

    async def stale_instance(_instance_id: str) -> None:
        raise HistoryStaleError(messages[0])

    monkeypatch.setattr(supervisor, "_run_instance", stale_instance)
    failures: dict[str, int] = {}
    retry_at: dict[str, float] = {}

    with caplog.at_level(logging.WARNING, logger="futures_trading.processes.strategy_core"):
        await supervisor._run_instance_guarded("si-stale", failures, retry_at)
        # 同原因立即再失败：WARNING 限频，不重复打印。
        await supervisor._run_instance_guarded("si-stale", failures, retry_at)
        # 原因变化（symbol/timeframe/首个不一致变化）：立即打印新 WARNING。
        messages[0] = "历史派生尚未修复一致，拒绝启动预热（symbol=i timeframe=1m 首个不一致：i: 1m 桶缺失）"
        await supervisor._run_instance_guarded("si-stale", failures, retry_at)

    assert [item[1] for item in statuses] == ["RECOVERING", "RECOVERING", "RECOVERING"]
    assert all(item[2] and "拒绝启动预热" in item[2] for item in statuses)
    assert "RUNNING" not in {item[1] for item in statuses}
    assert failures["si-stale"] == 3
    assert retry_at["si-stale"] > 0

    warnings = [
        record for record in caplog.records if record.levelno == logging.WARNING and "si-stale" in record.getMessage()
    ]
    assert len(warnings) == 2
    assert "历史新鲜度门禁拦截" in warnings[0].getMessage()
    assert "symbol=rb" in warnings[0].getMessage()
    assert "symbol=i" in warnings[1].getMessage()
    assert "Traceback" not in caplog.text
    assert not any(record.levelno >= logging.ERROR for record in caplog.records)


@pytest.mark.parametrize(
    "moment",
    [datetime(2026, 11, 6, 11, 0), FIXED_NOW],
)
async def test_1m_dirty_only_checks_required_timeframes_not_4h(
    monkeypatch: pytest.MonkeyPatch,
    moment: datetime,
) -> None:
    """策略只用 1m/15m 时，1m dirty 不得因无关 4h 未定稿/不一致阻塞启动。"""
    client = _StrictReaderRedis({_dirty_key("rb"): json.dumps([_dirty_entry("rb", "1m")])})
    _patch_strict_reader(monkeypatch, client)
    checker = _ConsistencyChecker(mismatch_intervals=("4h",), now=moment)
    monkeypatch.setattr(core_bars, "entries_consistency_issues", checker)

    await strategy_core.StrategySupervisor()._assert_live_history_fresh(_live())

    assert len(checker.calls) == 1
    assert checker.allowed_calls == [["15m", "1m"]]
    # 旧的全周期校验确实会被 4h 未定稿/不一致阻塞（证明用例覆盖 P0 场景）。
    full_issues = entries_consistency_issues(
        "rb",
        [_dirty_entry("rb", "1m")],
        loader=checker.loader,
        range_loader=checker.range_loader,
        now=moment,
    )
    assert any("4h" in issue for issue in full_issues)


@pytest.mark.parametrize("execution_timeframe", ["5m", "30m"])
async def test_execution_timeframe_dirty_is_checked(
    monkeypatch: pytest.MonkeyPatch,
    execution_timeframe: str,
) -> None:
    live = replace(
        _live(),
        evaluation_timeframes=("15m",),
        execution_timeframe=execution_timeframe,
    )
    client = _StrictReaderRedis({_dirty_key("rb"): json.dumps([_dirty_entry("rb", execution_timeframe)])})
    _patch_strict_reader(monkeypatch, client)
    checker = _ConsistencyChecker(mismatch_intervals=(execution_timeframe,))
    monkeypatch.setattr(core_bars, "entries_consistency_issues", checker)

    with pytest.raises(HistoryStaleError) as info:
        await strategy_core.StrategySupervisor()._assert_live_history_fresh(live)

    assert len(checker.calls) == 1
    assert set(checker.allowed_calls[0] or []) == {"15m", execution_timeframe}
    assert f"timeframe={execution_timeframe}" in str(info.value)
    assert execution_timeframe in str(info.value).split("首个不一致", 1)[1]


async def test_execution_timeframe_consistent_dirty_allows_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    live = replace(_live(), evaluation_timeframes=("15m",), execution_timeframe="5m")
    client = _StrictReaderRedis({_dirty_key("rb"): json.dumps([_dirty_entry("rb", "5m")])})
    _patch_strict_reader(monkeypatch, client)
    checker = _ConsistencyChecker()
    monkeypatch.setattr(core_bars, "entries_consistency_issues", checker)

    await strategy_core.StrategySupervisor()._assert_live_history_fresh(live)

    assert checker.allowed_calls == [["15m", "5m"]]


@pytest.mark.parametrize(
    ("entry", "match"),
    [
        ({"symbol": "rb", "late_ts": LATE_TS}, "缺少 late_interval"),
        ({"symbol": "rb", "late_interval": "", "late_ts": LATE_TS}, "缺少 late_interval"),
        ({"symbol": "rb", "late_interval": "7m", "late_ts": LATE_TS}, "late_interval 非法"),
        ({"symbol": "i", "late_interval": "15m", "late_ts": LATE_TS}, "symbol 与 key 不一致"),
    ],
)
async def test_corrupt_entry_fails_closed_in_strict_reader_and_gate(
    monkeypatch: pytest.MonkeyPatch,
    entry: dict[str, str],
    match: str,
) -> None:
    client = _StrictReaderRedis({_dirty_key("rb"): json.dumps([entry])})
    with pytest.raises(ValueError, match=match):
        derived_repair.read_dirty_entries_strict(client)

    _patch_strict_reader(monkeypatch, client)

    def forbidden(*_args: object, **_kwargs: object) -> list[str]:
        raise AssertionError("损坏 entry 必须在 strict 读阶段 fail-closed")

    monkeypatch.setattr(core_bars, "entries_consistency_issues", forbidden)
    with pytest.raises(HistoryStaleError, match="读取历史脏标记失败"):
        await strategy_core.StrategySupervisor()._assert_live_history_fresh(_live())


async def test_strict_reader_skips_day_residue_with_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    client = _StrictReaderRedis({_dirty_key("rb"): json.dumps([_dirty_entry("rb", "day")])})
    with caplog.at_level(logging.WARNING, logger="derived_repair"):
        assert derived_repair.read_dirty_entries_strict(client) == []
    assert any("跳过非派生周期脏标记" in record.getMessage() for record in caplog.records)


async def test_strict_reader_creates_and_closes_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _StrictReaderRedis({_dirty_key("rb"): json.dumps([_dirty_entry("rb", "15m")])})
    strict_calls: list[bool] = []

    def fake_connection(*, strict: bool = False) -> _StrictReaderRedis:
        strict_calls.append(strict)
        return client

    monkeypatch.setattr(derived_repair, "_redis_connection", fake_connection)

    entries = derived_repair.read_dirty_entries_strict()

    assert [entry["late_interval"] for entry in entries] == ["15m"]
    assert strict_calls == [True]
    assert client.closed is True

    failing_client = _StrictReaderRedis(scan_error=OSError("scan down"))

    def fake_failing_connection(*, strict: bool = False) -> _StrictReaderRedis:
        assert strict is True
        return failing_client

    monkeypatch.setattr(derived_repair, "_redis_connection", fake_failing_connection)
    with pytest.raises(OSError):
        derived_repair.read_dirty_entries_strict()
    assert failing_client.closed is True


async def test_strict_reader_connection_sets_socket_timeouts(monkeypatch: pytest.MonkeyPatch) -> None:
    redis = pytest.importorskip("redis")
    captured: dict[str, object] = {}
    client = _StrictReaderRedis()

    def fake_from_url(url: str, **kwargs: object) -> _StrictReaderRedis:
        captured["url"] = url
        captured.update(kwargs)
        return client

    monkeypatch.setattr(redis, "from_url", fake_from_url)

    assert derived_repair.read_dirty_entries_strict() == []

    assert captured["socket_connect_timeout"] == derived_repair.STRICT_REDIS_TIMEOUT_SECONDS
    assert captured["socket_timeout"] == derived_repair.STRICT_REDIS_TIMEOUT_SECONDS
    assert captured["decode_responses"] is True
    assert client.closed is True


async def test_redis_timeout_fails_closed_as_history_stale(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _StrictReaderRedis(
        {_dirty_key("rb"): "[]"},
        read_error=TimeoutError("redis read timeout"),
    )

    def fake_connection(*, strict: bool = False) -> _StrictReaderRedis:
        assert strict is True
        return client

    monkeypatch.setattr(derived_repair, "_redis_connection", fake_connection)

    with pytest.raises(HistoryStaleError, match="读取历史脏标记失败.*redis read timeout"):
        await strategy_core.StrategySupervisor()._assert_live_history_fresh(_live())

    assert client.closed is True


async def test_freshness_check_outer_timeout_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    release = threading.Event()

    def slow_read() -> list[dict[str, Any]]:
        release.wait(2.0)
        return []

    monkeypatch.setattr(core_bars, "read_dirty_entries_strict", slow_read)
    monkeypatch.setattr(core_bars, "HISTORY_FRESHNESS_READ_TIMEOUT_SECONDS", 0.05)
    try:
        with pytest.raises(HistoryStaleError, match="超时"):
            await strategy_core.StrategySupervisor()._assert_live_history_fresh(_live())
    finally:
        release.set()


async def test_history_stale_warning_window_expires_and_success_clears(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def fake_status(_instance_id: str, _status: str, _error: str | None = None) -> None:
        return None

    monkeypatch.setattr(core_lifecycle, "set_instance_status", fake_status)
    clock = [1000.0]
    monkeypatch.setattr(core_lifecycle.time, "monotonic", lambda: clock[0])
    supervisor = strategy_core.StrategySupervisor()
    message = "历史派生尚未修复一致，拒绝启动预热（symbol=rb timeframe=15m 首个不一致：x）"
    mode = {"fail": True}

    async def run_instance(_instance_id: str) -> None:
        if mode["fail"]:
            raise HistoryStaleError(message)
        return None

    monkeypatch.setattr(supervisor, "_run_instance", run_instance)
    failures: dict[str, int] = {}
    retry_at: dict[str, float] = {}

    with caplog.at_level(logging.WARNING, logger="futures_trading.processes.strategy_core"):
        await supervisor._run_instance_guarded("si-throttle", failures, retry_at)
        clock[0] += 299.0
        await supervisor._run_instance_guarded("si-throttle", failures, retry_at)
        clock[0] += 2.0
        await supervisor._run_instance_guarded("si-throttle", failures, retry_at)
        mode["fail"] = False
        await supervisor._run_instance_guarded("si-throttle", failures, retry_at)
        mode["fail"] = True
        await supervisor._run_instance_guarded("si-throttle", failures, retry_at)

    warnings = [
        record
        for record in caplog.records
        if record.levelno == logging.WARNING
        and "历史新鲜度门禁拦截" in record.getMessage()
        and "si-throttle" in record.getMessage()
    ]
    assert len(warnings) == 3
