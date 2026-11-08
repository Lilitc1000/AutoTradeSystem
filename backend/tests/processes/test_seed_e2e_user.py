"""seed_e2e_user 执行守卫单测（F-106）：无凭据/弱口令/生产库必须拒绝。"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.seed import seed_e2e_user as seed

BACKEND_DIR = Path(__file__).resolve().parents[2]
PROD_URL = "postgresql+asyncpg://user:secret@db:5432/autotrade"
TEST_URL = "postgresql+asyncpg://user:secret@db:5432/autotrade_test"
STRONG_PASSWORD = "E2e-Str0ng-Pass-1234"


def _run_seed(extra_env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """以子进程运行 seed 脚本；清掉宿主 E2E/DB 环境，避免测试相互污染。"""
    env = {k: v for k, v in os.environ.items() if not k.startswith("E2E_")}
    for key in ("DATABASE_URL", "ATS_TEST_DATABASE_URL"):
        env.pop(key, None)
    env["PYTHONPATH"] = "src"
    env.update(extra_env)
    return subprocess.run(
        [sys.executable, "scripts/seed/seed_e2e_user.py"],
        cwd=BACKEND_DIR,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


class TestCredentialGuards:
    def test_missing_username_rejected(self) -> None:
        with pytest.raises(seed.SeedGuardError, match="E2E_USERNAME"):
            seed.read_e2e_username({})

    def test_blank_username_rejected(self) -> None:
        with pytest.raises(seed.SeedGuardError, match="E2E_USERNAME"):
            seed.read_e2e_username({"E2E_USERNAME": "   "})

    @pytest.mark.parametrize("username", ["admin", "e2e", "E2E_User", "user_e2e_1"])
    def test_real_username_without_e2e_prefix_rejected(self, username: str) -> None:
        with pytest.raises(seed.SeedGuardError, match="e2e_"):
            seed.read_e2e_username({"E2E_USERNAME": username})

    def test_existing_real_username_rejected_even_if_prefix_bypassed(self) -> None:
        # 双保险：库里已存在的非 e2e_ 用户不允许被覆盖/删除。
        with pytest.raises(seed.SeedGuardError, match="e2e_"):
            seed.validate_e2e_username("admin")

    def test_missing_password_rejected(self) -> None:
        with pytest.raises(seed.SeedGuardError, match="E2E_PASSWORD"):
            seed.read_e2e_password("e2e_user", {"E2E_USERNAME": "e2e_user"})

    @pytest.mark.parametrize(
        "password",
        [
            "short123456",  # 12 字符以下
            "e2e_admin_123456",  # 历史默认口令
            "123456789012",  # 纯数字
            "aaaaaaaaaaaa",  # 单一重复字符
            "e2e_user",  # 与用户名相同
        ],
    )
    def test_weak_passwords_rejected(self, password: str) -> None:
        with pytest.raises(seed.SeedGuardError):
            seed.validate_e2e_password("e2e_user", password)

    def test_strong_password_accepted(self) -> None:
        seed.validate_e2e_password("e2e_user", STRONG_PASSWORD)


class TestDatabaseGuards:
    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            (TEST_URL, "autotrade_test"),
            ("postgresql+asyncpg://user:secret@db:5432/ats_e2e", "ats_e2e"),
        ],
    )
    def test_test_and_e2e_databases_allowed_by_default(self, url: str, expected: str) -> None:
        assert seed.validate_database_allowed(url, None) == expected

    def test_production_database_rejected_by_default(self) -> None:
        with pytest.raises(seed.SeedGuardError, match="autotrade"):
            seed.validate_database_allowed(PROD_URL, None)

    def test_explicit_allow_db_unlocks_current_database(self) -> None:
        assert seed.validate_database_allowed(PROD_URL, "autotrade") == "autotrade"

    def test_explicit_allow_db_must_match_exactly(self) -> None:
        with pytest.raises(seed.SeedGuardError, match="autotrade"):
            seed.validate_database_allowed(PROD_URL, "other_db")


class TestCliRejections:
    def test_no_env_exits_nonzero(self) -> None:
        result = _run_seed({})
        assert result.returncode != 0
        assert "E2E_USERNAME" in result.stderr
        assert "Traceback" not in result.stderr

    def test_real_username_exits_nonzero(self) -> None:
        result = _run_seed({"E2E_USERNAME": "admin", "E2E_PASSWORD": STRONG_PASSWORD})
        assert result.returncode != 0
        assert "e2e_" in result.stderr
        assert "Traceback" not in result.stderr

    def test_weak_default_password_exits_nonzero(self) -> None:
        result = _run_seed({"E2E_USERNAME": "e2e_user", "E2E_PASSWORD": "e2e_admin_123456"})
        assert result.returncode != 0
        assert "E2E_PASSWORD" in result.stderr
        assert "e2e_admin_123456" not in (result.stdout + result.stderr)
        assert "Traceback" not in result.stderr

    def test_production_database_exits_nonzero(self) -> None:
        result = _run_seed(
            {
                "E2E_USERNAME": "e2e_user",
                "E2E_PASSWORD": STRONG_PASSWORD,
                "DATABASE_URL": PROD_URL,
            }
        )
        assert result.returncode != 0
        assert "autotrade" in result.stderr
        assert "Traceback" not in result.stderr
