"""换月映射刷新编排测试（F-94）。

覆盖：新鲜映射跳过 TQ、过期/缺失/损坏触发、无凭证只跑增量、map 失败保留旧文件
且继续生成事件、validate 成功/无凭证/失败恢复旧 validated、失败退出码、dry-run
透传。runner 全部注入，不触网。
"""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Callable
from datetime import date
from pathlib import Path

from scripts.data import refresh_roll_data as script

TODAY = date(2026, 11, 9)
DEFAULT_BUILD_STATUS: dict[str, object] = {
    "status": "OK",
    "added": 1,
    "added_symbols": ["rb"],
    "skipped": [],
    "skipped_count": 0,
}


class FakeRunner:
    """模拟子进程；build 步骤按 build_status 写 --status-json（None=不写）。"""

    def __init__(
        self,
        results: dict[str, bool] | None = None,
        build_status: dict[str, object] | None = DEFAULT_BUILD_STATUS,
    ) -> None:
        self.results = results or {}
        self.build_status = build_status
        self.calls: list[list[str]] = []

    def __call__(self, cmd: list[str]) -> bool:
        self.calls.append(cmd)
        text = " ".join(cmd)
        ok = True
        for key, result in self.results.items():
            if key in text:
                ok = result
                break
        if "build_roll_events.py" in text:
            if not ok or self.build_status is None:
                payload: dict[str, object] = {"status": "FAIL"}
            else:
                payload = self.build_status
            index = cmd.index("--status-json")
            Path(cmd[index + 1]).write_text(json.dumps(payload), encoding="utf-8")
        return ok

    @property
    def steps(self) -> list[str]:
        return [" ".join(cmd) for cmd in self.calls]


def _write_map(path: Path, latest: str) -> None:
    path.write_text(json.dumps({"rb": {latest: "rb2605"}}), encoding="utf-8")


def _refresh(
    map_path: Path,
    runner: Callable[[list[str]], bool],
    *,
    credentials: bool = True,
    force_map: bool = False,
    dry_run: bool = False,
    write_validated: bool = True,
) -> dict[str, str]:
    return script.refresh(
        map_path=map_path,
        out_path=map_path.parent / "roll_events.json",
        backup_dir=map_path.parent / "backups",
        dry_run=dry_run,
        force_map=force_map,
        today=TODAY,
        runner=runner,
        credentials=credentials,
        write_validated=write_validated,
    )


def test_fresh_map_skips_tq_and_runs_api_build(tmp_path: Path) -> None:
    map_path = tmp_path / "main_contract_history.json"
    _write_map(map_path, TODAY.isoformat())
    runner = FakeRunner()

    status = _refresh(map_path, runner)

    assert status == {
        "roll_map": "SKIP",
        "roll_events": "OK",
        "validate": "OK",
        "roll_validate": "OK",
    }
    assert len(runner.calls) == 2
    assert "build_roll_events.py" in runner.steps[0]
    assert "--symbols all" in runner.steps[0]
    assert "--source api" not in runner.steps[0]
    assert f"--existing {tmp_path / 'roll_events.json'}" in runner.steps[0]
    assert "--status-json" in runner.steps[0]
    assert "fetch_contract_map.py" not in runner.steps[0]
    assert "validate_roll_events.py" in runner.steps[1]
    # 只校验 build 报告的新增品种并合并，不再全量 --no-resume（F-94 P1 超时）
    assert "--symbols rb" in runner.steps[1]
    assert "--merge-validated" in runner.steps[1]
    assert "--no-resume" not in runner.steps[1]


def test_stale_map_with_credentials_refreshes_then_builds(tmp_path: Path) -> None:
    map_path = tmp_path / "main_contract_history.json"
    _write_map(map_path, "2026-10-20")
    runner = FakeRunner()

    status = _refresh(map_path, runner, credentials=True)

    assert status == {
        "roll_map": "OK",
        "roll_events": "OK",
        "validate": "OK",
        "roll_validate": "OK",
    }
    assert len(runner.calls) == 3
    assert "fetch_contract_map.py" in runner.steps[0]
    assert f"--days {script.MAP_HISTORY_DAYS}" in runner.steps[0]
    assert script.MAP_HISTORY_DAYS == 1500
    assert "build_roll_events.py" in runner.steps[1]
    assert "--symbols all" in runner.steps[1]
    assert "--source api" not in runner.steps[1]
    assert "validate_roll_events.py" in runner.steps[2]


