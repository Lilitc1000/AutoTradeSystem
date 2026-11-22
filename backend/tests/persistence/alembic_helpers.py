"""迁移测试共享辅助：从 alembic 脚本目录动态解析唯一 head。

迁移测试不再硬编码具体 revision：新增迁移后 ``current_head()`` 自动跟随，
避免每新增一个迁移都要同步修改多个测试。本模块只读脚本目录、不连接数据库；
解析结果按进程缓存，测试可调用 ``clear_cache()`` 主动失效。
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory

BACKEND_DIR = Path(__file__).resolve().parents[2]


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
