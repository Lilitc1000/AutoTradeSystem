"""maintenance：容器内置定时维护（compose 服务，随容器自愈重启）。

每日 16:30 先用交易日历判定当天是否交易日：
- **非交易日**（周末/法定节假日）整条维护跳过，仅记录 `skipped_non_trading_day`，
  不 pause/resume、不补缺、不校验（避免无数据的假失败与空跑）；
- 交易日执行：pause tq_stream（释放 TQSDK 订阅配额）→
  `scripts/data/backfill.py --with-secondary` 补缺（day/1m + 次主连 L7 的 1m）→ resume；
  → `verify_data.py --future-only` 门禁：补缺后发现未来日期/占位日立即 FAIL，
  **跳过**后续 build_intervals/lifecycle（防止在异常数据上继续聚合/清理）；
  → `build_intervals.py` 本地派生大周期 → `lifecycle.py` min1 清理 →
  `verify_data.py --cross`。任一步失败都记 ERROR，汇总日志明确每步 OK/FAIL。

交易日历不可用（无缓存且刷新失败/日期越界）时 fail-closed：记 ERROR 并跳过当天维护，
不猜“是否交易日”。替代 WorkBuddy 侧定时任务——容器重启自愈（restart: unless-stopped）。

执行时刻默认每日 16:30，可用环境变量 `ATS_MAINTENANCE_RUN_AT`（HH:MM）临时覆盖，
便于 ops 验证/补跑；非法值 fail-closed（启动即失败），不静默回退默认时刻。

换月映射（`data/main_contract_history.json` / `data/roll_events.json`）**不由本进程刷新**，
不存在“每日 16:30 自动刷新主力合约映射”这一步（F-94）：
- 责任方：owner=ops，按外部 SOP 手工维护（见 `docs/agents/ops.md`「换月映射维护」）；
- 触发时机：合约换月、映射过期（历史映射最新日期落后于当前交易日）、
  回测出现换月异常（`roll_mapping_exceptions` 或未验证换月事件）；
- 执行前备份 `data/main_contract_history.json` 与 `data/roll_events.json`
  （按 ops.md「备份与恢复」门禁，失败可回滚）；
- 命令（backend 目录；fetch 需 TQ_USER/TQ_PASS）：
  `PYTHONPATH=src python3 scripts/data/fetch_contract_map.py --days 800`
  `PYTHONPATH=src python3 scripts/data/build_roll_events.py`
  （build 依赖 TDX L7/L8，默认 `--src /mnt/d/ds/minline`）
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from futures_trading.common.trading_calendar import (  # noqa: E402
    TradingCalendarError,
    is_trading_day,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [maintenance] %(message)s")
logger = logging.getLogger("maintenance")

DEFAULT_RUN_AT = (16, 30)  # 每日 16:30
RUN_AT_ENV = "ATS_MAINTENANCE_RUN_AT"
_RUN_AT_PATTERN = re.compile(r"^(\d{1,2}):(\d{2})$")
FETCH_INTERVALS = "1m,3m,5m,day"  # 细周期优先（限流砍后段时 1m/3m 已拿到最新）
# 15m/30m/60m/4h 由本地 5m 聚合生成（数学等价，已交叉验证），1m/3m 由实时落盘积累


def _configured_run_at() -> tuple[int, int]:
    """读取执行时刻：未设置用默认 16:30；非法值抛 ValueError（fail-closed）。

    非法值不回退默认：ops 临时改了环境变量却按 16:30 执行会造成“已模拟”的
    错觉，宁可启动失败让编排器/日志立即暴露。
    """
    raw = os.getenv(RUN_AT_ENV, "").strip()
    if not raw:
        return DEFAULT_RUN_AT
    match = _RUN_AT_PATTERN.match(raw)
    if not match:
        raise ValueError(f"{RUN_AT_ENV}={raw!r} 非法（格式应为 HH:MM）")
    hour, minute = int(match.group(1)), int(match.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"{RUN_AT_ENV}={raw!r} 越界（HH 00-23、MM 00-59）")
    return hour, minute


def _seconds_until_next_run(
    run_at: tuple[int, int] = DEFAULT_RUN_AT, now: datetime | None = None
) -> float:
    # 容器 TZ=Asia/Shanghai（见 PROJECT.md），本地时间即北京时间——
    # 直接用 datetime.now()，勿再自行 tz 转换（会重复 +8）
    moment = now or datetime.now()
    target = moment.replace(hour=run_at[0], minute=run_at[1], second=0, microsecond=0)
    if moment >= target:
        target += timedelta(days=1)
    return (target - moment).total_seconds()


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


def _log_summary(results: dict[str, bool]) -> None:
    summary = " / ".join(f"{name}={'OK' if ok else 'FAIL'}" for name, ok in results.items())
    if all(results.values()):
        logger.info("每日维护完成（%s）", summary)
    else:
        logger.error("每日维护失败（%s）", summary)


def daily_maintenance(
    runner: Callable[[list[str]], bool] = _run,
    control: Callable[[str], None] = _publish_control,
    today: date | None = None,
) -> bool:
    """执行一次每日维护；runner/control/today 可注入以便单测替换。

    非交易日返回 True（无需维护，不算失败）；交易日历不可用返回 False（fail-closed）。
    """
    day = today or datetime.now().date()
    try:
        trading_day = is_trading_day(day)
    except TradingCalendarError as exc:
        logger.error("交易日历不可用，跳过维护（fail-closed）：%s", exc)
        return False
    if not trading_day:
        logger.info("skipped_non_trading_day date=%s：非交易日，跳过整条维护", day)
        return True

    results: dict[str, bool] = {}
    # 1) 暂停 tq_stream（释放 TQSDK 订阅配额——实测其常驻订阅是限流主因）
    control("pause")
    try:
        # 2) 补缺导入（只拉没到最新的品种/周期——实时落盘已保证大部分数据，
        #    不重复拉取最新的，请求量减 78%+，避开限流）
        results["backfill"] = runner(["python3", "scripts/data/backfill.py", "--with-secondary"])
    finally:
        # 3) 无论补缺成功与否都恢复实时推送
        control("resume")
    if not results["backfill"]:
        logger.error("补缺失败——暂停 build_intervals/lifecycle，避免在异常数据上继续派生/清理")
        _log_summary(results)
        return False
    # 4) 未来日期门禁：补缺写入了未来日期/占位日时不得继续聚合（F-90）
    results["future"] = runner(["python3", "scripts/data/verify_data.py", "--future-only"])
    if not results["future"]:
        logger.error("补缺后发现未来日期/占位日——暂停 build_intervals/lifecycle")
        _log_summary(results)
        return False
    # 5) 大周期由 5m 本地聚合（15m/30m/60m/4h）
    results["build"] = runner(["python3", "scripts/data/build_intervals.py"])
    # 6) min1 生命周期清理（不清理 1m 主历史）
    results["lifecycle"] = runner(
        ["python3", "scripts/data/lifecycle.py", "--interval", "min1", "--days", "7", "--apply"]
    )
    # 7) 数据质量自动校验（不依赖人工复查——问题清单进日志）
    results["verify"] = runner(["python3", "scripts/data/verify_data.py", "--cross"])
    _log_summary(results)
    return all(results.values())


def main() -> int:
    try:
        run_at = _configured_run_at()
    except ValueError as exc:
        logger.error("维护时刻配置非法，拒绝启动（fail-closed）：%s", exc)
        return 2
    logger.info(
        "maintenance 启动：每日 %02d:%02d 执行补缺导入 + 生命周期清理（%s）",
        run_at[0],
        run_at[1],
        f"来源 {RUN_AT_ENV}" if os.getenv(RUN_AT_ENV) else "默认时刻",
    )
    while True:
        wait = _seconds_until_next_run(run_at)
        logger.info("距下次执行 %.1f 小时（%02d:%02d）", wait / 3600, run_at[0], run_at[1])
        time.sleep(wait)
        try:
            daily_maintenance()
        except Exception as exc:  # noqa: BLE001 单日失败不退出进程（明天再试）
            logger.error("每日维护异常: %s", exc)


if __name__ == "__main__":
    sys.exit(main())
