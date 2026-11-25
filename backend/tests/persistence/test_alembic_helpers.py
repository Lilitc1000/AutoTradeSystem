"""alembic 迁移辅助校验：动态解析的 head 必须与 CLI 一致且唯一。

不新增真实迁移：只要 helper 始终从脚本目录重新解析，后续新增迁移时
``current_head()`` 会自动跟随，迁移测试无需再同步硬编码 revision。
"""

from __future__ import annotations

import os
import re
import subprocess
import sys

from tests.persistence.alembic_helpers import (
    BACKEND_DIR,
    alembic_heads,
    clear_cache,
    current_head,
)

_HEAD_RE = re.compile(r"^[0-9a-f]{12}$")



# 本模块验证 CLI 输出文本与跨进程隔离语义，保持 alembic 子进程执行
# （进程内化会改变语义，见 tests/persistence/conftest.py）
ALEMBIC_SUBPROCESS_ONLY = True

def _cli_heads() -> tuple[str, ...]:
    """通过 ``python -m alembic heads`` 取 head，作为独立真相源。"""
    proc = subprocess.run(
        [sys.executable, "-m", "alembic", "-c", "alembic.ini", "heads"],
        cwd=BACKEND_DIR,
        env={**os.environ, "PYTHONPATH": "src"},
        capture_output=True,
        text=True,
        check=True,
    )
    heads = [line.split()[0] for line in proc.stdout.splitlines() if line.strip()]
    return tuple(sorted(heads))


def test_current_head_is_unique_and_matches_alembic_cli() -> None:
    """helper 返回唯一 head，且与 alembic CLI 的解析结果一致。"""
    heads = alembic_heads()
    assert len(heads) == 1
    assert _HEAD_RE.match(heads[0]) is not None
    assert current_head() == heads[0]
    assert current_head() == _cli_heads()[0]


def test_current_head_follows_script_directory_after_cache_clear() -> None:
    """清缓存后重新解析仍返回同一 head（不依赖跨测试残留状态）。"""
    before = current_head()
    clear_cache()
    assert current_head() == before == _cli_heads()[0]
