"""交易业务错误。"""

from __future__ import annotations

from ...common.errors import DomainError


class InvalidOrderTransitionError(DomainError):
    """订单状态机非法迁移（如从 FILLED 再 submit）。"""


class InvalidFillError(DomainError):
    """非法成交（成交量为负、超出订单剩余量等）。"""


class InsufficientPositionError(DomainError):
    """平仓量超过可用持仓。"""


class CostProfileNotFoundError(DomainError):
    """缺少该品种在该交易日适用的成本配置版本（fail-closed，不用旧值/内置值兜底）。"""


class CostProfileIncompleteError(DomainError):
    """成本配置不完整：缺保证金率、缺今昨桶费率、缺乘数或无法判定节假日规则。"""