def test_missing_credentials_needing_refresh_fails_closed(tmp_path: Path) -> None:
    """需要刷新但没有 TQ 凭证：roll_map 必须 FAIL（不能 SKIP），阻断依赖映射的步骤。"""
    map_path = tmp_path / "main_contract_history.json"
    _write_map(map_path, "2026-10-20")
    runner = FakeRunner()

    status = _refresh(map_path, runner, credentials=False)

    assert status == {
        "roll_map": "FAIL",
        "roll_events": "OK",
        "validate": "SKIP",
        "roll_validate": "FAIL",
    }
    assert len(runner.calls) == 1
    assert "fetch_contract_map.py" not in runner.steps[0]
    assert "build_roll_events.py" in runner.steps[0]
    assert "validate_roll_events.py" not in runner.steps[0]


def test_missing_or_unreadable_map_triggers_tq_refresh(tmp_path: Path) -> None:
    missing = tmp_path / "missing.json"
    assert script.needs_map_refresh(missing, TODAY)[0] is True

    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    assert script.needs_map_refresh(broken, TODAY)[0] is True

    runner = FakeRunner()
    status = _refresh(broken, runner, credentials=True)
    assert status["roll_map"] == "OK"
    assert status["validate"] == "OK"
    assert "fetch_contract_map.py" in runner.steps[0]


def test_force_map_refreshes_even_when_fresh(tmp_path: Path) -> None:
    map_path = tmp_path / "main_contract_history.json"
    _write_map(map_path, "2026-11-09")
    runner = FakeRunner()

    status = _refresh(map_path, runner, force_map=True)

    assert status["roll_map"] == "OK"
    assert "fetch_contract_map.py" in runner.steps[0]


def test_credentials_loaded_from_devcontainer_env(tmp_path: Path, monkeypatch) -> None:
    """无环境变量时从 .devcontainer/.env 读凭证；编排不得误判为无凭证。"""
    env_file = tmp_path / ".env"
    env_file.write_text("TQ_USER=envuser\nTQ_PASS=envpass\n", encoding="utf-8")
    monkeypatch.setattr(script, "ENV_FILE", env_file)
    monkeypatch.delenv("TQ_USER", raising=False)
    monkeypatch.delenv("TQ_PASS", raising=False)

    assert script.load_tq_credentials() == ("envuser", "envpass")
    assert script.has_tq_credentials() is True


def test_refresh_uses_env_file_credentials_for_stale_map(tmp_path: Path, monkeypatch) -> None:
    """.env 有凭证时，需要刷新必须走 fetch 而不是 SKIP/FAIL。"""
    env_file = tmp_path / ".env"
    env_file.write_text("TQ_USER=envuser\nTQ_PASS=envpass\n", encoding="utf-8")
    monkeypatch.setattr(script, "ENV_FILE", env_file)
    monkeypatch.delenv("TQ_USER", raising=False)
    monkeypatch.delenv("TQ_PASS", raising=False)
    map_path = tmp_path / "main_contract_history.json"
    _write_map(map_path, "2026-10-20")
    runner = FakeRunner()

    status = script.refresh(
        map_path=map_path,
        out_path=tmp_path / "roll_events.json",
        backup_dir=tmp_path / "backups",
        today=TODAY,
        runner=runner,
        credentials=None,
    )

    assert status["roll_map"] == "OK"
    assert status["roll_validate"] == "OK"
    assert "fetch_contract_map.py" in runner.steps[0]


