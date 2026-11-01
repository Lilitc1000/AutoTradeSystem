"""期货交易时段与交易日计算（Python 版，与前端 lib/trading_sessions.ts 对齐）。

关键约定：**夜盘属于下一个交易日**（周一 21:00 的夜盘算「周二」交易日）。
故有夜盘品种的「当日分时」必须包含**前一自然日 21:00 起**的夜盘数据——
此前按自然日零点截取会漏掉夜盘，导致列表走势与详情分时图对不上。

夜盘收盘三档：
- 21:00-23:00：多数黑色/化工/农产品
- 21:00-次日 01:00：有色金属（cu al zn pb ni sn ss ao bc ad）
- 21:00-次日 02:30：贵金属与原油（au ag sc）
无夜盘：中金所全部（IF IC IH IM T TF TS TL）、wr、ec。
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime

# 夜盘到次日 01:00（有色金属）
NIGHT_0100 = {"cu", "al", "zn", "pb", "ni", "sn", "ss", "ao", "bc", "ad"}
# 夜盘到次日 02:30（贵金属 + 原油）
NIGHT_0230 = {"au", "ag", "sc"}
# 无夜盘
NO_NIGHT = {"IF", "IC", "IH", "IM", "T", "TF", "TS", "TL", "wr", "ec"}
# 中金所（09:30 开盘）
CFFEX = {"IF", "IC", "IH", "IM", "T", "TF", "TS", "TL"}


_NO_NIGHT_UPPER = {s.upper() for s in NO_NIGHT}


def has_night(symbol: str) -> bool:
    return symbol.upper() not in _NO_NIGHT_UPPER


def in_trading_window(symbols: Iterable[str], now: datetime | None = None) -> bool:
    """是否处于「大概率有行情」的时段（用于避免休市 CTP 重连刷屏）。

    这是**宽窗口**，不处理法定节假日/临时休市：日盘 08:55-15:05，夜盘
    20:55 起按品种延到 23:05 / 次日 01:05 / 02:35。节假日仍会尝试连接，
    但至少不会整夜/整个周末每 10 秒刷 4097。
    """
    now = now or datetime.now()
    # 兼容合约代码（rb2701）与品种代码（rb）
    syms = ["".join(ch for ch in s if not ch.isdigit()) for s in symbols if s]
    minutes = now.hour * 60 + now.minute
    weekday = now.weekday()

    # 商品 + 中金所日盘（宽窗口覆盖集合竞价/收盘后回报）
    if weekday < 5 and 8 * 60 + 55 <= minutes <= 15 * 60 + 5:
        return True

    lower = {s.lower() for s in syms}
    # 23:05 后仍属延长夜盘（有色到 01:00 / 贵金属到 02:30）
    if (
        weekday < 5
        and any(has_night(s) for s in syms)
        and minutes >= 20 * 60 + 55
        and (minutes <= 23 * 60 + 5 or lower & (NIGHT_0100 | NIGHT_0230))
    ):
        return True

    # 凌晨延续：周二~周六（周一 00:00 是周日，无夜盘）
    if weekday in (1, 2, 3, 4, 5):
        if lower & NIGHT_0230 and minutes <= 2 * 60 + 35:
            return True
        if lower & NIGHT_0100 and minutes <= 1 * 60 + 5:
            return True

    return False


def static_has_night(symbol: str) -> bool:
    """静态表判断（数据驱动 has_night 不可用时的兜底）。
    ⚠️ 交易日的取数请勿用日历回退（周一交易日的夜盘在周五晚，自然日 -1 会漏），
    应按 bar 的 21:00 归属规则数据驱动分组（见 market.py list_instruments）。
    """
    return has_night(symbol)
