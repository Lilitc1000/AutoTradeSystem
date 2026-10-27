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

# 夜盘到次日 01:00（有色金属）
NIGHT_0100 = {"cu", "al", "zn", "pb", "ni", "sn", "ss", "ao", "bc", "ad"}
# 夜盘到次日 02:30（贵金属 + 原油）
NIGHT_0230 = {"au", "ag", "sc"}
# 无夜盘
NO_NIGHT = {"IF", "IC", "IH", "IM", "T", "TF", "TS", "TL", "wr", "ec"}
# 中金所（09:30 开盘）
CFFEX = {"IF", "IC", "IH", "IM", "T", "TF", "TS", "TL"}


def has_night(symbol: str) -> bool:
    return symbol not in NO_NIGHT


def static_has_night(symbol: str) -> bool:
    """静态表判断（数据驱动 has_night 不可用时的兜底）。
    ⚠️ 交易日的取数请勿用日历回退（周一交易日的夜盘在周五晚，自然日 -1 会漏），
    应按 bar 的 21:00 归属规则数据驱动分组（见 market.py list_instruments）。
    """
    return has_night(symbol)
