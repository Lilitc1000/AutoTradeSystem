"""series 修复门禁（maintenance 的子步骤实现）。

补 K 线 ``series``（实际价格来源序列）的空值：调用
``scripts/data/repair_bar_series.py --days 7 --apply``，只把有证据的行
（``source`` 已知且 ``contract`` 非空）填成 ``series=contract``，不改
OHLCV/contract/source；``legacy``/无 contract 的空 series 是有证据缺口，
脚本按约定跳过且不算失败。

脚本非零退出（apply 中途失败，或 apply 后仍有“来源已知 + contract 非空 +
series 空”的行）即 FAIL，由 maintenance 跳过 integrity/lifecycle/verify，
保持 fail-closed。位置在 contract_labels 之后、integrity 之前：先保证标签
两列都可追溯，再做末根/末桶与内容一致性检查。
"""

from __future__ import annotations

import logging
from collections.abc import Callable

# 沿用 maintenance 日志通道，保持既有 `series=OK/FAIL` 日志可被同一处采集。
logger = logging.getLogger("maintenance")

BAR_SERIES_SCRIPT = "scripts/data/repair_bar_series.py"
BAR_SERIES_DAYS = 7


def run_gate(runner: Callable[[list[str]], bool]) -> bool:
    """执行 series 修复；返回是否通过（非零退出即 FAIL）。"""
    cmd = [
        "python3",
        BAR_SERIES_SCRIPT,
        "--days",
        str(BAR_SERIES_DAYS),
        "--apply",
    ]
    if not runner(cmd):
        logger.error(
            "series=FAIL（修复脚本非零退出：apply 失败，或 apply 后仍有来源已知、"
            "contract 非空但 series 为空的行）——跳过 lifecycle/verify；"
            "blocked/明细见子进程 stderr"
        )
        return False
    logger.info(
        "series=OK（最近 %d 天空 series 已按来源证据补为 contract；"
        "legacy/无 contract 历史行按约定保留）",
        BAR_SERIES_DAYS,
    )
    return True
