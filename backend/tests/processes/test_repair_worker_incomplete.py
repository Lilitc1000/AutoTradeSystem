"""repair_worker 1m 末根前置检查：缺根 deferred，补齐后恢复 build。"""

from __future__ import annotations

import logging
from typing import Any

import pytest

from futures_trading.processes import derived_repair, repair_worker
from futures_trading.processes.repair_observability import reset_summary_throttle

from .test_repair_worker import (
    _clearer_recording,
    _entry,
    _FakeRedis,
)


class TestRepairCycleIncomplete1m:
    @pytest.fixture(autouse=True)
    def _reset_summary(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # 前置受影响桶校验统一返回“不一致”，保留本类关心的 build 前置门禁。
        monkeypatch.setattr(
            repair_worker,
            "entries_consistency_issues",
            lambda _symbol, _entries, **_kwargs: ["test: 受影响桶不一致"],
        )
        reset_summary_throttle()

    def test_incomplete_last_1m_defers_without_building(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """P1：1m 末根缺失时不得每轮重建派生周期，只归入 incomplete 等补齐。"""
        built: list[list[str]] = []
        cleared: list[tuple[str, list[dict[str, Any]]]] = []
        monkeypatch.setattr(
            derived_repair,
            "incomplete_last_minute",
            lambda _symbol, _entries: "2026-11-06 最后 1m 桶 14:59 缺失",
        )
        monkeypatch.setattr(
            derived_repair,
            "_run_command",
            lambda command: built.append(command) or True,
        )

        counts = repair_worker.repair_cycle(
            entries_reader=lambda: [_entry("rb")],
            window_checker=lambda _symbols: False,
            consistency_checker=lambda *_a: [],
            clearer=_clearer_recording(cleared),
            redis_client=_FakeRedis(),
        )

        assert built == []
        assert cleared == []
        assert counts["incomplete"] == 1
        assert counts["window_deferred"] == 0
        assert counts["lock_deferred"] == 0
        assert counts["repaired"] == 0
        assert counts["cleared"] == 0

    def test_incomplete_gap_log_is_emitted_once_per_window(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """同一品种连续多轮缺口只打一条（进程内 30 分钟节流，不需要 Redis）。"""
        monkeypatch.setattr(derived_repair, "_INCOMPLETE_LOG_AT", {})
        monkeypatch.setattr(
            derived_repair,
            "incomplete_last_minute",
            lambda _symbol, _entries: "2026-11-06 最后 1m 桶 14:59 缺失",
        )
        monkeypatch.setattr(derived_repair, "_run_command", lambda _c: True)

        with caplog.at_level(logging.WARNING, logger="derived_repair"):
            for _ in range(3):
                repair_worker.repair_cycle(
                    entries_reader=lambda: [_entry("rb")],
                    window_checker=lambda _symbols: False,
                    redis_client=_FakeRedis(),
                )

        logs = [record for record in caplog.records if "reason=incomplete_1m" in record.getMessage()]
        assert len(logs) == 1

    def test_complete_last_1m_resumes_build(self, monkeypatch: pytest.MonkeyPatch) -> None:
        built: list[list[str]] = []
        cleared: list[tuple[str, list[dict[str, Any]]]] = []
        monkeypatch.setattr(derived_repair, "incomplete_last_minute", lambda _symbol, _entries: None)
        monkeypatch.setattr(
            derived_repair,
            "_run_command",
            lambda command: built.append(command) or True,
        )

        counts = repair_worker.repair_cycle(
            entries_reader=lambda: [_entry("rb")],
            window_checker=lambda _symbols: False,
            consistency_checker=lambda *_a: [],
            clearer=_clearer_recording(cleared),
            redis_client=_FakeRedis(),
        )

        assert len(built) == 1
        assert counts["repaired"] == 1
        assert counts["cleared"] == 1
