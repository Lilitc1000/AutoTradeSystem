"""maintenance 测试（F-90）：每步失败可见、未来日期门禁、runner 可注入。

不启动进程、不连真实 Redis/子进程：runner/control/dirty reader 全部注入 fake。
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from futures_trading.common.settings import settings
from futures_trading.common.trading_calendar import TradingCalendarError
from futures_trading.processes import maintenance
from futures_trading.processes.maintenance import (
    _check_last_bar_integrity,
)
from tests.processes.maintenance_fakes import (
    FakeLockRedis,
    FakeRunner,
    _control,
    _recording_clearer,
)
from tests.processes.maintenance_fakes import (
    _isolated_roll_map as _isolated_roll_map,
)

TRADING_DAY = date(2026, 11, 6)  # 周五


def _global_build_lock_key() -> str:
    return f"{settings.redis_key_prefix}:md:derived_build_lock"


def test_all_steps_ok_runs_in_order() -> None:
    runner = FakeRunner()
    actions, control = _control()

    assert maintenance.daily_maintenance(runner=runner, control=control, today=TRADING_DAY) is True

    steps = runner.steps
    assert [s.split()[1] for s in steps] == [
        "scripts/data/backfill.py",
        "scripts/data/verify_data.py",
        "scripts/data/backfill.py",
        "scripts/data/finalize_last_bar.py",
        "scripts/data/build_intervals.py",
        "scripts/data/repair_bar_contract_labels.py",
        "scripts/data/repair_bar_series.py",
        "scripts/data/lifecycle.py",
        "scripts/data/rebuild_roll_events_canonical.py",
        "scripts/data/verify_data.py",
    ]
    assert "--future-only" in steps[1]
    roll_step = next(step for step in steps if "rebuild_roll_events_canonical.py" in step)
    assert "--apply" in roll_step and "--preserve-before 2026-12-10" in roll_step
    assert "--tq-day-fallback-only" in steps[2]
    assert "finalize_last_bar.py" in steps[3]
    assert "--cross" in steps[-1]
    assert actions == ["pause", "resume"]


def test_tq_recent_repair_disabled_by_default_and_enabled_by_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """最近 TQ 窗口修补默认关闭（旧测试零额外命令）；env=1 时在 build 前调用并取前一交易日。"""
    runner = FakeRunner()
    monkeypatch.delenv(maintenance.TQ_RECENT_REPAIR_ENV, raising=False)
    assert maintenance.run_tq_recent_repair(runner, TRADING_DAY) is None
    assert runner.calls == []

    monkeypatch.setenv(maintenance.TQ_RECENT_REPAIR_ENV, "1")
    assert maintenance.run_tq_recent_repair(runner, TRADING_DAY) is True
    assert len(runner.calls) == 1
    cmd = runner.calls[0]
    assert cmd[:3] == ["python3", "scripts/data/repair_tq_recent.py", "--only-non-tq"]
    assert cmd[cmd.index("--start-day") + 1] == "2026-11-05"


def test_tq_recent_repair_failure_warns_without_blocking(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    runner = FakeRunner({"repair_tq_recent.py": False})
    monkeypatch.setenv(maintenance.TQ_RECENT_REPAIR_ENV, "1")
    with caplog.at_level(logging.WARNING, logger="maintenance"):
        assert maintenance.run_tq_recent_repair(runner, TRADING_DAY) is False
    assert any("tq_recent=FAIL" in rec.getMessage() for rec in caplog.records)


def test_tq_contract_master_sync_enabled_by_default_and_env_switch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TQ 合约主数据同步默认启用；ATS_AUTO_CONTRACT_MASTER=0 时零调用。"""
    monkeypatch.delenv(maintenance.CONTRACT_MASTER_SYNC_ENV, raising=False)
    runner = FakeRunner()
    assert maintenance.run_tq_contract_master_sync(runner) is True
    assert runner.calls == [["python3", "scripts/data/sync_contract_master.py", "--batch-size", "100"]]

    monkeypatch.setenv(maintenance.CONTRACT_MASTER_SYNC_ENV, "0")
    disabled_runner = FakeRunner()
    assert maintenance.run_tq_contract_master_sync(disabled_runner) is None
    assert disabled_runner.calls == []


def test_tq_contract_master_sync_failure_and_runner_error_only_warn(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.delenv(maintenance.CONTRACT_MASTER_SYNC_ENV, raising=False)
    runner = FakeRunner({"sync_contract_master.py": False})
    with caplog.at_level(logging.WARNING, logger="maintenance"):
        assert maintenance.run_tq_contract_master_sync(runner) is False
    assert any(
        "contract_master_tq=FAIL" in rec.getMessage() and "保留旧主数据" in rec.getMessage() for rec in caplog.records
    )

    def broken(_cmd: list[str]) -> bool:
        raise RuntimeError("sync subprocess unavailable")

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="maintenance"):
        assert maintenance.run_tq_contract_master_sync(broken) is False
    assert any("contract_master_tq=FAIL" in rec.getMessage() for rec in caplog.records)


def test_tq_contract_master_sync_default_runner_uses_bounded_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(maintenance.CONTRACT_MASTER_SYNC_ENV, raising=False)
    calls: list[tuple[list[str], float]] = []

    def fake_run(cmd: list[str], *, timeout: float = 3600) -> bool:
        calls.append((cmd, timeout))
        return True

    monkeypatch.setattr(maintenance, "_run", fake_run)
    assert maintenance.run_tq_contract_master_sync() is True
    assert calls == [
        (
            ["python3", "scripts/data/sync_contract_master.py", "--batch-size", "100"],
            maintenance.CONTRACT_MASTER_SYNC_TIMEOUT_SECONDS,
        )
    ]
    assert maintenance.CONTRACT_MASTER_SYNC_TIMEOUT_SECONDS < 3600


