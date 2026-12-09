"""run_e2e.sh 入口守卫的 bash 级测试（F-106）。

用假 docker 记录 argv，验证隔离栈安全契约（与 scripts/test/run_e2e.sh 同步）：
- 数据面库名必须精确等于 autotrade_test，否则拒绝；
- E2E_ALLOW_DB 只允许 autotrade_test，不再放行生产库 autotrade；
- 口令只传变量名（-e E2E_PASSWORD），明文不进入 argv；
- 显式账号分支结束后清理 E2E 隔离栈数据但不删用户。
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
RUN_E2E = ROOT / "scripts" / "test" / "run_e2e.sh"

FAKE_DOCKER = """#!/usr/bin/env bash
set -euo pipefail
printf '%s\\n' "$*" >> "$DOCKER_LOG"
case "$*" in
    *" ps -q app")
        printf 'fake-app-id\\n'
        ;;
    # validation worker 不持 DB：printenv DATABASE_URL 必须无输出且非零退出，
    # 以保持 run_e2e.sh “validation 无 DB 凭证”的生产断言。
    *"strategy_validation_e2e printenv DATABASE_URL"*)
        exit 1
        ;;
    # 数据面服务通过容器内 python 解析 DATABASE_URL，只输出库名
    *"exec -T"*"DATABASE_URL"*)
        printf '%s\\n' "${FAKE_DB_NAME:-autotrade_test}"
        ;;
    *"printenv REDIS_KEY_PREFIX"*)
        printf 'autotrade_e2e\\n'
        ;;
    *)
        ;;
esac
"""


@pytest.fixture()
def fake_docker(tmp_path: Path) -> tuple[dict[str, str], Path]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text(FAKE_DOCKER, encoding="utf-8")
    docker.chmod(0o755)
    log = tmp_path / "docker.log"
    env = {k: v for k, v in os.environ.items() if not k.startswith("E2E_")}
    env["PATH"] = f"{bin_dir}:{env['PATH']}"
    env["DOCKER_LOG"] = str(log)
    return env, log


def _run(
    env: dict[str, str], extra_env: dict[str, str], *, db: str = "autotrade_test"
) -> subprocess.CompletedProcess[str]:
    run_env = dict(env)
    run_env["FAKE_DB_NAME"] = db
    run_env.update(extra_env)
    return subprocess.run(
        ["bash", str(RUN_E2E)],
        cwd=ROOT,
        env=run_env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def _log_text(log: Path) -> str:
    return log.read_text(encoding="utf-8") if log.exists() else ""


def test_non_test_database_rejected(fake_docker: tuple[dict[str, str], Path]) -> None:
    """数据面不是 autotrade_test 时，即使 E2E_ALLOW_DB 未设置也拒绝。"""
    env, log = fake_docker
    result = _run(env, {}, db="autotrade")
    assert result.returncode != 0
    assert "autotrade_test" in result.stderr
    assert "seed_e2e_user.py" not in _log_text(log)
    assert "seed_e2e_trading_data.py" not in _log_text(log)


def test_explicit_real_username_rejected_before_docker(fake_docker: tuple[dict[str, str], Path]) -> None:
    env, log = fake_docker
    result = _run(env, {"E2E_USERNAME": "admin", "E2E_PASSWORD": "E2e-Str0ng-Pass-1234"})
    assert result.returncode != 0
    assert "e2e_" in result.stderr
    assert _log_text(log) == ""


def test_production_allow_db_rejected(fake_docker: tuple[dict[str, str], Path]) -> None:
    """E2E_ALLOW_DB 不再允许生产库 autotrade，必须在启动 docker 前拒绝。"""
    env, log = fake_docker
    result = _run(env, {"E2E_ALLOW_DB": "autotrade"})
    assert result.returncode != 0
    assert "E2E_ALLOW_DB=autotrade" in result.stderr
    assert "autotrade_test" in result.stderr
    assert _log_text(log) == ""


def test_mismatched_allow_db_rejected(fake_docker: tuple[dict[str, str], Path]) -> None:
    env, _ = fake_docker
    result = _run(env, {"E2E_ALLOW_DB": "other_db"})
    assert result.returncode != 0
    assert "other_db" in result.stderr
    assert "autotrade_test" in result.stderr


def test_test_database_allowed(fake_docker: tuple[dict[str, str], Path]) -> None:
    env, log = fake_docker
    result = _run(env, {}, db="autotrade_test")
    assert result.returncode == 0, result.stderr
    assert "-e E2E_ALLOW_DB" in _log_text(log)


def test_explicit_user_cleans_seeded_data_without_deleting_user(fake_docker: tuple[dict[str, str], Path]) -> None:
    env, log = fake_docker
    result = _run(
        env,
        {
            "E2E_USERNAME": "e2e_manual",
            "E2E_PASSWORD": "E2e-Str0ng-Pass-1234",
            "E2E_ALLOW_DB": "autotrade_test",
        },
    )
    assert result.returncode == 0, result.stderr
    text = _log_text(log)
    assert text.count("seed_e2e_trading_data.py") == 2  # 播种 + 退出清理
    assert "E2E_DELETE=1" in text
    assert "seed_e2e_user.py" not in text  # 不播种也不删除显式账号
    assert "E2e-Str0ng-Pass-1234" not in text


def test_generated_user_password_not_leaked_to_argv(fake_docker: tuple[dict[str, str], Path]) -> None:
    env, log = fake_docker
    result = _run(env, {"E2E_ALLOW_DB": "autotrade_test"})
    assert result.returncode == 0, result.stderr
    text = _log_text(log)
    assert text.count("seed_e2e_user.py") == 2  # 播种 + 退出删除
    assert text.count("seed_e2e_trading_data.py") == 2
    assert "-e E2E_PASSWORD " in text
    assert "E2E_PASSWORD=" not in text
    assert "E2e-" not in text  # 自动生成的口令不从 argv 泄漏
