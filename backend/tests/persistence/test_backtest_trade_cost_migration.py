"""RC-C2 迁移验证：backtest_trades 逐笔成本列可升可降且可重入。

覆盖：
- 迁移前状态（无两列）``upgrade head`` 正常加列，旧/新行可读写；
- ``create_all`` 已建列但版本仍停在上一版时，``upgrade head`` 不报错（条件加列）；
- ``downgrade`` 删列，再次 ``upgrade head`` 可重建；
- 版本已到本迁移但列被外部删掉时，``downgrade`` 不报错（条件删列）。
旧数据不迁移、不填 0 冒充；测试不靠「重置测试库」作为唯一手段。
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from tests.conftest import resolve_test_db_url

pytestmark = pytest.mark.db

BACKEND_DIR = Path(__file__).resolve().parents[2]
_REVISION = "f4a5b6c7d8e9"
_PREVIOUS_REVISION = "a9b8c7d6e5f4"
# 当前 alembic head（新增迁移后同步）；本文件只验证 f4a5 迁移本身。
_HEAD_REVISION = "c2d3e4f5a6b7"
_TABLE = "backtest_trades"
_COLUMNS = ("slippage_cost", "fee_detail")


def _alembic(*args: str, url: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "alembic", "-c", "alembic.ini", *args],
        cwd=BACKEND_DIR,
        env={**os.environ, "DATABASE_URL": url, "PYTHONPATH": "src"},
        capture_output=True,
        text=True,
        check=False,
    )


def _alembic_ok(*args: str, url: str) -> None:
    proc = _alembic(*args, url=url)
    assert proc.returncode == 0, (
        f"alembic {' '.join(args)} 失败（exit={proc.returncode}）:\n"
        f"{proc.stderr}\n{proc.stdout}"
    )


async def _execute(url: str, sql: str, params: dict[str, Any] | None = None) -> None:
    engine = create_async_engine(url)
    try:
        async with engine.begin() as conn:
            await conn.execute(text(sql), params or {})
    finally:
        await engine.dispose()


async def _fetch_all(url: str, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
    engine = create_async_engine(url)
    try:
        async with engine.connect() as conn:
            return list((await conn.execute(text(sql), params or {})).all())
    finally:
        await engine.dispose()


async def _execute_returning(
    url: str, sql: str, params: dict[str, Any] | None = None
) -> list[Any]:
    """写语句 + RETURNING：必须用 begin() 提交（connect() 退出会回滚）。"""
    engine = create_async_engine(url)
    try:
        async with engine.begin() as conn:
            return list((await conn.execute(text(sql), params or {})).all())
    finally:
        await engine.dispose()


async def _table_exists(url: str, table: str) -> bool:
    rows = await _fetch_all(url, "SELECT to_regclass(:name)", {"name": f"public.{table}"})
    return rows[0][0] is not None


async def _columns(url: str) -> set[str]:
    rows = await _fetch_all(
        url,
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = :table",
        {"table": _TABLE},
    )
    return {str(row[0]) for row in rows}


async def _ensure_previous(url: str) -> None:
    """对齐到本迁移前：表存在、版本=上一版、两列不存在。

    不 drop 表/库：已由 create_all 混用建出的表先 upgrade 到 head
    （迁移自身条件加列，不冲突），再降回上一版删除两列。
    """
    has_table = await _table_exists(url, _TABLE)
    has_version = await _table_exists(url, "alembic_version")
    if not has_version:
        # 无版本表：空库直接重放迁移链；有表（create_all 混用）则 stamp 到 head。
        _alembic_ok("stamp" if has_table else "upgrade", "head", url=url)
    _alembic_ok("upgrade", "head", url=url)
    _alembic_ok("downgrade", _PREVIOUS_REVISION, url=url)
    assert not (set(_COLUMNS) & await _columns(url))


async def _seed_run_and_trade(url: str) -> None:
    await _execute(
        url,
        "DELETE FROM backtest_trades WHERE run_pk IN "
        "(SELECT id FROM backtest_runs WHERE run_id = 'bt-cost-mig')",
    )
    await _execute(
        url,
        "DELETE FROM backtest_runs WHERE run_id = 'bt-cost-mig'",
    )
    rows = await _execute_returning(
        url,
        "INSERT INTO backtest_runs ("
        "run_id, strategy_id, param_version, universe, interval_minutes, "
        "start_date, end_date, status, created_at"
        ") VALUES ('bt-cost-mig', 'TREND_ATR', 1, '[\"rb\"]'::jsonb, 1440, "
        "now(), now(), 'SUCCEEDED', now()) RETURNING id",
    )
    run_pk = int(rows[0][0])
    await _execute(
        url,
        "INSERT INTO backtest_trades ("
        'run_pk, symbol, contract, direction, "offset", quantity, price, '
        "commission, slippage_cost, fee_detail, ts"
        ") VALUES (:run_pk, 'rb', 'rb2701', 'LONG', 'OPEN', 1, 3000, 1, 10, "
        "'{\"commission_mode\": \"PER_LOT\"}'::jsonb, now())",
        {"run_pk": run_pk},
    )


async def test_upgrade_adds_columns_to_empty_table() -> None:
    """迁移前状态（两列不存在）升级：正常加列且可读写。"""
    url = resolve_test_db_url()
    await _ensure_previous(url)

    _alembic_ok("upgrade", "head", url=url)
    assert set(_COLUMNS) <= await _columns(url)

    await _seed_run_and_trade(url)
    rows = await _fetch_all(
        url,
        "SELECT slippage_cost, fee_detail FROM backtest_trades "
        "WHERE run_pk IN (SELECT id FROM backtest_runs WHERE run_id = 'bt-cost-mig')",
    )
    assert rows[0][0] == 10
    assert rows[0][1]["commission_mode"] == "PER_LOT"


async def test_upgrade_is_idempotent_when_columns_already_exist() -> None:
    """create_all 已建列但版本停在上一版：upgrade 条件加列，不报错不丢数据。"""
    url = resolve_test_db_url()
    await _ensure_previous(url)
    await _execute(
        url, f"ALTER TABLE {_TABLE} ADD COLUMN IF NOT EXISTS slippage_cost numeric(20, 8)"
    )
    await _execute(url, f"ALTER TABLE {_TABLE} ADD COLUMN IF NOT EXISTS fee_detail jsonb")
    assert set(_COLUMNS) <= await _columns(url)

    # 版本仍停在上一版，模拟「列已存在但迁移未记录」的混用状态。
    _alembic_ok("stamp", _PREVIOUS_REVISION, url=url)
    _alembic_ok("upgrade", "head", url=url)
    assert set(_COLUMNS) <= await _columns(url)
    assert _HEAD_REVISION in {
        str(row[0])
        for row in await _fetch_all(url, "SELECT version_num FROM alembic_version")
    }


async def test_downgrade_drops_columns_and_upgrade_rebuilds() -> None:
    """降级删列，再升级重建（同一库连续往返）。"""
    url = resolve_test_db_url()
    await _ensure_previous(url)

    _alembic_ok("upgrade", "head", url=url)
    assert set(_COLUMNS) <= await _columns(url)

    _alembic_ok("downgrade", _PREVIOUS_REVISION, url=url)
    assert not (set(_COLUMNS) & await _columns(url))

    _alembic_ok("upgrade", "head", url=url)
    assert set(_COLUMNS) <= await _columns(url)


async def test_downgrade_is_idempotent_when_columns_missing() -> None:
    """版本已到本迁移但列被外部删除：downgrade 条件删列，不报错。"""
    url = resolve_test_db_url()
    await _ensure_previous(url)

    _alembic_ok("stamp", _REVISION, url=url)
    _alembic_ok("downgrade", _PREVIOUS_REVISION, url=url)
    assert not (set(_COLUMNS) & await _columns(url))

    # 收尾恢复 head，避免污染后续 MIG 用例。
    _alembic_ok("upgrade", "head", url=url)
    assert set(_COLUMNS) <= await _columns(url)