def test_tq_contract_master_sync_runs_after_backfill_in_pause_and_failure_does_not_block(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """自动同步在暂停窗口、backfill 之后执行；失败只告警，后续 build/verify 照常。"""
    monkeypatch.delenv(maintenance.CONTRACT_MASTER_SYNC_ENV, raising=False)
    runner = FakeRunner({"sync_contract_master.py": False})
    actions, control = _control()
    with caplog.at_level(logging.WARNING, logger="maintenance"):
        assert maintenance.daily_maintenance(runner=runner, control=control, today=TRADING_DAY) is True
    steps = runner.steps
    backfill_index = next(i for i, step in enumerate(steps) if "scripts/data/backfill.py --with-secondary" in step)
    sync_index = next(i for i, step in enumerate(steps) if "sync_contract_master.py" in step)
    assert sync_index == backfill_index + 1
    assert actions == ["pause", "resume"]
    assert any("contract_master_tq=FAIL" in rec.getMessage() for rec in caplog.records)
    assert any("build_intervals.py" in step for step in steps)
    assert any("verify_data.py --cross" in step for step in steps)
    assert not any("每日维护失败" in rec.getMessage() for rec in caplog.records)


def test_tq_contract_master_sync_skipped_on_non_trading_day(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(maintenance.CONTRACT_MASTER_SYNC_ENV, raising=False)
    runner = FakeRunner()
    actions, control = _control()
    assert maintenance.daily_maintenance(runner=runner, control=control, today=date(2026, 11, 7)) is True
    assert runner.calls == []
    assert actions == []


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
    assert "finalize=OK" in text
    assert "contract_labels=OK" in text
    assert "series=OK" in text
    assert "verify=OK" in text


def test_finalize_failure_does_not_block_build_or_fail_core(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """末根补拉是兜底：失败只日志/WARNING，继续 build，不改变核心维护结论。"""
    runner = FakeRunner({"finalize_last_bar.py": False})
    _, control = _control()

    with caplog.at_level(logging.INFO, logger="maintenance"):
        ok = maintenance.daily_maintenance(runner=runner, control=control, today=TRADING_DAY)

    assert ok is True
    assert any("build_intervals.py" in step for step in runner.steps)
    assert any("lifecycle.py" in step for step in runner.steps)
    text = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "finalize=FAIL" in text
    # 汇总不得把非核心 finalize 失败报成“每日维护失败”。
    assert "每日维护失败" not in text
    assert "非核心" in text


class TestNonTradingDay:
    """非交易日整条维护跳过（不 pause/resume、不补缺、不校验）。"""

    def test_weekend_is_skipped(self, caplog: pytest.LogCaptureFixture) -> None:
        runner = FakeRunner()
        actions, control = _control()

        with caplog.at_level(logging.INFO, logger="maintenance"):
            ok = maintenance.daily_maintenance(runner=runner, control=control, today=date(2026, 11, 7))

        assert ok is True
        assert runner.calls == []
        assert actions == []
        assert any("skipped_non_trading_day" in rec.getMessage() for rec in caplog.records)

    def test_holiday_is_skipped(self) -> None:
        runner = FakeRunner()
        actions, control = _control()

        assert maintenance.daily_maintenance(runner=runner, control=control, today=date(2026, 10, 1)) is True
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
            ok = maintenance.daily_maintenance(runner=runner, control=control, today=TRADING_DAY)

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
    def test_invalid_env_fails_closed(self, monkeypatch: pytest.MonkeyPatch, value: str) -> None:
        monkeypatch.setenv(maintenance.RUN_AT_ENV, value)
        with pytest.raises(ValueError, match="非法|越界"):
            maintenance._configured_run_at()

    def test_main_exits_nonzero_on_invalid_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(maintenance.RUN_AT_ENV, "25:00")
        assert maintenance.main() == 2

    def test_seconds_until_next_run_uses_configured_time(self) -> None:
        # 16:00 距当天 16:30 还有 30 分钟
        assert maintenance._seconds_until_next_run((16, 30), now=datetime(2026, 11, 9, 16, 0)) == 1800
        # 已过节 09:15 → 顺延到次日 09:15（17 小时 15 分）
        assert maintenance._seconds_until_next_run((9, 15), now=datetime(2026, 11, 9, 16, 0)) == 17 * 3600 + 15 * 60

    def test_main_logs_actual_configured_time(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.setenv(maintenance.RUN_AT_ENV, "09:15")
        monkeypatch.setattr(
            maintenance,
            "_seconds_until_next_run",
            lambda _run_at, _now=None: 0,
        )

        def _stop(_seconds: float) -> None:
            raise SystemExit

        monkeypatch.setattr(maintenance.time, "sleep", _stop)

        with caplog.at_level(logging.INFO, logger="maintenance"), pytest.raises(SystemExit):
            maintenance.main()

        text = "\n".join(rec.getMessage() for rec in caplog.records)
        assert "09:15" in text
        assert maintenance.RUN_AT_ENV in text


class _FakeClock:
    def __init__(self, start: datetime) -> None:
        self._now = start

    def __call__(self) -> datetime:
        return self._now

    def sleep(self, seconds: float) -> None:
        self._now += timedelta(seconds=seconds)


class TestCloseRetryWindow:
    """收盘后短窗口重试：+30s 首枪，失败 2/5/10/20/30 分钟，成功/窗口结束即停。"""

    def test_offsets_and_next_close_time(self) -> None:
        offsets = [int(o.total_seconds()) for o in maintenance.CLOSE_RETRY_OFFSETS]
        assert offsets == [30, 120, 300, 600, 1200, 1800]
        expected = [
            (datetime(2026, 12, 11, 21, 55), datetime(2026, 12, 11, 23, 0)),
            # 23:00 后（即使仍在窗口内）下一次是次日 01:00
            (datetime(2026, 12, 11, 23, 0, 10), datetime(2026, 12, 12, 1, 0)),
            (datetime(2026, 12, 12, 2, 31), datetime(2026, 12, 12, 11, 30)),
        ]
        assert [maintenance._next_close_time(now) for now, _ in expected] == [want for _, want in expected]

    @pytest.mark.parametrize(
        ("failures", "expected"),
        [(0, ["23:00:30"]), (1, ["23:00:30", "23:02:00"])],
    )
    def test_2300_success_stops(self, failures: int, expected: list[str]) -> None:
        clock = _FakeClock(datetime(2026, 12, 11, 22, 59))
        calls: list[datetime] = []

        def runner(_cmd: list[str]) -> bool:
            calls.append(clock())
            return len(calls) > failures

        assert maintenance.run_close_retry_window(
            datetime(2026, 12, 11, 23, 0), runner=runner, clock=clock, sleep=clock.sleep
        )
        assert [call.strftime("%H:%M:%S") for call in calls] == expected

    @pytest.mark.parametrize(
        ("close_at", "stop_before", "expected"),
        [
            (
                datetime(2026, 12, 11, 23, 0),
                None,
                ["23:00:30", "23:02:00", "23:05:00", "23:10:00", "23:20:00", "23:30:00"],
            ),
            (
                datetime(2026, 12, 11, 15, 0),
                datetime(2026, 12, 11, 15, 15, 30),
                ["15:00:30", "15:02:00", "15:05:00", "15:10:00"],
            ),
        ],
    )
    def test_window_stops_after_last_offset(
        self, close_at: datetime, stop_before: datetime | None, expected: list[str]
    ) -> None:
        clock = _FakeClock(close_at)
        calls: list[datetime] = []

        def runner(_cmd: list[str]) -> bool:
            calls.append(clock())
            return False

        assert not maintenance.run_close_retry_window(
            close_at, stop_before=stop_before, runner=runner, clock=clock, sleep=clock.sleep
        )
        assert [call.strftime("%H:%M:%S") for call in calls] == expected


class TestCloseRetryTradingDayGate:
    """收盘短窗口交易日门禁：非交易日不启动 finalize（周五夜盘 02:30 例外）。

    判定必须与 ``finalize_last_bar`` 的 session anchor 同口径：01:00/02:30
    属前一自然日夜盘，其余窗口属当天；日历不可用 fail-closed 跳过。
    """

    FRIDAY = date(2026, 12, 11)
    SATURDAY = date(2026, 12, 12)
    SUNDAY = date(2026, 12, 13)

    @staticmethod
    def _calendar(*trading_days: date) -> Callable[[date], bool]:
        trading = set(trading_days)
        return lambda day: day in trading

    def test_anchor_day_mapping(self) -> None:
        assert maintenance.close_retry_anchor(datetime(2026, 12, 11, 23, 0)) == self.FRIDAY
        assert maintenance.close_retry_anchor(datetime(2026, 12, 12, 2, 30)) == self.FRIDAY
        assert maintenance.close_retry_anchor(datetime(2026, 12, 12, 11, 30)) == self.SATURDAY

    @pytest.mark.parametrize(
        ("close_at", "expected"),
        [
            # 周五 23:00：当天交易日 → 有效
            (datetime(2026, 12, 11, 23, 0), True),
            # 周六 11:30：当天非交易日 → 跳过
            (datetime(2026, 12, 12, 11, 30), False),
            # 周六 02:30：anchor=周五（交易日）→ 周五夜盘有效
            (datetime(2026, 12, 12, 2, 30), True),
            # 周日 02:30：anchor=周六（非交易日）→ 无夜盘跳过
            (datetime(2026, 12, 13, 2, 30), False),
            # 周日 23:00：当天非交易日 → 跳过
            (datetime(2026, 12, 13, 23, 0), False),
        ],
    )
    def test_anchor_matrix(self, close_at: datetime, expected: bool) -> None:
        checker = self._calendar(self.FRIDAY)
        assert maintenance.is_close_retry_trading_day(close_at, checker=checker) is expected
        assert maintenance._close_retry_applicable(close_at, checker=checker) is expected

    def test_calendar_unavailable_skips(self, caplog: pytest.LogCaptureFixture) -> None:
        def boom(_day: date) -> bool:
            raise TradingCalendarError("no calendar")

        with pytest.raises(TradingCalendarError):
            maintenance.is_close_retry_trading_day(datetime(2026, 12, 11, 23, 0), checker=boom)

        with caplog.at_level(logging.ERROR, logger="maintenance"):
            assert maintenance._close_retry_applicable(datetime(2026, 12, 11, 23, 0), checker=boom) is False

        text = "\n".join(rec.getMessage() for rec in caplog.records)
        assert "close_retry=SKIP" in text
        assert "交易日历不可用" in text

    def test_logs_skip_with_anchor_on_non_trading_day(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.INFO, logger="maintenance"):
            assert not maintenance._close_retry_applicable(
                datetime(2026, 12, 12, 11, 30), checker=self._calendar(self.FRIDAY)
            )

        text = "\n".join(rec.getMessage() for rec in caplog.records)
        assert "close_retry=SKIP" in text
        assert "anchor=2026-12-12" in text


class _StubDateTime(datetime):
    """固定 now() 便于驱动 main 调度循环，不等待真实时间。"""

    @classmethod
    def now(cls, _tz: Any = None) -> _StubDateTime:
        return cls(2026, 12, 12, 11, 29, 0)


class TestCloseRetryScheduling:
    """main() 调度：sleep 到收盘 +30s 后先判交易日，非交易日跳过补拉窗口。"""

    def _drive_one_close_round(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *,
        trading_day: bool,
    ) -> list[datetime]:
        close_at = datetime(2026, 12, 12, 11, 30)  # 周六
        monkeypatch.delenv(maintenance.RUN_AT_ENV, raising=False)
        monkeypatch.setattr(maintenance, "_next_close_time", lambda _now: close_at)
        monkeypatch.setattr(maintenance, "_seconds_until_next_run", lambda _run_at, _now=None: 10**9)
        monkeypatch.setattr(maintenance, "datetime", _StubDateTime)
        monkeypatch.setattr(maintenance, "is_trading_day", lambda _day: trading_day)
        calls: list[datetime] = []
        monkeypatch.setattr(maintenance, "run_close_retry_window", lambda *_a, **_k: calls.append(close_at))

        sleeps: list[float] = []

        def sleeper(seconds: float) -> None:
            sleeps.append(seconds)
            if len(sleeps) >= 2:  # 跳过/补拉后进入下一轮 sleep：借机退出常驻循环
                raise SystemExit

        monkeypatch.setattr(maintenance.time, "sleep", sleeper)

        with pytest.raises(SystemExit):
            maintenance.main()
        assert len(sleeps) == 2
        return calls

    def test_non_trading_day_skips_window(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.INFO, logger="maintenance"):
            calls = self._drive_one_close_round(monkeypatch, trading_day=False)

        assert calls == []
        text = "\n".join(rec.getMessage() for rec in caplog.records)
        assert "close_retry=SKIP" in text

    def test_trading_day_runs_window(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls = self._drive_one_close_round(monkeypatch, trading_day=True)
        assert calls == [datetime(2026, 12, 12, 11, 30)]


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
                Path(cmd[index + 1]).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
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
            assert maintenance.daily_maintenance(runner=runner, control=control, today=TRADING_DAY) is True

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
        runner = self._status_runner({"roll_map": "OK", "roll_events": "OK", "validate": "FAIL"})
        _, control = _control()

        with caplog.at_level(logging.ERROR, logger="maintenance"):
            assert maintenance.daily_maintenance(runner=runner, control=control, today=TRADING_DAY) is False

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
        problems = _check_last_bar_integrity(TRADING_DAY, symbols=["rb"], loader=self._loader(rows))
        assert any("1m 末根" in problem for problem in problems)
        # 末根缺失会同时让全部分钟周期最后桶缺 1m
        for interval in maintenance.INTEGRITY_INTERVALS:
            assert any(f"{interval} 最后桶" in problem for problem in problems)

    @pytest.mark.parametrize("interval", ["3m", "5m", "15m", "30m", "60m", "4h"])
    def test_missing_interval_last_bucket_is_reported(self, interval: str) -> None:
        rows = self._complete_last_bucket()
        rows[("rb", interval)] = rows[("rb", interval)][:-1]
        problems = _check_last_bar_integrity(TRADING_DAY, symbols=["rb"], loader=self._loader(rows))
        assert any(f"{interval} 缺最后桶" in problem for problem in problems)
        assert not any("1m 末根" in problem for problem in problems)

    def test_missing_1m_data_is_reported(self) -> None:
        rows = self._complete_last_bucket()
        rows.pop(("rb", "1m"))
        problems = _check_last_bar_integrity(TRADING_DAY, symbols=["rb"], loader=self._loader(rows))
        assert any("1m 无数据" in problem for problem in problems)

    def test_unknown_symbol_is_skipped(self) -> None:
        problems = _check_last_bar_integrity(TRADING_DAY, symbols=["zz"], loader=self._loader({}))
        assert problems == []

    def test_no_source_symbol_is_skipped(self) -> None:
        """无行情源长期停更品种不得让每日维护误报（与 verify_data 口径一致）。"""
        problems = _check_last_bar_integrity(TRADING_DAY, symbols=["JR"], loader=self._loader({}))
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
            ok = maintenance.daily_maintenance(runner=runner, control=control, today=TRADING_DAY)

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


class TestTraceabilityGate:
    """K 线可追溯性门禁：最新交易日有数据的周期 series/contract 必须非空。"""

    @staticmethod
    def _loader(rows: dict[tuple[str, str], pd.DataFrame | None]) -> Callable:
        def load(symbol: str, interval: str) -> pd.DataFrame | None:
            return rows.get((symbol, interval))

        return load

    @staticmethod
    def _frame(series: list[object], contract: list[object]) -> pd.DataFrame:
        return pd.DataFrame(
            {
                "ts": pd.to_datetime(
                    [
                        datetime.combine(TRADING_DAY, datetime.min.time()).replace(hour=14, minute=minute)
                        for minute in range(len(series))
                    ]
                ),
                "series": series,
                "contract": contract,
            }
        )

    def test_today_rows_with_both_labels_pass(self) -> None:
        rows = {
            ("rb", "1m"): self._frame(["rb2701", "rb2701"], ["rb2701", "rb2701"]),
            ("rb", "5m"): self._frame(["rb2701"], ["rb2701"]),
        }
        problems = maintenance._check_traceability(TRADING_DAY, symbols=["rb"], loader=self._loader(rows))
        assert problems == []
        assert maintenance._traceability_gate(TRADING_DAY, symbols=["rb"], loader=self._loader(rows))

    def test_empty_file_and_no_today_rows_are_skipped(self) -> None:
        """空文件、今天无行（停更/无源）不算 FAIL。"""
        stale = pd.DataFrame(
            {
                "ts": pd.to_datetime([datetime(2026, 10, 1, 9, 0)]),
                "series": [None],
                "contract": [None],
            }
        )
        rows: dict[tuple[str, str], pd.DataFrame | None] = {
            ("rb", "1m"): stale,
            ("rb", "3m"): None,
            ("rb", "5m"): pd.DataFrame(),
        }
        problems = maintenance._check_traceability(TRADING_DAY, symbols=["rb"], loader=self._loader(rows))
        assert problems == []

    @pytest.mark.parametrize("column", ["series", "contract"])
    def test_blank_label_in_today_row_fails(self, column: str) -> None:
        labels: dict[str, list[object]] = {"series": ["rb2701"], "contract": ["rb2701"]}
        labels[column] = [None]
        rows = {("rb", "1m"): self._frame(labels["series"], labels["contract"])}
        problems = maintenance._check_traceability(TRADING_DAY, symbols=["rb"], loader=self._loader(rows))
        assert any(f"1m 今日 1 行 {column} 为空" in problem for problem in problems)
        assert not maintenance._traceability_gate(TRADING_DAY, symbols=["rb"], loader=self._loader(rows))

    def test_whitespace_label_and_missing_column_fail(self) -> None:
        whitespace = self._frame(["  "], ["rb2701"])
        rows_missing = {
            ("rb", "1m"): whitespace,
            ("rb", "5m"): pd.DataFrame(
                {
                    "ts": pd.to_datetime([datetime(2026, 11, 6, 14, 55)]),
                    "contract": ["rb2701"],
                }
            ),
        }
        problems = maintenance._check_traceability(TRADING_DAY, symbols=["rb"], loader=self._loader(rows_missing))
        assert any("1m 今日 1 行 series 为空" in p for p in problems)
        assert any("5m 今日 1 行缺 series 列" in p for p in problems)

    def test_gate_failure_skips_lifecycle_but_keeps_resume(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        monkeypatch.setattr(
            maintenance,
            "_check_traceability",
            lambda *_a, **_k: ["rb: 1m 今日 1 行 series 为空"],
        )
        runner = FakeRunner()
        actions, control = _control()

        with caplog.at_level(logging.ERROR, logger="maintenance"):
            ok = maintenance.daily_maintenance(runner=runner, control=control, today=TRADING_DAY)

        assert ok is False
        assert any("build_intervals.py" in step for step in runner.steps)
        assert actions == ["pause", "resume"]
        assert not any("lifecycle.py" in step for step in runner.steps)
        assert not any("verify_data.py --cross" in step for step in runner.steps)
        text = "\n".join(rec.getMessage() for rec in caplog.records)
        assert "traceability=FAIL" in text
        assert "series 为空" in text


class TestContractLabelsGate:
    """contract 标签一致性门禁：build 后 apply 修复，失败/仍有 mismatch 即 FAIL。"""

    def test_command_uses_days_7_and_apply(self) -> None:
        runner = FakeRunner()
        _, control = _control()

        assert maintenance.daily_maintenance(runner=runner, control=control, today=TRADING_DAY) is True

        cmd = next(step for step in runner.steps if "scripts/data/repair_bar_contract_labels.py" in step)
        assert "--days 7" in cmd
        assert cmd.endswith("--apply")

    def test_failure_fails_closed_and_skips_lifecycle(self, caplog: pytest.LogCaptureFixture) -> None:
        """脚本非零退出（apply 失败、blocked>0 或 mismatch_after>0）必须让维护 FAIL。"""
        runner = FakeRunner({"repair_bar_contract_labels.py": False})
        actions, control = _control()

        with caplog.at_level(logging.ERROR, logger="maintenance"):
            ok = maintenance.daily_maintenance(runner=runner, control=control, today=TRADING_DAY)

        assert ok is False
        assert actions == ["pause", "resume"]
        assert not any("lifecycle.py" in step for step in runner.steps)
        assert not any("verify_data.py --cross" in step for step in runner.steps)
        text = "\n".join(rec.getMessage() for rec in caplog.records)
        assert "contract_labels=FAIL" in text


class TestGateOrder:
    """内容门禁顺序：build → contract_labels → series → integrity。"""

    def test_build_then_labels_then_series_then_integrity(self, monkeypatch: pytest.MonkeyPatch) -> None:
        order: list[str] = []

        def integrity(*_args: Any, **_kwargs: Any) -> list[str]:
            order.append("integrity")
            return []

        monkeypatch.setattr(maintenance, "_check_last_bar_integrity", integrity)

        def runner(cmd: list[str]) -> bool:
            order.append(" ".join(cmd))
            return True

        assert maintenance.daily_maintenance(runner=runner, control=_control()[1], today=TRADING_DAY) is True

        build_index = next(index for index, item in enumerate(order) if "build_intervals.py" in item)
        labels_index = next(index for index, item in enumerate(order) if "repair_bar_contract_labels.py" in item)
        series_index = next(index for index, item in enumerate(order) if "repair_bar_series.py" in item)
        assert build_index < labels_index < series_index < order.index("integrity")


class TestBarSeriesGate:
    """series 修复门禁：contract_labels 之后、integrity 之前；失败即 FAIL。"""

    def test_command_uses_days_7_and_apply(self) -> None:
        runner = FakeRunner()
        _, control = _control()

        assert maintenance.daily_maintenance(runner=runner, control=control, today=TRADING_DAY) is True

        cmd = next(step for step in runner.steps if "scripts/data/repair_bar_series.py" in step)
        assert "--days 7" in cmd
        assert cmd.endswith("--apply")

    def test_failure_fails_closed_and_skips_lifecycle(self, caplog: pytest.LogCaptureFixture) -> None:
        """脚本非零退出（apply 失败或来源已知仍空）必须让维护 FAIL。"""
        runner = FakeRunner({"repair_bar_series.py": False})
        actions, control = _control()

        with caplog.at_level(logging.ERROR, logger="maintenance"):
            ok = maintenance.daily_maintenance(runner=runner, control=control, today=TRADING_DAY)

        assert ok is False
        assert actions == ["pause", "resume"]
        assert any("repair_bar_contract_labels.py" in step for step in runner.steps)
        assert not any("lifecycle.py" in step for step in runner.steps)
        assert not any("verify_data.py --cross" in step for step in runner.steps)
        text = "\n".join(rec.getMessage() for rec in caplog.records)
        assert "series=FAIL" in text


class TestRollDetectionHook:
    """16:30 核心维护成功后触发换月检测（只建计划，失败不影响维护）。"""

    def test_roll_detect_runs_after_core_success(self) -> None:
        runner = FakeRunner()
        _actions, control = _control()
        calls: list[tuple[date, bool]] = []

        def roll_detect(day: date, refresh_ok: bool) -> None:
            calls.append((day, refresh_ok))

        assert (
            maintenance.daily_maintenance(runner=runner, control=control, today=TRADING_DAY, roll_detect=roll_detect)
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
            maintenance.daily_maintenance(runner=runner, control=control, today=TRADING_DAY, roll_detect=roll_detect)
            is True
        )

    def test_verify_failure_does_not_skip_roll_detect(self) -> None:
        """verify 失败仍返回 FAIL，但单品种 day 缺口/数据质量告警不阻断换月检测。"""
        runner = FakeRunner({"verify_data.py --cross": False})
        _actions, control = _control()
        calls: list[tuple[date, bool]] = []

        def roll_detect(day: date, refresh_ok: bool) -> None:
            calls.append((day, refresh_ok))

        ok = maintenance.daily_maintenance(runner=runner, control=control, today=TRADING_DAY, roll_detect=roll_detect)

        assert ok is False
        assert calls == [(TRADING_DAY, True)]
        assert any("verify_data.py --cross" in step for step in runner.steps)

    def test_roll_detect_skipped_when_core_fails(self) -> None:
        runner = FakeRunner({"backfill.py": False})
        _actions, control = _control()
        calls: list[tuple[date, bool]] = []

        def roll_detect(day: date, refresh_ok: bool) -> None:
            calls.append((day, refresh_ok))

        assert (
            maintenance.daily_maintenance(runner=runner, control=control, today=TRADING_DAY, roll_detect=roll_detect)
            is False
        )
        assert calls == []

    def test_refresh_failure_blocks_detector(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """映射刷新失败时不得用旧映射做换月判定（fail-closed 提前返回）。"""
        monkeypatch.setattr(maintenance, "_refresh_roll_map", lambda *_a, **_k: False)
        runner = FakeRunner()
        _actions, control = _control()
        calls: list[tuple[date, bool]] = []

        def roll_detect(day: date, refresh_ok: bool) -> None:
            calls.append((day, refresh_ok))

        assert not maintenance.daily_maintenance(
            runner=runner, control=control, today=TRADING_DAY, roll_detect=roll_detect
        )
        assert calls == []


class TestTqDayFallbackHook:
    """roll_map 刷新成功后、build 前再次执行有界 TQ day 回退；失败不阻断核心。"""

    def test_runs_after_roll_map_refresh_before_build(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        path = tmp_path / "stale_map.json"
        path.write_text(json.dumps({"rb": {"2026-11-05": "rb2601"}}), encoding="utf-8")
        monkeypatch.setattr(maintenance, "ROLL_MAP_PATH", path)
        runner = FakeRunner()
        _actions, control = _control()

        assert maintenance.daily_maintenance(runner=runner, control=control, today=TRADING_DAY) is True

        steps = runner.steps
        refresh_index = next(index for index, step in enumerate(steps) if "refresh_roll_data.py" in step)
        fallback_index = next(index for index, step in enumerate(steps) if "--tq-day-fallback-only" in step)
        build_index = next(
            index for index, step in enumerate(steps) if step.endswith("scripts/data/build_intervals.py")
        )
        assert refresh_index < fallback_index < build_index
        assert f"--target-day {TRADING_DAY.isoformat()}" in steps[fallback_index]

    def test_failure_does_not_fail_core(self, caplog: pytest.LogCaptureFixture) -> None:
        runner = FakeRunner({"tq-day-fallback-only": False})
        _actions, control = _control()

        with caplog.at_level(logging.WARNING, logger="maintenance"):
            assert maintenance.daily_maintenance(runner=runner, control=control, today=TRADING_DAY) is True

        text = "\n".join(rec.getMessage() for rec in caplog.records)
        assert "tq_day_fallback=FAIL" in text
        assert any("lifecycle.py" in step for step in runner.steps)

    def test_runner_unlisted_exception_is_safe_false_and_core_continues(self, caplog: pytest.LogCaptureFixture) -> None:
        class _Unlisted(Exception):
            pass

        calls: list[list[str]] = []

        def runner(cmd: list[str]) -> bool:
            calls.append(cmd)
            if "--tq-day-fallback-only" in " ".join(cmd):
                raise _Unlisted("boom")
            return True

        with caplog.at_level(logging.WARNING, logger="maintenance"):
            ok = maintenance.daily_maintenance(runner=runner, control=_control()[1], today=TRADING_DAY)

        assert ok is True
        assert any("build_intervals.py" in " ".join(cmd) for cmd in calls)
        assert any("lifecycle.py" in " ".join(cmd) for cmd in calls)
        assert "tq_day_fallback=FAIL" in "\n".join(rec.getMessage() for rec in caplog.records)

    def test_runner_unlisted_exception_returns_false(self, caplog: pytest.LogCaptureFixture) -> None:
        class _Unlisted(Exception):
            pass

        def runner(_cmd: list[str]) -> bool:
            raise _Unlisted("boom")

        with caplog.at_level(logging.WARNING, logger="maintenance"):
            assert maintenance.run_tq_day_fallback_once(runner, TRADING_DAY) is False
        assert "tq_day_fallback=FAIL" in "\n".join(rec.getMessage() for rec in caplog.records)

    def test_runner_keyboard_interrupt_not_swallowed(self) -> None:
        def runner(_cmd: list[str]) -> bool:
            raise KeyboardInterrupt

        with pytest.raises(KeyboardInterrupt):
            maintenance.run_tq_day_fallback_once(runner, TRADING_DAY)

    def test_not_run_when_roll_map_refresh_fails(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        path = tmp_path / "stale_map.json"
        path.write_text(json.dumps({"rb": {"2026-11-05": "rb2601"}}), encoding="utf-8")
        monkeypatch.setattr(maintenance, "ROLL_MAP_PATH", path)
        runner = FakeRunner({"refresh_roll_data.py": False})
        _actions, control = _control()

        assert maintenance.daily_maintenance(runner=runner, control=control, today=TRADING_DAY) is False
        assert not any("--tq-day-fallback-only" in step for step in runner.steps)


class TestDerivedDirtyRepair:
    @pytest.fixture(autouse=True)
    def _complete_last_1m(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """默认前置检查读生产 1m；本类统一放行，避免依赖磁盘状态。"""
        monkeypatch.setattr(
            maintenance.derived_repair,
            "incomplete_last_minute",
            lambda _s, _e: None,
        )

    """迟到 1m 派生修复：逐 symbol 加锁重建，门禁通过后按 entry 快照清 dirty。"""

    @pytest.fixture(autouse=True)
    def _affected_day_consistency_ok(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """默认 affected-day 检查返回空报告（numeric/skipped 均空）。

        真实 loader 在单测环境读不到 parquet，会得到 skipped；本类默认隔离，
        需要 skipped/numeric 的用例在测试体内覆盖此断言。
        """
        monkeypatch.setattr(
            maintenance.derived_consistency,
            "consistency_report",
            lambda _symbols, day, **_kwargs: maintenance.derived_consistency.ConsistencyReport(day=day),
        )

    @staticmethod
    def _entry(symbol: str, late_ts: str = "2026-11-06T14:55:00") -> dict[str, str]:
        return {
            "symbol": symbol,
            "late_interval": "5m",
            "late_ts": late_ts,
            "created_at": "2026-11-06T15:01:00",
        }

    def test_only_dirty_symbols_are_rebuilt_with_replace_start(self) -> None:
        runner = FakeRunner()
        _, control = _control()
        cleared: list[tuple[str, list[dict[str, Any]]]] = []
        entries = [self._entry("rb"), self._entry("i")]

        assert (
            maintenance.daily_maintenance(
                runner=runner,
                control=control,
                today=TRADING_DAY,
                dirty_reader=lambda: entries,
                dirty_clearer=_recording_clearer(cleared),
            )
            is True
        )

        repair = [step for step in runner.steps if "build_intervals.py --symbols" in step]
        assert repair == ["python3 scripts/data/build_intervals.py --symbols i,rb --replace-start 2026-11-06"]
        # 自动修复不使用全量 --replace；全量 build 也不带 --replace
        full_build = [step for step in runner.steps if step.endswith("scripts/data/build_intervals.py")]
        assert full_build == ["python3 scripts/data/build_intervals.py"]
        # 按 symbol 传入本轮读取到的 entry 快照，而非整 key 删除
        assert [symbol for symbol, _ in cleared] == ["i", "rb"]
        assert cleared[0][1] == [entries[1]]
        assert cleared[1][1] == [entries[0]]

    def test_no_dirty_marks_skips_rebuild_and_clear(self) -> None:
        runner = FakeRunner()
        _, control = _control()
        cleared: list[tuple[str, list[dict[str, Any]]]] = []

        assert (
            maintenance.daily_maintenance(
                runner=runner,
                control=control,
                today=TRADING_DAY,
                dirty_reader=lambda: [],
                dirty_clearer=_recording_clearer(cleared),
            )
            is True
        )

        assert not any("--symbols" in step for step in runner.steps)
        assert cleared == []

    def test_uses_shared_repair_service(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """maintenance 直接调用共享服务读取/修复/清理，不保留本地重复实现。"""
        calls: list[tuple[object, ...]] = []
        seen_entries: list[Any] = []
        monkeypatch.setattr(
            maintenance.derived_repair,
            "read_dirty_entries",
            lambda *_a, **_k: [{"symbol": "rb"}],
        )

        def fake_repair(symbols: list[str], **kwargs: Any) -> Any:
            calls.append(("repair", symbols))
            seen_entries.append(kwargs.get("entries"))
            return maintenance.derived_repair.RepairOutcome(repaired=symbols, deferred=[], failed=[])

        def fake_clear(_client: Any, symbol: str, entries: list[dict[str, Any]]) -> int:
            calls.append(("clear", symbol, entries))
            return 1

        monkeypatch.setattr(maintenance.derived_repair, "repair_symbols", fake_repair)
        monkeypatch.setattr(maintenance.derived_repair, "clear_dirty_entries", fake_clear)
        runner = FakeRunner()
        _, control = _control()

        assert maintenance.daily_maintenance(runner=runner, control=control, today=TRADING_DAY) is True
        assert calls == [
            ("repair", ["rb"]),
            ("clear", "rb", [{"symbol": "rb"}]),
        ]
        # 修复服务必须拿到本轮 entry 快照以推导 replace-start 日期。
        assert seen_entries == [[{"symbol": "rb"}]]

    def test_deferred_symbol_keeps_dirty_and_does_not_fail_core(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """锁被其它进程占用时 maintenance 延后该品种，不重建也不清 dirty。"""
        client = FakeLockRedis()
        client.values[f"{settings.redis_key_prefix}:md:derived_repair_lock:rb"] = "other"
        monkeypatch.setattr(maintenance.derived_repair, "_redis_connection", lambda: client)
        runner = FakeRunner()
        _, control = _control()
        cleared: list[tuple[str, list[dict[str, Any]]]] = []

        with caplog.at_level(logging.INFO, logger="maintenance"):
            ok = maintenance.daily_maintenance(
                runner=runner,
                control=control,
                today=TRADING_DAY,
                dirty_reader=lambda: [self._entry("rb")],
                dirty_clearer=_recording_clearer(cleared),
            )

        assert ok is True
        assert not any("--symbols" in step for step in runner.steps)
        assert cleared == []
        text = "\n".join(rec.getMessage() for rec in caplog.records)
        assert "derived_repair=DEFERRED" in text

    def test_rebuild_failure_keeps_dirty_and_does_not_fail_core(self, caplog: pytest.LogCaptureFixture) -> None:
        runner = FakeRunner({"--symbols": False})
        _, control = _control()
        cleared: list[tuple[str, list[dict[str, Any]]]] = []

        with caplog.at_level(logging.ERROR, logger="derived_repair"):
            ok = maintenance.daily_maintenance(
                runner=runner,
                control=control,
                today=TRADING_DAY,
                dirty_reader=lambda: [self._entry("rb")],
                dirty_clearer=_recording_clearer(cleared),
            )

        # 修复是补救路径：失败保留标记，不改变核心维护结果
        assert ok is True
        assert cleared == []
        text = "\n".join(rec.getMessage() for rec in caplog.records)
        assert "derived_repair=FAIL" in text

    def test_consistency_failure_keeps_dirty_and_skips_lifecycle(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.setattr(maintenance, "known_symbols", lambda: ["rb"])
        monkeypatch.setattr(maintenance, "_check_traceability", lambda *_a, **_k: [])
        monkeypatch.setattr(
            maintenance,
            "_derived_consistency_report",
            lambda *_a, **_k: maintenance.derived_consistency.ConsistencyReport(
                day=TRADING_DAY,
                numeric=(
                    maintenance.derived_consistency.ConsistencyIssue(
                        "rb",
                        "5m",
                        "2026-11-06 14:55",
                        "numeric",
                        "rb: 5m 最后桶 close 不一致",
                    ),
                ),
            ),
        )
        runner = FakeRunner()
        _, control = _control()
        cleared: list[tuple[str, list[dict[str, Any]]]] = []

        with caplog.at_level(logging.ERROR, logger="maintenance"):
            ok = maintenance.daily_maintenance(
                runner=runner,
                control=control,
                today=TRADING_DAY,
                dirty_reader=lambda: [self._entry("rb")],
                dirty_clearer=_recording_clearer(cleared),
            )

        assert ok is False
        assert cleared == []
        assert any("--symbols" in step for step in runner.steps)
        assert not any("lifecycle.py" in step for step in runner.steps)
        assert not any("verify_data.py --cross" in step for step in runner.steps)
        text = "\n".join(rec.getMessage() for rec in caplog.records)
        assert "consistency=FAIL" in text

    def test_affected_day_numeric_keeps_dirty_even_when_today_passes(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """清 dirty 前逐 affected day 用 numeric 复核；lineage 不阻止清理。"""
        monkeypatch.setattr(
            maintenance,
            "_derived_consistency_report",
            lambda *_a, **_k: maintenance.derived_consistency.ConsistencyReport(day=TRADING_DAY),
        )
        monkeypatch.setattr(
            maintenance.derived_consistency,
            "consistency_report",
            lambda _symbols, day, **_kwargs: maintenance.derived_consistency.ConsistencyReport(
                day=day,
                numeric=(
                    maintenance.derived_consistency.ConsistencyIssue(
                        "rb", "5m", "", "numeric", "rb: 历史 affected-day numeric 不一致"
                    ),
                ),
            ),
        )
        runner = FakeRunner()
        _, control = _control()
        cleared: list[tuple[str, list[dict[str, Any]]]] = []

        ok = maintenance.daily_maintenance(
            runner=runner,
            control=control,
            today=TRADING_DAY,
            dirty_reader=lambda: [self._entry("rb", "2026-11-05T14:55:00")],
            dirty_clearer=_recording_clearer(cleared),
        )

        assert ok is True
        assert cleared == []

    def test_skipped_affected_day_keeps_dirty(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """无交易日窗口/1m 无数据（skipped）时不得清 dirty（INV-D-6）。"""
        monkeypatch.setattr(
            maintenance.derived_consistency,
            "consistency_report",
            lambda _symbols, day, **_kwargs: maintenance.derived_consistency.ConsistencyReport(
                day=day,
                skipped=(
                    maintenance.derived_consistency.ConsistencyIssue("rb", "1m", "", "skipped", "rb: 1m 无数据，跳过"),
                ),
            ),
        )
        runner = FakeRunner()
        _, control = _control()
        cleared: list[tuple[str, list[dict[str, Any]]]] = []

        ok = maintenance.daily_maintenance(
            runner=runner,
            control=control,
            today=TRADING_DAY,
            dirty_reader=lambda: [self._entry("rb")],
            dirty_clearer=_recording_clearer(cleared),
        )

        assert ok is True
        assert cleared == []

    def test_no_source_skipped_is_whitelisted_for_clear(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """NO_SOURCE 品种无行情源，历史遗留 dirty 允许清理（显式白名单）。"""
        monkeypatch.setattr(
            maintenance.derived_consistency,
            "consistency_report",
            lambda _symbols, day, **_kwargs: maintenance.derived_consistency.ConsistencyReport(
                day=day,
                skipped=(
                    maintenance.derived_consistency.ConsistencyIssue(
                        "jr", "*", "", "skipped", "jr: NO_SOURCE 品种跳过"
                    ),
                ),
            ),
        )
        runner = FakeRunner()
        _, control = _control()
        cleared: list[tuple[str, list[dict[str, Any]]]] = []

        ok = maintenance.daily_maintenance(
            runner=runner,
            control=control,
            today=TRADING_DAY,
            dirty_reader=lambda: [self._entry("jr")],
            dirty_clearer=_recording_clearer(cleared),
        )

        assert ok is True
        assert [symbol for symbol, _ in cleared] == ["jr"]

    def test_integrity_failure_keeps_dirty(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """repair 成功但 integrity 失败时不得清 dirty（后续门禁未通过）。"""
        monkeypatch.setattr(
            maintenance,
            "_check_last_bar_integrity",
            lambda *_a, **_k: ["rb: 1m 末根缺失"],
        )
        runner = FakeRunner()
        _, control = _control()
        cleared: list[tuple[str, list[dict[str, Any]]]] = []

        assert (
            maintenance.daily_maintenance(
                runner=runner,
                control=control,
                today=TRADING_DAY,
                dirty_reader=lambda: [self._entry("rb")],
                dirty_clearer=_recording_clearer(cleared),
            )
            is False
        )
        assert cleared == []


class TestFullBuildGlobalLock:
    """全量 build 与逐品种修复共享全局构建锁；锁不可用必须 fail-closed。"""

    def test_full_build_runs_under_global_lock_then_releases(self) -> None:
        client = FakeLockRedis()
        inside: list[bool] = []

        def runner(cmd: list[str]) -> bool:
            if cmd[-1].endswith("scripts/data/build_intervals.py"):
                inside.append(_global_build_lock_key() in client.values)
            return True

        assert (
            maintenance.daily_maintenance(
                runner=runner,
                control=_control()[1],
                today=TRADING_DAY,
                build_lock_client=client,
            )
            is True
        )
        assert inside == [True]
        assert _global_build_lock_key() not in client.values

    def test_lock_held_by_worker_skips_build_and_lifecycle(self, caplog: pytest.LogCaptureFixture) -> None:
        client = FakeLockRedis()
        client.values[_global_build_lock_key()] = "repair-worker-token"
        runner = FakeRunner()

        with caplog.at_level(logging.ERROR, logger="maintenance"):
            ok = maintenance.daily_maintenance(
                runner=runner,
                control=_control()[1],
                today=TRADING_DAY,
                build_lock_client=client,
                build_lock_wait_seconds=0,
            )

        assert ok is False
        assert not any("build_intervals.py" in step for step in runner.steps)
        assert not any("lifecycle.py" in step for step in runner.steps)
        assert not any("verify_data.py --cross" in step for step in runner.steps)
        text = "\n".join(rec.getMessage() for rec in caplog.records)
        assert "build=FAIL" in text
        # 他人的锁不得被删除
        assert client.values[_global_build_lock_key()] == "repair-worker-token"

    def test_redis_unavailable_is_fail_closed(self, caplog: pytest.LogCaptureFixture) -> None:
        client = FakeLockRedis()
        client.set_error = OSError("redis down")
        runner = FakeRunner()

        with caplog.at_level(logging.ERROR, logger="maintenance"):
            ok = maintenance.daily_maintenance(
                runner=runner,
                control=_control()[1],
                today=TRADING_DAY,
                build_lock_client=client,
            )

        assert ok is False
        assert not any("build_intervals.py" in step for step in runner.steps)
        assert not any("lifecycle.py" in step for step in runner.steps)
        assert not any("verify_data.py --cross" in step for step in runner.steps)
        text = "\n".join(rec.getMessage() for rec in caplog.records)
        assert "build=FAIL" in text

    def test_build_runner_exception_releases_lock_and_fails_closed(self) -> None:
        client = FakeLockRedis()

        def runner(cmd: list[str]) -> bool:
            if cmd[-1].endswith("scripts/data/build_intervals.py"):
                assert _global_build_lock_key() in client.values
                raise OSError("spawn failed")
            return True

        assert (
            maintenance.daily_maintenance(
                runner=runner,
                control=_control()[1],
                today=TRADING_DAY,
                build_lock_client=client,
            )
            is False
        )
        assert _global_build_lock_key() not in client.values
