"""严格交易日窗口：只做纯日期序列计算，日历查询由调用方注入。"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, timedelta


def build_trading_day_window(
    as_of: date,
    count: int,
    previous_trading_day: Callable[[date], date],
) -> list[date]:
    """构造恰为 ``[as_of-(count-1) 个交易日, ..., as_of]`` 的升序窗口。

    不按自然日/周末推算：每个前驱交易日都由调用方注入的
    ``previous_trading_day``（生产= ``common.trading_calendar.previous_trading_day``）
    取得，缺日历/越界时由该函数抛错，调用方 fail-closed。
    """
    if isinstance(count, bool) or not isinstance(count, int) or count < 1:
        raise ValueError("count 必须是正整数")
    days: list[date] = [as_of]
    for _ in range(count - 1):
        days.append(previous_trading_day(days[-1]))
    days.reverse()
    return days


def window_bounds(
    as_of: date,
    count: int,
    previous_trading_day: Callable[[date], date],
) -> tuple[date, date]:
    """返回 ``(window_start, end_exclusive)``；end_exclusive = as_of + 1 自然日。"""
    days = build_trading_day_window(as_of, count, previous_trading_day)
    return days[0], as_of + timedelta(days=1)


__all__ = ["build_trading_day_window", "window_bounds"]
