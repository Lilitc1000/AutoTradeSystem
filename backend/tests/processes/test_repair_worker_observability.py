"""repair_worker 观测与分类：前置受影响桶校验、日志收敛、Redis 快照不变。"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta
from typing import Any

import pytest

from futures_trading.common.settings import settings
from futures_trading.processes import repair_worker
from futures_trading.processes.derived_repair import RepairOutcome
from futures_trading.processes.repair_observability import reset_summary_throttle

from .test_repair_worker import _clearer_recording, _entry, _FakeRedis, _outcome


class TestRepairCycleObservability:
    @pytest.fixture(autouse=True)
    def _setup(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # 本类关注分类/日志：前置校验统一返回“不一致”，保留原流程。
        monkeypatch.setattr(
            repair_worker,
            "entries_consistency_issues",
            lambda _symbol, _entries, **_kwargs: ["test: 受影响桶不一致"],
        )
        reset_summary_throttle()

    def test_categories_are_mutually_exclusive(self) -> None:
        """window/lock/incomplete/failed 各自独立计数，不混入旧 ``deferred``。"""
        entries = [_entry(symbol) for symbol in ("win", "lock", "inc", "fail")]

        def repairer(symbols: list[str]) -> RepairOutcome:
            assert symbols == ["fail", "inc", "lock"]
            return _outcome(deferred=["lock"], incomplete=["inc"], failed=["fail"])

        counts = repair_worker.repair_cycle(
            entries_reader=lambda: entries,
            window_checker=lambda symbols: symbols == ["win"],
            repairer=repairer,
            consistency_checker=lambda *_a: [],
            clearer=lambda _client, _symbol, _entries: 1,
        )

        assert counts["window_deferred"] == 1
        assert counts["lock_deferred"] == 1
        assert counts["incomplete"] == 1
        assert counts["failed"] == 1
        assert counts["already_consistent"] == 0
        assert counts["repaired"] == 0
        assert counts["cleared"] == 0
        assert "deferred" not in counts
        assert counts["window_deferred"] + counts["lock_deferred"] + counts["incomplete"] + counts["failed"] == 4

    def test_idle_summary_reports_symbols_and_entries_only_debug(self, caplog: pytest.LogCaptureFixture) -> None:
        """81 个 dirty 品种 / 411 条 entry：内部 DEBUG 同时给出两字段，不刷 INFO。"""
        symbols = [f"s{index:02d}" for index in range(81)]
        entries = [
            dict(_entry(symbol, late_ts=f"2026-11-06T14:{minute:02d}:00")) for symbol in symbols for minute in range(5)
        ]
        entries.extend(dict(_entry(symbols[index], late_ts=f"2026-11-06T15:{index:02d}:00")) for index in range(6))
        assert len(entries) == 411

        with caplog.at_level(logging.DEBUG, logger="repair_worker"):
            counts = repair_worker.repair_cycle(
                entries_reader=lambda: entries,
                window_checker=lambda _symbols: True,
                clearer=lambda _client, _symbol, _entries: 1,
                # 固定 now，避免 created_at=2026-11-06 在当前时间下超过 2 个交易日
                # 触发 OLDEST_AGE_OVERDUE，破坏“正常只 DEBUG”断言。
                now=datetime(2026, 11, 6, 16, 0),
            )

        assert counts["symbols"] == 81
        assert counts["entries"] == 411
        assert counts["window_deferred"] == 81
        records = [record for record in caplog.records if record.name == "repair_worker"]
        assert all(record.levelno < logging.INFO for record in records)
        messages = [record.getMessage() for record in records]
        idle = [message for message in messages if message.startswith("history_materialization=idle")]
        assert len(idle) == 1
        assert "symbols=81 entries=411" in idle[0]
        assert "window_deferred=81 lock_deferred=0 incomplete=0" in idle[0]
        assert "oldest_age=" in idle[0]
        assert not any("repair_worker round:" in message for message in messages)
        assert not any("dirty=" in message for message in messages)

    def test_window_waiting_is_debug_only(self, caplog: pytest.LogCaptureFixture) -> None:
        """窗口内等待每轮只 DEBUG，不再每分钟 INFO 心跳。"""
        base = datetime(2026, 11, 6, 16, 0)

        with caplog.at_level(logging.DEBUG, logger="repair_worker"):
            for index in range(5):
                repair_worker.repair_cycle(
                    entries_reader=lambda: [_entry("rb")],
                    window_checker=lambda _symbols: True,
                    clearer=lambda _client, _symbol, _entries: 1,
                    now=base + timedelta(seconds=index * 60),
                )

        records = [record for record in caplog.records if record.name == "repair_worker"]
        assert all(record.levelno < logging.INFO for record in records)
        idles = [record for record in records if "history_materialization=idle" in record.getMessage()]
        assert len(idles) == 5
        assert "window_deferred=1" in idles[-1].getMessage()

    def test_needs_rebuild_warning_is_throttled(self, caplog: pytest.LogCaptureFixture) -> None:
        """窗口外真不一致：同 symbols 状态 600s 内只一条 NEEDS_REBUILD。"""
        base = datetime(2026, 11, 6, 16, 0)

        with caplog.at_level(logging.WARNING, logger="repair_worker"):
            for index in range(5):
                repair_worker.repair_cycle(
                    entries_reader=lambda: [_entry("rb")],
                    window_checker=lambda _symbols: False,
                    repairer=lambda symbols: _outcome(deferred=symbols),
                    consistency_checker=lambda *_a: [],
                    clearer=lambda _client, _symbol, _entries: 1,
                    now=base + timedelta(seconds=index * 60),
                )
            # 无 dirty 一轮：清空节流。
            repair_worker.repair_cycle(entries_reader=lambda: [], now=base + timedelta(seconds=300))
            repair_worker.repair_cycle(
                entries_reader=lambda: [_entry("rb")],
                window_checker=lambda _symbols: False,
                repairer=lambda symbols: _outcome(deferred=symbols),
                consistency_checker=lambda *_a: [],
                clearer=lambda _client, _symbol, _entries: 1,
                now=base + timedelta(seconds=360),
            )

        warnings = [
            record for record in caplog.records if "history_materialization=NEEDS_REBUILD" in record.getMessage()
        ]
        assert len(warnings) == 2
        assert "symbols=rb" in warnings[0].getMessage()
        assert "reasons=" in warnings[0].getMessage()

    def test_needs_rebuild_warning_on_symbol_change(self, caplog: pytest.LogCaptureFixture) -> None:
        """同 600s 内 symbols 集合变化：立即输出，不隐藏新状态。"""
        base = datetime(2026, 11, 6, 16, 0)

        with caplog.at_level(logging.WARNING, logger="repair_worker"):
            repair_worker.repair_cycle(
                entries_reader=lambda: [_entry("rb")],
                window_checker=lambda _symbols: False,
                repairer=lambda symbols: _outcome(deferred=symbols),
                consistency_checker=lambda *_a: [],
                clearer=lambda _client, _symbol, _entries: 1,
                now=base,
            )
            repair_worker.repair_cycle(
                entries_reader=lambda: [_entry("rb"), _entry("ag")],
                window_checker=lambda _symbols: False,
                repairer=lambda symbols: _outcome(deferred=symbols),
                consistency_checker=lambda *_a: [],
                clearer=lambda _client, _symbol, _entries: 1,
                now=base + timedelta(seconds=60),
            )

        warnings = [
            record for record in caplog.records if "history_materialization=NEEDS_REBUILD" in record.getMessage()
        ]
        assert len(warnings) == 2
        assert "symbols=rb" in warnings[0].getMessage()
        assert "symbols=ag,rb" in warnings[1].getMessage()

    def test_failure_summaries_are_warning(self, caplog: pytest.LogCaptureFixture) -> None:
        """failed / consistency_failed 始终 WARNING，使用 history_materialization=FAILED。"""
        with caplog.at_level(logging.WARNING, logger="repair_worker"):
            repair_worker.repair_cycle(
                entries_reader=lambda: [_entry("rb")],
                window_checker=lambda _symbols: False,
                repairer=lambda symbols: _outcome(failed=symbols),
                consistency_checker=lambda *_a: [],
                clearer=lambda _client, _symbol, _entries: 1,
            )
            repair_worker.repair_cycle(
                entries_reader=lambda: [_entry("rb")],
                window_checker=lambda _symbols: False,
                repairer=lambda symbols: _outcome(repaired=symbols),
                consistency_checker=lambda *_a: ["rb: 5m 最后桶 close 不一致"],
                clearer=lambda _client, _symbol, _entries: 1,
            )

        failures = [record for record in caplog.records if "history_materialization=FAILED" in record.getMessage()]
        assert len(failures) == 2
        assert "failed=1 consistency_failed=0" in failures[0].getMessage()
        assert "failed=0 consistency_failed=1" in failures[1].getMessage()
        assert "rb: 5m 最后桶 close 不一致" in failures[1].getMessage()

    def test_window_round_keeps_dirty_redis_value_unchanged(self) -> None:
        """前置校验不一致且窗口内：不 build/不清，dirty key/value 快照完全一致。"""
        old = _entry("rb")
        dirty_key = f"{settings.redis_key_prefix}:md:derived_dirty:rb"
        client = _FakeRedis({dirty_key: json.dumps([old], ensure_ascii=False)})
        before = dict(client.values)

        counts = repair_worker.repair_cycle(
            entries_reader=lambda: [old],
            window_checker=lambda _symbols: True,
            clearer=lambda _client, _symbol, _entries: 1,
            redis_client=client,
            now=datetime(2026, 11, 6, 15, 30),
        )

        assert counts["window_deferred"] == 1
        assert counts["already_consistent"] == 0
        assert client.values == before


class TestAffectedBucketPrecheck:
    """repair_worker 前置受影响桶校验：一致直接清、异常 fail-closed。"""

    @pytest.fixture(autouse=True)
    def _reset_summary(self) -> None:
        reset_summary_throttle()

    @staticmethod
    def _run_cycle(
        *,
        window: bool,
    ) -> tuple[dict[str, int | None], list[list[str]], list[tuple[str, list[dict[str, Any]]]]]:
        """跑一轮固定 rb dirty 的修复，返回计数与 build/clear 记录。"""
        built: list[list[str]] = []
        cleared: list[tuple[str, list[dict[str, Any]]]] = []
        counts = repair_worker.repair_cycle(
            entries_reader=lambda: [_entry("rb")],
            window_checker=lambda _symbols: window,
            repairer=lambda symbols: built.append(symbols) or _outcome(repaired=symbols),
            consistency_checker=lambda *_a: [],
            clearer=_clearer_recording(cleared),
        )
        return counts, built, cleared

    def test_consistent_entries_clear_without_build_or_window(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(repair_worker, "entries_consistency_issues", lambda _s, _e, **_kwargs: [])
        counts, built, cleared = self._run_cycle(window=True)

        assert built == []
        assert cleared == [("rb", [_entry("rb")])]
        assert counts["already_consistent"] == 1
        assert counts["cleared"] == 1
        assert counts["window_deferred"] == 0
        assert counts["repaired"] == 0

    def test_consistent_entries_are_silent_at_info(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.setattr(repair_worker, "entries_consistency_issues", lambda _s, _e, **_kwargs: [])

        with caplog.at_level(logging.INFO, logger="repair_worker"):
            repair_worker.repair_cycle(
                entries_reader=lambda: [_entry("rb")],
                window_checker=lambda _symbols: True,
                repairer=lambda symbols: _outcome(repaired=symbols),
                clearer=lambda _client, _symbol, _entries: 1,
                now=datetime(2026, 11, 6, 16, 0),
            )

        assert [record for record in caplog.records if record.name == "repair_worker"] == []

    def test_inconsistent_entries_keep_dirty_and_build(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.setattr(
            repair_worker,
            "entries_consistency_issues",
            lambda _s, _e, **_kwargs: ["rb: 5m 桶 10:10 close 不一致（派生=1.0 1m=2.0）"],
        )
        with caplog.at_level(logging.WARNING, logger="repair_worker"):
            counts, built, cleared = self._run_cycle(window=False)

        assert built == [["rb"]]
        assert counts["already_consistent"] == 0
        assert counts["repaired"] == 1
        assert counts["cleared"] == 1
        warnings = [
            record for record in caplog.records if "history_materialization=NEEDS_REBUILD" in record.getMessage()
        ]
        assert len(warnings) == 1
        assert "5m 桶 10:10 close 不一致" in warnings[0].getMessage()

    def test_unfinalized_bucket_waits_without_build(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """未定稿桶不 build、不清 dirty，归入 incomplete 等定稿。"""
        monkeypatch.setattr(
            repair_worker,
            "entries_consistency_issues",
            lambda _s, _e, **_kwargs: ["rb: 60m 桶 11-06 10:00 未定稿（final_at=11-06 11:00），等待定稿后再校验"],
        )
        counts, built, cleared = self._run_cycle(window=False)

        assert built == []
        assert cleared == []
        assert counts["incomplete"] == 1
        assert counts["window_deferred"] == 0
        assert counts["failed"] == 0

    def test_check_exception_fails_closed(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        def boom(_symbol: str, _entries: list[dict[str, Any]], **_kwargs: Any) -> list[str]:
            raise OSError("坏 parquet")

        monkeypatch.setattr(repair_worker, "entries_consistency_issues", boom)

        with caplog.at_level(logging.WARNING, logger="repair_worker"):
            counts, built, cleared = self._run_cycle(window=False)

        assert built == []
        assert cleared == []
        assert counts["already_consistent"] == 0
        assert counts["failed"] == 1
        assert counts["cleared"] == 0
        warnings = [
            record for record in caplog.records if "history_materialization=CHECK_FAILED" in record.getMessage()
        ]
        assert len(warnings) == 1
        assert "坏 parquet" in warnings[0].getMessage()

    def test_clear_returning_zero_keeps_dirty_and_not_counted(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """前置校验一致但 compare-delete 返回 0：不 pop、不计 cleared，等下一轮。"""
        monkeypatch.setattr(repair_worker, "entries_consistency_issues", lambda _s, _e, **_kwargs: [])

        with caplog.at_level(logging.WARNING, logger="repair_worker"):
            counts = repair_worker.repair_cycle(
                entries_reader=lambda: [_entry("rb")],
                window_checker=lambda _symbols: True,
                repairer=lambda symbols: _outcome(repaired=symbols),
                consistency_checker=lambda *_a: [],
                clearer=lambda _client, _symbol, _entries: 0,
                now=datetime(2026, 11, 6, 16, 0),
            )

        assert counts["already_consistent"] == 0
        assert counts["cleared"] == 0
        # 未 pop：仍在本轮流程中，窗口内计 window_deferred，下一轮重新读取 dirty。
        assert counts["window_deferred"] == 1
        warnings = [record for record in caplog.records if "CLEAR_UNCONFIRMED" in record.getMessage()]
        assert len(warnings) == 1
        assert "symbol=rb" in warnings[0].getMessage()

    def test_post_repair_clear_returning_zero_keeps_dirty(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """修复后一致性通过但 clear=0：不计 cleared，保留 dirty 下一轮重试。"""
        monkeypatch.setattr(
            repair_worker,
            "entries_consistency_issues",
            lambda _s, _e, **_kwargs: ["rb: 5m 桶 10:10 close 不一致（派生=1.0 1m=2.0）"],
        )

        counts = repair_worker.repair_cycle(
            entries_reader=lambda: [_entry("rb")],
            window_checker=lambda _symbols: False,
            repairer=lambda symbols: _outcome(repaired=symbols),
            consistency_checker=lambda *_a: [],
            clearer=lambda _client, _symbol, _entries: 0,
            now=datetime(2026, 11, 6, 16, 0),
        )

        assert counts["repaired"] == 1
        assert counts["cleared"] == 0


class TestOldestAgeWarning:
    """INV-DIRTY-02：正常 DEBUG，最老 dirty 超过 2 个交易日才节流 WARNING。"""

    @pytest.fixture(autouse=True)
    def _setup(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # 前置校验返回不一致：保持窗口内等待，不触发 build。
        monkeypatch.setattr(
            repair_worker,
            "entries_consistency_issues",
            lambda _symbol, _entries, **_kwargs: ["test: 受影响桶不一致"],
        )
        reset_summary_throttle()

    @staticmethod
    def _run(created_at: str, now: datetime) -> None:
        entry = {**_entry("rb"), "created_at": created_at}
        repair_worker.repair_cycle(
            entries_reader=lambda: [entry],
            window_checker=lambda _symbols: True,
            now=now,
        )

    def test_over_two_trading_days_warns(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.WARNING, logger="repair_worker"):
            # 11-04（周三）→ 11-09（周一）：跨过 11-05/11-06 两个交易日，超过 2 天。
            self._run("2026-11-04T15:01:00", datetime(2026, 11, 9, 10, 0))

        warnings = [record for record in caplog.records if "OLDEST_AGE_OVERDUE" in record.getMessage()]
        assert len(warnings) == 1
        assert "超过 2 个交易日" in warnings[0].getMessage()

    def test_within_two_trading_days_stays_debug(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.DEBUG, logger="repair_worker"):
            # 11-05 → 11-09 恰好 2 个交易日，不告警。
            self._run("2026-11-05T15:01:00", datetime(2026, 11, 9, 10, 0))

        assert not any("OLDEST_AGE_OVERDUE" in record.getMessage() for record in caplog.records)

    def test_warning_is_throttled(self, caplog: pytest.LogCaptureFixture) -> None:
        base = datetime(2026, 11, 9, 10, 0)
        with caplog.at_level(logging.WARNING, logger="repair_worker"):
            for index in range(3):
                self._run("2026-11-04T15:01:00", base + timedelta(seconds=index * 60))

        warnings = [record for record in caplog.records if "OLDEST_AGE_OVERDUE" in record.getMessage()]
        assert len(warnings) == 1
