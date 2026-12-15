"""repair_worker：交易中/锁占用延后、收盘修复、一致性通过才 compare-delete 清 dirty。"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from datetime import date, datetime
from pathlib import Path
from typing import Any

import pytest

from futures_trading.common.settings import settings
from futures_trading.processes import derived_consistency, derived_repair, repair_worker
from futures_trading.processes.derived_repair import RepairOutcome
from futures_trading.processes.repair_observability import reset_summary_throttle

from ._redis_fakes import FakePipeline as _FakePipeline

REPO_ROOT = Path(__file__).resolve().parents[3]
COMPOSE = REPO_ROOT / ".devcontainer" / "docker-compose.devcontainer.yml"


def _service_block(text: str, name: str) -> str:
    """截取 compose 中指定服务块（与 validation compose 测试同构）。"""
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
    """去掉注释行，避免注释里的关键词干扰安全断言。"""
    return "\n".join(line for line in block.splitlines() if not line.lstrip().startswith("#"))


def _entry(symbol: str, late_ts: str = "2026-11-06T14:55:00") -> dict[str, str]:
    return {
        "symbol": symbol,
        "late_interval": "5m",
        "late_ts": late_ts,
        "created_at": "2026-11-06T15:01:00",
    }


def _outcome(
    *,
    repaired: list[str] | None = None,
    deferred: list[str] | None = None,
    failed: list[str] | None = None,
    incomplete: list[str] | None = None,
) -> RepairOutcome:
    return RepairOutcome(
        repaired=repaired or [],
        deferred=deferred or [],
        failed=failed or [],
        incomplete=incomplete or [],
    )


def _repairer_recording(
    repaired: list[list[str]],
) -> Callable[[list[str]], RepairOutcome]:
    def repairer(symbols: list[str]) -> RepairOutcome:
        repaired.append(symbols)
        return _outcome(repaired=symbols)

    return repairer


def _clearer_recording(
    cleared: list[tuple[str, list[dict[str, Any]]]],
) -> Callable[[Any, str, list[dict[str, Any]]], int]:
    def clearer(_client: Any, symbol: str, entries: list[dict[str, Any]]) -> int:
        cleared.append((symbol, entries))
        return 1

    return clearer


def _consistency_recording(
    checks: list[tuple[list[str], date]],
) -> Callable[[list[str], date], list[str]]:
    def checker(symbols: list[str], day: date) -> list[str]:
        checks.append((symbols, day))
        return []

    return checker


def _build_recorder(built: list[list[str]]) -> Callable[[list[str]], bool]:
    def runner(cmd: list[str]) -> bool:
        built.append(cmd)
        return True

    return runner


class _FakeRedis:
    """最小 dirty/锁 Redis 替身，供 worker 默认 clearer 使用。"""

    def __init__(self, values: dict[object, object] | None = None) -> None:
        self.values = dict(values or {})
        self.deleted: list[object] = []

    def __getitem__(self, key: object) -> object:
        return self.values[key]

    def __contains__(self, key: object) -> bool:
        return key in self.values

    def get(self, key: object) -> object:
        return self.values.get(key)

    def set(self, key: object, value: object, **options: object) -> bool:
        if options.get("nx") and key in self.values:
            return False
        self.values[key] = value
        return True

    def delete(self, key: object) -> int:
        self.deleted.append(key)
        self.values.pop(key, None)
        return 1

    def eval(self, _script: str, _numkeys: int, key: object, token: str) -> int:
        if self.values.get(key) == token:
            self.values.pop(key, None)
            return 1
        return 0

    def pipeline(self) -> _FakePipeline:
        return _FakePipeline(self)

    def close(self) -> None:
        return None


class TestRepairCycle:
    @pytest.fixture(autouse=True)
    def _complete_last_1m(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """默认检查读生产数据；本类统一放行 build 前置，避免依赖磁盘状态。

        受影响桶前置校验默认返回“不一致”，保持本类关心的 window/lock/build
        流程；需要“已一致”的用例在测试内显式覆盖。
        """
        monkeypatch.setattr(derived_repair, "incomplete_last_minute", lambda _s, _e: None)
        monkeypatch.setattr(
            repair_worker,
            "entries_consistency_issues",
            lambda _s, _e, **_kwargs: ["test: 受影响桶不一致"],
        )
        reset_summary_throttle()

    def test_symbol_in_trading_window_is_deferred(self) -> None:
        repaired: list[list[str]] = []
        cleared: list[tuple[str, list[dict[str, Any]]]] = []

        counts = repair_worker.repair_cycle(
            entries_reader=lambda: [_entry("rb")],
            window_checker=lambda _symbols: True,
            repairer=_repairer_recording(repaired),
            consistency_checker=lambda *_a: [],
            clearer=_clearer_recording(cleared),
            now=datetime(2026, 11, 6, 15, 30),
        )

        assert repaired == []
        assert cleared == []
        # created_at=2026-11-06T15:01:00，now=15:30 → 最老 dirty 29 分钟。
        assert counts == {
            "symbols": 1,
            "entries": 1,
            "already_consistent": 0,
            "window_deferred": 1,
            "lock_deferred": 0,
            "incomplete": 0,
            "repaired": 0,
            "failed": 0,
            "consistency_failed": 0,
            "cleared": 0,
            "oldest_age": 29 * 60,
        }

    def test_closed_symbol_is_repaired_checked_and_cleared(self) -> None:
        entries = [_entry("rb", "2026-11-05T14:55:00")]
        repaired: list[list[str]] = []
        checks: list[tuple[list[str], date]] = []
        cleared: list[tuple[str, list[dict[str, Any]]]] = []

        counts = repair_worker.repair_cycle(
            entries_reader=lambda: entries,
            window_checker=lambda _symbols: False,
            repairer=_repairer_recording(repaired),
            consistency_checker=_consistency_recording(checks),
            clearer=_clearer_recording(cleared),
        )

        assert repaired == [["rb"]]
        # 只检查 dirty late_ts 所属交易日，无 entry 的今天不再顺带检查。
        assert checks == [(["rb"], date(2026, 11, 5))]
        assert cleared == [("rb", entries)]
        assert counts["repaired"] == 1
        assert counts["cleared"] == 1

    @pytest.mark.parametrize(
        ("late_ts", "expected_day"),
        [
            ("2026-12-10T14:55:00", date(2026, 12, 10)),
            ("2026-12-11T14:55:00", date(2026, 12, 11)),
        ],
    )
    def test_only_late_ts_day_is_checked_and_cleared(self, late_ts: str, expected_day: date) -> None:
        """只查 dirty late_ts 所属日：12-11 无 1m 不阻断 12-10 的清理。"""
        entries = [_entry("rb", late_ts)]
        checks: list[tuple[list[str], date]] = []
        cleared: list[tuple[str, list[dict[str, Any]]]] = []

        counts = repair_worker.repair_cycle(
            entries_reader=lambda: entries,
            window_checker=lambda _symbols: False,
            repairer=_repairer_recording([]),
            consistency_checker=_consistency_recording(checks),
            clearer=_clearer_recording(cleared),
        )

        assert checks == [(["rb"], expected_day)]
        assert cleared == [("rb", entries)]
        assert counts["cleared"] == 1

    def test_repair_failure_keeps_dirty(self) -> None:
        cleared: list[tuple[str, list[dict[str, Any]]]] = []

        counts = repair_worker.repair_cycle(
            entries_reader=lambda: [_entry("rb")],
            window_checker=lambda _symbols: False,
            repairer=lambda symbols: _outcome(failed=symbols),
            consistency_checker=lambda *_a: [],
            clearer=_clearer_recording(cleared),
        )

        assert cleared == []
        assert counts["failed"] == 1
        assert counts["cleared"] == 0

    def test_lock_deferred_keeps_dirty_and_counts_as_deferred(self) -> None:
        cleared: list[tuple[str, list[dict[str, Any]]]] = []

        counts = repair_worker.repair_cycle(
            entries_reader=lambda: [_entry("rb")],
            window_checker=lambda _symbols: False,
            repairer=lambda symbols: _outcome(deferred=symbols),
            consistency_checker=lambda *_a: [],
            clearer=_clearer_recording(cleared),
        )

        assert cleared == []
        assert counts["lock_deferred"] == 1
        assert counts["window_deferred"] == 0
        assert counts["incomplete"] == 0
        assert counts["repaired"] == 0
        assert counts["failed"] == 0

    def test_consistency_failure_keeps_dirty(self) -> None:
        cleared: list[tuple[str, list[dict[str, Any]]]] = []

        counts = repair_worker.repair_cycle(
            entries_reader=lambda: [_entry("rb")],
            window_checker=lambda _symbols: False,
            repairer=lambda symbols: _outcome(repaired=symbols),
            consistency_checker=lambda *_a: ["rb: 5m 最后桶 close 不一致"],
            clearer=_clearer_recording(cleared),
        )

        assert cleared == []
        assert counts["consistency_failed"] == 1
        assert counts["cleared"] == 0

    def test_clear_exception_keeps_dirty(self) -> None:
        def boom(_client: Any, _symbol: str, _entries: list[dict[str, str]]) -> int:
            raise OSError("redis down")

        counts = repair_worker.repair_cycle(
            entries_reader=lambda: [_entry("rb")],
            window_checker=lambda _symbols: False,
            repairer=lambda symbols: _outcome(repaired=symbols),
            consistency_checker=lambda *_a: [],
            clearer=boom,
        )

        assert counts["cleared"] == 0

    def test_clear_returning_none_keeps_dirty(self) -> None:
        counts = repair_worker.repair_cycle(
            entries_reader=lambda: [_entry("rb")],
            window_checker=lambda _symbols: False,
            repairer=lambda symbols: _outcome(repaired=symbols),
            consistency_checker=lambda *_a: [],
            clearer=lambda _client, _symbol, _entries: None,
        )

        assert counts["cleared"] == 0

    def test_default_clear_compare_delete_keeps_new_entries(self) -> None:
        old = _entry("rb", "2026-11-06T14:55:00")
        new = {
            "symbol": "rb",
            "late_interval": "5m",
            "late_ts": "2026-11-06T14:56:00",
            "created_at": "2026-11-06T15:05:00",
        }
        dirty_key = f"{settings.redis_key_prefix}:md:derived_dirty:rb"
        client = _FakeRedis({dirty_key: json.dumps([old, new])})

        # 本轮读取快照只包含 old，清 dirty 时必须保留轮中新增的 new。
        counts = repair_worker.repair_cycle(
            entries_reader=lambda: [old],
            window_checker=lambda _symbols: False,
            repairer=lambda symbols: _outcome(repaired=symbols),
            consistency_checker=lambda *_a: [],
            redis_client=client,
        )

        assert counts["cleared"] == 1
        assert json.loads(str(client.values[dirty_key])) == [new]

    def test_shared_lock_prevents_build_when_other_service_holds_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """maintenance/其它 worker 持有锁时，本轮直接延后且不调用 build。"""
        lock_key = f"{settings.redis_key_prefix}:md:derived_repair_lock:rb"
        client = _FakeRedis({lock_key: "other-service-token"})
        built: list[list[str]] = []
        monkeypatch.setattr(
            derived_repair,
            "_run_command",
            _build_recorder(built),
        )

        counts = repair_worker.repair_cycle(
            entries_reader=lambda: [_entry("rb")],
            window_checker=lambda _symbols: False,
            consistency_checker=lambda *_a: [],
            redis_client=client,
        )

        assert built == []
        assert counts["lock_deferred"] == 1
        assert counts["repaired"] == 0
        assert client.values[lock_key] == "other-service-token"

    def test_global_build_lock_prevents_build(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """maintenance 全量 build 持有全局构建锁时本轮不 build。"""
        lock_key = f"{settings.redis_key_prefix}:md:derived_build_lock"
        client = _FakeRedis({lock_key: "maintenance-token"})
        built: list[list[str]] = []
        monkeypatch.setattr(
            derived_repair,
            "_run_command",
            _build_recorder(built),
        )

        counts = repair_worker.repair_cycle(
            entries_reader=lambda: [_entry("rb")],
            window_checker=lambda _symbols: False,
            consistency_checker=lambda *_a: [],
            redis_client=client,
        )

        assert built == []
        assert counts["lock_deferred"] == 1
        assert counts["repaired"] == 0
        assert client.values[lock_key] == "maintenance-token"

    def test_build_runs_under_global_lock_and_releases(self, monkeypatch: pytest.MonkeyPatch) -> None:
        lock_key = f"{settings.redis_key_prefix}:md:derived_build_lock"
        client = _FakeRedis()
        inside: list[bool] = []

        def runner(_cmd: list[str]) -> bool:
            inside.append(lock_key in client.values)
            return True

        monkeypatch.setattr(derived_repair, "_run_command", runner)

        counts = repair_worker.repair_cycle(
            entries_reader=lambda: [_entry("rb")],
            window_checker=lambda _symbols: False,
            consistency_checker=lambda *_a: [],
            redis_client=client,
        )

        assert inside == [True]
        assert lock_key not in client.values
        assert counts["repaired"] == 1

    def test_redis_unavailable_defers_without_building(self, monkeypatch: pytest.MonkeyPatch) -> None:
        class _BrokenRedis(_FakeRedis):
            def set(self, _key: object, _value: object, **_options: object) -> bool:
                raise OSError("redis down")

        built: list[list[str]] = []
        monkeypatch.setattr(
            derived_repair,
            "_run_command",
            _build_recorder(built),
        )

        counts = repair_worker.repair_cycle(
            entries_reader=lambda: [_entry("rb")],
            window_checker=lambda _symbols: False,
            consistency_checker=lambda *_a: [],
            redis_client=_BrokenRedis(),
        )

        assert built == []
        assert counts["lock_deferred"] == 1
        assert counts["repaired"] == 0

    def test_missing_outcome_entries_are_treated_as_failed(self) -> None:
        """注入实现漏报品种时按失败保留 dirty，不清标记。"""
        cleared: list[tuple[str, list[dict[str, Any]]]] = []

        counts = repair_worker.repair_cycle(
            entries_reader=lambda: [_entry("rb")],
            window_checker=lambda _symbols: False,
            repairer=lambda _symbols: _outcome(),
            consistency_checker=lambda *_a: [],
            clearer=_clearer_recording(cleared),
        )

        assert cleared == []
        assert counts["failed"] == 1

    def test_window_checker_exception_defers_conservatively(self) -> None:
        def boom(_symbols: list[str]) -> bool:
            raise OSError("clock broken")

        repaired: list[list[str]] = []
        counts = repair_worker.repair_cycle(
            entries_reader=lambda: [_entry("rb")],
            window_checker=boom,
            repairer=_repairer_recording(repaired),
            consistency_checker=lambda *_a: [],
            clearer=lambda _client, _symbol, _entries: 1,
        )

        assert repaired == []
        assert counts["window_deferred"] == 1
        assert counts["lock_deferred"] == 0

    def test_rebuild_logs_info(self, caplog: pytest.LogCaptureFixture) -> None:
        """真实重建成功输出 INFO；无进展/一致清标记仍不输出 INFO。"""
        with caplog.at_level(logging.DEBUG, logger="repair_worker"):
            repair_worker.repair_cycle(
                entries_reader=lambda: [_entry("rb")],
                window_checker=lambda _symbols: False,
                repairer=lambda symbols: _outcome(repaired=symbols),
                consistency_checker=lambda *_a: [],
                clearer=lambda _client, _symbol, _entries: 1,
            )

        records = [record for record in caplog.records if record.name == "repair_worker"]
        rebuilt = [record for record in records if "history_materialization=REBUILT" in record.getMessage()]
        assert len(rebuilt) == 1
        assert rebuilt[0].levelno == logging.INFO
        assert "symbols=rb" in rebuilt[0].getMessage()
        assert not any("repair_worker round:" in record.getMessage() for record in records)
        assert not any("dirty=" in record.getMessage() for record in records)

    def test_no_progress_is_silent_at_info(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.INFO, logger="repair_worker"):
            repair_worker.repair_cycle(
                entries_reader=lambda: [_entry("rb")],
                window_checker=lambda _symbols: False,
                repairer=lambda symbols: _outcome(deferred=symbols),
                consistency_checker=lambda *_a: [],
                clearer=lambda _client, _symbol, _entries: 1,
            )

        records = [record for record in caplog.records if record.name == "repair_worker"]
        assert all(record.levelno != logging.INFO for record in records)
        assert not any("history_materialization=REBUILT" in record.getMessage() for record in records)

    def test_no_dirty_does_nothing(self) -> None:
        repaired: list[list[str]] = []
        counts = repair_worker.repair_cycle(
            entries_reader=lambda: [],
            repairer=_repairer_recording(repaired),
        )
        assert repaired == []
        assert counts["symbols"] == 0
        assert counts["entries"] == 0
        assert counts["oldest_age"] is None

    def test_future_created_at_never_yields_negative_age(self) -> None:
        """created_at 晚于 now（时钟偏差）时年龄按 0，不产生负数。"""
        future = {**_entry("rb"), "created_at": "2026-11-06T16:05:00"}

        counts = repair_worker.repair_cycle(
            entries_reader=lambda: [future],
            window_checker=lambda _symbols: True,
            now=datetime(2026, 11, 6, 16, 0),
        )

        assert counts["oldest_age"] == 0

    @pytest.mark.parametrize("created_at", ["", "not-a-date"])
    def test_invalid_created_at_yields_none(self, created_at: str) -> None:
        """created_at 缺失/非法时 oldest_age 保持 None，不伪造年龄。"""
        entry = {**_entry("rb"), "created_at": created_at}

        counts = repair_worker.repair_cycle(
            entries_reader=lambda: [entry],
            window_checker=lambda _symbols: True,
            now=datetime(2026, 11, 6, 16, 0),
        )

        assert counts["oldest_age"] is None

    def test_mixed_future_and_past_uses_positive_age(self) -> None:
        """未来 entry 归零，但存在过去 entry 时仍取最老的正年龄。"""
        old = {**_entry("rb"), "created_at": "2026-11-06T15:00:00"}
        future = {**_entry("rb", late_ts="2026-11-06T15:50:00"), "created_at": "2026-11-06T16:30:00"}

        counts = repair_worker.repair_cycle(
            entries_reader=lambda: [old, future],
            window_checker=lambda _symbols: True,
            now=datetime(2026, 11, 6, 16, 0),
        )

        assert counts["oldest_age"] == 60 * 60

    def test_default_repair_uses_replace_start(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client = _FakeRedis()
        built: list[list[str]] = []
        monkeypatch.setattr(derived_repair, "_run_command", _build_recorder(built))

        counts = repair_worker.repair_cycle(
            entries_reader=lambda: [_entry("rb", "2026-11-05T21:05:00")],
            window_checker=lambda _symbols: False,
            consistency_checker=lambda *_a: [],
            redis_client=client,
        )

        assert built == [
            [
                "python3",
                "scripts/data/build_intervals.py",
                "--symbols",
                "rb",
                "--replace-start",
                "2026-11-05",
            ]
        ]
        assert "--replace" not in built[0]
        assert counts["repaired"] == 1

    def test_no_valid_late_ts_does_not_guess_full_replace(self, monkeypatch: pytest.MonkeyPatch) -> None:
        built: list[list[str]] = []
        monkeypatch.setattr(derived_repair, "_run_command", _build_recorder(built))

        counts = repair_worker.repair_cycle(
            entries_reader=lambda: [_entry("rb", "bad-value")],
            window_checker=lambda _symbols: False,
            consistency_checker=lambda *_a: [],
            redis_client=_FakeRedis(),
        )

        assert built == []
        assert counts["failed"] == 1
        assert counts["repaired"] == 0

    def test_default_checker_keeps_dirty_on_skipped(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """默认一致性检查遇到 skipped（无法验证）不得 compare-delete。"""
        monkeypatch.setattr(
            repair_worker,
            "consistency_report",
            lambda _symbols, day, **_kwargs: derived_consistency.ConsistencyReport(
                day=day,
                skipped=(derived_consistency.ConsistencyIssue("rb", "1m", "", "skipped", "rb: 1m 无数据，跳过"),),
            ),
        )
        cleared: list[tuple[str, list[dict[str, Any]]]] = []

        counts = repair_worker.repair_cycle(
            entries_reader=lambda: [_entry("rb")],
            window_checker=lambda _symbols: False,
            repairer=lambda symbols: _outcome(repaired=symbols),
            clearer=_clearer_recording(cleared),
        )

        assert counts["consistency_failed"] == 1
        assert cleared == []

    def test_default_checker_allows_no_source_whitelist(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """NO_SOURCE 品种的 skipped 不阻塞 cleanup（显式白名单）。"""
        monkeypatch.setattr(
            repair_worker,
            "consistency_report",
            lambda _symbols, day, **_kwargs: derived_consistency.ConsistencyReport(
                day=day,
                skipped=(derived_consistency.ConsistencyIssue("jr", "*", "", "skipped", "jr: NO_SOURCE 品种跳过"),),
            ),
        )
        entries = [_entry("jr")]
        cleared: list[tuple[str, list[dict[str, Any]]]] = []

        counts = repair_worker.repair_cycle(
            entries_reader=lambda: entries,
            window_checker=lambda _symbols: False,
            repairer=_repairer_recording([]),
            clearer=_clearer_recording(cleared),
        )

        assert counts["cleared"] == 1
        assert cleared == [("jr", entries)]


class TestExactSessionWindow:
    """修复窗口用 exact static_sessions + is_tradable，不用宽窗口。"""

    def _run(self, symbol: str, moment: datetime) -> tuple[list[list[str]], dict[str, int | None]]:
        repaired: list[list[str]] = []
        counts = repair_worker.repair_cycle(
            entries_reader=lambda: [_entry(symbol)],
            now=moment,
            affected_checker=lambda _symbol, _entries: ["test: 受影响桶不一致"],
            repairer=_repairer_recording(repaired),
            consistency_checker=lambda *_a: [],
            clearer=lambda _client, _symbol, _entries: 1,
        )
        return repaired, counts

    def test_ap_2100_has_no_night_session_and_is_repairable(self) -> None:
        repaired, counts = self._run("ap", datetime(2026, 12, 10, 21, 0))
        assert repaired == [["ap"]]
        assert counts["window_deferred"] == 0
        assert counts["lock_deferred"] == 0

    def test_au_0200_still_in_night_session_is_deferred(self) -> None:
        repaired, counts = self._run("au", datetime(2026, 12, 11, 2, 0))
        assert repaired == []
        assert counts["window_deferred"] == 1

    def test_unknown_symbol_is_deferred_conservatively(self) -> None:
        repaired, counts = self._run("zz", datetime(2026, 12, 10, 21, 0))
        assert repaired == []
        assert counts["window_deferred"] == 1


class TestComposeRepairWorker:
    """compose 安全边界：只挂 backend，不暴露 .devcontainer/.env 业务凭证。"""

    def test_compose_repair_worker_mounts_backend_only(self) -> None:
        text = COMPOSE.read_text(encoding="utf-8")
        block = _config_lines(_service_block(text, "repair_worker"))

        assert "../backend:/workspace/backend:delegated" in block
        assert "- ..:/workspace:delegated" not in block
        assert "/workspace/.devcontainer/.env" not in block
        assert "working_dir: /workspace/backend" in block
        assert "PYTHONPATH=src" in block
        # 不注入 DB/CTP/TQ 凭证，也不使用 env_file 整包加载 .devcontainer/.env。
        assert "env_file" not in block
        assert "DATABASE_URL" not in block
        assert "CTP_" not in block
        assert "TTS_" not in block
        assert "TQ_" not in block


class TestIntervalConfig:
    def test_default_is_60_seconds(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(repair_worker.REPAIR_INTERVAL_ENV, raising=False)
        assert repair_worker._configured_interval() == 60

    def test_env_override(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(repair_worker.REPAIR_INTERVAL_ENV, "15")
        assert repair_worker._configured_interval() == 15

    @pytest.mark.parametrize("value", ["0", "-5", "abc", "1.5"])
    def test_invalid_env_fails_closed(self, monkeypatch: pytest.MonkeyPatch, value: str) -> None:
        monkeypatch.setenv(repair_worker.REPAIR_INTERVAL_ENV, value)
        with pytest.raises(ValueError, match="非法|越界"):
            repair_worker._configured_interval()
