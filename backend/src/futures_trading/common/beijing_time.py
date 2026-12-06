"""北京时间（CST）日期口径的唯一 helper。

项目容器统一 ``TZ=Asia/Shanghai``，业务代码默认使用本地 naive 时间；需要与
DB ``timestamptz`` 比较、按 CST 自然日聚合或拼 SQL 日期表达式时，统一走本模块，
禁止自行 ``+8``，也禁止各模块重复 ``ZoneInfo("Asia/Shanghai")``。

时区契约（调用方必须按此理解）：

- ``now_cst()`` 永远返回 **aware CST**；
- ``to_cst()`` 对 aware 输入做 ``astimezone``，对 naive 输入**按项目本地时间
  解释**（直接 ``replace(tzinfo=CST)``，绝不 +8）；非 ``datetime`` 输入抛
  ``TypeError``（fail-closed）；无法确定偏移的 datetime 同样按 naive 处理；
- ``day_bounds_cst()`` 返回 CST 自然日 ``[start, end)`` 的 **aware UTC** 边界，
  可直接与 ``timestamptz`` 列比较；
- ``sql_cst_date()`` 返回 ``date(timezone('Asia/Shanghai', column))`` 表达式；
- ``trading_day_cst()`` 只复用 ``trading_calendar.trading_day_of``，不复制
  夜盘/节假日规则。

本模块顶层不导入 SQLAlchemy，避免把 DB 依赖带给沙箱等轻量导入方；
``sql_cst_date`` 内部延迟导入。
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .trading_calendar import trading_day_of

CST = ZoneInfo("Asia/Shanghai")


def now_cst() -> datetime:
    """返回当前时刻的 aware CST datetime（容器本地时间口径）。"""
    return datetime.now(CST)


def to_cst(moment: datetime) -> datetime:
    """把 datetime 归一为 aware CST；naive 按项目本地时间解释，不 +8。

    非 ``datetime`` 输入抛 ``TypeError``；``tzinfo`` 缺失或 ``utcoffset()`` 为
    ``None`` 时按 naive 处理（即认为墙上时间就是 CST），不猜测其它时区。
    """
    if not isinstance(moment, datetime):
        raise TypeError(f"to_cst 需要 datetime，收到 {type(moment).__name__}")
    if moment.tzinfo is None or moment.utcoffset() is None:
        return moment.replace(tzinfo=CST)
    return moment.astimezone(CST)


def day_bounds_cst(day: date) -> tuple[datetime, datetime]:
    """CST 自然日 ``[start, end)`` 的 aware UTC 边界。

    传入 ``datetime`` 时先按 CST 取自然日（aware 会转换，naive 视为 CST）。
    返回的 UTC 边界可直接用于 ``timestamptz`` 列的 ``>= start`` / ``< end``
    比较；CST 无夏令时，``+1 day`` 即下一个自然日零点。
    """
    target = to_cst(day).date() if isinstance(day, datetime) else day
    start = datetime.combine(target, time.min, tzinfo=CST).astimezone(UTC)
    end = datetime.combine(target + timedelta(days=1), time.min, tzinfo=CST).astimezone(UTC)
    return start, end


def sql_cst_date(column: Any) -> Any:
    """SQL 表达式：``timestamptz`` 列 → Asia/Shanghai 自然日 ``date``。

    与历史落库口径兼容：旧行可能落在 UTC 00:00，新行落在 CST 00:00 → UTC
    前一日 16:00，两者按 CST 自然日比较才是同一天。
    """
    from sqlalchemy import func

    return func.date(func.timezone("Asia/Shanghai", column))


def trading_day_cst(moment: datetime) -> date:
    """CST 时刻所属期货交易日；规则唯一来源为 ``trading_day_of``。"""
    return trading_day_of(to_cst(moment))


__all__ = [
    "CST",
    "day_bounds_cst",
    "now_cst",
    "sql_cst_date",
    "to_cst",
    "trading_day_cst",
]
