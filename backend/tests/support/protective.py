"""保护单 service 拆分后的测试 database 注入辅助。

G-01-E3-C1～C4 起保护单实现分散到多个 ``protective_*`` 模块，每个模块的
``database`` 都是自己的模块级全局。测试 fixture 通过本函数一次性把测试库
注入全部模块，避免逐个文件重复维护注入清单（patch 目标仍是实际模块）。
"""

from __future__ import annotations

from typing import Any

from futures_trading.trading.application.risk_protection import (
    closed as protective_closed,
)
from futures_trading.trading.application.risk_protection import (
    create as protective_create,
)
from futures_trading.trading.application.risk_protection import (
    edit as protective_edit,
)
from futures_trading.trading.application.risk_protection import (
    query as protective_query,
)
from futures_trading.trading.application.risk_protection import (
    roll as protective_roll,
)
from futures_trading.trading.application.risk_protection import (
    strategy_update as protective_strategy_update,
)
from futures_trading.trading.application.risk_protection import (
    trigger as protective_trigger,
)

_PROTECTIVE_MODULES = (
    protective_query,
    protective_closed,
    protective_create,
    protective_edit,
    protective_strategy_update,
    protective_trigger,
    protective_roll,
)


def patch_protective_database(monkeypatch: Any, database: Any) -> None:
    """把 ``database`` 注入全部保护单模块（含自开事务的入口）。"""
    for module in _PROTECTIVE_MODULES:
        monkeypatch.setattr(module, "database", database)
