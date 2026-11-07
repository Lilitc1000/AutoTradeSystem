"""B-015 迁移验证：SHADOW/PAUSED 模式（含混合大小写）归一为 SIM。

在真实测试库执行 alembic（``resolve_test_db_url`` 拒绝非 _test 库）。
每个测试结束恢复 head 并清理测试行，避免影响后续测试。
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
B014_REVISION = "b014c7d8e9f0"
B015_REVISION = "b015c1d2e3f4"
STRATEGY_ID = "stg-b015-case"
INSTANCE_PREFIX = "si-b015-case-"

# (instance_id, 迁移前 mode, 迁移后期望 mode)
MODE_CASES = (
    (f"{INSTANCE_PREFIX}upper-shadow", "SHADOW", "SIM"),
    (f"{INSTANCE_PREFIX}lower-shadow", "shadow", "SIM"),
    (f"{INSTANCE_PREFIX}mixed-shadow", "Shadow", "SIM"),
    (f"{INSTANCE_PREFIX}upper-paused", "PAUSED", "SIM"),
    (f"{INSTANCE_PREFIX}lower-paused", "paused", "SIM"),
    (f"{INSTANCE_PREFIX}mixed-paused", "PaUsEd", "SIM"),
    (f"{INSTANCE_PREFIX}sim", "SIM", "SIM"),
    (f"{INSTANCE_PREFIX}live", "LIVE", "LIVE"),
)

_INSERT_STRATEGY = """
INSERT INTO strategies (strategy_id, type, universe, created_at, name)
VALUES (:strategy_id, 'USER', '["rb"]'::jsonb, now(), 'b015-case')
"""

_INSERT_INSTANCE = """
INSERT INTO strategy_instances (
    instance_id, strategy_pk, param_version, mode, capital_slice, slice_peak, created_at
)
SELECT :instance_id, id, 1, :mode, 1000000, 1000000, now()
FROM strategies WHERE strategy_id = :strategy_id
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


async def _fetch_all(url: str, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
    engine = create_async_engine(url)
    try:
        async with engine.connect() as conn:
            return list((await conn.execute(text(sql), params or {})).all())
    finally:
        await engine.dispose()


async def _cleanup(url: str) -> None:
    await _execute(
        url,
        (
            "DELETE FROM strategy_instances WHERE instance_id LIKE :prefix",
            {"prefix": f"{INSTANCE_PREFIX}%"},
        ),
        ("DELETE FROM strategies WHERE strategy_id = :sid", {"sid": STRATEGY_ID}),
    )


async def _seed_legacy_modes(url: str) -> None:
    await _cleanup(url)
    await _execute(
        url,
        (_INSERT_STRATEGY, {"strategy_id": STRATEGY_ID}),
        *(
            (
                _INSERT_INSTANCE,
                {
                    "instance_id": instance_id,
                    "mode": mode,
                    "strategy_id": STRATEGY_ID,
                },
            )
            for instance_id, mode, _expected in MODE_CASES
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
        await _cleanup(url)


async def test_upgrade_normalizes_mixed_case_shadow_and_paused(
    alembic_env: str,
) -> None:
    url = alembic_env
    # 回到 B-015 之前，模拟历史数据（含混合大小写）。
    _alembic("downgrade", B014_REVISION, url=url)
    await _seed_legacy_modes(url)

    _alembic("upgrade", "head", url=url)

    rows = await _fetch_all(
        url,
        """
        SELECT instance_id, mode FROM strategy_instances
        WHERE instance_id LIKE :prefix ORDER BY instance_id
        """,
        {"prefix": f"{INSTANCE_PREFIX}%"},
    )
    actual = {row.instance_id: row.mode for row in rows}
    assert actual == {
        instance_id: expected for instance_id, _mode, expected in MODE_CASES
    }
    # 计数验收：迁移后不再有 SHADOW/PAUSED（任意大小写）残留。
    leftover = await _fetch_all(
        url,
        """
        SELECT count(*) AS n FROM strategy_instances
        WHERE instance_id LIKE :prefix AND upper(mode) IN ('SHADOW', 'PAUSED')
        """,
        {"prefix": f"{INSTANCE_PREFIX}%"},
    )
    assert leftover[0].n == 0
    total = await _fetch_all(
        url,
        "SELECT count(*) AS n FROM strategy_instances WHERE instance_id LIKE :prefix",
        {"prefix": f"{INSTANCE_PREFIX}%"},
    )
    assert total[0].n == len(MODE_CASES)

    default = await _fetch_all(
        url,
        """
        SELECT column_default FROM information_schema.columns
        WHERE table_name = 'strategy_instances' AND column_name = 'mode'
        """,
    )
    assert "SIM" in str(default[0].column_default)


async def test_downgrade_keeps_normalized_rows(alembic_env: str) -> None:
    url = alembic_env
    _alembic("downgrade", B014_REVISION, url=url)
    await _seed_legacy_modes(url)
    _alembic("upgrade", "head", url=url)

    _alembic("downgrade", B014_REVISION, url=url)

    rows = await _fetch_all(
        url,
        """
        SELECT instance_id, mode FROM strategy_instances
        WHERE instance_id LIKE :prefix AND instance_id <> :live
        ORDER BY instance_id
        """,
        {"prefix": f"{INSTANCE_PREFIX}%", "live": f"{INSTANCE_PREFIX}live"},
    )
    # downgrade 不回写：已归一为 SIM 的历史行保持 SIM，不丢数据。
    assert {row.mode for row in rows} == {"SIM"}
    default = await _fetch_all(
        url,
        """
        SELECT column_default FROM information_schema.columns
        WHERE table_name = 'strategy_instances' AND column_name = 'mode'
        """,
    )
    assert "SHADOW" in str(default[0].column_default)
    versions = await _fetch_all(url, "SELECT version_num FROM alembic_version")
    assert versions[0].version_num == B014_REVISION
