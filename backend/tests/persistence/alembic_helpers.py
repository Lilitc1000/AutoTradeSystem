"""迁移测试共享辅助：从 alembic 脚本目录动态解析唯一 head。

迁移测试不再硬编码具体 revision：新增迁移后 ``current_head()`` 自动跟随，
避免每新增一个迁移都要同步修改多个测试。本模块只读脚本目录、不连接数据库；
解析结果按进程缓存，测试可调用 ``clear_cache()`` 主动失效。
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path
from typing import Any

from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

BACKEND_DIR = Path(__file__).resolve().parents[2]


def alembic_proc(
    *args: str,
    url: str,
    check: bool = True,
    extra_env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """在指定测试库执行 alembic 命令，返回进程结果。

    ``tests/persistence/conftest.py`` 会把子进程调用重定向为进程内执行；
    这里保持标准 ``subprocess.run`` 调用形态，不感知具体执行方式。
    ``check=True`` 时失败即带完整输出断言（迁移用例的通用形态）。
    """
    env = {**os.environ, "DATABASE_URL": url, "PYTHONPATH": "src"}
    if extra_env:
        env.update(extra_env)
    proc = subprocess.run(
        [sys.executable, "-m", "alembic", "-c", "alembic.ini", *args],
        cwd=BACKEND_DIR,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if check:
        assert proc.returncode == 0, (
            f"alembic {' '.join(args)} 失败（exit={proc.returncode}）:\n{proc.stderr}\n{proc.stdout}"
        )
    return proc


def run_alembic(*args: str, url: str) -> None:
    """执行 alembic 命令并在失败时断言（不返回进程结果）。"""
    alembic_proc(*args, url=url, check=True)


def alembic_result(*args: str, url: str) -> subprocess.CompletedProcess[str]:
    """执行 alembic 命令并返回结果，不因非 0 退出码断言（调用方自行判断）。"""
    return alembic_proc(*args, url=url, check=False)


def run_alembic_failure(*args: str, url: str) -> str:
    """执行预期失败的 alembic 命令，返回输出（stderr+stdout）供断言。"""
    proc = alembic_proc(*args, url=url, check=False)
    assert proc.returncode != 0, f"alembic {' '.join(args)} 本应失败但成功：{proc.stdout}"
    return f"{proc.stderr}\n{proc.stdout}"


async def execute_sql(url: str, sql: str, params: dict[str, Any] | None = None) -> None:
    """在测试库执行单条写语句（自动提交）。"""
    engine = create_async_engine(url)
    try:
        async with engine.begin() as conn:
            await conn.execute(text(sql), params or {})
    finally:
        await engine.dispose()


async def execute_statements(url: str, *statements: tuple[str, dict[str, Any]]) -> None:
    """在测试库同一事务内依次执行多条写语句。"""
    engine = create_async_engine(url)
    try:
        async with engine.begin() as conn:
            for sql, params in statements:
                await conn.execute(text(sql), params)
    finally:
        await engine.dispose()


async def fetch_all(url: str, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
    """在测试库执行只读查询并返回全部行。"""
    engine = create_async_engine(url)
    try:
        async with engine.connect() as conn:
            return list((await conn.execute(text(sql), params or {})).all())
    finally:
        await engine.dispose()


async def fetch_scalar(url: str, sql: str, params: dict[str, Any] | None = None) -> Any:
    """在测试库执行只读查询并返回首行首列（无行返回 None）。"""
    engine = create_async_engine(url)
    try:
        async with engine.connect() as conn:
            return (await conn.execute(text(sql), params or {})).scalar()
    finally:
        await engine.dispose()


async def has_check_constraint(url: str, *, table: str, column: str) -> bool:
    """判断 ``table`` 上是否存在名称包含 ``column`` 的 CHECK 约束。"""
    engine = create_async_engine(url)
    try:
        async with engine.connect() as conn:
            value = (
                await conn.execute(
                    text(
                        "SELECT 1 FROM pg_constraint "
                        "WHERE conrelid = CAST(:table AS regclass) "
                        "AND contype = 'c' AND conname LIKE :pattern"
                    ),
                    {"table": table, "pattern": f"%{column}%"},
                )
            ).scalar()
            return bool(value)
    finally:
        await engine.dispose()


async def table_exists(url: str, table: str) -> bool:
    """判断测试库 ``public`` schema 下是否存在指定表。"""
    return (
        await fetch_scalar(url, "SELECT to_regclass(:name)", {"name": f"public.{table}"})
        is not None
    )


async def column_exists(url: str, table: str, column: str) -> bool:
    """判断指定表是否包含某列（只读 information_schema）。"""
    return bool(
        await fetch_scalar(
            url,
            "SELECT 1 FROM information_schema.columns "
            "WHERE table_name = :table AND column_name = :column",
            {"table": table, "column": column},
        )
    )


async def index_definition(url: str, table: str, index: str) -> str | None:
    """返回指定索引的 ``indexdef``；索引不存在时返回 None。"""
    value = await fetch_scalar(
        url,
        "SELECT indexdef FROM pg_indexes WHERE tablename = :table AND indexname = :index",
        {"table": table, "index": index},
    )
    return None if value is None else str(value)


@lru_cache(maxsize=1)
def _heads() -> tuple[str, ...]:
    """解析 ``alembic.ini`` 的脚本目录并返回全部 head（仅缓存一次）。"""
    config = Config(str(BACKEND_DIR / "alembic.ini"))
    script = ScriptDirectory.from_config(config)
    return tuple(sorted(script.get_heads()))


def alembic_heads() -> tuple[str, ...]:
    """返回当前 alembic 的全部 head revision（按字典序稳定）。"""
    return _heads()


def current_head() -> str:
    """返回当前唯一 head；迁移链分叉（多 head）时直接失败。"""
    heads = alembic_heads()
    if len(heads) != 1:
        raise AssertionError(f"alembic 应只有一个 head，实际为 {heads}")
    return heads[0]


def clear_cache() -> None:
    """清空进程内缓存（需要在同一测试中模拟脚本目录变化时使用）。"""
    _heads.cache_clear()
