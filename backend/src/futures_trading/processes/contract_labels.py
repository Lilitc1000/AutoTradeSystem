"""contract 标签一致性门禁（maintenance 的子步骤实现）。

按主力映射修 K 线 ``contract`` 标签：调用
``scripts/data/repair_bar_contract_labels.py --days 7 --apply``，只改 contract 列，
不碰 series/source/OHLCV。脚本非零退出（apply 中途失败或 apply 后仍有 mismatch）
即 FAIL，由 maintenance 跳过 lifecycle/verify，保持 fail-closed。
"""

from __future__ import annotations

import logging
from collections.abc import Callable

# 沿用 maintenance 日志通道，保持既有 `contract_labels=OK/FAIL` 日志可被同一处采集。
logger = logging.getLogger("maintenance")

CONTRACT_LABEL_SCRIPT = "scripts/data/repair_bar_contract_labels.py"
CONTRACT_LABEL_DAYS = 7


def run_gate(runner: Callable[[list[str]], bool]) -> bool:
    """执行 contract 标签修复；返回是否通过（非零退出即 FAIL）。"""
    cmd = [
        "python3",
        CONTRACT_LABEL_SCRIPT,
        "--days",
        str(CONTRACT_LABEL_DAYS),
        "--apply",
    ]
    if not runner(cmd):
        logger.error(
            "contract_labels=FAIL（修复脚本非零退出：apply 后仍有 mismatch 或执行失败）"
            "——跳过 lifecycle/verify"
        )
        return False
    logger.info(
        "contract_labels=OK（最近 %d 天 contract 标签与主力映射一致）",
        CONTRACT_LABEL_DAYS,
    )
    return True
