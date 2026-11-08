"""seed_e2e_trading_data 执行守卫单测（F-106）：无账号/真实账号/生产库必须拒绝。"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.seed import seed_e2e_trading_data as seed

BACKEND_DIR = Path(__file__).resolve().parents[2]
PROD_URL = "postgresql+asyncpg://user:secret@db:5432/autotrade"
TEST_URL = "postgresql+asyncpg://user:secret@db:5432/autotrade_test"


def _run_seed(extra_env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """以子进程运行 seed 脚本；清掉宿主 E2E/DB 环境，避免测试相互污染。"""
    env = {k: v for k, v in os.environ.items() if not k.startswith("E2E_")}
    for key in ("DATABASE_URL", "ATS_TEST_DATABASE_URL"):
        env.pop(key, None)
    env["PYTHONPATH"] = "src"
    env.update(extra_env)
    return subprocess.run(
        [sys.executable, "scripts/seed/seed_e2e_trading_data.py"],
        cwd=BACKEND_DIR,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


class TestGuards:
    def test_missing_username_rejected(self) -> None:
        with pytest.raises(seed.SeedGuardError, match="E2E_USERNAME"):
            seed.read_e2e_username({})

    def test_real_username_without_e2e_prefix_rejected(self) -> None:
        with pytest.raises(seed.SeedGuardError, match="e2e_"):
            seed.read_e2e_username({"E2E_USERNAME": "admin"})

    def test_production_database_rejected_by_default(self) -> None:
        with pytest.raises(seed.SeedGuardError, match="autotrade"):
            seed.validate_database_allowed(PROD_URL, None)

    def test_test_database_allowed_by_default(self) -> None:
        assert seed.validate_database_allowed(TEST_URL, None) == "autotrade_test"

    def test_explicit_allow_db_unlocks_current_database(self) -> None:
        assert seed.validate_database_allowed(PROD_URL, "autotrade") == "autotrade"


class TestCliRejections:
    def test_no_env_exits_nonzero(self) -> None:
        result = _run_seed({})
        assert result.returncode != 0
        assert "E2E_USERNAME" in result.stderr
        assert "Traceback" not in result.stderr

    def test_real_username_exits_nonzero(self) -> None:
        result = _run_seed({"E2E_USERNAME": "admin", "DATABASE_URL": TEST_URL})
        assert result.returncode != 0
        assert "e2e_" in result.stderr
        assert "Traceback" not in result.stderr

    def test_production_database_exits_nonzero(self) -> None:
        result = _run_seed({"E2E_USERNAME": "e2e_user", "DATABASE_URL": PROD_URL})
        assert result.returncode != 0
        assert "autotrade" in result.stderr
        assert "Traceback" not in result.stderr
