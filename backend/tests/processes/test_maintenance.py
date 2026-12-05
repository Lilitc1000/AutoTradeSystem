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

TRADING_DAY = date(2026, 11, 6)  # 周五


def _global_build_lock_key() -> str:
    return f"{settings.redis_key_prefix}:md:derived_build_lock"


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
    # 可追溯性门禁默认不扫描真实 data/bars：品种列表置空即快速通过；
    # 语义/失败分支由 TestTraceabilityGate 注入 loader 直接测。
    monkeypatch.setattr(maintenance, "known_symbols", lambda: [])
    # 不读真实 Redis（生产 dirty key 可能真实存在）：默认视为无待修复品种；
    # repair 语义由 TestDerivedDirtyRepair 注入 reader/runner 直接测。
    monkeypatch.setattr(maintenance.derived_repair, "read_dirty_entries", lambda *_a, **_k: [])
    # repair_symbols 默认会建 Redis 连接取 per-symbol 锁：测试用最小替身。
    monkeypatch.setattr(
        maintenance.derived_repair, "_redis_connection", lambda: FakeLockRedis()
    )


class FakeLockRedis:
    """最小锁 Redis 替身：SET NX EX + token compare-delete。"""

    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.deleted: list[str] = []
        self.set_error: Exception | None = None

    def set(self, key: str, value: str, **_options: object) -> bool:
        if self.set_error is not None:
            raise self.set_error
        if _options.get("nx") and key in self.values:
            return False
        self.values[key] = value
        return True

    def eval(self, _script: str, _numkeys: int, key: str, token: str) -> int:
        if self.values.get(key) == token:
            self.values.pop(key, None)
            return 1
        return 0

    def get(self, key: str) -> str | None:
        return self.values.get(key)

    def delete(self, key: str) -> int:
        self.deleted.append(key)
        self.values.pop(key, None)
        return 1

    def close(self) -> None:
        return None


def _recording_clearer(
    cleared: list[tuple[str, list[dict[str, Any]]]],
) -> Callable[[Any, str, list[dict[str, Any]]], int]:
    def clearer(_client: Any, symbol: str, snapshot: list[dict[str, Any]]) -> int:
        cleared.append((symbol, snapshot))
        return 1

    return clearer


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
                        datetime.combine(TRADING_DAY, datetime.min.time()).replace(
                            hour=14, minute=minute
                        )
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
        problems = maintenance._check_traceability(
            TRADING_DAY, symbols=["rb"], loader=self._loader(rows)
        )
        assert problems == []
        assert maintenance._traceability_gate(
            TRADING_DAY, symbols=["rb"], loader=self._loader(rows)
        )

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
        problems = maintenance._check_traceability(
            TRADING_DAY, symbols=["rb"], loader=self._loader(rows)
        )
        assert problems == []

    @pytest.mark.parametrize("column", ["series", "contract"])
    def test_blank_label_in_today_row_fails(self, column: str) -> None:
        labels: dict[str, list[object]] = {"series": ["rb2701"], "contract": ["rb2701"]}
        labels[column] = [None]
        rows = {("rb", "1m"): self._frame(labels["series"], labels["contract"])}
        problems = maintenance._check_traceability(
            TRADING_DAY, symbols=["rb"], loader=self._loader(rows)
        )
        assert any(f"1m 今日 1 行 {column} 为空" in problem for problem in problems)
        assert not maintenance._traceability_gate(
            TRADING_DAY, symbols=["rb"], loader=self._loader(rows)
        )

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
        problems = maintenance._check_traceability(
            TRADING_DAY, symbols=["rb"], loader=self._loader(rows_missing)
        )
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
            ok = maintenance.daily_maintenance(
                runner=runner, control=control, today=TRADING_DAY
            )

        assert ok is False
        assert any("build_intervals.py" in step for step in runner.steps)
        assert actions == ["pause", "resume"]
        assert not any("lifecycle.py" in step for step in runner.steps)
        assert not any("verify_data.py --cross" in step for step in runner.steps)
        text = "\n".join(rec.getMessage() for rec in caplog.records)
        assert "traceability=FAIL" in text
        assert "series 为空" in text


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


