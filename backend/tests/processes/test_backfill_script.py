"""backfill 脚本测试（F-81/F-90/F-91）：目标交易日、次主连交易日缺口、失败退出码。

不访问真实数据目录：目标日/缺口检测与批次排序均 mock；subprocess 用 fake 记录调用。
L7 交易日用例把 ROOT/SECONDARY_ROOT 重定向到 tmp_path 后写真实 parquet。
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable, Iterator
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pandas as pd
import pytest

from scripts.data import backfill


def _fake_run(
    returncode: int = 0,
    stdout: str = "[完成] ExHq 写入 2 个组合，未取到 0 个",
    stderr: str = "",
) -> tuple[Callable[..., SimpleNamespace], list[tuple[list[str], dict[str, Any]]]]:
    calls: list[tuple[list[str], dict[str, Any]]] = []

    def run(cmd: list[str], **kwargs: Any) -> SimpleNamespace:
        calls.append((cmd, kwargs))
        return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)

    return run, calls


@pytest.fixture(autouse=True)
def _argv(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(sys, "argv", ["backfill.py"])
    # 默认不允许过期目标日，避免宿主机环境变量让 fail-closed 用例假绿
    monkeypatch.delenv(backfill.STALE_TARGET_ENV, raising=False)


class TestLatestTradingDay:
    def test_weekend_returns_friday(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(backfill, "_latest_1m_ts", lambda: pd.Timestamp("2026-11-06 14:59"))
        # 2026-11-08 是周日
        assert backfill._latest_trading_day(datetime(2026, 11, 8, 21, 49)) == "2026-11-06"

    def test_saturday_dawn_keeps_friday_not_next_monday(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """周六凌晨仍在周五夜盘时段，最新已完成交易日是周五。"""
        monkeypatch.setattr(backfill, "_latest_1m_ts", lambda: pd.Timestamp("2026-11-07 01:00"))
        assert backfill._latest_trading_day(datetime(2026, 11, 7, 1, 0)) == "2026-11-06"

    def test_weekday_dawn_returns_previous_day(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """周二凌晨日盘未开始，不能把周二当已完成交易日。"""
        monkeypatch.setattr(backfill, "_latest_1m_ts", lambda: pd.Timestamp("2026-11-10 01:00"))
        assert backfill._latest_trading_day(datetime(2026, 11, 10, 1, 0)) == "2026-11-09"

    def test_no_data_falls_back_to_calendar(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(backfill, "_latest_1m_ts", lambda: None)
        assert backfill._latest_trading_day(datetime(2026, 11, 9, 21, 0)) == "2026-11-09"

    def test_stale_1m_returns_earlier_than_calendar(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """F-90：本地 1m 停更一天时目标日回退，必须能被日历基准识别。"""
        moment = datetime(2026, 11, 6, 16, 30)  # 周五
        monkeypatch.setattr(backfill, "_latest_1m_ts", lambda: pd.Timestamp("2026-11-05 14:59"))
        assert backfill._calendar_trading_day(moment) == "2026-11-06"
        assert backfill._latest_trading_day(moment) == "2026-11-05"

    def test_covers_target_ignores_future_placeholder(self) -> None:
        """F-90：day max=11-09 占位不能掩盖 11-06 真实缺口。"""
        ts = pd.to_datetime(["2026-11-05", "2026-11-09"])
        assert backfill._covers_target(ts, "day", pd.Timestamp("2026-11-06")) is False
        assert backfill._covers_target(ts, "day", pd.Timestamp("2026-11-05")) is True

    def test_covers_target_minute_requires_close_coverage(self) -> None:
        ts = pd.to_datetime(["2026-11-06 09:00", "2026-11-06 11:30"])
        assert backfill._covers_target(ts, "1m", pd.Timestamp("2026-11-06")) is False
        ts = pd.to_datetime(["2026-11-06 14:55"])
        assert backfill._covers_target(ts, "1m", pd.Timestamp("2026-11-06")) is True

    def test_covers_target_minute_ignores_target_night_session(self) -> None:
        """目标日当晚 21:00+ 夜盘属下一交易日，不能抬高 1m 覆盖判断。"""
        ts = pd.to_datetime(["2026-11-06 21:00", "2026-11-06 23:00"])
        assert backfill._covers_target(ts, "1m", pd.Timestamp("2026-11-06")) is False

    def test_covers_target_minute_ignores_dawn_bars(self) -> None:
        """跨零点凌晨 bar 属同一交易日，但不是日盘收盘，不能算覆盖。"""
        ts = pd.to_datetime(["2026-11-06 00:30", "2026-11-06 02:29"])
        assert backfill._covers_target(ts, "1m", pd.Timestamp("2026-11-06")) is False

    def test_national_day_returns_last_trading_day(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """国庆（10-01）自动回退到节前最后交易日 09-30，不需要显式 override。"""
        monkeypatch.setattr(backfill, "_latest_1m_ts", lambda: pd.Timestamp("2026-09-30 14:59"))
        assert backfill._latest_trading_day(datetime(2026, 10, 1, 17, 0)) == "2026-09-30"

    def test_calendar_trading_day_skips_spring_festival(self) -> None:
        assert backfill._calendar_trading_day(datetime(2026, 2, 17, 17, 0)) == "2026-02-13"


def _write_1m(root: Path, symbol: str, ts: list[str]) -> None:
    path = root / "1m" / f"{symbol}.parquet"
    path.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame({"ts": pd.to_datetime(ts)}).to_parquet(path, index=False)


class TestLatest1mTs:
    """_latest_1m_ts 必须扫描全部文件，不能只信最近 3 个 mtime（F-90 假成功）。"""

    OLD_MTIME = 1_600_000_000

    @pytest.fixture(autouse=True)
    def _isolate(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(backfill, "ROOT", tmp_path / "bars")
        (backfill.ROOT / "1m").mkdir(parents=True, exist_ok=True)

    def _write(self, symbol: str, ts: list[str], mtime: int) -> None:
        path = backfill.ROOT / "1m" / f"{symbol}.parquet"
        pd.DataFrame({"ts": pd.to_datetime(ts)}).to_parquet(path, index=False)
        os.utime(path, (mtime, mtime))

    def test_old_mtime_file_with_latest_ts_wins(self) -> None:
        # 最近写入的 3 个文件都是旧数据，真正最新的 ts 在 mtime 最旧的文件里
        self._write("rb", ["2026-11-06 14:59"], self.OLD_MTIME)
        for index, symbol in enumerate(("au", "ag", "cu")):
            self._write(symbol, ["2026-11-05 14:59"], self.OLD_MTIME + 1000 + index)

        assert backfill._latest_1m_ts() == pd.Timestamp("2026-11-06 14:59")

    def test_stale_mtime_does_not_regress_target_day(self) -> None:
        self._write("rb", ["2026-11-09 14:59"], self.OLD_MTIME)
        for index, symbol in enumerate(("au", "ag", "cu")):
            self._write(symbol, ["2026-11-06 14:59"], self.OLD_MTIME + 1000 + index)

        # 16:30 运行：最新 ts 已是 11-09 日盘收盘，目标日不能被旧 mtime 文件拉回 11-06
        assert (
            backfill._latest_trading_day(datetime(2026, 11, 9, 16, 30)) == "2026-11-09"
        )

    def test_skips_unreadable_file(self) -> None:
        broken = backfill.ROOT / "1m" / "bad.parquet"
        broken.write_bytes(b"not a parquet file")
        self._write("rb", ["2026-11-06 14:59"], self.OLD_MTIME)

        assert backfill._latest_1m_ts() == pd.Timestamp("2026-11-06 14:59")

    def test_returns_none_without_files(self) -> None:
        assert backfill._latest_1m_ts() is None


class TestSecondaryGapsTradingDay:
    """F-91 修正：L7 缺口以 L8 同一交易日的 ts 集合为基准（交易日语义）。

    11-07 凌晨（周五夜盘延续）归属 11-09 交易日，target=11-06 时不得要求；
    只有 target=11-09 才应把它们纳入对比。
    """

    FRIDAY = "2026-11-06"
    MONDAY = "2026-11-09"
    FRIDAY_DAWN = ["2026-11-07 00:00", "2026-11-07 01:00", "2026-11-07 02:29"]

    @pytest.fixture(autouse=True)
    def _isolate(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(backfill, "ROOT", tmp_path / "bars")
        monkeypatch.setattr(backfill, "SECONDARY_ROOT", tmp_path / "bars_l7")
        monkeypatch.setattr(backfill, "known_symbols", lambda: ["ag"])

    def test_friday_target_does_not_require_saturday_dawn(self) -> None:
        """target=11-06 不要求 11-07 凌晨（归属 11-09，尚未完成）。"""
        _write_1m(backfill.ROOT, "ag", [self.FRIDAY + " 14:55", *self.FRIDAY_DAWN])
        _write_1m(backfill.SECONDARY_ROOT, "ag", [self.FRIDAY + " 14:55"])
        assert backfill.find_secondary_gaps(self.FRIDAY) == []

    def test_monday_target_reports_missing_friday_dawn(self) -> None:
        """target=11-09 时，11-07 凌晨属于该交易日，L7 缺失必须报。"""
        _write_1m(backfill.ROOT, "ag", [*self.FRIDAY_DAWN, self.MONDAY + " 14:55"])
        _write_1m(backfill.SECONDARY_ROOT, "ag", [self.MONDAY + " 14:55"])
        assert backfill.find_secondary_gaps(self.MONDAY) == ["ag"]

    def test_no_gap_when_l7_covers_same_trading_day(self) -> None:
        _write_1m(backfill.ROOT, "ag", [*self.FRIDAY_DAWN, self.MONDAY + " 14:55"])
        _write_1m(backfill.SECONDARY_ROOT, "ag", [*self.FRIDAY_DAWN, self.MONDAY + " 14:55"])
        assert backfill.find_secondary_gaps(self.MONDAY) == []

    def test_no_gap_when_no_night_session(self) -> None:
        """合法无夜盘品种：L8 本身没有凌晨 bar，不能据此判 L7 缺口。"""
        _write_1m(backfill.ROOT, "ag", [self.MONDAY + " 14:55"])
        _write_1m(backfill.SECONDARY_ROOT, "ag", [self.MONDAY + " 14:55"])
        assert backfill.find_secondary_gaps(self.MONDAY) == []

    def test_no_gap_when_l8_file_missing(self) -> None:
        """主层无基准（文件缺失）时不报 L7 缺口，避免误报。"""
        _write_1m(backfill.SECONDARY_ROOT, "ag", [self.MONDAY + " 14:55"])
        assert backfill.find_secondary_gaps(self.MONDAY) == []

    def test_reports_missing_intraday_bar(self) -> None:
        """集合对比：L8 有而 L7 缺任意分钟都报，不再只看 14:55。"""
        _write_1m(backfill.ROOT, "ag", [self.MONDAY + " 09:00", self.MONDAY + " 14:55"])
        _write_1m(backfill.SECONDARY_ROOT, "ag", [self.MONDAY + " 14:55"])
        assert backfill.find_secondary_gaps(self.MONDAY) == ["ag"]

    def test_l7_file_missing_reports_symbol(self) -> None:
        _write_1m(backfill.ROOT, "ag", [self.MONDAY + " 14:55"])
        assert backfill.find_secondary_gaps(self.MONDAY) == ["ag"]


class TestBackfillSubprocess:
    @pytest.fixture(autouse=True)
    def _isolate(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """隔离文件系统：固定 2 个品种缺口，不读真实 parquet。"""
        monkeypatch.setattr(backfill, "find_gaps", lambda *_a, **_k: {"1m": ["rb", "au"]})
        monkeypatch.setattr(backfill, "_majority_first", lambda syms: list(syms))
        monkeypatch.setattr(backfill, "_latest_trading_day", lambda *_a, **_k: "2026-11-06")
        monkeypatch.setattr(backfill, "_calendar_trading_day", lambda *_a, **_k: "2026-11-06")

    def test_runs_from_backend_root_not_scripts_dir(self, monkeypatch: pytest.MonkeyPatch) -> None:
        run, calls = _fake_run()
        monkeypatch.setattr(backfill.subprocess, "run", run)

        assert backfill.main() == 0
        assert len(calls) == 1
        cmd, kwargs = calls[0]
        # 命令本身是相对 backend 的 scripts/data/...，cwd 必须也是 backend 根。
        # 断言目录名与包结构，而不是与测试里同一表达式算出的 BACKEND_ROOT 互证。
        assert cmd[1] == "scripts/data/fetch_exhq.py"
        assert kwargs["cwd"].name == "backend"
        assert (kwargs["cwd"] / "src" / "futures_trading").is_dir()

    def test_passes_explicit_target_day(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """F-90：目标交易日必须显式传给 fetch_exhq，不能让它用源数据 max。"""
        run, calls = _fake_run()
        monkeypatch.setattr(backfill.subprocess, "run", run)

        assert backfill.main() == 0
        cmd, _ = calls[0]
        assert "--target-day" in cmd
        assert cmd[cmd.index("--target-day") + 1] == "2026-11-06"
        assert "--only-today" in cmd

    def test_1m_max_bars_covers_long_night_session(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """F-92：target 日 555 根 + 次一交易日夜盘早段 330 根，700 会截断。"""
        run, calls = _fake_run()
        monkeypatch.setattr(backfill.subprocess, "run", run)

        assert backfill.main() == 0
        cmd, _ = calls[0]
        max_bars = int(cmd[cmd.index("--max-bars") + 1])
        assert max_bars >= 1000
        assert max_bars >= 555 + 330  # 目标日 + 次日夜盘早段

    def test_day_max_bars_stays_at_3(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """day 仍为 3 根，不被 1m 的长夜盘容量需求放大。"""
        monkeypatch.setattr(backfill, "find_gaps", lambda *_a, **_k: {"day": ["rb"]})
        run, calls = _fake_run()
        monkeypatch.setattr(backfill.subprocess, "run", run)

        assert backfill.main() == 0
        cmd, _ = calls[0]
        assert cmd[cmd.index("--intervals") + 1] == "day"
        assert int(cmd[cmd.index("--max-bars") + 1]) == 3

    def test_explicit_target_day_overrides_auto(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """运维/验收可显式指定目标日，不再推算。"""
        monkeypatch.setattr(sys, "argv", ["backfill.py", "--target-day", "2026-10-09"])
        called: list[int] = []

        def _auto(*_args: object, **_kwargs: object) -> str:
            called.append(1)
            return "2026-11-06"

        monkeypatch.setattr(backfill, "_latest_trading_day", _auto)
        run, calls = _fake_run()
        monkeypatch.setattr(backfill.subprocess, "run", run)

        assert backfill.main() == 0
        assert called == []
        cmd, _ = calls[0]
        assert cmd[cmd.index("--target-day") + 1] == "2026-10-09"
        # 显式目标日属于人工指定，不受“目标日回退”的 stale 门禁影响
        assert "疑似数据停更" not in capsys.readouterr().out

    def test_stale_target_fails_closed_without_no_gap_claim(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """F-90：本地 1m 停更一天 → 目标日回退，默认 exit 1，不进入补缺也不报“无缺口”。"""
        monkeypatch.setattr(backfill, "_latest_trading_day", lambda *_a, **_k: "2026-11-05")
        monkeypatch.setattr(backfill, "_calendar_trading_day", lambda *_a, **_k: "2026-11-06")
        run, calls = _fake_run()
        monkeypatch.setattr(backfill.subprocess, "run", run)

        assert backfill.main() == 1
        assert calls == []  # 不进入补缺
        out = capsys.readouterr().out
        assert "疑似数据停更" in out
        assert "无缺口" not in out

    def test_stale_target_allowed_by_flag_continues_dry_run(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """显式 --allow-stale-target：允许继续（dry-run 只列缺口），但必须醒目告警。"""
        monkeypatch.setattr(
            sys, "argv", ["backfill.py", "--allow-stale-target", "--dry-run"]
        )
        monkeypatch.setattr(backfill, "_latest_trading_day", lambda *_a, **_k: "2026-11-05")
        monkeypatch.setattr(backfill, "_calendar_trading_day", lambda *_a, **_k: "2026-11-06")
        run, calls = _fake_run()
        monkeypatch.setattr(backfill.subprocess, "run", run)

        assert backfill.main() == 0
        assert calls == []
        out = capsys.readouterr().out
        assert "⚠" in out
        assert "已按显式授权继续" in out
        assert "检测到 2 个品种/周期缺口" in out

    def test_holiday_stale_target_allowed_by_env_override(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """节假日场景（10-12 周一，1m 停在 10-09）：仅显式环境开关可继续。"""
        monkeypatch.setenv(backfill.STALE_TARGET_ENV, "1")
        monkeypatch.setattr(sys, "argv", ["backfill.py", "--dry-run"])
        monkeypatch.setattr(backfill, "_latest_trading_day", lambda *_a, **_k: "2026-10-09")
        monkeypatch.setattr(backfill, "_calendar_trading_day", lambda *_a, **_k: "2026-10-12")
        run, calls = _fake_run()
        monkeypatch.setattr(backfill.subprocess, "run", run)

        assert backfill.main() == 0
        assert calls == []
        out = capsys.readouterr().out
        assert "2026-10-09" in out and "2026-10-12" in out
        assert "已按显式授权继续" in out

    def test_override_no_gap_still_marks_stale_in_tail(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """回退目标日即使无缺口，也不能在 maintenance 末尾日志里静默报“全部最新”。"""
        monkeypatch.setenv(backfill.STALE_TARGET_ENV, "1")
        monkeypatch.setattr(backfill, "_latest_trading_day", lambda *_a, **_k: "2026-11-05")
        monkeypatch.setattr(backfill, "_calendar_trading_day", lambda *_a, **_k: "2026-11-06")
        monkeypatch.setattr(backfill, "find_gaps", lambda *_a, **_k: {})
        run, calls = _fake_run()
        monkeypatch.setattr(backfill.subprocess, "run", run)

        assert backfill.main() == 0
        assert calls == []
        out = capsys.readouterr().out
        assert "无缺口" in out
        assert "已按显式授权回退" in out
        assert "全部最新" not in out

    def test_target_equal_calendar_day_exits_zero(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """正常场景（target == 日历最近完成日）不得被 stale 门禁误伤。"""
        run, _ = _fake_run()
        monkeypatch.setattr(backfill.subprocess, "run", run)

        assert backfill.main() == 0
        assert "疑似数据停更" not in capsys.readouterr().out

    def test_invalid_target_day_exits_nonzero(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(sys, "argv", ["backfill.py", "--target-day", "not-a-date"])
        run, calls = _fake_run()
        monkeypatch.setattr(backfill.subprocess, "run", run)

        assert backfill.main() == 2
        assert calls == []
        assert "非法目标交易日" in capsys.readouterr().out

    def test_non_trading_target_day_rejected(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """显式目标日必须是交易日：周末/节假日直接拒绝。"""
        monkeypatch.setattr(sys, "argv", ["backfill.py", "--target-day", "2026-11-07"])
        run, calls = _fake_run()
        monkeypatch.setattr(backfill.subprocess, "run", run)

        assert backfill.main() == 2
        assert calls == []
        assert "不是交易日" in capsys.readouterr().out

    def test_holiday_target_day_rejected(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """法定节假日（10-05）同样不是可补缺的目标交易日。"""
        monkeypatch.setattr(sys, "argv", ["backfill.py", "--target-day", "2026-10-05"])
        run, calls = _fake_run()
        monkeypatch.setattr(backfill.subprocess, "run", run)

        assert backfill.main() == 2
        assert calls == []
        assert "不是交易日" in capsys.readouterr().out

    def test_target_day_in_future_exits_nonzero(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(backfill, "_latest_trading_day", lambda *_a, **_k: "2099-01-01")
        run, calls = _fake_run()
        monkeypatch.setattr(backfill.subprocess, "run", run)

        assert backfill.main() == 1
        assert calls == []
        assert "晚于今天" in capsys.readouterr().out

    def test_batch_failure_exits_nonzero_and_keeps_stats(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        run, _ = _fake_run(returncode=1, stdout="[完成] ExHq 写入 2 个组合，未取到 1 个")
        monkeypatch.setattr(backfill.subprocess, "run", run)

        assert backfill.main() == 1
        out = capsys.readouterr().out
        # 统计仍要保留（写入/未取到），失败批次单独可见
        assert "完成：写入 2，未取到 1" in out
        assert "失败批次 1 个" in out

    def test_timeout_marks_failed_batch_and_continues(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """单批 subprocess 超时只记失败，不能中止后续批次（F-81）。"""
        # 31 个品种 → 30 + 1 两个批次
        monkeypatch.setattr(
            backfill, "find_gaps", lambda *_a, **_k: {"1m": [f"s{i}" for i in range(31)]}
        )
        calls: list[list[str]] = []

        def run(cmd: list[str], **kwargs: Any) -> SimpleNamespace:
            calls.append(cmd)
            if len(calls) == 1:
                raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout"))
            return SimpleNamespace(
                returncode=0, stdout="[完成] ExHq 写入 1 个组合，未取到 0 个", stderr=""
            )

        monkeypatch.setattr(backfill.subprocess, "run", run)

        assert backfill.main() == 1
        out = capsys.readouterr().out
        assert len(calls) == 2  # 第一批超时后仍在跑第二批
        assert "超时" in out
        assert "失败批次 1 个" in out

    def test_all_batches_ok_exits_zero(self, monkeypatch: pytest.MonkeyPatch) -> None:
        run, _ = _fake_run(returncode=0)
        monkeypatch.setattr(backfill.subprocess, "run", run)

        assert backfill.main() == 0
