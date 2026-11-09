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

换月映射自动刷新（F-94，云上自动化）：核心维护全部成功后，按条件调用
`scripts/data/refresh_roll_data.py`，触发条件：
- 每周一次（周一）；
- 或映射最新日期落后当前自然日超过 `ROLL_MAP_MAX_LAG_DAYS`（3）天；
- 或映射文件缺失/不可读。
环境变量 `ATS_AUTO_ROLL_MAP=0`（false/no/off）可禁用，默认启用。
刷新编排内部依次为：TQ 主力映射（需刷新且有 `TQ_USER`/`TQ_PASS` 时）→
ExHq API 增量换月事件（`roll_events.json`）→ tqsdk 校验（有凭证时）生成/更新
`roll_events_validated.json`。失败语义：子步骤失败只保留旧文件、绝不删空或半成品
覆盖（validate 失败会恢复调用前的 validated 内容）；刷新失败只记 ERROR
（`roll_map=FAIL`），不改变核心维护结果。日志通过 `--status-json` 透传编排的真实
子步骤状态 `roll_map=... roll_events=... validate=...`（含 `roll_events_skipped`），
不再仅凭退出码把内部 SKIP 记成 OK。TQ 凭证只从环境继承，本进程不读取、不打印凭证值。
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from futures_trading.common.trading_calendar import (  # noqa: E402
    TradingCalendarError,
    is_trading_day,
)
from futures_trading.trading.infrastructure.parquet_store import DATA_ROOT  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s [maintenance] %(message)s")
logger = logging.getLogger("maintenance")

DEFAULT_RUN_AT = (16, 30)  # 每日 16:30
RUN_AT_ENV = "ATS_MAINTENANCE_RUN_AT"
_RUN_AT_PATTERN = re.compile(r"^(\d{1,2}):(\d{2})$")
FETCH_INTERVALS = "1m,3m,5m,day"  # 细周期优先（限流砍后段时 1m/3m 已拿到最新）
# 15m/30m/60m/4h 由本地 5m 聚合生成（数学等价，已交叉验证），1m/3m 由实时落盘积累
ROLL_MAP_ENV = "ATS_AUTO_ROLL_MAP"
ROLL_MAP_SCRIPT = "scripts/data/refresh_roll_data.py"
ROLL_MAP_PATH = DATA_ROOT / "main_contract_history.json"
ROLL_MAP_MAX_LAG_DAYS = 3
ROLL_MAP_WEEKDAY = 0  # 周一


def _env_switch(name: str) -> bool:
    """解析布尔环境开关：0/false/no/off 视为关闭，未设置视为启用。"""
    return os.getenv(name, "").strip().lower() not in {"0", "false", "no", "off"}


def _map_latest_day(path: Path) -> date | None:
    """读取映射中最新日期；缺失/损坏返回 None。"""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict):
        return None
    latest: date | None = None
    for rows in raw.values():
        if not isinstance(rows, dict):
            continue
        for day in rows:
            try:
                parsed = date.fromisoformat(str(day)[:10])
            except ValueError:
                continue
            if latest is None or parsed > latest:
                latest = parsed
    return latest


def should_refresh_roll_map(today: date, map_path: Path | None = None) -> tuple[bool, str]:
    """是否刷新换月映射及原因（env 开关、每周一次、映射落后 >N 天）。"""
    if not _env_switch(ROLL_MAP_ENV):
        return False, "disabled"
    path = map_path or ROLL_MAP_PATH
    latest = _map_latest_day(path)
    if latest is None:
        return True, "missing_or_unreadable"
    lag = (today - latest).days
    if today.weekday() == ROLL_MAP_WEEKDAY:
        return True, f"weekly lag={lag}d"
    if lag > ROLL_MAP_MAX_LAG_DAYS:
        return True, f"lag={lag}d>max={ROLL_MAP_MAX_LAG_DAYS}d"
    return False, f"fresh lag={lag}d"


def _read_refresh_status(path: Path) -> dict[str, object]:
    """读取 refresh_roll_data 的状态 JSON；缺失/损坏返回空（回退退出码）。"""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _refresh_roll_map(runner: Callable[[list[str]], bool], today: date) -> None:
    """核心维护成功后执行映射刷新；失败只记 ERROR，不影响核心结果。

    refresh_roll_data.py 内部继续执行 ExHq 增量与 validate；无凭证/校验失败时
    编排自身保留旧 `roll_events.json`/`roll_events_validated.json`。仅凭退出码会
    把内部 `roll_map=SKIP`（如周一但映射仅落后 3 天）误报成 OK，因此通过
    `--status-json` 读取并透传各子步骤真实状态。本进程不读取 TQ 凭证。
    """
    need, reason = should_refresh_roll_map(today)
    if not need:
        logger.info("roll_map=SKIP（%s）", reason)
        return
    fd, name = tempfile.mkstemp(prefix="roll_refresh_", suffix=".json")
    os.close(fd)
    status_path = Path(name)
    status_path.unlink(missing_ok=True)
    status: dict[str, object] = {}
    try:
        ok = runner(["python3", ROLL_MAP_SCRIPT, "--status-json", str(status_path)])
        status = _read_refresh_status(status_path)
    finally:
        status_path.unlink(missing_ok=True)

    if not ok:
        logger.error("roll_map=FAIL（%s）——保留旧映射，核心维护结果不受影响", reason)
        return
    if not status:
        logger.info("roll_map=OK（%s）", reason)
        return
    parts = [
        f"{name}={status[name]}"
        for name in ("roll_map", "roll_events", "validate")
        if name in status
    ]
    skipped = status.get("roll_events_skipped", 0)
    if isinstance(skipped, int) and skipped:
        parts.append(f"roll_events_skipped={skipped}")
    summary = " ".join(parts) or "roll_map=OK"
    if "FAIL" in {str(status.get(key)) for key in ("roll_map", "roll_events", "validate")}:
        logger.error("%s（%s）——保留旧文件，核心维护结果不受影响", summary, reason)
    else:
        logger.info("%s（%s）", summary, reason)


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
        logger.info("roll_map=SKIP（核心维护未执行）")
        return False
    if not trading_day:
        logger.info("skipped_non_trading_day date=%s：非交易日，跳过整条维护", day)
        logger.info("roll_map=SKIP（非交易日）")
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
        logger.info("roll_map=SKIP（核心维护已中止）")
        return False
    # 4) 未来日期门禁：补缺写入了未来日期/占位日时不得继续聚合（F-90）
    results["future"] = runner(["python3", "scripts/data/verify_data.py", "--future-only"])
    if not results["future"]:
        logger.error("补缺后发现未来日期/占位日——暂停 build_intervals/lifecycle")
        _log_summary(results)
        logger.info("roll_map=SKIP（核心维护已中止）")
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
    core_ok = all(results.values())
    # 8) 换月映射自动刷新（F-94）：只在核心维护成功后执行；失败不影响核心结果
    if core_ok:
        _refresh_roll_map(runner, day)
    else:
        logger.info("roll_map=SKIP（核心维护失败，保留旧映射）")
    return core_ok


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
