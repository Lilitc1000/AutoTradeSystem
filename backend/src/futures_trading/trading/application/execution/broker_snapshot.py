"""柜台持仓快照读取入口（execution 域公开兼容入口）。

实现已下沉 kernel ``common.broker_snapshot``（G-08-C）：account 运行态与切换
预检需要读取同一份 Redis 快照，而 account 不得向上依赖 execution。本模块保留
原导入路径供 router / processes / 测试使用，函数与常量原样 re-export。
"""

from __future__ import annotations

from ....common.broker_snapshot import (
    BROKER_SNAPSHOT_CORRUPT,
    BROKER_SNAPSHOT_FUTURE_TOLERANCE_SECONDS,
    BROKER_SNAPSHOT_MAX_AGE_SECONDS,
    BROKER_SNAPSHOT_REDIS_UNAVAILABLE,
    read_broker_position_snapshot,
    snapshot_is_fresh,
)

__all__ = [
    "BROKER_SNAPSHOT_CORRUPT",
    "BROKER_SNAPSHOT_FUTURE_TOLERANCE_SECONDS",
    "BROKER_SNAPSHOT_MAX_AGE_SECONDS",
    "BROKER_SNAPSHOT_REDIS_UNAVAILABLE",
    "read_broker_position_snapshot",
    "snapshot_is_fresh",
]
