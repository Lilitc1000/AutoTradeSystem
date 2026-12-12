"""迁移测试共享入口：alembic 进程内执行与测试库只读查询。

部分迁移用例只需要 ``alembic_proc``/``execute_statements``/``fetch_scalar``/
``has_check_constraint`` 这几项；集中 re-export 便于测试文件保持各自的
import 风格，同时避免每个新迁移用例重复实现一遍只读查询辅助。
"""

from __future__ import annotations

from tests.conftest import resolve_test_db_url
from tests.persistence.alembic_helpers import (
    alembic_proc,
    execute_statements,
    fetch_scalar,
    has_check_constraint,
)

__all__ = [
    "alembic_proc",
    "execute_statements",
    "fetch_scalar",
    "has_check_constraint",
    "resolve_test_db_url",
]