class TestDerivedDirtyRepair:
    """迟到 1m 派生修复：逐 symbol 加锁重建，门禁通过后按 entry 快照清 dirty。"""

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

        repair = [
            step
            for step in runner.steps
            if "build_intervals.py --symbols" in step
        ]
        assert repair == [
            "python3 scripts/data/build_intervals.py --symbols i,rb"
            " --replace-start 2026-11-06"
        ]
        # 自动修复不使用全量 --replace；全量 build 也不带 --replace
        full_build = [
            step
            for step in runner.steps
            if step.endswith("scripts/data/build_intervals.py")
        ]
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

    def test_uses_shared_repair_service(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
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
            return maintenance.derived_repair.RepairOutcome(
                repaired=symbols, deferred=[], failed=[]
            )

        def fake_clear(
            _client: Any, symbol: str, entries: list[dict[str, Any]]
        ) -> int:
            calls.append(("clear", symbol, entries))
            return 1

        monkeypatch.setattr(
            maintenance.derived_repair, "repair_symbols", fake_repair
        )
        monkeypatch.setattr(
            maintenance.derived_repair, "clear_dirty_entries", fake_clear
        )
        runner = FakeRunner()
        _, control = _control()

        assert (
            maintenance.daily_maintenance(
                runner=runner, control=control, today=TRADING_DAY
            )
            is True
        )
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
        monkeypatch.setattr(
            maintenance.derived_repair, "_redis_connection", lambda: client
        )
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

    def test_rebuild_failure_keeps_dirty_and_does_not_fail_core(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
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
            maintenance.derived_repair,
            "consistency_issues",
            lambda *_a, **_k: ["rb: 5m 最后桶 close 不一致"],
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

    def test_integrity_failure_keeps_dirty(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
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

    def test_lock_held_by_worker_skips_build_and_lifecycle(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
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

    def test_redis_unavailable_is_fail_closed(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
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


class TestDerivedConsistencyGate:
    """派生内容一致性：只查今日最后桶，OHLC 容差 0.01、volume 精确收敛。"""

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

    @classmethod
    def inconsistent_loader(cls) -> Callable[[str, str], pd.DataFrame | None]:
        return cls._loader(cls._one_minute_frame(), cls._derived_frame(close=3510.0))

    def test_matching_last_bucket_passes(self) -> None:
        loader = self._loader(self._one_minute_frame(), self._derived_frame())
        assert (
            maintenance._check_derived_consistency(
                TRADING_DAY, symbols=["rb"], loader=loader
            )
            == []
        )
        assert maintenance._derived_consistency_gate(
            TRADING_DAY, symbols=["rb"], loader=loader
        )

    def test_price_difference_over_tolerance_fails(self) -> None:
        loader = self._loader(
            self._one_minute_frame(), self._derived_frame(close=3505.02)
        )
        problems = maintenance._check_derived_consistency(
            TRADING_DAY, symbols=["rb"], loader=loader
        )
        assert any("5m 最后桶 14:55 close 不一致" in problem for problem in problems)
        assert not maintenance._derived_consistency_gate(
            TRADING_DAY, symbols=["rb"], loader=loader
        )

    def test_price_difference_within_tolerance_passes(self) -> None:
        loader = self._loader(
            self._one_minute_frame(), self._derived_frame(close=3505.01)
        )
        assert (
            maintenance._check_derived_consistency(
                TRADING_DAY, symbols=["rb"], loader=loader
            )
            == []
        )

    def test_volume_difference_fails(self) -> None:
        loader = self._loader(
            self._one_minute_frame(), self._derived_frame(volume=51.0)
        )
        problems = maintenance._check_derived_consistency(
            TRADING_DAY, symbols=["rb"], loader=loader
        )
        assert any("volume 不一致" in problem for problem in problems)

    def test_empty_or_no_today_rows_are_skipped(self) -> None:
        stale = self._derived_frame(day=date(2026, 11, 5))
        loader = self._loader(self._one_minute_frame(), stale)
        assert (
            maintenance._check_derived_consistency(
                TRADING_DAY, symbols=["rb"], loader=loader
            )
            == []
        )

        empty_loader = self._loader(pd.DataFrame(), self._derived_frame())
        assert (
            maintenance._check_derived_consistency(
                TRADING_DAY, symbols=["rb"], loader=empty_loader
            )
            == []
        )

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
        problems = maintenance._check_derived_consistency(
            TRADING_DAY, symbols=["rb"], loader=loader
        )
        assert any("无对应 1m 数据" in problem for problem in problems)

    def test_loader_exception_is_fail_closed(self) -> None:
        def boom(_symbol: str, _interval: str) -> pd.DataFrame | None:
            raise OSError("坏文件")

        problems = maintenance._check_derived_consistency(
            TRADING_DAY, symbols=["rb"], loader=boom
        )
        assert any("一致性检查异常" in problem for problem in problems)
        assert not maintenance._derived_consistency_gate(
            TRADING_DAY, symbols=["rb"], loader=boom
        )
