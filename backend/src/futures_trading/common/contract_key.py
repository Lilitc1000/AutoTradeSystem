"""合约身份键与月份合约判定的公共实现。

**唯一实现**：``contract_key``（strip + 小写）是系统内部身份键的归一函数，
CODE 回测内核（``strategy_runtime``）、信号管线（``signal_pipeline``）与行情
落盘（``parquet_store.normalize_contract_label``）共用这里，禁止各自再复制一份。

本模块**不依赖 pandas / trading 层**：沙箱 worker 的常规路径不常驻
OpenBLAS/pandas（见 ``strategy_runtime`` 模块 docstring），因此不能复用
``parquet_store``；同时也避免 common → trading 的反向依赖。
"""

from __future__ import annotations


def contract_key(value: object) -> str:
    """合约内部身份键：strip + 小写（None → 空串）。

    所有身份比较/索引都必须经过这里：持仓与订单契约、活价缓存键、换月事件
    与持仓匹配。``instruments[symbol].contract`` 例外——它是对外真相，用
    registry 形式（CZCE 为 ``TA505``），与身份键只通过本函数比较。
    """
    if value is None:
        return ""
    return str(value).strip().lower()


def is_month_contract(symbol: str, contract: str) -> bool:
    """contract 是否为真实月份合约（rb2701/CF701 是；rb9999/RBL8 否）。

    与 ``is_contract_of`` 同口径（前缀属于 symbol、剩余纯数字），再加月份
    约束：数字 3 位（郑商所）或 4 位（其余），末两位 01-12。主连 ``9999``
    虽 ``is_contract_of`` 为真，但不是可交割月份，不能作为合约真相源。
    """
    symbol_key = contract_key(symbol)
    contract_value = contract_key(contract)
    if not symbol_key or not contract_value.startswith(symbol_key):
        return False
    digits = contract_value[len(symbol_key) :]
    if not digits.isdigit() or len(digits) not in (3, 4):
        return False
    return 1 <= int(digits[-2:]) <= 12


__all__ = ["contract_key", "is_month_contract"]
