"""maintenance 换月映射刷新回归（从 test_maintenance.py 拆出，控制单文件体量）。

覆盖：映射每日刷新、缺失/新鲜/周末判定、refresh 前置于 build/contract_labels、
刷新失败与本次新增事件未验证的 hard gate、AP 映射落后 + consistency 失败顺序。
"""

from __future__ import annotations

import json
import logging
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from futures_trading.processes import maintenance
from tests.processes.maintenance_fakes import (
    FakeRunner,
    RollStatusRunner,
    _control,
)
from tests.processes.maintenance_fakes import (
    _isolated_roll_map as _isolated_roll_map,
)

TRADING_DAY = date(2026, 11, 6)  # 周五


class TestRollMapRefresh:
    """换月映射刷新前置于 build/contract_labels；失败/未验证 hard gate 阻断后续。"""

    def _map(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, latest: str) -> Path:
        path = tmp_path / f"map_{latest}.json"
        path.write_text(json.dumps({"rb": {latest: "rb2601"}}), encoding="utf-8")
        monkeypatch.setattr(maintenance, "ROLL_MAP_PATH", path)
        return path

    def test_should_refresh_every_day_when_map_before_trading_day(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = self._map(tmp_path, monkeypatch, "2026-11-05")
        need, reason = maintenance.should_refresh_roll_map(date(2026, 11, 6), path)
        assert need is True
        assert "stale" in reason

    def test_should_refresh_missing_or_unreadable(self, tmp_path: Path) -> None:
        need, reason = maintenance.should_refresh_roll_map(date(2026, 11, 6), tmp_path / "missing.json")
        assert need is True
        assert reason == "missing_or_unreadable"

    def test_should_not_refresh_when_map_is_current(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        path = self._map(tmp_path, monkeypatch, "2026-11-06")
        need, reason = maintenance.should_refresh_roll_map(date(2026, 11, 6), path)
        assert need is False
        assert "fresh" in reason

    def test_should_not_refresh_weekend_when_map_covers_friday(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = self._map(tmp_path, monkeypatch, "2026-11-06")
        need, _ = maintenance.should_refresh_roll_map(date(2026, 11, 7), path, trading_day=date(2026, 11, 6))
        assert need is False

    def test_fresh_map_skips(self, caplog: pytest.LogCaptureFixture) -> None:
        runner = FakeRunner()
        _, control = _control()

        with caplog.at_level(logging.INFO, logger="maintenance"):
            assert maintenance.daily_maintenance(runner=runner, control=control, today=TRADING_DAY) is True

        assert not any("refresh_roll_data.py" in step for step in runner.steps)
        text = "\n".join(rec.getMessage() for rec in caplog.records)
        assert "roll_map=SKIP" in text

    def test_stale_map_refreshes_before_build_and_contract_labels(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        self._map(tmp_path, monkeypatch, "2026-11-05")
        runner = FakeRunner()
        _, control = _control()

        with caplog.at_level(logging.INFO, logger="maintenance"):
            assert maintenance.daily_maintenance(runner=runner, control=control, today=TRADING_DAY) is True

        steps = runner.steps
        refresh_index = next(index for index, step in enumerate(steps) if "refresh_roll_data.py" in step)
        build_index = next(
            index for index, step in enumerate(steps) if step.endswith("scripts/data/build_intervals.py")
        )
        labels_index = next(index for index, step in enumerate(steps) if "repair_bar_contract_labels.py" in step)
        assert refresh_index < build_index < labels_index
        text = "\n".join(rec.getMessage() for rec in caplog.records)
        assert "roll_map=OK" in text

    def test_missing_map_triggers_refresh_before_build(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(maintenance, "ROLL_MAP_PATH", tmp_path / "missing.json")
        runner = FakeRunner()
        _, control = _control()

        assert maintenance.daily_maintenance(runner=runner, control=control, today=TRADING_DAY) is True
        steps = runner.steps
        refresh_index = next(index for index, step in enumerate(steps) if "refresh_roll_data.py" in step)
        build_index = next(
            index for index, step in enumerate(steps) if step.endswith("scripts/data/build_intervals.py")
        )
        assert refresh_index < build_index

    def test_refresh_failure_fails_closed_and_blocks_dependent_steps(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        self._map(tmp_path, monkeypatch, "2026-11-05")
        runner = FakeRunner({"refresh_roll_data.py": False})
        _, control = _control()
        detect_calls: list[tuple[date, bool]] = []

        with caplog.at_level(logging.ERROR, logger="maintenance"):
            ok = maintenance.daily_maintenance(
                runner=runner,
                control=control,
                today=TRADING_DAY,
                roll_detect=lambda day, refresh_ok: detect_calls.append((day, refresh_ok)),
            )

        assert ok is False
        assert any("build_intervals.py" in step for step in runner.steps)
        assert not any("repair_bar_contract_labels.py" in step for step in runner.steps)
        assert not any("lifecycle.py" in step for step in runner.steps)
        assert not any("verify_data.py --cross" in step for step in runner.steps)
        assert detect_calls == []
        text = "\n".join(rec.getMessage() for rec in caplog.records)
        assert "roll_map=FAIL" in text
        assert "阻断 contract_labels" in text

    def test_new_event_unverified_is_hard_gate(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        self._map(tmp_path, monkeypatch, "2026-11-05")
        runner = RollStatusRunner(
            {
                "roll_map": "OK",
                "roll_events": "OK",
                "validate": "OK",
                "roll_validate": "FAIL",
                "validate_unverified": 1,
            }
        )
        _, control = _control()

        with caplog.at_level(logging.ERROR, logger="maintenance"):
            ok = maintenance.daily_maintenance(runner=runner, control=control, today=TRADING_DAY)

        assert ok is False
        assert any("build_intervals.py" in step for step in runner.steps)
        assert not any("repair_bar_contract_labels.py" in step for step in runner.steps)
        text = "\n".join(rec.getMessage() for rec in caplog.records)
        assert "roll_validate=FAIL" in text
        assert "validate_unverified=1" in text

    def test_env_switch_disables(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        self._map(tmp_path, monkeypatch, "2026-11-05")
        monkeypatch.setenv(maintenance.ROLL_MAP_ENV, "0")
        runner = FakeRunner()
        _, control = _control()

        with caplog.at_level(logging.INFO, logger="maintenance"):
            assert maintenance.daily_maintenance(runner=runner, control=control, today=TRADING_DAY) is True

        assert not any("refresh_roll_data.py" in step for step in runner.steps)
        text = "\n".join(rec.getMessage() for rec in caplog.records)
        assert "roll_map=SKIP" in text
        assert "disabled" in text

    def test_core_failure_before_refresh_skips_refresh(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        self._map(tmp_path, monkeypatch, "2026-11-05")
        runner = FakeRunner({"backfill.py": False})
        _, control = _control()

        with caplog.at_level(logging.INFO, logger="maintenance"):
            assert maintenance.daily_maintenance(runner=runner, control=control, today=TRADING_DAY) is False

        assert not any("refresh_roll_data.py" in step for step in runner.steps)
        text = "\n".join(rec.getMessage() for rec in caplog.records)
        assert "roll_map=SKIP" in text

    def test_ap_consistency_failure_does_not_skip_roll_refresh_or_labels(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """AP 回归：map 落后（12-04 → 12-08）+ 1m L8 标签不一致时，
        映射刷新与 contract_labels 仍先于 consistency 执行；consistency
        失败只阻断 lifecycle/verify，不得把 roll_map 记成 SKIP。"""
        day = date(2026, 12, 8)
        monkeypatch.setattr(maintenance, "is_trading_day", lambda _day: True)
        monkeypatch.setattr(maintenance, "known_symbols", lambda: ["AP"])
        # 1m L8 末根/末桶与可追溯性视为已通过（真实检查由 TestLastBarIntegrity 覆盖）
        monkeypatch.setattr(maintenance, "_check_last_bar_integrity", lambda *_a, **_k: [])
        monkeypatch.setattr(maintenance, "_check_traceability", lambda *_a, **_k: [])
        self._map(tmp_path, monkeypatch, "2026-12-04")
        runner = RollStatusRunner(
            {
                "roll_map": "OK",
                "roll_events": "OK",
                "validate": "OK",
                "roll_validate": "OK",
            }
        )
        detect_calls: list[tuple[date, bool]] = []

        def consistency(*_args: Any, **_kwargs: Any) -> Any:
            snapshot = runner.steps
            assert any("refresh_roll_data.py" in step for step in snapshot)
            assert any(step.endswith("scripts/data/build_intervals.py") for step in snapshot)
            assert any("repair_bar_contract_labels.py" in step for step in snapshot)
            return maintenance.derived_consistency.ConsistencyReport(
                day=day,
                numeric=(
                    maintenance.derived_consistency.ConsistencyIssue(
                        "AP",
                        "1m",
                        "2026-12-08 14:59",
                        "numeric",
                        "AP: 1m L8 contract 标签与映射不一致",
                    ),
                ),
            )

        monkeypatch.setattr(maintenance, "_derived_consistency_report", consistency)
        _, control = _control()

        # 用 INFO 级别捕获完整日志，确保 consistency 失败路径不再输出 roll_map=SKIP。
        with caplog.at_level(logging.INFO, logger="maintenance"):
            ok = maintenance.daily_maintenance(
                runner=runner,
                control=control,
                today=day,
                roll_detect=lambda d, refresh_ok: detect_calls.append((d, refresh_ok)),
            )

        assert ok is False
        steps = runner.steps
        refresh_index = next(index for index, step in enumerate(steps) if "refresh_roll_data.py" in step)
        build_index = next(
            index for index, step in enumerate(steps) if step.endswith("scripts/data/build_intervals.py")
        )
        labels_index = next(index for index, step in enumerate(steps) if "repair_bar_contract_labels.py" in step)
        assert refresh_index < build_index < labels_index
        assert not any("lifecycle.py" in step for step in steps)
        assert not any("verify_data.py --cross" in step for step in steps)
        assert detect_calls == []
        text = "\n".join(rec.getMessage() for rec in caplog.records)
        assert "consistency=FAIL" in text
        assert "roll_map=SKIP" not in text


class TestRollMapStatusHardGate:
    """refresh 状态透传：本次新增/变更事件 unverified 时不得静默放行。"""

    @staticmethod
    def _map_file(tmp_path: Path, latest: str) -> Path:
        path = tmp_path / f"status_map_{latest}.json"
        path.write_text(json.dumps({"rb": {latest: "rb2611"}}), encoding="utf-8")
        return path

    def test_internal_validate_fail_is_logged_as_error(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        monkeypatch.setattr(maintenance, "ROLL_MAP_PATH", self._map_file(tmp_path, "2026-10-20"))
        runner = RollStatusRunner({"roll_map": "OK", "roll_events": "OK", "validate": "FAIL"})
        _, control = _control()

        with caplog.at_level(logging.ERROR, logger="maintenance"):
            assert maintenance.daily_maintenance(runner=runner, control=control, today=TRADING_DAY) is False

        text = "\n".join(rec.getMessage() for rec in caplog.records)
        assert "validate=FAIL" in text

    def test_internal_unverified_changed_event_is_hard_gate(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """本次新增/变更事件 unverified>0：即使子进程退出 0 也记 roll_validate=FAIL。"""
        monkeypatch.setattr(maintenance, "ROLL_MAP_PATH", self._map_file(tmp_path, "2026-10-20"))
        runner = RollStatusRunner(
            {
                "roll_map": "OK",
                "roll_events": "OK",
                "validate": "OK",
                "roll_validate": "FAIL",
                "validate_unverified": 2,
            }
        )
        _, control = _control()

        with caplog.at_level(logging.ERROR, logger="maintenance"):
            assert maintenance.daily_maintenance(runner=runner, control=control, today=TRADING_DAY) is False

        text = "\n".join(rec.getMessage() for rec in caplog.records)
        assert "roll_validate=FAIL" in text
        assert "validate_unverified=2" in text

    def test_unverified_without_roll_validate_field_falls_back_to_hard_gate(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """状态文件未写 roll_validate 时，validate_unverified>0 仍必须阻断。"""
        monkeypatch.setattr(maintenance, "ROLL_MAP_PATH", self._map_file(tmp_path, "2026-10-20"))
        runner = RollStatusRunner(
            {
                "roll_map": "OK",
                "roll_events": "OK",
                "validate": "OK",
                "validate_unverified": 1,
            }
        )
        _, control = _control()

        with caplog.at_level(logging.ERROR, logger="maintenance"):
            assert maintenance.daily_maintenance(runner=runner, control=control, today=TRADING_DAY) is False

        text = "\n".join(rec.getMessage() for rec in caplog.records)
        assert "roll_validate=FAIL" in text
        assert "validate_unverified=1" in text


class TestCanonicalRollRebuild:
    """maintenance 每日以 mainmap+1m 重建 canonical；TQ refresh 不再直接写 validated。"""

    def test_refresh_skips_validated_write_and_canonical_runs_before_final_verify(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(maintenance, "ROLL_MAP_PATH", tmp_path / "missing.json")
        runner = FakeRunner()
        _, control = _control()

        assert maintenance.daily_maintenance(runner=runner, control=control, today=TRADING_DAY) is True

        steps = runner.steps
        refresh_index = next(i for i, step in enumerate(steps) if "refresh_roll_data.py" in step)
        assert "--no-validated-write" in steps[refresh_index]
        lifecycle_index = next(i for i, step in enumerate(steps) if "scripts/data/lifecycle.py" in step)
        canonical_index = next(
            i for i, step in enumerate(steps) if "scripts/data/rebuild_roll_events_canonical.py" in step
        )
        assert "--apply" in steps[canonical_index]
        assert "--preserve-before 2026-12-10" in steps[canonical_index]
        verify_indices = [i for i, step in enumerate(steps) if "scripts/data/verify_data.py" in step]
        assert lifecycle_index < canonical_index < verify_indices[-1]

    def test_canonical_failure_blocks_roll_detect(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(maintenance, "ROLL_MAP_PATH", tmp_path / "missing.json")
        runner = FakeRunner({"rebuild_roll_events_canonical.py": False})
        _, control = _control()
        detect_calls: list[tuple[date, bool]] = []

        ok = maintenance.daily_maintenance(
            runner=runner,
            control=control,
            today=TRADING_DAY,
            roll_detect=lambda day, refresh_ok: detect_calls.append((day, refresh_ok)),
        )

        assert ok is False
        assert detect_calls == []
        assert any("rebuild_roll_events_canonical.py" in step for step in runner.steps)