def test_run_injects_env_file_credentials_into_subprocess(tmp_path: Path, monkeypatch) -> None:
    """fetch/validate 子脚本只读 env：编排必须把 .env 凭证注入，且环境变量优先。"""
    env_file = tmp_path / ".env"
    env_file.write_text("TQ_USER=envuser\nTQ_PASS=envpass\n", encoding="utf-8")
    monkeypatch.setattr(script, "ENV_FILE", env_file)
    monkeypatch.delenv("TQ_USER", raising=False)
    monkeypatch.delenv("TQ_PASS", raising=False)
    captured: dict[str, str] = {}

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        env = kwargs["env"]
        assert isinstance(env, dict)
        captured.update({str(key): str(value) for key, value in env.items()})
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(script.subprocess, "run", fake_run)

    assert script._run(["python3", "noop.py"]) is True
    assert captured["TQ_USER"] == "envuser"
    assert captured["TQ_PASS"] == "envpass"


def test_map_failure_preserves_old_file_and_still_builds(tmp_path: Path) -> None:
    map_path = tmp_path / "main_contract_history.json"
    _write_map(map_path, "2026-10-20")
    before = map_path.read_bytes()
    runner = FakeRunner({"fetch_contract_map.py": False})

    status = _refresh(map_path, runner)

    assert status == {
        "roll_map": "FAIL",
        "roll_events": "OK",
        "validate": "OK",
        "roll_validate": "OK",
    }
    assert map_path.read_bytes() == before
    assert "build_roll_events.py" in runner.steps[1]


def test_build_failure_is_reported(tmp_path: Path) -> None:
    map_path = tmp_path / "main_contract_history.json"
    _write_map(map_path, "2026-11-09")
    runner = FakeRunner({"build_roll_events.py": False})

    status = _refresh(map_path, runner)

    assert status == {"roll_map": "SKIP", "roll_events": "FAIL", "validate": "SKIP"}


def test_dry_run_is_passed_to_fetch_and_build_and_skips_validate(tmp_path: Path) -> None:
    map_path = tmp_path / "main_contract_history.json"
    _write_map(map_path, "2026-10-20")
    runner = FakeRunner()

    status = _refresh(map_path, runner, dry_run=True)

    assert "--dry-run" in runner.steps[0]
    assert "--dry-run" in runner.steps[1]
    assert status["validate"] == "SKIP"
    assert len(runner.calls) == 2


def test_main_returns_nonzero_when_any_step_fails(monkeypatch) -> None:
    monkeypatch.setattr(script, "refresh", lambda **_kwargs: {"roll_map": "FAIL", "roll_events": "OK"})
    monkeypatch.setattr(sys, "argv", ["refresh_roll_data.py"])
    assert script.main() == 1

    monkeypatch.setattr(
        script,
        "refresh",
        lambda **_kwargs: {
            "roll_map": "SKIP",
            "roll_events": "OK",
            "validate": "OK",
            "roll_validate": "OK",
        },
    )
    assert script.main() == 0

    monkeypatch.setattr(
        script,
        "refresh",
        lambda **_kwargs: {"roll_map": "SKIP", "roll_events": "OK", "validate": "FAIL"},
    )
    assert script.main() == 1


def _validate_runner(
    validated: Path,
    *,
    ok: bool,
    payload: str = '{"rb": []}',
    build_status: dict[str, object] | None = None,
) -> tuple[Callable[[list[str]], bool], list[list[str]]]:
    """模拟 build/validate 子进程：build 写 added_symbols，validate 写 validated。"""
    calls: list[list[str]] = []
    status_payload = build_status or DEFAULT_BUILD_STATUS

    def runner(cmd: list[str]) -> bool:
        calls.append(cmd)
        text = " ".join(cmd)
        if "build_roll_events.py" in text:
            index = cmd.index("--status-json")
            Path(cmd[index + 1]).write_text(json.dumps(status_payload), encoding="utf-8")
            return True
        if "validate_roll_events.py" in text:
            validated.write_text(payload, encoding="utf-8")
            return ok
        return True

    return runner, calls


