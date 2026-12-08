"""risk_protection 的 kernel 端口装配点（G-08-G）。

端口实现由组合根（``trading/composition/risk_adapters.py``）注入；risk 侧
只依赖 kernel 协议，不 import execution / settlement 的 application 实现。
未注入即 ``RuntimeError``（装配错误），不静默按空数据放行。
"""

from __future__ import annotations

from ....common.risk_ports import CostProfileReadPort, PositionReadPort

_position_read_port: PositionReadPort | None = None
_cost_profile_read_port: CostProfileReadPort | None = None


def configure_position_read_port(port: PositionReadPort) -> None:
    """注入持仓投影端口（进程/API 启动或测试 fixture 调用）。"""
    global _position_read_port
    _position_read_port = port


def configure_cost_profile_read_port(port: CostProfileReadPort) -> None:
    """注入成本配置端口（进程/API 启动或测试 fixture 调用）。"""
    global _cost_profile_read_port
    _cost_profile_read_port = port


def get_position_read_port() -> PositionReadPort:
    """取已注入的持仓端口；未装配时直接失败（不返回空投影）。"""
    if _position_read_port is None:
        raise RuntimeError(
            "risk_protection 需要注入 PositionReadPort（组合根装配）"
        )
    return _position_read_port


def get_cost_profile_read_port() -> CostProfileReadPort:
    """取已注入的成本配置端口；未装配时直接失败。"""
    if _cost_profile_read_port is None:
        raise RuntimeError(
            "risk_protection 需要注入 CostProfileReadPort（组合根装配）"
        )
    return _cost_profile_read_port


def reset_risk_ports() -> None:
    """清空注入（仅测试隔离使用）。"""
    global _position_read_port, _cost_profile_read_port
    _position_read_port = None
    _cost_profile_read_port = None


__all__ = [
    "configure_cost_profile_read_port",
    "configure_position_read_port",
    "get_cost_profile_read_port",
    "get_position_read_port",
    "reset_risk_ports",
]
