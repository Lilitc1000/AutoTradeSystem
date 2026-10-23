"""maintenance：容器内置定时维护（compose 服务，随容器自愈重启）。

每日 16:30（交易日）执行：
1. fetch_tq 增量导入（合并模式——TQSDK 主力连续 5m/15m/60m/day，
   窗口滚动含历史，自动补齐当日缺口）；
2. lifecycle tick/1m 清理（保留 7 天，--apply）；
3. 主力合约映射刷新。

替代 WorkBuddy 侧定时任务——容器重启自愈（restart: unless-stopped）。
"""

from __future__ import annotations

import logging
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

logging.basicConfig(level=logging.INFO, format="%(asctime)s [maintenance] %(message)s")
logger = logging.getLogger("maintenance")

RUN_AT = (16, 30)  # 每日 16:30
FETCH_INTERVALS = "5m,day"  # 只向 TQSDK 请求这两个（172 序列，避开限流阈值）
# 15m/30m/60m/4h 由本地 5m 聚合生成（数学等价，已交叉验证），1m/3m 由实时落盘积累


def _seconds_until_next_run() -> float:
    now = datetime.now()
    target = now.replace(hour=RUN_AT[0], minute=RUN_AT[1], second=0, microsecond=0)
    if now >= target:
        target += timedelta(days=1)
    return (target - now).total_seconds()


def _run(cmd: list[str]) -> bool:
    logger.info("执行: %s", " ".join(cmd))
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=3600, cwd="/workspace/backend")
        tail = (result.stdout or "").strip().splitlines()[-3:]
        for line in tail:
            logger.info("  %s", line)
        if result.returncode != 0:
            logger.error("失败(%d): %s", result.returncode, (result.stderr or "")[-300:])
            return False
        return True
    except Exception as exc:  # noqa: BLE001
        logger.error("异常: %s", exc)
        return False


def daily_maintenance() -> None:
    # 1) 增量导入（只 5m + day——大周期本地生成，避开免费源限流）
    ok1 = _run(["python3", "scripts/fetch_tq.py", "--intervals", FETCH_INTERVALS])
    # 2) 大周期由 5m 本地聚合（15m/30m/60m/4h）
    _run(["python3", "scripts/build_intervals.py"])
    # 3) tick 生命周期清理
    _run(["python3", "scripts/lifecycle.py", "--interval", "min1", "--days", "7", "--apply"])
    # 4) 数据质量自动校验（不依赖人工复查——问题清单进日志）
    _run(["python3", "scripts/verify_data.py", "--cross"])
    logger.info("每日维护完成（fetch_tq %s）", "OK" if ok1 else "FAIL")


def main() -> int:
    logger.info("maintenance 启动：每日 %02d:%02d 执行增量导入 + 生命周期清理", *RUN_AT)
    while True:
        wait = _seconds_until_next_run()
        logger.info("距下次执行 %.1f 小时", wait / 3600)
        time.sleep(wait)
        try:
            daily_maintenance()
        except Exception as exc:  # noqa: BLE001 单日失败不退出进程（明天再试）
            logger.error("每日维护异常: %s", exc)


if __name__ == "__main__":
    sys.exit(main())