def test_validate_success_writes_validated(tmp_path: Path) -> None:
    map_path = tmp_path / "main_contract_history.json"
    _write_map(map_path, "2026-11-09")
    validated = tmp_path / "roll_events_validated.json"
    runner, calls = _validate_runner(validated, ok=True, payload='{"rb": [{"verified": true}]}')

    status = _refresh(map_path, runner)

    assert status == {
        "roll_map": "SKIP",
        "roll_events": "OK",
        "validate": "OK",
        "roll_validate": "OK",
    }
    cmd = " ".join(calls[-1])
    assert "validate_roll_events.py" in cmd
    assert f"--events {tmp_path / 'roll_events.json'}" in cmd
    assert f"--out {validated}" in cmd
    # F-94 P1：只校验新增品种并合并，避免真实全量 1800s 超时
    assert "--symbols rb" in cmd
    assert "--merge-validated" in cmd
    assert "--no-resume" not in cmd
    assert json.loads(validated.read_text(encoding="utf-8")) == {"rb": [{"verified": True}]}


def test_validate_failure_restores_previous_validated(tmp_path: Path) -> None:
    map_path = tmp_path / "main_contract_history.json"
    _write_map(map_path, "2026-11-09")
    validated = tmp_path / "roll_events_validated.json"
    previous = '{"rb": [{"verified": true, "validation": "ok"}]}'
    validated.write_text(previous, encoding="utf-8")
    events = tmp_path / "roll_events.json"
    events.write_text('{"rb": [{"ts": "2026-01-01"}]}', encoding="utf-8")
    runner, _calls = _validate_runner(validated, ok=False, payload='{"rb": []}')

    status = _refresh(map_path, runner)

    assert status["validate"] == "FAIL"
    assert validated.read_text(encoding="utf-8") == previous
    # 恢复走 tmp + os.replace，不留下半成品临时文件
    assert not validated.with_suffix(validated.suffix + ".tmp").exists()
    # validate 只读 roll_events，失败不得破坏事件文件
    assert json.loads(events.read_text(encoding="utf-8")) == {"rb": [{"ts": "2026-01-01"}]}


def test_validate_failure_drops_partial_when_no_previous(tmp_path: Path) -> None:
    map_path = tmp_path / "main_contract_history.json"
    _write_map(map_path, "2026-11-09")
    validated = tmp_path / "roll_events_validated.json"
    runner, _calls = _validate_runner(validated, ok=False, payload='{"rb": []}')

    status = _refresh(map_path, runner)

    assert status["validate"] == "FAIL"
    assert not validated.exists()


def test_validate_skipped_without_credentials_keeps_old_validated(tmp_path: Path) -> None:
    map_path = tmp_path / "main_contract_history.json"
    _write_map(map_path, "2026-11-09")
    validated = tmp_path / "roll_events_validated.json"
    previous = '{"rb": [{"verified": true}]}'
    validated.write_text(previous, encoding="utf-8")
    runner = FakeRunner()

    status = _refresh(map_path, runner, credentials=False)

    assert status["validate"] == "SKIP"
    assert status["roll_validate"] == "FAIL"
    assert len(runner.calls) == 1
    assert validated.read_text(encoding="utf-8") == previous


def test_validate_skipped_when_build_fails_keeps_old_validated(tmp_path: Path) -> None:
    map_path = tmp_path / "main_contract_history.json"
    _write_map(map_path, "2026-11-09")
    validated = tmp_path / "roll_events_validated.json"
    previous = '{"rb": [{"verified": true}]}'
    validated.write_text(previous, encoding="utf-8")
    runner = FakeRunner({"build_roll_events.py": False})

    status = _refresh(map_path, runner)

    assert status == {"roll_map": "SKIP", "roll_events": "FAIL", "validate": "SKIP"}
    assert len(runner.calls) == 1
    assert validated.read_text(encoding="utf-8") == previous


