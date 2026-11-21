"""Wave RC-B2 补 seed 脚本：已 stamp head 的库缺行/空表/幂等/不覆盖。

迁移 ``a9b8c7d6e5f4`` 只在 upgrade 时写 seed；已应用（stamp=head）的库不会自动
补行。本文件验证 ``scripts/data/seed_cost_profiles.py`` 的补种入口：

1. 空表 → 补齐全部 seed（已确认 EXCHANGE_DEFAULT + 全品种 MANUAL 近似）；
2. 已 stamp head 且删掉部分行 → 只补缺行，Alembic 版本不变；
3. 连续执行两次 → 第二次 inserted=0，且不覆盖已有行（管理员版本保持）；
4. 表不存在 → fail-closed，提示先升级迁移；
5. 近似行 source=MANUAL/note 明示非官方；已有 EXCHANGE_DEFAULT 不被覆盖。

只在 ``_test`` 库执行（``resolve_test_db_url`` 拒绝非测试库）。
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from collections.abc import AsyncIterator
from decimal import Decimal
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from futures_trading.common.instrument_registry import known_symbols
from tests.conftest import resolve_test_db_url

pytestmark = pytest.mark.db

BACKEND_DIR = Path(__file__).resolve().parents[2]
_SCRIPT = BACKEND_DIR / "scripts" / "data" / "seed_cost_profiles.py"
_REVISION = "a9b8c7d6e5f4"
_PREVIOUS_REVISION = "c7d8e9f0a1b2"
# 当前 alembic head（新增迁移后同步）；seed 脚本与 head 版本无关。
_HEAD_REVISION = "f4a5b6c7d8e9"
_TABLE = "instrument_cost_profiles"
_CONFIRMED_COUNT = 21
# registry 全品种（含 catalog 小写品种）；无法形成 profile 的品种本次为 0。
_TOTAL_COUNT = len(known_symbols())


def _load_seed_script() -> ModuleType:
    """按路径加载脚本模块（scripts 不是包），读取被测函数。"""
    spec = importlib.util.spec_from_file_location("seed_cost_profiles_script", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


seed_script = _load_seed_script()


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
        f"alembic {' '.join(args)} 失败（exit={proc.returncode}）:\n{proc.stderr}\n{proc.stdout}"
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


async def _table_exists(url: str) -> bool:
    rows = await _fetch_all(url, "SELECT to_regclass(:name)", {"name": _TABLE})
    return rows[0][0] is not None


async def _current_revision(url: str) -> str | None:
    if not await _table_exists_rev(url):
        return None
    rows = await _fetch_all(url, "SELECT version_num FROM alembic_version")
    return str(rows[0][0]) if rows else None


async def _table_exists_rev(url: str) -> bool:
    rows = await _fetch_all(url, "SELECT to_regclass('public.alembic_version')")
    return rows[0][0] is not None


async def _rebuild_with_seed(url: str) -> None:
    """强制重跑本迁移 upgrade，保证每个用例看到迁移 seed。"""
    if not await _table_exists_rev(url):
        _alembic_ok("upgrade", "head", url=url)
        return
    await _execute(url, f"DROP TABLE IF EXISTS {_TABLE} CASCADE")
    _alembic_ok("stamp", _PREVIOUS_REVISION, url=url)
    _alembic_ok("upgrade", "head", url=url)


async def _ensure_head(url: str) -> None:
    if await _current_revision(url) == _HEAD_REVISION and await _table_exists(url):
        return
    if not await _table_exists_rev(url):
        _alembic_ok("upgrade", "head", url=url)
        return
    await _execute(url, f"DROP TABLE IF EXISTS {_TABLE} CASCADE")
    _alembic_ok("stamp", _PREVIOUS_REVISION, url=url)
    _alembic_ok("upgrade", "head", url=url)


async def _count(url: str) -> int:
    return int((await _fetch_all(url, f"SELECT count(*) FROM {_TABLE}"))[0][0])


@pytest_asyncio.fixture
async def seeded_url() -> AsyncIterator[str]:
    url = resolve_test_db_url()
    await _rebuild_with_seed(url)
    try:
        yield url
    finally:
        if await _table_exists(url):
            await _execute(url, f'DELETE FROM "{_TABLE}"')
        await _ensure_head(url)


async def test_empty_table_is_fully_seeded(seeded_url: str) -> None:
    url = seeded_url
    await _execute(url, f"DELETE FROM {_TABLE}")
    assert await _current_revision(url) == _HEAD_REVISION  # 已 stamp head，但表为空

    result = await seed_script.seed_missing_profiles(url)

    assert (result.inserted, result.skipped) == (_TOTAL_COUNT, 0)
    assert result.approximate == _TOTAL_COUNT - _CONFIRMED_COUNT
    assert result.unavailable == ()
    assert await _count(url) == _TOTAL_COUNT
    # 补种不改迁移版本
    assert await _current_revision(url) == _HEAD_REVISION


async def test_stamped_head_missing_rows_are_backfilled(seeded_url: str) -> None:
    url = seeded_url
    await _execute(url, f"DELETE FROM {_TABLE} WHERE symbol IN ('rb', 'IH', 'IM')")
    assert await _count(url) == _TOTAL_COUNT - 3

    result = await seed_script.seed_missing_profiles(url)

    assert (result.inserted, result.skipped) == (3, _TOTAL_COUNT - 3)
    assert await _count(url) == _TOTAL_COUNT
    # 不写错值：IH/IM 取 catalog 真实保证金。
    rows = await _fetch_all(
        url,
        f"SELECT symbol, margin_exchange_rate FROM {_TABLE} WHERE symbol IN ('IH', 'IM') ORDER BY symbol",
    )
    assert [(row.symbol, Decimal(row.margin_exchange_rate)) for row in rows] == [
        ("IH", Decimal("0.15")),
        ("IM", Decimal("0.18")),
    ]
    # 不重复插同 (symbol, effective_from)
    duplicates = await _fetch_all(
        url,
        f"SELECT count(*) FROM (SELECT symbol, effective_from FROM {_TABLE} "
        "GROUP BY symbol, effective_from HAVING count(*) > 1) AS dup",
    )
    assert duplicates[0][0] == 0
    assert await _current_revision(url) == _HEAD_REVISION


async def test_second_run_is_idempotent_and_does_not_overwrite(seeded_url: str) -> None:
    url = seeded_url
    await _execute(
        url,
        f"UPDATE {_TABLE} SET note = 'admin-kept' WHERE symbol = 'rb'",
    )

    first = await seed_script.seed_missing_profiles(url)
    second = await seed_script.seed_missing_profiles(url)

    assert (first.inserted, first.skipped) == (0, _TOTAL_COUNT)
    assert (second.inserted, second.skipped) == (0, _TOTAL_COUNT)
    assert await _count(url) == _TOTAL_COUNT
    note = (await _fetch_all(url, f"SELECT note FROM {_TABLE} WHERE symbol = 'rb'"))[0][0]
    assert note == "admin-kept"


async def test_approximate_rows_are_manual_and_registry_is_covered(seeded_url: str) -> None:
    url = seeded_url
    # 人工改过的 EXCHANGE_DEFAULT 行必须保留，不能被近似 seed 覆盖。
    await _execute(
        url,
        f"UPDATE {_TABLE} SET note = 'admin-kept', margin_exchange_rate = 0.99 "
        "WHERE symbol = 'rb'",
    )

    result = await seed_script.seed_missing_profiles(url)

    assert result.inserted == 0
    rows = await _fetch_all(
        url,
        "SELECT symbol, source, note FROM "
        f"{_TABLE} WHERE symbol IN ('rb', 'lc', 'si', 'ps', 'sc') ORDER BY symbol",
    )
    by_symbol = {row.symbol: row for row in rows}
    assert by_symbol["rb"].source == "EXCHANGE_DEFAULT"
    assert by_symbol["rb"].note == "admin-kept"
    for symbol in ("lc", "si", "ps", "sc"):
        row = by_symbol[symbol]
        assert row.source == "MANUAL", symbol
        assert "全品种近似 seed" in row.note, symbol
        assert "不是逐合约官方标准" in row.note, symbol

    # registry 全品种（除无法形成 profile 的品种）都有可用 profile。
    symbols = {row[0] for row in await _fetch_all(url, f"SELECT symbol FROM {_TABLE}")}
    assert symbols == set(known_symbols())


async def test_missing_table_fails_closed(seeded_url: str) -> None:
    url = seeded_url
    await _execute(url, f"DROP TABLE {_TABLE} CASCADE")

    with pytest.raises(RuntimeError, match="alembic upgrade head"):
        await seed_script.seed_missing_profiles(url)
