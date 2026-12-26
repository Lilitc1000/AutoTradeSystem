"""自动跟踪名单的“单实例最大订阅品种数”配额上限。

配额来自用户配额 ``max_symbols_per_instance``（前端用户管理页可配置）。自动名单
按严格评估的成交额排名（``total_turnover_yuan`` 降序、同额 symbol 升序）截取前 N 个；
快照仍保存全部符合条件的候选，配额只在读取/物化生效名单时裁剪，因此快照保持
``(policy_hash, as_of)`` 共享与不可变，不因某个用户的配额不同而改变历史事实。

- ``None`` 表示无上限（内部系统或迁移/回退路径）；
- ``0`` 表示配额不允许任何品种，生效名单为空；
- 上限调用方（预览/回测/实盘）在各自入口传入，避免 resolver 依赖用户配额。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from ...account import get_quota


async def auto_member_limit(owner_id: int | None) -> int | None:
    """读取用户当前的单实例订阅品种数上限；无 owner 的内部策略不设上限。"""
    if owner_id is None:
        return None
    quota = await get_quota(int(owner_id))
    return max(0, int(quota.get("max_symbols_per_instance", 0)))


def limit_member_dicts(
    members: Sequence[Mapping[str, Any]],
    limit: int | None,
) -> list[dict[str, Any]]:
    """按已排序的成员列表截取前 limit 个（不重排、不改写快照）。"""
    rows = [dict(item) for item in members]
    if limit is None:
        return rows
    return rows[: max(0, int(limit))]


def limit_member_symbols(
    members: Sequence[Mapping[str, Any]],
    limit: int | None,
) -> list[str]:
    """从已排序成员摘要中取前 limit 个 symbol（保持排名顺序）。"""
    result: list[str] = []
    for item in limit_member_dicts(members, limit):
        symbol = item.get("symbol")
        if isinstance(symbol, str) and symbol and symbol not in result:
            result.append(symbol)
    return result


__all__ = ["auto_member_limit", "limit_member_dicts", "limit_member_symbols"]