def test_status_json_reports_internal_skip_for_maintenance(tmp_path: Path) -> None:
    """maintenance 不能只看退出码：映射新鲜时内部 roll_map=SKIP 必须可见。"""
    map_path = tmp_path / "main_contract_history.json"
    _write_map(map_path, TODAY.isoformat())
    status_file = tmp_path / "refresh-status.json"

    status = script.refresh(
        map_path=map_path,
        out_path=tmp_path / "roll_events.json",
        backup_dir=tmp_path / "backups",
        today=TODAY,
        runner=FakeRunner(
            build_status={
                "status": "NO_CHANGE",
                "added": 0,
                "added_symbols": [],
                "changed_symbols": [],
                "skipped": [],
            }
        ),
        credentials=False,
        status_path=status_file,
    )

    assert status["roll_map"] == "SKIP"
    assert json.loads(status_file.read_text(encoding="utf-8")) == {
        "roll_map": "SKIP",
        "roll_events": "OK",
        "validate": "SKIP",
        "roll_events_skipped": 0,
        "added_symbols": [],
        "validate_symbols": 0,
        "validate_skipped": 0,
        "validate_unverified": 0,
    }


def test_build_skipped_count_is_exposed_in_status(tmp_path: Path) -> None:
    """API 只能覆盖近期日：build 的 skipped 必须透传，不能 roll_events=OK 掩盖历史缺口。"""
    map_path = tmp_path / "main_contract_history.json"
    _write_map(map_path, "2026-11-07")
    status_file = tmp_path / "refresh-status.json"
    skipped_reason = "rb 2024-01-02: API 缺 L7/L8 09:00 后首根"

    def runner(cmd: list[str]) -> bool:
        if "build_roll_events.py" in " ".join(cmd):
            index = cmd.index("--status-json")
            Path(cmd[index + 1]).write_text(json.dumps({"skipped": [skipped_reason]}), encoding="utf-8")
        return True

    status = script.refresh(
        map_path=map_path,
        out_path=tmp_path / "roll_events.json",
        backup_dir=tmp_path / "backups",
        today=TODAY,
        runner=runner,
        credentials=True,
        status_path=status_file,
    )

    assert status["roll_events"] == "OK"
    data = json.loads(status_file.read_text(encoding="utf-8"))
    assert data["roll_events_skipped"] == 1


def test_no_added_symbols_skips_validate(tmp_path: Path) -> None:
    """无新增事件时不再空跑 validate（全量会超时，空跑也无意义）。"""
    map_path = tmp_path / "main_contract_history.json"
    _write_map(map_path, "2026-11-09")
    runner = FakeRunner(build_status={"status": "NO_CHANGE", "added": 0, "added_symbols": [], "skipped": []})

    status = _refresh(map_path, runner)

    assert status == {"roll_map": "SKIP", "roll_events": "OK", "validate": "SKIP"}
    assert len(runner.calls) == 1
    assert "validate_roll_events.py" not in runner.steps[0]


def test_build_status_without_added_symbols_skips_validate(tmp_path: Path) -> None:
    """状态缺字段（旧版/写失败）不能当无新增静默成功，也不能跑全量。"""
    map_path = tmp_path / "main_contract_history.json"
    _write_map(map_path, "2026-11-09")
    runner = FakeRunner(build_status={"status": "OK", "added": 0})

    status = _refresh(map_path, runner)

    assert status["validate"] == "SKIP"
    assert len(runner.calls) == 1


