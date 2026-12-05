"""derived_repair 共享服务：dirty 读写、加锁重建、compare-delete 清理、一致性检查。"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from datetime import date, datetime, timedelta
from typing import Any

import pandas as pd
import pytest

from futures_trading.common.settings import settings
from futures_trading.processes import derived_repair as dr

TRADING_DAY = date(2026, 11, 6)


def _key(symbol: str) -> str:
    return f"{settings.redis_key_prefix}:md:derived_dirty:{symbol}"


def _lock_key(symbol: str) -> str:
    return f"{settings.redis_key_prefix}:md:derived_repair_lock:{symbol}"


def _global_lock_key() -> str:
    return f"{settings.redis_key_prefix}:md:derived_build_lock"


def _entry(
    symbol: str,
    *,
    late_interval: str = "5m",
    late_ts: str = "2026-11-06T14:55:00",
    created_at: str = "2026-11-06T15:01:00",
) -> dict[str, str]:
    return {
        "symbol": symbol,
        "late_interval": late_interval,
        "late_ts": late_ts,
        "created_at": created_at,
    }


class _FakePipeline:
    """最小 WATCH/MULTI 替身：读走 client，写延迟到 execute。"""

    def __init__(self, client: FakeRedis) -> None:
        self.client = client
        self.ops: list[tuple[str, object, object | None]] = []

    def watch(self, _key: object) -> None:
        return None

    def unwatch(self) -> None:
        return None

    def reset(self) -> None:
        self.ops.clear()

    def get(self, key: object) -> object:
        return self.client.get(key)

    def multi(self) -> None:
        return None

    def set(self, key: object, value: object, **_options: object) -> None:
        self.ops.append(("set", key, value))

    def delete(self, key: object) -> None:
        self.ops.append(("delete", key, None))

    def execute(self) -> list[object]:
        for op, key, value in self.ops:
            if op == "set":
                self.client.values[key] = value
            else:
                self.client.delete(key)
        self.ops.clear()
        return []


class FakeRedis:
    """最小 Redis 替身：scan/get/delete/set/eval/pipeline，可注入异常。"""

    def __init__(
        self,
        values: dict[object, object] | None = None,
        *,
        scan_error: Exception | None = None,
        read_error: Exception | None = None,
        delete_error: Exception | None = None,
        set_error: Exception | None = None,
        pipeline_error: Exception | None = None,
    ) -> None:
        self.values = dict(values or {})
        self.scan_error = scan_error
        self.read_error = read_error
        self.delete_error = delete_error
        self.set_error = set_error
        self.pipeline_error = pipeline_error
        self.deleted: list[object] = []
        self.set_calls: list[tuple[object, object, dict[str, object]]] = []

    def scan_iter(self, match: str) -> object:
        assert match.endswith(":md:derived_dirty:*")
        if self.scan_error is not None:
            raise self.scan_error
        return iter(list(self.values))

    def get(self, key: object) -> object:
        if self.read_error is not None:
            raise self.read_error
        return self.values.get(key)

    def set(self, key: object, value: object, **options: object) -> bool:
        if self.set_error is not None:
            raise self.set_error
        if options.get("nx") and key in self.values:
            return False
        self.values[key] = value
        self.set_calls.append((key, value, dict(options)))
        return True

    def eval(self, _script: str, _numkeys: int, key: object, token: str) -> int:
        if self.values.get(key) == token:
            self.values.pop(key, None)
            return 1
        return 0

    def delete(self, key: object) -> int:
        if self.delete_error is not None:
            raise self.delete_error
        self.deleted.append(key)
        self.values.pop(key, None)
        return 1

    def pipeline(self) -> _FakePipeline:
        if self.pipeline_error is not None:
            raise self.pipeline_error
        return _FakePipeline(self)

    def close(self) -> None:
        return None


def _success_runner(calls: list[list[str]]) -> Callable[[list[str]], bool]:
    def runner(cmd: list[str]) -> bool:
        calls.append(cmd)
        return True

    return runner


class TestReadDirtyEntries:
    """读取 JSON list，补齐 symbol，解析失败只跳过损坏 key。"""

    def test_reads_entries_and_falls_back_symbol_from_key(self) -> None:
        client = FakeRedis(
            {
                _key("rb"): json.dumps(
                    [
                        {
                            "symbol": "rb",
                            "late_interval": "5m",
                            "late_ts": "2026-11-06T14:55:00",
                            "created_at": "2026-11-06T15:01:00",
                        }
                    ]
                ),
                _key("i").encode(): json.dumps(
                    [{"late_interval": "15m", "late_ts": "2026-11-06T14:45:00"}]
                ).encode(),
            }
        )

        entries = dr.read_dirty_entries(client)

        assert [entry["symbol"] for entry in entries] == ["i", "rb"]
        assert entries[0]["late_interval"] == "15m"
        assert entries[0]["late_ts"] == "2026-11-06T14:45:00"
        assert entries[1]["created_at"] == "2026-11-06T15:01:00"

    def test_corrupt_or_non_list_value_is_skipped(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        client = FakeRedis(
            {
                _key("rb"): "{not-json",
                _key("i"): json.dumps({"symbol": "i"}),
                _key("m"): json.dumps([{"symbol": "m", "late_ts": "2026-11-06T14:00:00"}]),
            }
        )

        with caplog.at_level(logging.WARNING, logger="derived_repair"):
            entries = dr.read_dirty_entries(client)

        assert [entry["symbol"] for entry in entries] == ["m"]
        text = "\n".join(rec.getMessage() for rec in caplog.records)
        assert "解析失败" in text
        assert "格式异常" in text

    def test_redis_scan_error_is_fail_soft(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        client = FakeRedis(scan_error=OSError("redis down"))

        with caplog.at_level(logging.WARNING, logger="derived_repair"):
            assert dr.read_dirty_entries(client) == []

        assert any("读取派生脏标记失败" in rec.getMessage() for rec in caplog.records)

    def test_redis_read_error_is_fail_soft(self) -> None:
        client = FakeRedis({_key("rb"): "[]"}, read_error=OSError("read boom"))
        assert dr.read_dirty_entries(client) == []

    def test_non_derived_day_entry_is_filtered_but_key_kept(self) -> None:
        """历史残留 day entry 读取时跳过，但不回写/删除原 key（等 TTL 过期）。"""
        day_entry = _entry("rb", late_interval="day")
        minute_entry = _entry("rb")
        raw = json.dumps([day_entry, minute_entry])
        client = FakeRedis({_key("rb"): raw})

        entries = dr.read_dirty_entries(client)

        assert entries == [minute_entry]
        assert client.values[_key("rb")] == raw

    def test_dirty_symbols_dedupes_and_accepts_strings(self) -> None:
        assert dr.dirty_symbols(
            [{"symbol": "rb"}, {"symbol": "rb"}, {"symbol": "i"}, "ap", ""]
        ) == ["ap", "i", "rb"]

    def test_group_dirty_entries_normalizes_strings(self) -> None:
        grouped = dr.group_dirty_entries([_entry("rb"), "rb", _entry("i"), {"no": 1}])
        assert sorted(grouped) == ["i", "rb"]
        assert [item["symbol"] for item in grouped["rb"]] == ["rb", "rb"]
        assert grouped["i"][0]["late_ts"] == "2026-11-06T14:55:00"

    def test_entry_days_uses_late_ts_and_today(self) -> None:
        entries = [
            {"symbol": "rb", "late_ts": "2026-11-05T21:15:00"},
            {"symbol": "rb", "late_ts": "bad-value"},
        ]
        assert dr.entry_days(entries, TRADING_DAY) == [date(2026, 11, 5), TRADING_DAY]


class TestRepairSymbols:
    """逐 symbol 加锁；锁占用延后、失败保留、成功释放。"""

    def test_only_acquired_symbols_are_rebuilt_with_replace_start(self) -> None:
        calls: list[list[str]] = []
        client = FakeRedis()
        entries = [_entry("rb"), _entry("i"), _entry("rb")]

        outcome = dr.repair_symbols(
            ["rb", "i", "rb"],
            runner=_success_runner(calls),
            lock_client=client,
            entries=entries,
        )

        assert outcome == dr.RepairOutcome(repaired=["i", "rb"], deferred=[], failed=[])
        assert calls == [
            [
                "python3",
                "scripts/data/build_intervals.py",
                "--symbols",
                "i,rb",
                "--replace-start",
                "2026-11-06",
            ]
        ]
        # 自动修复不得退化成全量 --replace
        assert "--replace" not in calls[0]
        # 成功/失败都必须释放锁
        assert not any(str(key).startswith(_lock_key("")) for key in client.values)

    def test_empty_symbols_does_not_run_subprocess(self) -> None:
        calls: list[list[str]] = []
        outcome = dr.repair_symbols(
            [], runner=_success_runner(calls), lock_client=FakeRedis()
        )
        assert outcome.repaired == []
        assert calls == []

    def test_symbol_locked_by_other_process_is_deferred_and_not_rebuilt(self) -> None:
        client = FakeRedis({_lock_key("rb"): "other-token"})
        calls: list[list[str]] = []

        outcome = dr.repair_symbols(
            ["rb", "i"],
            runner=_success_runner(calls),
            lock_client=client,
            entries=[_entry("rb"), _entry("i")],
        )

        assert outcome == dr.RepairOutcome(repaired=["i"], deferred=["rb"], failed=[])
        assert calls == [
            [
                "python3",
                "scripts/data/build_intervals.py",
                "--symbols",
                "i",
                "--replace-start",
                "2026-11-06",
            ]
        ]
        # 他人的锁不能被本进程释放
        assert client.values[_lock_key("rb")] == "other-token"

    def test_all_locked_defers_without_running_subprocess(self) -> None:
        client = FakeRedis({_lock_key("rb"): "other-token"})
        calls: list[list[str]] = []

        outcome = dr.repair_symbols(["rb"], runner=_success_runner(calls), lock_client=client)

        assert outcome.repaired == []
        assert outcome.deferred == ["rb"]
        assert calls == []

    def test_subprocess_failure_is_failed_and_releases_lock(self) -> None:
        client = FakeRedis()
        outcome = dr.repair_symbols(
            ["rb"],
            runner=lambda _cmd: False,
            lock_client=client,
            entries=[_entry("rb")],
        )

        assert outcome == dr.RepairOutcome(repaired=[], deferred=[], failed=["rb"])
        assert _lock_key("rb") not in client.values

    def test_runner_exception_is_failed_and_releases_lock(self) -> None:
        client = FakeRedis()

        def boom(_cmd: list[str]) -> bool:
            assert _lock_key("rb") in client.values
            raise OSError("spawn failed")

        outcome = dr.repair_symbols(
            ["rb"], runner=boom, lock_client=client, entries=[_entry("rb")]
        )

        assert outcome.failed == ["rb"]
        assert _lock_key("rb") not in client.values

    def test_release_token_mismatch_keeps_other_process_lock(self) -> None:
        """锁 TTL 过期后被其它进程重取：旧持有者释放不得误删新锁。"""
        client = FakeRedis()

        def runner(_cmd: list[str]) -> bool:
            client.values[_lock_key("rb")] = "new-owner-token"
            return True

        outcome = dr.repair_symbols(
            ["rb"], runner=runner, lock_client=client, entries=[_entry("rb")]
        )

        assert outcome.repaired == ["rb"]
        assert client.values[_lock_key("rb")] == "new-owner-token"

    def test_redis_unavailable_defers_all_fail_soft(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        client = FakeRedis(set_error=OSError("redis down"))
        calls: list[list[str]] = []

        with caplog.at_level(logging.WARNING, logger="derived_repair"):
            outcome = dr.repair_symbols(
                ["rb", "i"],
                runner=_success_runner(calls),
                lock_client=client,
                entries=[_entry("rb"), _entry("i")],
            )

        assert outcome == dr.RepairOutcome(repaired=[], deferred=["i", "rb"], failed=[])
        assert calls == []
        assert any("获取全局构建锁失败" in rec.getMessage() for rec in caplog.records)

    def test_connection_error_defers_without_running(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def boom() -> Any:
            raise OSError("redis down")

        monkeypatch.setattr(dr, "_redis_connection", boom)
        calls: list[list[str]] = []

        outcome = dr.repair_symbols(
            ["rb"], runner=_success_runner(calls), entries=[_entry("rb")]
        )

        assert outcome.deferred == ["rb"]
        assert outcome.repaired == []
        assert calls == []

    def test_global_lock_held_defers_all_without_per_symbol_locks(self) -> None:
        client = FakeRedis({_global_lock_key(): "maintenance-token"})
        calls: list[list[str]] = []

        outcome = dr.repair_symbols(
            ["rb", "i"],
            runner=_success_runner(calls),
            lock_client=client,
            entries=[_entry("rb"), _entry("i")],
        )

        assert outcome == dr.RepairOutcome(repaired=[], deferred=["i", "rb"], failed=[])
        assert calls == []
        # 他人全局锁不得被删，也不应再取 per-symbol 锁
        assert client.values[_global_lock_key()] == "maintenance-token"
        assert not any(str(key).startswith(_lock_key("")) for key in client.values)

    def test_global_lock_acquired_once_and_released(self) -> None:
        client = FakeRedis()
        calls: list[list[str]] = []

        outcome = dr.repair_symbols(
            ["rb", "i", "ap"],
            runner=_success_runner(calls),
            lock_client=client,
            entries=[_entry("rb"), _entry("i"), _entry("ap")],
        )

        assert outcome.repaired == ["ap", "i", "rb"]
        global_sets = [key for key, _value, _opts in client.set_calls if key == _global_lock_key()]
        assert len(global_sets) == 1
        assert _global_lock_key() not in client.values

    def test_runner_exception_releases_global_lock(self) -> None:
        client = FakeRedis()

        def boom(_cmd: list[str]) -> bool:
            raise OSError("spawn failed")

        outcome = dr.repair_symbols(
            ["rb"], runner=boom, lock_client=client, entries=[_entry("rb")]
        )

        assert outcome.failed == ["rb"]
        assert _global_lock_key() not in client.values


    def test_earliest_late_ts_date_across_symbols_is_used(self) -> None:
        """多品种修复取全部目标中最早的 late_ts 日作为 replace-start。"""
        calls: list[list[str]] = []
        entries = [
            _entry("rb", late_ts="2026-11-06T09:05:00"),
            _entry("i", late_ts="2026-11-05T21:05:00"),
        ]

        outcome = dr.repair_symbols(
            ["rb", "i"],
            runner=_success_runner(calls),
            lock_client=FakeRedis(),
            entries=entries,
        )

        assert outcome.repaired == ["i", "rb"]
        assert calls[0][-2:] == ["--replace-start", "2026-11-05"]
        assert "--replace" not in calls[0]

    def test_symbols_without_valid_late_ts_fail_without_rebuild(self) -> None:
        """无有效 late_ts 时不得猜全量替换：保留脏标记、不派生子进程。"""
        calls: list[list[str]] = []

        outcome = dr.repair_symbols(
            ["rb"],
            runner=_success_runner(calls),
            lock_client=FakeRedis(),
            entries=[{"symbol": "rb", "late_ts": "bad-value"}],
        )

        assert outcome == dr.RepairOutcome(repaired=[], deferred=[], failed=["rb"])
        assert calls == []

    def test_only_symbols_with_valid_late_ts_are_rebuilt(self) -> None:
        calls: list[list[str]] = []
        entries = [_entry("rb"), {"symbol": "i", "late_ts": "bad-value"}]

        outcome = dr.repair_symbols(
            ["rb", "i"],
            runner=_success_runner(calls),
            lock_client=FakeRedis(),
            entries=entries,
        )

        assert outcome == dr.RepairOutcome(repaired=["rb"], deferred=[], failed=["i"])
        assert calls == [
            [
                "python3",
                "scripts/data/build_intervals.py",
                "--symbols",
                "rb",
                "--replace-start",
                "2026-11-06",
            ]
        ]


    def test_day_only_symbol_never_appears_in_repair_command(self) -> None:
        """读取过滤后，仅含 day 残留的品种不产生修复命令，分钟周期照常修复。"""
        client = FakeRedis(
            {
                _key("rb"): json.dumps([_entry("rb", late_interval="3m")]),
                _key("dayonly"): json.dumps(
                    [_entry("dayonly", late_interval="day")]
                ),
            }
        )
        entries = dr.read_dirty_entries(client)
        assert [entry["symbol"] for entry in entries] == ["rb"]
        calls: list[list[str]] = []

        outcome = dr.repair_symbols(
            entries=entries,
            runner=_success_runner(calls),
            lock_client=FakeRedis(),
        )

        assert outcome == dr.RepairOutcome(repaired=["rb"], deferred=[], failed=[])
        assert len(calls) == 1
        command = calls[0]
        assert command[command.index("--symbols") + 1] == "rb"
        assert "dayonly" not in command


class TestClearDirtyEntries:
    """compare-and-delete：只删本轮快照 entry，保留新写入；空则 DEL。"""

    def test_removes_only_snapshot_entries_and_keeps_new_entries(self) -> None:
        old = _entry("rb", late_ts="2026-11-06T14:55:00")
        new = _entry("rb", late_ts="2026-11-06T14:56:00", created_at="2026-11-06T15:05:00")
        client = FakeRedis({_key("rb"): json.dumps([old, new])})

        removed = dr.clear_dirty_entries(client, "rb", [old])

        assert removed == 1
        remaining = json.loads(str(client.values[_key("rb")]))
        assert remaining == [new]

    def test_empty_after_removal_deletes_key(self) -> None:
        old = _entry("rb")
        client = FakeRedis({_key("rb"): json.dumps([old])})

        removed = dr.clear_dirty_entries(client, "rb", [old])

        assert removed == 1
        assert _key("rb") not in client.values
        assert _key("rb") in client.deleted

    def test_unknown_snapshot_is_noop(self) -> None:
        client = FakeRedis({_key("rb"): json.dumps([_entry("rb")])})
        other = _entry("rb", late_ts="2026-11-06T15:00:00")

        assert dr.clear_dirty_entries(client, "rb", [other]) == 0
        assert _key("rb") in client.values

    def test_no_identity_entries_are_not_matched(self) -> None:
        """无时间字段的标记（旧字符串注入）不能误删真实 entry。"""
        client = FakeRedis({_key("rb"): json.dumps([_entry("rb")])})

        assert dr.clear_dirty_entries(client, "rb", [{"symbol": "rb"}]) == 0
        assert _key("rb") in client.values

    def test_missing_key_is_noop(self) -> None:
        assert dr.clear_dirty_entries(FakeRedis(), "rb", [_entry("rb")]) == 0

    def test_corrupt_value_is_noop(self) -> None:
        client = FakeRedis({_key("rb"): "{not-json"})
        assert dr.clear_dirty_entries(client, "rb", [_entry("rb")]) == 0

    def test_day_entry_is_kept_when_minute_entries_are_cleared(self) -> None:
        """分钟周期修复只清 expected；残留 day entry 原样保留（不删原 key）。"""
        day = _entry("rb", late_interval="day")
        minute = _entry("rb")
        client = FakeRedis({_key("rb"): json.dumps([day, minute])})

        removed = dr.clear_dirty_entries(client, "rb", [minute])

        assert removed == 1
        remaining = json.loads(str(client.values[_key("rb")]))
        assert remaining == [day]

    def test_day_only_snapshot_is_never_cleared(self) -> None:
        """即使误传 day 快照，清理也不能删除 day entry。"""
        day = _entry("rb", late_interval="day")
        client = FakeRedis({_key("rb"): json.dumps([day])})

        assert dr.clear_dirty_entries(client, "rb", [day]) == 0
        assert _key("rb") in client.values

    def test_pipeline_error_is_fail_soft(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        client = FakeRedis({_key("rb"): json.dumps([_entry("rb")])}, pipeline_error=OSError("boom"))

        with caplog.at_level(logging.WARNING, logger="derived_repair"):
            removed = dr.clear_dirty_entries(client, "rb", [_entry("rb")])

        assert removed is None
        assert any("清理派生脏标记失败" in rec.getMessage() for rec in caplog.records)


class TestConsistency:
    """只比较指定日最后桶：价格容差 0.01、volume 精确收敛。"""

    @staticmethod
    def _one_minute_frame(
        *,
        day: date = TRADING_DAY,
        close: float = 3505.0,
        volume: float = 10.0,
        count: int = 5,
    ) -> pd.DataFrame:
        start = datetime.combine(day, datetime.min.time()).replace(hour=14, minute=55)
        return pd.DataFrame(
            {
                "ts": pd.to_datetime(
                    [start + timedelta(minutes=i) for i in range(count)]
                ),
                "open": [3500.0 + i for i in range(count)],
                "high": [3502.0 + i for i in range(count)],
                "low": [3498.0 + i for i in range(count)],
                "close": [
                    close if i == count - 1 else 3501.0 + i for i in range(count)
                ],
                "volume": [volume for _ in range(count)],
            }
        )

    @staticmethod
    def _derived_frame(
        *,
        day: date = TRADING_DAY,
        close: float = 3505.0,
        volume: float = 50.0,
    ) -> pd.DataFrame:
        return pd.DataFrame(
            {
                "ts": pd.to_datetime(
                    [datetime.combine(day, datetime.min.time()).replace(hour=14, minute=55)]
                ),
                "open": [3500.0],
                "high": [3506.0],
                "low": [3498.0],
                "close": [close],
                "volume": [volume],
            }
        )

    @classmethod
    def _loader(
        cls, one: pd.DataFrame, derived: pd.DataFrame
    ) -> Callable[[str, str], pd.DataFrame | None]:
        def load(_symbol: str, interval: str) -> pd.DataFrame | None:
            if interval == "1m":
                return one
            if interval == "5m":
                return derived
            return None

        return load

    def test_matching_last_bucket_passes(self) -> None:
        loader = self._loader(self._one_minute_frame(), self._derived_frame())
        assert dr.consistency_issues(["rb"], TRADING_DAY, loader=loader) == []
        assert dr.consistency_ok(["rb"], TRADING_DAY, loader=loader)

    def test_price_difference_over_tolerance_fails(self) -> None:
        loader = self._loader(
            self._one_minute_frame(), self._derived_frame(close=3505.02)
        )
        problems = dr.consistency_issues(["rb"], TRADING_DAY, loader=loader)
        assert any("5m 最后桶 14:55 close 不一致" in problem for problem in problems)
        assert not dr.consistency_ok(["rb"], TRADING_DAY, loader=loader)

    def test_price_difference_within_tolerance_passes(self) -> None:
        loader = self._loader(
            self._one_minute_frame(), self._derived_frame(close=3505.01)
        )
        assert dr.consistency_issues(["rb"], TRADING_DAY, loader=loader) == []

    def test_volume_difference_fails(self) -> None:
        loader = self._loader(
            self._one_minute_frame(), self._derived_frame(volume=51.0)
        )
        problems = dr.consistency_issues(["rb"], TRADING_DAY, loader=loader)
        assert any("volume 不一致" in problem for problem in problems)

    def test_empty_or_no_today_rows_are_skipped(self) -> None:
        stale = self._derived_frame(day=date(2026, 11, 5))
        loader = self._loader(self._one_minute_frame(), stale)
        assert dr.consistency_issues(["rb"], TRADING_DAY, loader=loader) == []

        empty_loader = self._loader(pd.DataFrame(), self._derived_frame())
        assert dr.consistency_issues(["rb"], TRADING_DAY, loader=empty_loader) == []

    def test_derived_today_row_without_matching_1m_bucket_fails(self) -> None:
        one = self._one_minute_frame().assign(
            ts=pd.to_datetime(
                [
                    datetime.combine(TRADING_DAY, datetime.min.time()).replace(
                        hour=9, minute=minute
                    )
                    for minute in range(5)
                ]
            )
        )
        loader = self._loader(one, self._derived_frame())
        problems = dr.consistency_issues(["rb"], TRADING_DAY, loader=loader)
        assert any("无对应 1m 数据" in problem for problem in problems)

    def test_loader_exception_is_fail_closed(self) -> None:
        def boom(_symbol: str, _interval: str) -> pd.DataFrame | None:
            raise OSError("坏文件")

        problems = dr.consistency_issues(["rb"], TRADING_DAY, loader=boom)
        assert any("一致性检查异常" in problem for problem in problems)
        assert not dr.consistency_ok(["rb"], TRADING_DAY, loader=boom)

    def test_no_source_symbol_is_skipped(self) -> None:
        assert dr.consistency_issues(["WH"], TRADING_DAY, loader=lambda *_a: None) == []


class TestGlobalBuildLock:
    """全局构建锁：SET NX EX + token、等待重试、compare-delete 安全释放。"""

    def test_acquire_sets_nx_ex_and_release_only_with_own_token(self) -> None:
        client = FakeRedis()

        token = dr.acquire_global_build_lock(client)

        assert token is not None
        assert client.values[_global_lock_key()] == token
        key, _value, options = client.set_calls[-1]
        assert key == _global_lock_key()
        assert options.get("nx") is True
        assert options.get("ex") == dr.GLOBAL_BUILD_LOCK_TTL_SECONDS
        # 错误 token 不得误删他人锁
        assert dr.release_global_build_lock(client, "other-token") is False
        assert client.values[_global_lock_key()] == token
        assert dr.release_global_build_lock(client, token) is True
        assert _global_lock_key() not in client.values

    def test_locked_without_wait_returns_none(self) -> None:
        client = FakeRedis({_global_lock_key(): "other"})
        assert dr.acquire_global_build_lock(client, 0) is None

    def test_wait_retries_until_released(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class _FlakyRedis(FakeRedis):
            def __init__(self) -> None:
                super().__init__({_global_lock_key(): "other"})
                self.attempts = 0

            def set(self, key: object, value: object, **options: object) -> bool:
                self.attempts += 1
                if self.attempts < 2:
                    return False
                self.values.pop(key, None)
                return super().set(key, value, **options)

        client = _FlakyRedis()
        monkeypatch.setattr(dr.time, "sleep", lambda _seconds: None)

        token = dr.acquire_global_build_lock(client, 5.0)

        assert token is not None
        assert client.attempts == 2

    def test_eval_failure_falls_back_to_token_compare(self) -> None:
        class _EvalBroken(FakeRedis):
            def eval(self, *_args: object, **_kwargs: object) -> int:
                raise OSError("eval unsupported")

        client = _EvalBroken()
        token = dr.acquire_global_build_lock(client)
        assert token is not None

        assert dr.release_global_build_lock(client, token) is True
        assert _global_lock_key() not in client.values


class TestRunFullBuild:
    """全量 build：锁内执行；锁不可用/超时/异常一律 fail-closed。"""

    def test_runs_under_global_lock_and_releases(self) -> None:
        client = FakeRedis()
        inside: list[bool] = []

        def runner(cmd: list[str]) -> bool:
            inside.append(_global_lock_key() in client.values)
            assert cmd == ["python3", "scripts/data/build_intervals.py"]
            return True

        assert dr.run_full_build(runner, lock_client=client, wait_seconds=0) is True
        assert inside == [True]
        assert _global_lock_key() not in client.values

    def test_lock_held_returns_false_without_running(self) -> None:
        client = FakeRedis({_global_lock_key(): "worker-token"})
        calls: list[list[str]] = []

        assert dr.run_full_build(
            _success_runner(calls), lock_client=client, wait_seconds=0
        ) is False
        assert calls == []
        assert client.values[_global_lock_key()] == "worker-token"

    def test_redis_unavailable_is_fail_closed(self) -> None:
        client = FakeRedis(set_error=OSError("redis down"))
        calls: list[list[str]] = []

        assert dr.run_full_build(
            _success_runner(calls), lock_client=client, wait_seconds=0
        ) is False
        assert calls == []

    def test_runner_exception_releases_lock_and_fails(self) -> None:
        client = FakeRedis()

        def boom(_cmd: list[str]) -> bool:
            raise OSError("spawn failed")

        assert dr.run_full_build(boom, lock_client=client, wait_seconds=0) is False
        assert _global_lock_key() not in client.values
