"""北京时间工具——容器时区为 UTC，凡涉及交易日/交易时段的判断都必须用它。

背景：devcontainer 镜像未设 TZ，`datetime.now()` / `pd.Timestamp.now()` 返回
UTC 时间（比北京时间晚 8 小时）。后果（2026-10-27 实测）：
- 夜盘判断 `hour >= 21` 永不成立（北京 21:00-23:00 = UTC 13:00-15:00）
- 北京时间 00:00-08:00 期间 `.date()` 是前一天 → 交易日整体算错一天

用法：`now_beijing()` / `today_beijing()` / `pd_now_beijing()` 返回**无时区**
的北京时间（与 parquet 中 naive 时间戳口径一致）。
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pandas as pd

TZ_BEIJING = timezone(timedelta(hours=8))


def now_beijing() -> datetime:
    """当前北京时间（naive）。"""
    return datetime.now(TZ_BEIJING).replace(tzinfo=None)


def today_beijing() -> date:
    """当前北京日期。"""
    return now_beijing().date()


def pd_now_beijing() -> pd.Timestamp:
    """当前北京时间（pandas Timestamp，naive）。"""
    return pd.Timestamp(now_beijing())
