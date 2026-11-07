"""B-014 迁移验证：trade_accounts.environment 的 upgrade / downgrade。

在真实测试库上执行 alembic（禁止对非 _test 库运行，resolve_test_db_url 负责
拦截）。每个测试结束时恢复 head 并清理测试行，避免影响后续测试。
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from tests.conftest import resolve_test_db_url

pytestmark = pytest.mark.db

BACKEND_DIR = Path(__file__).resolve().parents[2]
TEST_ACCOUNT_IDS = (318, 331, 401)

_INSERT_ACCOUNT = """
INSERT INTO trade_accounts (
    id, owner_id, name, broker_id, user_id, encrypted_password, app_id,
    encrypted_auth_code, md_front, trade_front, is_active, created_at, updated_at
) VALUES (
    :id, NULL, :name, :broker_id, :user_id, 'x', '', '',
    'tcp://md', 'tcp://td', false, now(), now()
)
"""


def _alembic(*args: str, url: str) -> None:
    env = {**os.environ, "DATABASE_URL": url, "PYTHONPATH": "src"}
    proc = subprocess.run(
        [sys.executable, "-m", "alembic", "-c", "alembic.ini", *args],
        cwd=BACKEND_DIR,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, (
        f"alembic {' '.join(args)} 失败（exit={proc.returncode}）:\n"
        f"{proc.stderr}\n{proc.stdout}"
    )


def _alembic_failure(*args: str, url: str) -> str:
    """执行预期失败的 alembic 命令，返回输出（stderr+stdout）供断言。"""
    env = {**os.environ, "DATABASE_URL": url, "PYTHONPATH": "src"}
    proc = subprocess.run(
        [sys.executable, "-m", "alembic", "-c", "alembic.ini", *args],
        cwd=BACKEND_DIR,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0, f"alembic {' '.join(args)} 本应失败但成功：{proc.stdout}"
    return f"{proc.stderr}\n{proc.stdout}"


async def _execute(url: str, *statements: tuple[str, dict[str, Any]]) -> None:
    engine = create_async_engine(url)
    try:
        async with engine.begin() as conn:
            for sql, params in statements:
                await conn.execute(text(sql), params)
    finally:
        await engine.dispose()


async def _fetch_all(url: str, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
    engine = create_async_engine(url)
    try:
        async with engine.connect() as conn:
            return list((await conn.execute(text(sql), params or {})).all())
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def alembic_env() -> AsyncIterator[str]:
    url = resolve_test_db_url()
    _alembic("upgrade", "head", url=url)
    try:
        yield url
    finally:
        _alembic("upgrade", "head", url=url)
        ids = ", ".join(str(account_id) for account_id in TEST_ACCOUNT_IDS)
        await _execute(
            url,
            (f"DELETE FROM trade_accounts WHERE id IN ({ids})", {}),
            ("DELETE FROM audit_log WHERE action = 'account.environment_downgrade'", {}),
        )


async def _seed_legacy_accounts(url: str) -> None:
    ids = ", ".join(str(account_id) for account_id in TEST_ACCOUNT_IDS)
    await _execute(
        url,
        (f"DELETE FROM trade_accounts WHERE id IN ({ids})", {}),
        (
            _INSERT_ACCOUNT,
            {"id": 318, "name": "sim-legacy-318", "broker_id": "9999", "user_id": "u318"},
        ),
        (
            _INSERT_ACCOUNT,
            {"id": 331, "name": "sim-legacy-331", "broker_id": "9999", "user_id": "u331"},
        ),
        (
            _INSERT_ACCOUNT,
            {"id": 401, "name": "unknown-401", "broker_id": "8888", "user_id": "u401"},
        ),
    )


async def test_upgrade_adds_environment_and_backfills_known_sim_accounts(
    alembic_env: str,
) -> None:
    url = alembic_env
    # 先回到迁移前，模拟旧代码插入的账号行（当时没有 environment 列）。
    # 固定目标 revision：不能用 -1，否则新增后续迁移后降级的不是 b014 本身。
    _alembic("downgrade", "e2f3a4b5c6d7", url=url)
    await _seed_legacy_accounts(url)
    _alembic("upgrade", "head", url=url)

    columns = await _fetch_all(
        url,
        """
        SELECT is_nullable, column_default
        FROM information_schema.columns
        WHERE table_name = 'trade_accounts' AND column_name = 'environment'
        """,
    )
    assert len(columns) == 1
    assert columns[0].is_nullable == "NO"
    assert "UNKNOWN" in str(columns[0].column_default)

    # 项目命名约定会给 CheckConstraint 加表名前缀（ck_<table>_<name>），
    # 因此按约束定义而不是裸名匹配；名字本体仍是 ck_trade_accounts_environment。
    constraints = await _fetch_all(
        url,
        """
        SELECT conname, pg_get_constraintdef(oid) AS definition
        FROM pg_constraint
        WHERE conrelid = 'trade_accounts'::regclass AND contype = 'c'
        """,
    )
    environment_checks = [
        row for row in constraints if "environment" in row.definition
    ]
    assert len(environment_checks) == 1
    assert "LIVE" in environment_checks[0].definition
    assert "SIM" in environment_checks[0].definition
    assert "UNKNOWN" in environment_checks[0].definition

    rows = await _fetch_all(
        url,
        "SELECT id, environment FROM trade_accounts WHERE id IN (318, 331, 401) ORDER BY id",
    )
    assert [(row.id, row.environment) for row in rows] == [
        (318, "SIM"),
        (331, "SIM"),
        (401, "UNKNOWN"),
    ]


async def test_upgrade_rejects_invalid_environment_value(alembic_env: str) -> None:
    url = alembic_env
    await _seed_legacy_accounts(url)
    with pytest.raises(Exception, match="ck_trade_accounts"):
        await _execute(
            url,
            ("UPDATE trade_accounts SET environment = 'PAPER' WHERE id = 401", {}),
        )


async def test_downgrade_fails_closed_when_classified_rows_exist(
    alembic_env: str,
) -> None:
    """F-108：有已分类账号时禁止静默 drop，必须在错误信息中给出明细。"""
    url = alembic_env
    before = await _fetch_all(url, "SELECT version_num FROM alembic_version")
    await _seed_legacy_accounts(url)
    await _execute(
        url,
        ("UPDATE trade_accounts SET environment = 'SIM' WHERE id = 318", {}),
    )

    output = _alembic_failure("downgrade", "e2f3a4b5c6d7", url=url)
    assert "无法回滚 b014c7d8e9f0" in output
    assert "318:SIM" in output

    # 失败后事务回滚：列与版本都保持不变。
    columns = await _fetch_all(
        url,
        """
        SELECT column_name
        FROM information_schema.columns
        WHERE table_name = 'trade_accounts' AND column_name = 'environment'
        """,
    )
    assert len(columns) == 1
    versions = await _fetch_all(url, "SELECT version_num FROM alembic_version")
    assert versions[0].version_num == before[0].version_num


async def test_downgrade_succeeds_when_all_rows_unknown(alembic_env: str) -> None:
    """空/全 UNKNOWN 才允许降级；降级动作写审计且无分类数据丢失。"""
    url = alembic_env
    await _execute(url, ("UPDATE trade_accounts SET environment = 'UNKNOWN'", {}))
    await _seed_legacy_accounts(url)

    _alembic("downgrade", "e2f3a4b5c6d7", url=url)

    columns = await _fetch_all(
        url,
        """
        SELECT column_name
        FROM information_schema.columns
        WHERE table_name = 'trade_accounts' AND column_name = 'environment'
        """,
    )
    assert columns == []

    versions = await _fetch_all(url, "SELECT version_num FROM alembic_version")
    assert versions[0].version_num == "e2f3a4b5c6d7"

    audits = await _fetch_all(
        url,
        """
        SELECT detail
        FROM audit_log
        WHERE action = 'account.environment_downgrade'
        ORDER BY id DESC
        LIMIT 1
        """,
    )
    assert len(audits) == 1
    assert audits[0].detail["classified_count"] == 0
