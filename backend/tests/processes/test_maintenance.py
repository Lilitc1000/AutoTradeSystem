"""maintenance 测试（F-90）：每步失败可见、未来日期门禁、runner 可注入。

不启动进程、不连 Redis/子进程：runner/control 全部注入 fake。
"""

from __future__ import annotations

import logging
from datetime import date, datetime

import pytest

from futures_trading.common.trading_calendar import TradingCalendarError
from futures_trading.processes import maintenance

TRADING_DAY = date(2026, 11, 6)  # 周五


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