def test_validate_only_runs_added_symbols_and_reports_stats(tmp_path: Path) -> None:
    """新增多品种时命令只带这些品种；status 反映 symbols/skipped/unverified。"""
    map_path = tmp_path / "main_contract_history.json"
    _write_map(map_path, "2026-11-09")
    events = tmp_path / "roll_events.json"
    events.write_text(
        json.dumps({"rb": [{"ts": "2026-11-05T09:00:00"}], "hc": [{"ts": "2026-11-05T09:00:00"}]}),
        encoding="utf-8",
    )
    validated = tmp_path / "roll_events_validated.json"
    build_status = {
        "status": "OK",
        "added": 2,
        "added_symbols": ["rb", "hc"],
        "skipped": ["cu 2026-11-05: API 缺 L7/L8 09:00 后首根"],
        "skipped_count": 1,
    }
    runner, calls = _validate_runner(
        validated,
        ok=True,
        payload=json.dumps(
            {
                "rb": [{"verified": True}, {"verified": False}],
                "hc": [{"verified": True}],
                "cu": [{"verified": True}],
            }
        ),
        build_status=build_status,
    )
    status_file = tmp_path / "refresh-status.json"

    status = script.refresh(
        map_path=map_path,
        out_path=events,
        backup_dir=tmp_path / "backups",
        today=TODAY,
        runner=runner,
        credentials=True,
        status_path=status_file,
    )

    assert status["validate"] == "OK"
    assert status["roll_validate"] == "FAIL"
    cmd = " ".join(calls[-1])
    assert "--symbols rb,hc" in cmd
    assert "--merge-validated" in cmd
    data = json.loads(status_file.read_text(encoding="utf-8"))
    assert data["roll_events_skipped"] == 1
    assert data["added_symbols"] == ["rb", "hc"]
    assert data["validate_symbols"] == 2
    assert data["validate_skipped"] == 0
    assert data["validate_unverified"] == 1  # 只统计本次品种，cu 不计入
    # 未验证事件不得覆盖旧 validated（原本不存在 → 不留下新文件）
    assert not validated.exists()


def test_changed_symbols_drive_validate_for_updated_events(tmp_path: Path) -> None:
    """价格被重算（updated）但无新增时，也必须进 validate，避免 validated 留旧价。"""
    map_path = tmp_path / "main_contract_history.json"
    _write_map(map_path, "2026-11-09")
    runner = FakeRunner(
        build_status={
            "status": "OK",
            "added": 0,
            "updated": 1,
            "added_symbols": [],
            "changed_symbols": ["rb"],
            "skipped": [],
        }
    )

    status = _refresh(map_path, runner)

    assert status == {
        "roll_map": "SKIP",
        "roll_events": "OK",
        "validate": "OK",
        "roll_validate": "OK",
    }
    assert "--symbols rb" in runner.steps[-1]
    assert "--merge-validated" in runner.steps[-1]


def test_validate_skipped_counts_symbols_missing_from_events(tmp_path: Path) -> None:
    """指定品种不在 roll_events 中时，validate 仍完成并记录 skipped 数（旧行保留）。"""
    map_path = tmp_path / "main_contract_history.json"
    _write_map(map_path, "2026-11-09")
    events = tmp_path / "roll_events.json"
    events.write_text(json.dumps({"rb": []}), encoding="utf-8")
    validated = tmp_path / "roll_events_validated.json"
    runner, _calls = _validate_runner(
        validated,
        ok=True,
        payload=json.dumps({"rb": [{"verified": False, "validation": "not_in_roll_events"}]}),
        build_status={
            "status": "OK",
            "added": 1,
            "added_symbols": ["rb"],
            "skipped": [],
        },
    )
    status_file = tmp_path / "refresh-status.json"

    status = script.refresh(
        map_path=map_path,
        out_path=events,
        backup_dir=tmp_path / "backups",
        today=TODAY,
        runner=runner,
        credentials=True,
        status_path=status_file,
    )

    assert status["validate"] == "OK"
    assert status["roll_validate"] == "FAIL"
    data = json.loads(status_file.read_text(encoding="utf-8"))
    assert data["validate_skipped"] == 1
    assert data["validate_unverified"] == 1
    assert not validated.exists()


def test_no_validated_write_skips_tq_validate_and_keeps_existing(tmp_path: Path) -> None:
    """maintenance 模式：TQ 增量不得覆盖 canonical validated；由独立重建步骤写入。"""
    map_path = tmp_path / "main_contract_history.json"
    _write_map(map_path, TODAY.isoformat())
    validated = tmp_path / "roll_events_validated.json"
    validated.write_text('{"rb": [{"source": "main_contract_schedule"}]}', encoding="utf-8")
    runner = FakeRunner()

    status = _refresh(map_path, runner, write_validated=False)

    assert status == {"roll_map": "SKIP", "roll_events": "OK", "validate": "SKIP"}
    assert not any("validate_roll_events.py" in step for step in runner.steps)
    assert json.loads(validated.read_text(encoding="utf-8")) == {"rb": [{"source": "main_contract_schedule"}]}
