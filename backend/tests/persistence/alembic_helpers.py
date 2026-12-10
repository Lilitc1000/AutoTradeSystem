"""迁移测试共享辅助：从 alembic 脚本目录动态解析唯一 head。

迁移测试不再硬编码具体 revision：新增迁移后 ``current_head()`` 自动跟随，
避免每新增一个迁移都要同步修改多个测试。本模块只读脚本目录、不连接数据库；
解析结果按进程缓存，测试可调用 ``clear_cache()`` 主动失效。
"""

from __future__ import annotations

import os
import subprocess
import sys
from functools import lru_cache
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory

BACKEND_DIR = Path(__file__).resolve().parents[2]


def run_alembic(*args: str, url: str) -> None:
    """在指定测试库执行 alembic 命令；失败时带完整输出断言。

    ``tests/persistence/conftest.py`` 会把子进程调用重定向为进程内执行；
    这里保持标准 ``subprocess.run`` 调用形态，不感知具体执行方式。
    """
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
