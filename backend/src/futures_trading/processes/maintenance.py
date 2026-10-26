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
FETCH_INTERVALS = "1m,3m,5m,day"  # 细周期优先（限流砍后段时 1m/3m 已拿到最新）
# 15m/30m/60m/4h 由本地 5m 聚合生成（数学等价，已交叉验证），1m/3m 由实时落盘积累


def _seconds_until_next_run() -> float:
    # 按**北京时间**计算（容器时区为 UTC——直接用 datetime.now() 会把
    # 16:30 算成北京凌晨 00:30，与预期不符）
    from zoneinfo import ZoneInfo

    now = datetime.now(ZoneInfo("Asia/Shanghai"))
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


def _publish_control(action: str) -> None:
    """发布 tq_stream 控制信号（pause/resume——释放/恢复 TQSDK 订阅配额）。"""
    try:
        import redis

        from futures_trading.common.settings import settings

        r = redis.from_url(settings.redis_url, decode_responses=True)
        r.publish(f"{settings.redis_key_prefix}:maintenance:control", action)
        r.close()
    except Exception as exc:  # noqa: BLE001 信号失败不阻断维护
        logger.warning("控制信号发送失败（%s）：%s", action, exc)


def daily_maintenance() -> None:
    # 1) 暂停 tq_stream（释放 TQSDK 订阅配额——实测其常驻订阅是限流主因）
    _publish_control("pause")
    # 2) 补缺导入（只拉没到最新的品种/周期——实时落盘已保证大部分数据，
    #    不重复拉取最新的，请求量减 78%+，避开限流）
    ok1 = _run(["python3", "scripts/backfill.py"])
    # 3) 恢复 tq_stream 实时推送
    _publish_control("resume")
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
