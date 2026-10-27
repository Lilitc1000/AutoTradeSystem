"""合约月份代码枚举（{symbol}{YYMM}）——共享工具。

新浪对已交割合约仍返回分钟数据（每合约约覆盖 1 个月的分钟线，
1023 根 5m），逐月拼接即可得到长历史；日线则有全历史。
fetch_history（脚本）与 MainContractService（应用层）共用。
"""

from __future__ import annotations

from .beijing_time import now_beijing


def contract_codes(symbol: str, months: int) -> list[str]:
    """枚举近 months 个月的合约月份代码（新的在前）。"""
    now = now_beijing()
    codes: list[str] = []
    year, month = now.year % 100, now.month
    for _ in range(months):
        codes.append(f"{symbol}{year:02d}{month:02d}")
        month -= 1
        if month == 0:
            month = 12
            year -= 1
    return codes


def active_contract_codes(symbol: str, *, future: int = 12, past: int = 2) -> list[str]:
    """仍可能交易的合约月份代码（当前月往后 future 个月 + 往前 past 个月）。

    主力合约通常是**未来**交割月的合约（如 2026-10 的螺纹主力是 rb2701），
    历史拼接用的 contract_codes() 只覆盖过去月份，不能用于主力判定。
    """
    now = now_beijing()
    codes: list[str] = []
    year, month = now.year % 100, now.month
    for _ in range(past):
        month -= 1
        if month == 0:
            month = 12
            year -= 1
        codes.append(f"{symbol}{year:02d}{month:02d}")
    year, month = now.year % 100, now.month
    for _ in range(future):
        codes.append(f"{symbol}{year:02d}{month:02d}")
        month += 1
        if month == 13:
            month = 1
            year += 1
    return codes
