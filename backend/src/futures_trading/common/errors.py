"""通用错误基类。"""

from __future__ import annotations


class DomainError(Exception):
    """领域错误基类：所有业务规则违反都以领域错误向上冒泡。"""


class InvariantViolationError(DomainError):
    """聚合根不变量被违反（如资金切片非正、参数版本号非递增）。"""


class ValidationError(DomainError):
    """输入值校验失败。"""


class CostProfileIncompleteError(DomainError):
    """成本配置不完整：缺保证金率、缺今昨桶费率、缺乘数或无法判定节假日规则。

    ``CostProfile`` 属 kernel 契约，其构造期 fail-closed 需要该错误类型。
    """
