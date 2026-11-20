"""maintenance 测试（F-90）：每步失败可见、未来日期门禁、runner 可注入。

不启动进程、不连 Redis/子进程：runner/control 全部注入 fake。
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd
import pytest

from futures_trading.common.trading_calendar import TradingCalendarError
from futures_trading.processes import maintenance
from futures_trading.processes.maintenance import _check_last_bar_integrity

TRADING_DAY = date(2026, 11, 6)  # 周五


@pytest.fixture(autouse=True)
def _isolated_roll_map(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """映射默认指向 tmp 新鲜文件，避免测试依赖仓库真实 data/ 与网络。

    映射日期与 TRADING_DAY 一致 → 默认 SKIP；需要触发的用例自行覆盖。
    末根/末桶完整性默认通过：真实检查会读仓库 data/bars 且依赖当日实盘数据，
    流程单测只关心门禁分支；检查逻辑本身由 TestLastBarIntegrity 直接测函数。
    """
    path = tmp_path / "main_contract_history.json"
    path.write_text(json.dumps({"rb": {"2026-11-06": "rb2601"}}), encoding="utf-8")
    monkeypatch.setattr(maintenance, "ROLL_MAP_PATH", path)
    monkeypatch.setenv(maintenance.ROLL_MAP_ENV, "1")
    monkeypatch.setattr(maintenance, "_check_last_bar_integrity", lambda *_a, **_k: [])


class FakeRunner:
    """按命令关键词返回预设结果并记录调用顺序。"""

    def __init__(self, results: dict[str, bool] | None = None) -> None:
        self.results = results or {}
        self.calls: list[list[str]] = []

    def __call__(self, cmd: list[str]) -> bool:
        self.calls.append(cmd)
        text = " ".join(cmd)
        for key, ok in self.results.items():
            if key in text:
                return ok
        return True

    @property
    def steps(self) -> list[str]:
        return [" ".join(cmd) for cmd in self.calls]


def _control() -> tuple[list[str], object]:
    actions: list[str] = []

    def control(action: str) -> None:
        actions.append(action)

    return actions, control


def test_all_steps_ok_runs_in_order() -> None:
    runner = FakeRunner()
    actions, control = _control()

    assert maintenance.daily_maintenance(runner=runner, control=control, today=TRADING_DAY) is True

    steps = runner.steps
    assert [s.split()[1] for s in steps] == [
        "scripts/data/backfill.py",
        "scripts/data/verify_data.py",
        "scripts/data/build_intervals.py",
        "scripts/data/lifecycle.py",
        "scripts/data/verify_data.py",
    ]
    assert "--future-only" in steps[1]
    assert "--cross" in steps[-1]
    assert actions == ["pause", "resume"]


def test_backfill_failure_skips_build_and_lifecycle() -> None:
    runner = FakeRunner({"backfill.py": False})
    actions, control = _control()

    assert maintenance.daily_maintenance(runner=runner, control=control, today=TRADING_DAY) is False

    assert len(runner.calls) == 1
    assert actions == ["pause", "resume"]  # 失败也必须恢复实时推送


def test_backfill_command_does_not_silently_allow_stale_target() -> None:
    """F-90：维护调用不得替用户放行过期目标日，否则本地 1m 停更会被静默绕过。"""
    runner = FakeRunner()
    _, control = _control()

    assert maintenance.daily_maintenance(runner=runner, control=control, today=TRADING_DAY) is True

    backfill_cmd = " ".join(runner.calls[0])
    assert "scripts/data/backfill.py" in backfill_cmd
    assert "--allow-stale-target" not in backfill_cmd


def test_future_date_gate_skips_build_and_lifecycle() -> None:
    """F-90：补缺后发现未来日期必须 FAIL，且不继续 build_intervals/lifecycle。"""
    runner = FakeRunner({"backfill.py": True, "--future-only": False})
    _, control = _control()

    assert maintenance.daily_maintenance(runner=runner, control=control, today=TRADING_DAY) is False

    steps = runner.steps
    assert len(steps) == 2
    assert "backfill.py" in steps[0]
    assert "--future-only" in steps[1]
    assert not any("build_intervals" in s or "lifecycle" in s for s in steps)


def test_later_step_failure_is_reported_as_fail(
    caplog: pytest.LogCaptureFixture,
) -> None:
    runner = FakeRunner({"build_intervals.py": False})
    _, control = _control()

    with caplog.at_level(logging.ERROR, logger="maintenance"):
        ok = maintenance.daily_maintenance(runner=runner, control=control, today=TRADING_DAY)

    assert ok is False
    assert any("build=FAIL" in rec.getMessage() for rec in caplog.records)


def test_summary_log_uses_real_steps_not_fetch_tq(
    caplog: pytest.LogCaptureFixture,
) -> None:
    runner = FakeRunner()
    _, control = _control()

    with caplog.at_level(logging.INFO, logger="maintenance"):
        assert maintenance.daily_maintenance(runner=runner, control=control, today=TRADING_DAY) is True

    text = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "fetch_tq" not in text
    assert "backfill=OK" in text
    assert "future=OK" in text
    assert "verify=OK" in text


class TestNonTradingDay:
    """非交易日整条维护跳过（不 pause/resume、不补缺、不校验）。"""

    def test_weekend_is_skipped(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        runner = FakeRunner()
        actions, control = _control()

        with caplog.at_level(logging.INFO, logger="maintenance"):
            ok = maintenance.daily_maintenance(
                runner=runner, control=control, today=date(2026, 11, 7)
            )

        assert ok is True
        assert runner.calls == []
        assert actions == []
        assert any(
            "skipped_non_trading_day" in rec.getMessage() for rec in caplog.records
        )

    def test_holiday_is_skipped(self) -> None:
        runner = FakeRunner()
        actions, control = _control()

        assert (
            maintenance.daily_maintenance(
                runner=runner, control=control, today=date(2026, 10, 1)
            )
            is True
        )
        assert runner.calls == []
        assert actions == []

    def test_calendar_unavailable_fails_closed(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        def boom(_day: date) -> bool:
            raise TradingCalendarError("无可用缓存")

        monkeypatch.setattr(maintenance, "is_trading_day", boom)
        runner = FakeRunner()
        actions, control = _control()

        with caplog.at_level(logging.ERROR, logger="maintenance"):
            ok = maintenance.daily_maintenance(
                runner=runner, control=control, today=TRADING_DAY
            )

        assert ok is False
        assert runner.calls == []
        assert actions == []
        assert any("fail-closed" in rec.getMessage() for rec in caplog.records)


def test_data_quality_verify_failure_is_reported_as_fail(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """verify_data 非 0 退出（存在未豁免问题）必须让 maintenance FAIL。"""
    runner = FakeRunner({"verify_data.py --cross": False})
    _, control = _control()

    with caplog.at_level(logging.ERROR, logger="maintenance"):
        ok = maintenance.daily_maintenance(runner=runner, control=control, today=TRADING_DAY)

    assert ok is False
    assert any("verify=FAIL" in rec.getMessage() for rec in caplog.records)
    # verify 是最后一步，不因失败而漏掉后续（此处无后续），但 build/lifecycle 已执行
    assert any("build_intervals.py" in s for s in runner.steps)
    assert any("lifecycle.py" in s for s in runner.steps)


def test_data_quality_verify_uses_repo_allowlist_and_fails_on_new_issue(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """verify 必须走默认 allowlist（不带 --exceptions）；仍有新问题时 maintenance FAIL。"""
    runner = FakeRunner({"verify_data.py --cross": False})
    _, control = _control()

    with caplog.at_level(logging.ERROR, logger="maintenance"):
        ok = maintenance.daily_maintenance(runner=runner, control=control, today=TRADING_DAY)

    assert ok is False
    verify_cmds = [s for s in runner.steps if "verify_data.py --cross" in s]
    assert len(verify_cmds) == 1
    assert "--exceptions" not in verify_cmds[0]
    assert any("verify=FAIL" in rec.getMessage() for rec in caplog.records)


def test_data_quality_verify_uses_repo_allowlist_and_passes_without_new_issue() -> None:
    """默认 allowlist 覆盖全部已知问题：verify 不带 --exceptions 时 maintenance PASS。"""
    runner = FakeRunner()
    _, control = _control()

    assert maintenance.daily_maintenance(runner=runner, control=control, today=TRADING_DAY) is True

    verify_cmds = [s for s in runner.steps if "verify_data.py --cross" in s]
    assert len(verify_cmds) == 1
    assert "--exceptions" not in verify_cmds[0]


class TestRunAtConfig:
    """ATS_MAINTENANCE_RUN_AT：默认 16:30，可临时覆盖，非法 fail-closed。"""

    def test_default_is_1630(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(maintenance.RUN_AT_ENV, raising=False)
        assert maintenance.DEFAULT_RUN_AT == (16, 30)
        assert maintenance._configured_run_at() == (16, 30)

    def test_env_override_is_used(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(maintenance.RUN_AT_ENV, "09:15")
        assert maintenance._configured_run_at() == (9, 15)

    @pytest.mark.parametrize("value", ["25:00", "16:60", "abc", "16:5", "16:300", "16-30"])
    def test_invalid_env_fails_closed(
        self, monkeypatch: pytest.MonkeyPatch, value: str
    ) -> None:
        monkeypatch.setenv(maintenance.RUN_AT_ENV, value)
        with pytest.raises(ValueError, match="非法|越界"):
            maintenance._configured_run_at()

    def test_main_exits_nonzero_on_invalid_env(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(maintenance.RUN_AT_ENV, "25:00")
        assert maintenance.main() == 2

    def test_seconds_until_next_run_uses_configured_time(self) -> None:
        # 16:00 距当天 16:30 还有 30 分钟
        assert maintenance._seconds_until_next_run(
            (16, 30), now=datetime(2026, 11, 9, 16, 0)
        ) == 1800
        # 已过节 09:15 → 顺延到次日 09:15（17 小时 15 分）
        assert maintenance._seconds_until_next_run(
            (9, 15), now=datetime(2026, 11, 9, 16, 0)
        ) == 17 * 3600 + 15 * 60

    def test_main_logs_actual_configured_time(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.setenv(maintenance.RUN_AT_ENV, "09:15")
        monkeypatch.setattr(maintenance, "_seconds_until_next_run", lambda _run_at: 0)

        def _stop(_seconds: float) -> None:
            raise SystemExit

        monkeypatch.setattr(maintenance.time, "sleep", _stop)

        with caplog.at_level(logging.INFO, logger="maintenance"), pytest.raises(SystemExit):
            maintenance.main()

        text = "\n".join(rec.getMessage() for rec in caplog.records)
        assert "09:15" in text
        assert maintenance.RUN_AT_ENV in text


class TestRollMapRefresh:
    """F-94：核心维护成功后的换月映射自动刷新（条件触发、失败不影响核心）。"""

    def _stale_map(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        path = tmp_path / "stale_map.json"
        path.write_text(json.dumps({"rb": {"2026-10-20": "rb2611"}}), encoding="utf-8")
        monkeypatch.setattr(maintenance, "ROLL_MAP_PATH", path)
        return path

    def test_fresh_map_skips(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        runner = FakeRunner()
        _, control = _control()

        with caplog.at_level(logging.INFO, logger="maintenance"):
            assert maintenance.daily_maintenance(
                runner=runner, control=control, today=TRADING_DAY
            ) is True

        assert not any("refresh_roll_data.py" in step for step in runner.steps)
        text = "\n".join(rec.getMessage() for rec in caplog.records)
        assert "roll_map=SKIP" in text

    def test_lag_triggers_refresh_after_core_steps(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        self._stale_map(tmp_path, monkeypatch)
        runner = FakeRunner()
        _, control = _control()

        with caplog.at_level(logging.INFO, logger="maintenance"):
            assert maintenance.daily_maintenance(
                runner=runner, control=control, today=TRADING_DAY
            ) is True

        assert runner.steps[-1].startswith("python3 scripts/data/refresh_roll_data.py")
        # 核心步骤仍全部先于映射刷新执行
        assert [s.split()[1] for s in runner.steps[:-1]] == [
            "scripts/data/backfill.py",
            "scripts/data/verify_data.py",
            "scripts/data/build_intervals.py",
            "scripts/data/lifecycle.py",
            "scripts/data/verify_data.py",
        ]
        text = "\n".join(rec.getMessage() for rec in caplog.records)
        assert "roll_map=OK" in text

    def test_monday_triggers_even_when_fresh(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        runner = FakeRunner()
        _, control = _control()

        with caplog.at_level(logging.INFO, logger="maintenance"):
            assert maintenance.daily_maintenance(
                runner=runner, control=control, today=date(2026, 11, 9)  # 周一
            ) is True

        assert runner.steps[-1].startswith("python3 scripts/data/refresh_roll_data.py")
        assert any("roll_map=OK" in rec.getMessage() for rec in caplog.records)

    def test_missing_map_triggers_refresh(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(maintenance, "ROLL_MAP_PATH", tmp_path / "missing.json")
        runner = FakeRunner()
        _, control = _control()

        assert maintenance.daily_maintenance(
            runner=runner, control=control, today=TRADING_DAY
        ) is True
        assert runner.steps[-1].startswith("python3 scripts/data/refresh_roll_data.py")

    def test_refresh_failure_does_not_break_core_result(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        self._stale_map(tmp_path, monkeypatch)
        runner = FakeRunner({"refresh_roll_data.py": False})
        _, control = _control()

        with caplog.at_level(logging.INFO, logger="maintenance"):
            ok = maintenance.daily_maintenance(
                runner=runner, control=control, today=TRADING_DAY
            )

        assert ok is True
        text = "\n".join(rec.getMessage() for rec in caplog.records)
        assert "每日维护完成" in text
        assert "roll_map=FAIL" in text

    def test_env_switch_disables(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        self._stale_map(tmp_path, monkeypatch)
        monkeypatch.setenv(maintenance.ROLL_MAP_ENV, "0")
        runner = FakeRunner()
        _, control = _control()

        with caplog.at_level(logging.INFO, logger="maintenance"):
            assert maintenance.daily_maintenance(
                runner=runner, control=control, today=TRADING_DAY
            ) is True

        assert not any("refresh_roll_data.py" in step for step in runner.steps)
        text = "\n".join(rec.getMessage() for rec in caplog.records)
        assert "roll_map=SKIP" in text
        assert "disabled" in text

    def test_core_failure_skips_refresh_without_error(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        self._stale_map(tmp_path, monkeypatch)
        runner = FakeRunner({"verify_data.py --cross": False})
        _, control = _control()

        with caplog.at_level(logging.INFO, logger="maintenance"):
            assert maintenance.daily_maintenance(
                runner=runner, control=control, today=TRADING_DAY
            ) is False

        assert not any("refresh_roll_data.py" in step for step in runner.steps)
        text = "\n".join(rec.getMessage() for rec in caplog.records)
        assert "roll_map=SKIP" in text


class TestRollMapStatusPropagation:
    """复审一般项 1：maintenance 必须透传 refresh 内部真实状态，不能只看退出码。"""

    def _stale_map(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        path = tmp_path / "stale_map.json"
        path.write_text(json.dumps({"rb": {"2026-10-20": "rb2611"}}), encoding="utf-8")
        monkeypatch.setattr(maintenance, "ROLL_MAP_PATH", path)

    def _status_runner(self, payload: dict[str, object]) -> Callable[[list[str]], bool]:
        def runner(cmd: list[str]) -> bool:
            if "refresh_roll_data.py" in " ".join(cmd):
                index = cmd.index("--status-json")
                Path(cmd[index + 1]).write_text(
                    json.dumps(payload, ensure_ascii=False), encoding="utf-8"
                )
            return True

        return runner

    def test_internal_map_skip_is_visible(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        self._stale_map(tmp_path, monkeypatch)
        runner = self._status_runner(
            {
                "roll_map": "SKIP",
                "roll_events": "OK",
                "validate": "OK",
                "roll_events_skipped": 2,
            }
        )
        _, control = _control()

        with caplog.at_level(logging.INFO, logger="maintenance"):
            assert maintenance.daily_maintenance(
                runner=runner, control=control, today=TRADING_DAY
            ) is True

        text = "\n".join(rec.getMessage() for rec in caplog.records)
        assert "roll_map=SKIP" in text
        assert "roll_events=OK" in text
        assert "roll_events_skipped=2" in text

    def test_internal_validate_fail_is_logged_as_error(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        self._stale_map(tmp_path, monkeypatch)
        runner = self._status_runner(
            {"roll_map": "OK", "roll_events": "OK", "validate": "FAIL"}
        )
        _, control = _control()

        with caplog.at_level(logging.ERROR, logger="maintenance"):
            assert maintenance.daily_maintenance(
                runner=runner, control=control, today=TRADING_DAY
            ) is True

        text = "\n".join(rec.getMessage() for rec in caplog.records)
        assert "validate=FAIL" in text


class TestLastBarIntegrity:
    """末根/末桶完整性门禁：1m 末根与全部分钟周期（3m/5m/15m/30m/60m/4h）
    最后桶缺失必须 fail-closed；day 由 backfill 真实日线提供，不在门禁内。"""

    @staticmethod
    def _loader(rows: dict[tuple[str, str], list[datetime]]) -> Callable[[str, str], pd.DataFrame]:
        def load(symbol: str, interval: str) -> pd.DataFrame | None:
            values = rows.get((symbol, interval))
            if values is None:
                return None
            return pd.DataFrame({"ts": pd.to_datetime(values)})

        return load

    @staticmethod
    def _complete_last_bucket(day: date = TRADING_DAY) -> dict[tuple[str, str], list[datetime]]:
        # 1m 覆盖 13:30–14:59（4h 末桶 12:00 的应有分钟从 13:30 起）
        start = datetime.combine(day, datetime.min.time()).replace(hour=13, minute=30)
        minutes = [start + timedelta(minutes=i) for i in range(90)]
        return {
            ("rb", "1m"): minutes,
            ("rb", "3m"): [start + timedelta(minutes=i) for i in range(0, 90, 3)],
            ("rb", "5m"): [start + timedelta(minutes=i) for i in range(0, 90, 5)],
            ("rb", "15m"): [start + timedelta(minutes=i) for i in range(0, 90, 15)],
            ("rb", "30m"): [start + timedelta(minutes=i) for i in range(0, 90, 30)],
            # 60m/4h 按自然时钟对齐：13:00/14:00、08:00/12:00（末桶分别 14:00/12:00）
            ("rb", "60m"): [start.replace(hour=13, minute=0), start.replace(hour=14, minute=0)],
            ("rb", "4h"): [start.replace(hour=8, minute=0), start.replace(hour=12, minute=0)],
        }

    def test_complete_last_bar_and_buckets_pass(self) -> None:
        problems = _check_last_bar_integrity(
            TRADING_DAY, symbols=["rb"], loader=self._loader(self._complete_last_bucket())
        )
        assert problems == []

    def test_missing_1m_last_bar_is_reported(self) -> None:
        rows = self._complete_last_bucket()
        rows[("rb", "1m")] = rows[("rb", "1m")][:-1]  # 缺 14:59
        problems = _check_last_bar_integrity(
            TRADING_DAY, symbols=["rb"], loader=self._loader(rows)
        )
        assert any("1m 末根" in problem for problem in problems)
        # 末根缺失会同时让全部分钟周期最后桶缺 1m
        for interval in maintenance.INTEGRITY_INTERVALS:
            assert any(f"{interval} 最后桶" in problem for problem in problems)

    @pytest.mark.parametrize("interval", ["3m", "5m", "15m", "30m", "60m", "4h"])
    def test_missing_interval_last_bucket_is_reported(self, interval: str) -> None:
        rows = self._complete_last_bucket()
        rows[("rb", interval)] = rows[("rb", interval)][:-1]
        problems = _check_last_bar_integrity(
            TRADING_DAY, symbols=["rb"], loader=self._loader(rows)
        )
        assert any(f"{interval} 缺最后桶" in problem for problem in problems)
        assert not any("1m 末根" in problem for problem in problems)

    def test_missing_1m_data_is_reported(self) -> None:
        rows = self._complete_last_bucket()
        rows.pop(("rb", "1m"))
        problems = _check_last_bar_integrity(
            TRADING_DAY, symbols=["rb"], loader=self._loader(rows)
        )
        assert any("1m 无数据" in problem for problem in problems)

    def test_unknown_symbol_is_skipped(self) -> None:
        problems = _check_last_bar_integrity(
            TRADING_DAY, symbols=["zz"], loader=self._loader({})
        )
        assert problems == []

    def test_no_source_symbol_is_skipped(self) -> None:
        """无行情源长期停更品种不得让每日维护误报（与 verify_data 口径一致）。"""
        problems = _check_last_bar_integrity(
            TRADING_DAY, symbols=["JR"], loader=self._loader({})
        )
        assert problems == []

    def test_integrity_failure_skips_lifecycle_but_keeps_resume(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        monkeypatch.setattr(
            maintenance,
            "_check_last_bar_integrity",
            lambda *_a, **_k: ["rb: 1m 末根 2026-11-06 14:58 早于期望 14:59"],
        )
        runner = FakeRunner()
        actions, control = _control()

        with caplog.at_level(logging.ERROR, logger="maintenance"):
            ok = maintenance.daily_maintenance(
                runner=runner, control=control, today=TRADING_DAY
            )

        assert ok is False
        # backfill/build 已执行，resume 已被 finally 触发（不受末根门禁影响）
        assert any("build_intervals.py" in step for step in runner.steps)
        assert actions == ["pause", "resume"]
        # 末根缺失不得继续 lifecycle/verify（fail-closed，不在异常数据上清理）
        assert not any("lifecycle.py" in step for step in runner.steps)
        assert not any("verify_data.py --cross" in step for step in runner.steps)
        text = "\n".join(rec.getMessage() for rec in caplog.records)
        assert "integrity=FAIL" in text
        assert "1m 末根" in text


class TestRollDetectionHook:
    """RC-G1：16:30 核心维护成功后触发换月检测（只建计划，失败不影响维护）。"""

    def test_roll_detect_runs_after_core_success(self) -> None:
        runner = FakeRunner()
        _actions, control = _control()
        calls: list[tuple[date, bool]] = []

        def roll_detect(day: date, refresh_ok: bool) -> None:
            calls.append((day, refresh_ok))

        assert (
            maintenance.daily_maintenance(
                runner=runner, control=control, today=TRADING_DAY, roll_detect=roll_detect
            )
            is True
        )
        # 默认映射新鲜 → refresh SKIP 仍允许判定（沿用旧 validated）。
        assert calls == [(TRADING_DAY, True)]

    def test_roll_detect_failure_does_not_break_maintenance(self) -> None:
        runner = FakeRunner()
        _actions, control = _control()

        def roll_detect(_day: date, _refresh_ok: bool) -> None:
            raise RuntimeError("roll detector boom")

        assert (
            maintenance.daily_maintenance(
                runner=runner, control=control, today=TRADING_DAY, roll_detect=roll_detect
            )
            is True
        )

    def test_roll_detect_skipped_when_core_fails(self) -> None:
        runner = FakeRunner({"backfill.py": False})
        _actions, control = _control()
        calls: list[tuple[date, bool]] = []

        def roll_detect(day: date, refresh_ok: bool) -> None:
            calls.append((day, refresh_ok))

        assert (
            maintenance.daily_maintenance(
                runner=runner, control=control, today=TRADING_DAY, roll_detect=roll_detect
            )
            is False
        )
        assert calls == []

    def test_refresh_failure_is_passed_to_detector(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(maintenance, "_refresh_roll_map", lambda *_a, **_k: False)
        runner = FakeRunner()
        _actions, control = _control()
        calls: list[tuple[date, bool]] = []

        def roll_detect(day: date, refresh_ok: bool) -> None:
            calls.append((day, refresh_ok))

        assert maintenance.daily_maintenance(
            runner=runner, control=control, today=TRADING_DAY, roll_detect=roll_detect
        )
        assert calls == [(TRADING_DAY, False)]
