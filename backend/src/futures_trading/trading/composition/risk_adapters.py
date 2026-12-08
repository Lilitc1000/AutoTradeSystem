"""risk_protection kernel 端口的组合根适配器（G-08-G）。

risk_protection 位于目标层序低层，不能 import execution / settlement 的
application 实现。本模块把两个域已有的查询/投影实现装配为 kernel 端口：

- ``ExecutionPositionReadPort``：复用 ``project_trades`` /
  ``project_account_trades``，不复制投影规则（U-11/U-12）；
- ``SettlementCostProfileReadPort``：复用成本配置版本解析与
  ``row_to_profile`` 校验（U-13）。

进程/API 启动时调用 ``configure_risk_ports``；测试由 conftest 统一装配。
"""

from __future__ import annotations

from ..application.execution import ExecutionPositionReadPort
from ..application.risk_protection import (
    configure_cost_profile_read_port,
    configure_position_read_port,
)
from ..application.settlement import SettlementCostProfileReadPort


def configure_risk_ports() -> None:
    """把 execution/settlement 实现注入 risk_protection 端口。"""
    configure_position_read_port(ExecutionPositionReadPort())
    configure_cost_profile_read_port(SettlementCostProfileReadPort())


__all__ = ["configure_risk_ports"]
