"""F80-D 迁移验证：trade_accounts 由 md_session_profile rename 为 ctp_session_profile。

在真实测试库上执行 alembic（``resolve_test_db_url`` 阻止非 ``_test`` 库）。
本迁移只做 rename（列名 + 约束名），**不改账号值**：正式库 318 已配置
``SIMNOW_7X24``，升级/降级都必须原样保留。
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
PARENT_REVISION = "a8b9c0d1e2f3"
TEST_ACCOUNT_IDS = (318, 331, 401, 402, 403, 404)

_INSERT_ACCOUNT = """
INSERT INTO trade_accounts (
    id, owner_id, name, broker_id, user_id, encrypted_password, app_id,
    encrypted_auth_code, md_front, trade_front, is_active, created_at, updated_at
) VALUES (
    :id, NULL, :name, '9999', :user_id, 'x', '', '',
    :md_front, :trade_front, false, now(), now()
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


async def _execute(url: str, *statements: tuple[str, dict[str, Any]]) -> None:
    engine = create_async_engine(url)
    try:
        async with engine.begin() as conn:
            for sql, params in statements:
                await conn.execute(text(sql), params)
    finally:
        await engine.dispose()


async def _fetch_all(
    url: str, sql: str, params: dict[str, Any] | None = None
) -> list[Any]:
    engine = create_async_engine(url)
    try:
        async with engine.connect() as conn:
            return list((await conn.execute(text(sql), params or {})).all())
    finally:
        await engine.dispose()


def _ids_sql() -> str:
    return ", ".join(str(account_id) for account_id in TEST_ACCOUNT_IDS)


async def _seed_legacy_accounts(url: str) -> None:
    """插入 rename 前的账号行（此阶段列名仍为 md_session_profile）。

    318/402/403 故意带上 7x24 名称或前置特征，用来证明迁移不按这些特征
    回填；本次专门把 318 显式设为 SIMNOW_7X24，验证 rename 保留用户配置。
    """
    await _execute(
        url,
        (f"DELETE FROM trade_accounts WHERE id IN ({_ids_sql()})", {}),
        (
            _INSERT_ACCOUNT,
            {
                "id": 318,
                "name": "Simnow 7*24",
                "user_id": "u318",
                "md_front": "tcp://182.254.243.31:40011",
                "trade_front": "tcp://182.254.243.31:40001",
            },
        ),
        (
            _INSERT_ACCOUNT,
            {
                "id": 331,
                "name": "Simnow仿真",
                "user_id": "u331",
                "md_front": "tcp://182.254.243.31:30011",
                "trade_front": "tcp://182.254.243.31:30001",
            },
        ),
        (
            _INSERT_ACCOUNT,
            {
                "id": 401,
                "name": "普通账号",
                "user_id": "u401",
                "md_front": "tcp://10.0.0.1:50011",
                "trade_front": "tcp://10.0.0.1:50001",
            },
        ),
        (
            _INSERT_ACCOUNT,
            {
                "id": 402,
                "name": "仅前置特征",
                "user_id": "u402",
                "md_front": "tcp://10.0.0.2:40001",
                "trade_front": "tcp://10.0.0.2:50001",
            },
        ),
        (
            _INSERT_ACCOUNT,
            {
                "id": 403,
                "name": "交易前置特征",
                "user_id": "u403",
                "md_front": "tcp://10.0.0.3:50011",
                "trade_front": "tcp://10.0.0.3:40001",
            },
        ),
        (
            "UPDATE trade_accounts SET md_session_profile = 'SIMNOW_7X24' "
            "WHERE id = 318",
            {},
        ),
    )


@pytest_asyncio.fixture
async def alembic_env() -> AsyncIterator[str]:
    url = resolve_test_db_url()
    _alembic("upgrade", "head", url=url)
    try:
        yield url
    finally:
        _alembic("upgrade", "head", url=url)
        await _execute(
            url,
            (f"DELETE FROM trade_accounts WHERE id IN ({_ids_sql()})", {}),
        )


async def test_upgrade_renames_column_constraint_and_preserves_318_value(
    alembic_env: str,
) -> None:
    url = alembic_env
    # 回到 rename 前（a8b9），模拟旧代码写入、318 已配置 SIMNOW_7X24。
    _alembic("downgrade", PARENT_REVISION, url=url)
    await _seed_legacy_accounts(url)
    _alembic("upgrade", "head", url=url)

    old_columns = await _fetch_all(
        url,
        """
        SELECT column_name
        FROM information_schema.columns
        WHERE table_name = 'trade_accounts' AND column_name = 'md_session_profile'
        """,
    )
    assert old_columns == []

    columns = await _fetch_all(
        url,
        """
        SELECT is_nullable, column_default
        FROM information_schema.columns
        WHERE table_name = 'trade_accounts' AND column_name = 'ctp_session_profile'
        """,
    )
    assert len(columns) == 1
    assert columns[0].is_nullable == "NO"
    assert "STANDARD" in str(columns[0].column_default)

    constraints = await _fetch_all(
        url,
        """
        SELECT conname, pg_get_constraintdef(oid) AS definition
        FROM pg_constraint
        WHERE conrelid = 'trade_accounts'::regclass AND contype = 'c'
        """,
    )
    profile_checks = [
        row for row in constraints if "ctp_session_profile" in row.definition
    ]
    assert len(profile_checks) == 1
    assert "ctp_session_profile" in profile_checks[0].conname
    assert "STANDARD" in profile_checks[0].definition
    assert "SIMNOW_7X24" in profile_checks[0].definition
    assert not [
        row for row in constraints if "md_session_profile" in row.definition
    ]

    rows = await _fetch_all(
        url,
        f"""
        SELECT id, ctp_session_profile
        FROM trade_accounts
        WHERE id IN ({_ids_sql()})
        ORDER BY id
        """,
    )
    # 318 的显式配置跨 rename 保留；其余账号保持默认 STANDARD。
    assert [(row.id, row.ctp_session_profile) for row in rows] == [
        (318, "SIMNOW_7X24"),
        (331, "STANDARD"),
        (401, "STANDARD"),
        (402, "STANDARD"),
        (403, "STANDARD"),
    ]

    # 新增行未显式给 profile 时使用列默认 STANDARD。
    await _execute(
        url,
        (
            _INSERT_ACCOUNT,
            {
                "id": 404,
                "name": "新账号",
                "user_id": "u404",
                "md_front": "tcp://10.0.0.4:50011",
                "trade_front": "tcp://10.0.0.4:50001",
            },
        ),
    )
    defaulted = await _fetch_all(
        url, "SELECT ctp_session_profile FROM trade_accounts WHERE id = 404"
    )
    assert defaulted[0].ctp_session_profile == "STANDARD"


async def test_upgrade_rejects_invalid_profile_value(alembic_env: str) -> None:
    url = alembic_env
    _alembic("downgrade", PARENT_REVISION, url=url)
    await _seed_legacy_accounts(url)
    _alembic("upgrade", "head", url=url)
    with pytest.raises(Exception, match="ck_trade_accounts_ctp_session_profile"):
        await _execute(
            url,
            (
                "UPDATE trade_accounts SET ctp_session_profile = 'GUESSED' "
                "WHERE id = 331",
                {},
            ),
        )


async def test_downgrade_restores_old_name_and_keeps_318_value(
    alembic_env: str,
) -> None:
    """downgrade 可逆：列/约束名恢复 md_session_profile，318 值不丢。"""
    url = alembic_env
    _alembic("downgrade", PARENT_REVISION, url=url)
    await _seed_legacy_accounts(url)
    _alembic("upgrade", "head", url=url)

    _alembic("downgrade", PARENT_REVISION, url=url)
    new_columns = await _fetch_all(
        url,
        """
        SELECT column_name
        FROM information_schema.columns
        WHERE table_name = 'trade_accounts' AND column_name = 'ctp_session_profile'
        """,
    )
    assert new_columns == []
    versions = await _fetch_all(url, "SELECT version_num FROM alembic_version")
    assert versions[0].version_num == PARENT_REVISION
    row = await _fetch_all(
        url, "SELECT md_session_profile FROM trade_accounts WHERE id = 318"
    )
    assert row[0].md_session_profile == "SIMNOW_7X24"

    _alembic("upgrade", "head", url=url)
    restored = await _fetch_all(
        url, "SELECT ctp_session_profile FROM trade_accounts WHERE id = 318"
    )
    assert restored[0].ctp_session_profile == "SIMNOW_7X24"
