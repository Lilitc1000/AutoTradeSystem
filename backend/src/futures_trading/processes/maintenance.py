"""maintenance：容器内置定时维护（compose 服务，随容器自愈重启）。

每日 16:30 先用交易日历判定当天是否交易日：
- **非交易日**（周末/法定节假日）整条维护跳过，仅记录 `skipped_non_trading_day`，
  不 pause/resume、不补缺、不校验（避免无数据的假失败与空跑）；
- 交易日执行：pause tq_stream（释放 TQSDK 订阅配额）→
  `scripts/data/backfill.py --with-secondary` 补缺（day/1m + 次主连 L7 的 1m）→
  `scripts/data/sync_contract_master.py` 同步 TQ 合约主数据（默认启用，
  `ATS_AUTO_CONTRACT_MASTER=0` 可关闭；失败只告警、保留旧主数据、不阻断后续步骤）→ resume；
  → `verify_data.py --future-only` 门禁：补缺后发现未来日期/占位日立即 FAIL，
  **跳过**后续 build_intervals/lifecycle（防止在异常数据上继续聚合/清理）；
   → `finalize_last_bar.py` 一次无状态末根补拉（backfill 之后、build 之前：
   只补本地缺的 session 末根 1m，附 `source=tq`；有失败时 CLI 非零退出并记
   WARNING，但不阻断 build，仍缺失的末根由完整性门禁暴露）→
   `build_intervals.py` 由 1m 本地派生全部分钟周期（3m/5m/15m/30m/60m/4h
   按 session 边界聚合，与实时 `MultiIntervalAggregator` 同口径）→
   **迟到 1m 派生修复**（读取 tq_stream 写入的 `md:derived_dirty:{symbol}`，
   逐 symbol 获取跨进程锁后只对拿锁成功的受影响品种调用
   `build_intervals.py --symbols ... --replace-start <最早 late_ts 日>`，
   不整库重建；锁被
   repair_worker 占用则本轮延后）→ **contract 标签一致性门禁**（只修 contract，
   失败即 FAIL）→ **series 修复门禁**（只把来源已知且 contract 非空的空 series
   补成 contract；legacy/无 contract 历史空值跳过，source 已知仍空即 FAIL）→
   **末根/末桶完整性门禁**（1m 末根与 3m/5m/15m/30m/60m/4h 最后桶
   缺失即 FAIL，跳过 lifecycle/verify）→ **可追溯性门禁**（series/contract
   非空）→ **派生内容一致性门禁**（今日最后桶的派生 OHLCV 与 1m 聚合比较，
   价格容差 0.01；不一致同样跳过 lifecycle/verify）→ 全部内容门禁通过后
   才按本轮 entry 快照 compare-and-delete 清理修复成功品种的 dirty entry
   （保留期间 tq_stream 新写入），失败则保留待下次重试 → `lifecycle.py`
   min1 清理 → `verify_data.py --cross`。任一步失败都记 ERROR，汇总日志明确
   每步 OK/FAIL。末根门禁位于 backfill 的 resume 之后，不影响实时推送恢复。

交易日历不可用（无缓存且刷新失败/日期越界）时 fail-closed：记 ERROR 并跳过当天维护，
不猜“是否交易日”。替代 WorkBuddy 侧定时任务——容器重启自愈（restart: unless-stopped）。

执行时刻默认每日 16:30，可用环境变量 `ATS_MAINTENANCE_RUN_AT`（HH:MM）临时覆盖，
便于 ops 验证/补跑；非法值 fail-closed（启动即失败），不静默回退默认时刻。

**收盘后短窗口重试**（复用本进程调度，不新增容器）：收盘时点（11:30/15:00/15:15/
23:00/01:00/02:30）后 `+30s` 首次执行 `finalize_last_bar.py`，失败/仍有缺失再按
`+2/5/10/20/30` 分钟重试，成功或无目标即停；窗口（收盘 +30 分钟或下一收盘时点）结束
停止。无状态、不写 Redis pending；进程重启后从下一收盘时点重排。16:30 内 finalize 兜底。

**收盘窗口交易日判定**（与 `finalize_last_bar` 的 session anchor 同口径）：11:30/15:00/
15:15/23:00 的 session 属于当天，要求当天是交易日；01:00/02:30 是前一日 21:00 夜盘的
延续，anchor 为前一自然日（周五夜盘 → 周六 02:30 有效，周日 02:30 无夜盘跳过）。非交易日
或日历不可用时调度层记 `close_retry=SKIP（...）` 并 `continue`，**不 sleep 到窗口内、不建
TQ、不执行补拉**（避免周末/节假日空转与无目标的 TQ 连接）。

换月映射自动刷新（F-94，云上自动化）：映射刷新**前置于 build/contract_labels/
consistency**——在 backfill 与 future 门禁通过后立即调用
`scripts/data/refresh_roll_data.py`，保证后续 contract 标签用当天新映射修复：
- 映射最新日期 < 当前交易日即刷新（每个交易日 16:30 都刷新到当天）；
- 或映射文件缺失/不可读（立即刷新）。
环境变量 `ATS_AUTO_ROLL_MAP=0`（false/no/off）可禁用，默认启用。
刷新编排内部依次为：TQ 主力映射（需刷新且有 `TQ_USER`/`TQ_PASS` 时）→
TQ 具体合约日线 open 增量换月事件（`roll_events.json`）→ tqsdk 校验（有凭证时）生成/更新
`roll_events_validated.json`。失败语义：子步骤失败只保留旧文件、绝不删空或半成品
覆盖（validate 失败或本次新增/变更事件仍有未验证时恢复调用前的 validated 内容）。
刷新失败或 `roll_validate=FAIL` 时记 ERROR 并 **fail-closed 跳过 contract_labels /
integrity / lifecycle / verify 与换月检测**，避免用旧映射修标签/判定；build 与
dirty repair 不依赖映射，仍先执行。日志通过 `--status-json` 透传编排的真实
子步骤状态 `roll_map=... roll_events=... validate=... roll_validate=...`
（含 `roll_events_skipped`/`validate_unverified`），不再仅凭退出码把内部 SKIP
记成 OK。TQ 凭证只从环境继承，本进程不读取、不打印凭证值。

换月检测：核心维护成功且映射刷新完成后调用
``trading.application.roll.run_detection``（每日 16:30，不新增轮询）。
只读 validated 事件并生成 ``WAITING_EXEC_BAR``/``MANUAL_REQUIRED`` 计划，
**不发任何订单**；刷新失败/映射硬门禁失败时维护提前返回，不判定。
``verify_data.py --cross`` 失败（含单品种 day 缺口）仍作为维护 FAIL 返回，
但不再阻断 roll_detect（换月判定与数据质量校验解耦）；映射刷新/validated
不可用仍 fail-closed 不判定。检测异常不影响核心维护结果（写 P1
``ROLL_DETECTION_FAILED`` + 日志）。
"""

from __future__ import annotations

import asyncio
import contextlib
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
from datetime import time as time_of_day
from pathlib import Path
from typing import Any

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from futures_trading.common.instrument_registry import (
    NO_SOURCE_SYMBOLS,
    known_symbols,
)
from futures_trading.common.trading_calendar import (
    TradingCalendarError,
    is_trading_day,
    previous_trading_day,
)
from futures_trading.processes import (
    bar_series,
    contract_labels,
    derived_consistency,
    derived_repair,
)
from futures_trading.trading.application.strategy.universe.marker import write_maintenance_marker
from futures_trading.trading.infrastructure.market_data.bar_aggregation import (
    bucket_start,
    expected_minutes,
)
from futures_trading.trading.infrastructure.market_data.parquet_store import (
    DATA_ROOT,
    load_bars_df,
)
from futures_trading.trading.infrastructure.trading_sessions import (
    static_sessions,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [maintenance] %(message)s")
logger = logging.getLogger("maintenance")

DEFAULT_RUN_AT = (16, 30)  # 每日 16:30
RUN_AT_ENV = "ATS_MAINTENANCE_RUN_AT"
FINALIZE_COMMAND = ["python3", "scripts/data/finalize_last_bar.py"]
TQ_DAY_FALLBACK_COMMAND = ["python3", "scripts/data/backfill.py", "--tq-day-fallback-only", "--target-day"]
# 最近 TQ 窗口修补（可选，compose 维护服务置 ATS_TQ_RECENT_REPAIR=1）：backfill/ExHq 后
# 若最近交易日窗口仍有 tick/tdx/legacy/缺 source 行，用 TQ Kline 覆盖并重建派生；
# --only-non-tq 在纯 TQ 时零 TQ 拉取；失败只告警不阻断 build（本地数据保留，下次重试）。
TQ_RECENT_REPAIR_ENV = "ATS_TQ_RECENT_REPAIR"
TQ_RECENT_REPAIR_COMMAND = ["python3", "scripts/data/repair_tq_recent.py", "--only-non-tq", "--start-day"]
# 收盘后短窗口重试：11:30/15:00/15:15/23:00/01:00/02:30；+30s 首枪，失败按 2/5/10/20/30 分钟重试。
CLOSE_RETRY_TIMES: tuple[tuple[int, int], ...] = ((11, 30), (15, 0), (15, 15), (23, 0), (1, 0), (2, 30))
# 跨零点夜盘的收盘窗口：01:00/02:30 的 session anchor 是前一自然日（周五夜盘 → 周六 02:30）。
OVERNIGHT_CLOSE_TIMES: frozenset[tuple[int, int]] = frozenset({(1, 0), (2, 30)})
CLOSE_RETRY_OFFSETS = tuple(timedelta(seconds=s) for s in (30, 120, 300, 600, 1200, 1800))
_RUN_AT_PATTERN = re.compile(r"^(\d{1,2}):(\d{2})$")
FETCH_INTERVALS = "1m,3m,5m,day"  # 细周期优先（限流砍后段时 1m/3m 已拿到最新）
# 3m/5m/15m/30m/60m/4h 由本地 1m 聚合生成（按 session 边界与实时一致），
# 1m/3m 由实时落盘 + backfill 积累
# 末根/末桶完整性门禁（backfill + build 之后）：覆盖 build_intervals 产出的
# **全部**分钟周期。day 不在门禁内——day 由 backfill 的真实日线提供，
# 16:30 运行时当日日线尚未落盘（不能按 1m 聚合冒充日线）。
# 派生周期定义与修复服务共用一份，避免 maintenance 与 repair_worker 漂移。
INTEGRITY_INTERVALS = derived_consistency.DERIVED_INTERVALS
# 可追溯性门禁：与完整性门禁同口径覆盖 1m + 全部分钟派生周期。只要求
# **最新交易日有数据的**品种/周期 series 与 contract 非空；day 不在此列
# （16:30 当日日线尚未落盘，且 day 由 backfill 提供，不由 build 派生）。
TRACEABILITY_INTERVALS = ("1m", *INTEGRITY_INTERVALS)
# 一致性完整问题清单落盘目录（日志可截断，报告不可截断）。
DERIVED_CONSISTENCY_REPORT_DIR = DATA_ROOT / "acceptance" / "20261211" / "derived-consistency"
ROLL_MAP_ENV = "ATS_AUTO_ROLL_MAP"
ROLL_MAP_SCRIPT = "scripts/data/refresh_roll_data.py"
ROLL_MAP_PATH = DATA_ROOT / "main_contract_history.json"
# 每交易日 16:30 在 tq_stream 暂停窗口内同步 TQ 合约主数据（默认启用）。
CONTRACT_MASTER_SYNC_ENV = "ATS_AUTO_CONTRACT_MASTER"
CONTRACT_MASTER_SYNC_COMMAND = ["python3", "scripts/data/sync_contract_master.py", "--batch-size", "100"]
# TQ 同步只读合约/行情信息，正常约 15s；独立 180s 上限避免 TQ 挂起把 tq_stream
# 的暂停窗口拖到既有命令的 3600s，超时只告警并保留旧主数据。
CONTRACT_MASTER_SYNC_TIMEOUT_SECONDS = 180.0
# 历史 TDX 推断换月保留到 2026-12-09（TQ 1m 从 2026-12-10 起覆盖全 86 品种）；2026-12-10 起用 TQ mainmap 维护近期。
ROLL_HISTORY_CUTOVER = "2026-12-10"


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


def should_refresh_roll_map(
    today: date,
    map_path: Path | None = None,
    *,
    trading_day: date | None = None,
) -> tuple[bool, str]:
    """是否刷新换月映射及原因。

    ``trading_day`` 是当前交易日（maintenance 已用交易日历判定）；未传时按
    ``today`` 处理。映射最新日期 < 当前交易日即刷新，保证每个交易日 16:30
    都拿到当天映射；周末/节假日由调用方传入最近交易日，函数本身不猜日历。
    缺失/损坏立即刷新。
    """
    if not _env_switch(ROLL_MAP_ENV):
        return False, "disabled"
    path = map_path or ROLL_MAP_PATH
    latest = _map_latest_day(path)
    if latest is None:
        return True, "missing_or_unreadable"
    target = trading_day or today
    if latest < target:
        return True, f"stale latest={latest.isoformat()} target={target.isoformat()}"
    return False, f"fresh latest={latest.isoformat()}"


def _read_refresh_status(path: Path) -> dict[str, object]:
    """读取 refresh_roll_data 的状态 JSON；缺失/损坏返回空（回退退出码）。"""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _refresh_roll_map(runner: Callable[[list[str]], bool], today: date) -> bool:
    """在 build/contract_labels 之前刷新映射；失败返回 ``False`` 阻断依赖映射的步骤。

    返回 ``False`` 表示刷新流程失败或本次新增/变更事件仍有未验证
    （``roll_validate=FAIL``），调用方必须 fail-closed 跳过 contract_labels /
    integrity / lifecycle / verify 与换月检测，避免用旧映射修标签。
    返回 ``True`` 表示刷新成功或无需刷新（沿用旧 validated，由 detector 只判定
    当日事件；旧历史 unverified 不重评）。

    refresh_roll_data.py 内部继续执行 TQ 日线换月事件与 validate；传
    ``--no-validated-write`` 后不写 validated（canonical 由后续独立重建步骤写），
    避免 TQ 事件整品种覆盖 canonical。无凭证/校验失败时编排自身保留旧
    `roll_events.json`/`roll_events_validated.json`。仅凭退出码会把内部
    `roll_map=SKIP` 误报成 OK，因此通过 `--status-json` 读取并透传各子步骤
    真实状态；`validate_unverified>0` 也视为硬失败（子进程可能退出 0）。
    本进程不读取 TQ 凭证。
    """
    need, reason = should_refresh_roll_map(today)
    if not need:
        logger.info("roll_map=SKIP（%s）", reason)
        return True
    fd, name = tempfile.mkstemp(prefix="roll_refresh_", suffix=".json")
    os.close(fd)
    status_path = Path(name)
    status_path.unlink(missing_ok=True)
    status: dict[str, object] = {}
    try:
        ok = runner(["python3", ROLL_MAP_SCRIPT, "--status-json", str(status_path), "--no-validated-write"])
        status = _read_refresh_status(status_path)
    finally:
        status_path.unlink(missing_ok=True)

    if not ok:
        logger.error("roll_map=FAIL（%s）——保留旧映射；阻断 contract_labels/roll_detect", reason)
        return False
    if not status:
        logger.info("roll_map=OK（%s）", reason)
        return True
    roll_validate = status.get("roll_validate")
    unverified = status.get("validate_unverified")
    if isinstance(unverified, int) and unverified > 0:
        # 本次新增/变更事件仍有未验证：无论状态字段是否写全都判硬失败。
        roll_validate = "FAIL"
    parts = [f"{name}={status[name]}" for name in ("roll_map", "roll_events", "validate") if name in status]
    if roll_validate is not None:
        parts.append(f"roll_validate={roll_validate}")
    skipped = status.get("roll_events_skipped", 0)
    if isinstance(skipped, int) and skipped:
        parts.append(f"roll_events_skipped={skipped}")
    if isinstance(unverified, int) and unverified:
        parts.append(f"validate_unverified={unverified}")
    summary = " ".join(parts) or "roll_map=OK"
    failed = (
        "FAIL" in {str(status.get(key)) for key in ("roll_map", "roll_events", "validate")}
        or str(roll_validate) == "FAIL"
    )
    if failed:
        logger.error("%s（%s）——保留旧文件；阻断 contract_labels/roll_detect", summary, reason)
    else:
        logger.info("%s（%s）", summary, reason)
    return not failed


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


def _seconds_until_next_run(run_at: tuple[int, int] = DEFAULT_RUN_AT, now: datetime | None = None) -> float:
    # 容器 TZ=Asia/Shanghai（见 PROJECT.md），本地时间即北京时间——
    # 直接用 datetime.now()，勿再自行 tz 转换（会重复 +8）
    moment = now or datetime.now()
    target = moment.replace(hour=run_at[0], minute=run_at[1], second=0, microsecond=0)
    if moment >= target:
        target += timedelta(days=1)
    return (target - moment).total_seconds()


def _next_close_time(now: datetime, close_times: tuple[tuple[int, int], ...] = CLOSE_RETRY_TIMES) -> datetime:
    """严格晚于 ``now`` 的最近收盘时点（按自然日，01:00/02:30 属次日凌晨）。"""
    targets = [now.replace(hour=h, minute=m, second=0, microsecond=0) for h, m in close_times]
    return min(target if target > now else target + timedelta(days=1) for target in targets)


def _offset_label(offset: timedelta) -> str:
    seconds = int(offset.total_seconds())
    return f"+{seconds // 60}m" if seconds % 60 == 0 else f"+{seconds}s"


def _run(cmd: list[str], *, timeout: float = 3600) -> bool:
    logger.info("执行: %s", " ".join(cmd))
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, cwd="/workspace/backend")
        tail = (result.stdout or "").strip().splitlines()[-3:]
        for line in tail:
            logger.info("  %s", line)
        if result.returncode != 0:
            # 保留更长的 stderr 尾部：contract_labels 的 blocked symbol/day 明细
            # 在 stderr，过短会截断到只剩退出码，无法定位缺失映射。
            logger.error("失败(%d): %s", result.returncode, (result.stderr or "")[-800:])
            return False
        return True
    except Exception as exc:  # noqa: BLE001 - 单条维护命令失败只返回 False，调度继续后续步骤
        logger.error("异常: %s", exc)
        return False


def close_retry_anchor(close_at: datetime) -> date:
    """收盘窗口的 session anchor 日：01:00/02:30 属前一日夜盘，其余属当天。

    `finalize_last_bar` 按 anchor 交易日生成 session 末根目标（夜盘跨午夜时
    anchor 仍是夜盘开始的自然日）。调度层必须用同一口径判定，否则会把周日
    02:30（无夜盘）当有效窗口，或误跳过周六 02:30（周五夜盘延续）。
    """
    if (close_at.hour, close_at.minute) in OVERNIGHT_CLOSE_TIMES:
        return close_at.date() - timedelta(days=1)
    return close_at.date()


def is_close_retry_trading_day(
    close_at: datetime,
    *,
    checker: Callable[[date], bool] | None = None,
) -> bool:
    """收盘短窗口是否有有效 session 末根目标（按 anchor 交易日判定）。

    - 11:30/15:00/15:15/23:00：anchor = 当天，当天是交易日才有目标；
    - 01:00/02:30：anchor = 前一日，周五夜盘延续到周六 02:30 仍有效，
      周日/节后凌晨无夜盘则跳过。
    非交易时段没有任何 session 收盘，调度层不应启动 `finalize_last_bar`
    （避免非交易日空转与无目标的 TQ 连接）。日历不可用抛
    `TradingCalendarError`，由调用方 fail-closed 跳过，不猜交易日。
    """
    check = checker or is_trading_day
    return check(close_retry_anchor(close_at))


def _close_retry_applicable(
    close_at: datetime,
    *,
    checker: Callable[[date], bool] | None = None,
) -> bool:
    """调度层收盘窗口交易日门禁：不适用时记 `close_retry=SKIP` 并返回 False。

    日历不可用按 fail-closed 跳过（不猜交易日）；非交易日无 session 末根，
    不调用 `run_close_retry_window`（不 sleep 到窗口内、不建 TQ、不落补拉动作）。
    """
    tag = f"{close_at.hour:02d}:{close_at.minute:02d}"
    try:
        applicable = is_close_retry_trading_day(close_at, checker=checker)
    except TradingCalendarError as exc:
        logger.error("close_retry=SKIP（%s 收盘：交易日历不可用，fail-closed 不猜）：%s", tag, exc)
        return False
    if not applicable:
        logger.info(
            "close_retry=SKIP（%s 收盘 anchor=%s 非交易日，无 session 末根目标）",
            tag,
            close_retry_anchor(close_at).isoformat(),
        )
        return False
    return True


def run_close_retry_window(
    close_at: datetime,
    *,
    stop_before: datetime | None = None,
    runner: Callable[[list[str]], bool] = _run,
    clock: Callable[[], datetime] = datetime.now,
    sleep: Callable[[float], None] = time.sleep,
) -> bool:
    """执行收盘后短窗口重试；成功/无目标即停，窗口结束返回 False。

    ``stop_before`` 让 15:00 窗口在 15:15 CFFEX 首枪前收口；``clock/sleep/runner``
    可注入便于单测。
    """
    events = [(offset, close_at + offset) for offset in CLOSE_RETRY_OFFSETS]
    if stop_before is not None:
        events = [(offset, event) for offset, event in events if event < stop_before]
    if not events:
        return False
    tag = f"{close_at.hour:02d}:{close_at.minute:02d}"
    for offset, event in events:
        wait = (event - clock()).total_seconds()
        if wait > 0:
            sleep(wait)
        if runner(list(FINALIZE_COMMAND)):
            logger.info("close_retry=OK（%s 收盘 %s 补拉成功，结束本轮）", tag, _offset_label(offset))
            return True
        logger.warning("close_retry=FAIL（%s 收盘 %s 仍有缺失，重试）", tag, _offset_label(offset))
    logger.warning(
        "close_retry=EXHAUSTED（%s 收盘 %s 窗口结束仍有缺失；16:30 兜底）",
        tag,
        _offset_label(events[-1][0]),
    )
    return False


def _publish_control(action: str) -> None:
    """发布 tq_stream 控制信号（pause/resume——释放/恢复 TQSDK 订阅配额）。"""
    try:
        import redis

        from futures_trading.common.settings import settings

        r = redis.from_url(settings.redis_url, decode_responses=True)
        r.publish(f"{settings.redis_key_prefix}:maintenance:control", action)
        r.close()
    except Exception as exc:  # noqa: BLE001 - 控制信号发布失败只告警，维护流程继续
        logger.warning("控制信号发送失败（%s）：%s", action, exc)


def _log_summary(results: dict[str, bool]) -> None:
    """打印每步 OK/FAIL；finalize 是兜底补拉，失败不算“每日维护失败”。"""
    summary = " / ".join(f"{name}={'OK' if ok else 'FAIL'}" for name, ok in results.items())
    core_ok = all(ok for name, ok in results.items() if name != "finalize")
    if core_ok:
        suffix = "；finalize 为非核心兜底，不影响核心结论" if results.get("finalize") is False else ""
        logger.info("每日维护完成（%s%s）", summary, suffix)
    else:
        logger.error("每日维护失败（%s）", summary)


def _day_session_close(symbol: str) -> time_of_day | None:
    """品种日盘最后交易时刻（session end）；未知品种返回 None。

    只取 start 在 16:00 前的 session（商品 08:55/中金所 09:25），排除夜盘
    20:55 起的分段。维护默认 16:30 运行时今日夜盘尚未开始，最后一根应是
    日盘收盘前 1 分钟（rb 14:59、T 15:14）。
    """
    ends = [session.end for session in static_sessions(symbol) if session.start.hour < 16]
    return max(ends) if ends else None


def _symbol_last_bar_issues(symbol: str, today: date, loader: Callable[[str, str], pd.DataFrame | None]) -> list[str]:
    """单品种末根/末桶完整性检查；返回问题列表（空 = 完整）。

    - 1m 末根必须覆盖今日日盘收盘前的最后 1 分钟；
    - 3m/5m/15m/30m/60m/4h 最后桶（起点标注）必须存在，且桶内应有 1m 无缺失
      （day 不在门禁内：由 backfill 的真实日线提供）。
    NO_SOURCE 品种（无 ExHq/tqsdk 源、长期停更）跳过，与 verify_data 的
    日线覆盖口径一致；未知品种（无静态 session）跳过，避免新上市品种误判；
    读取异常视为问题（fail-closed，不能因为坏文件静默放行）。
    """
    if symbol.upper() in NO_SOURCE_SYMBOLS:
        return []
    close_at = _day_session_close(symbol)
    if close_at is None:
        logger.warning("%s: 无静态 session 表，跳过末根/末桶检查", symbol)
        return []
    expected_last = datetime.combine(today, close_at) - timedelta(minutes=1)
    issues: list[str] = []

    df1 = loader(symbol, "1m")
    if df1 is None or df1.empty or "ts" not in df1.columns:
        return [f"{symbol}: 1m 无数据（期望末根 {expected_last}）"]
    ts1 = pd.to_datetime(df1["ts"])
    today_ts = ts1[ts1.dt.normalize() == pd.Timestamp(today)]
    if today_ts.empty:
        return [f"{symbol}: 1m 今日 {today} 无数据（期望末根 {expected_last}）"]
    actual_last = today_ts.max().to_pydatetime()
    if actual_last < expected_last:
        issues.append(f"{symbol}: 1m 末根 {actual_last:%Y-%m-%d %H:%M} 早于期望 {expected_last:%H:%M}")
    actual_minutes = set(pd.to_datetime(today_ts).dt.to_pydatetime())

    for interval, minutes in INTEGRITY_INTERVALS.items():
        bucket = bucket_start(expected_last, minutes)
        expected = expected_minutes(symbol, bucket, bucket + timedelta(minutes=minutes))
        missing = sorted(expected - actual_minutes)
        if missing:
            issues.append(
                f"{symbol}: {interval} 最后桶 {bucket:%H:%M} 缺 1m {len(missing)} 根（首个 {missing[0]:%H:%M}）"
            )
        df_interval = loader(symbol, interval)
        if df_interval is None or df_interval.empty or "ts" not in df_interval.columns:
            issues.append(f"{symbol}: {interval} 无数据（期望最后桶 {bucket:%H:%M}）")
            continue
        interval_ts = pd.to_datetime(df_interval["ts"])
        if not bool((interval_ts == pd.Timestamp(bucket)).any()):
            issues.append(f"{symbol}: {interval} 缺最后桶 {bucket:%H:%M}")
    return issues


def _check_last_bar_integrity(
    today: date,
    symbols: list[str] | None = None,
    loader: Callable[[str, str], pd.DataFrame | None] = load_bars_df,
) -> list[str]:
    """全部品种的末根/末桶完整性问题（backfill + build 之后调用）。

    symbols/loader 可注入便于单测；单个品种读取异常只记一条问题，不中断
    其余品种检查。
    """
    problems: list[str] = []
    for symbol in symbols if symbols is not None else known_symbols():
        try:
            problems.extend(_symbol_last_bar_issues(symbol, today, loader))
        except Exception as exc:  # noqa: BLE001 - 单品种坏文件不能拖垮整轮维护
            problems.append(f"{symbol}: 末根/末桶检查异常 {exc}")
    return problems


def _integrity_gate(today: date) -> bool:
    """末根/末桶完整性门禁：缺失记 ERROR 并 fail-closed（不影响已完成的 resume）。"""
    try:
        problems = _check_last_bar_integrity(today)
    except Exception as exc:  # noqa: BLE001 - 检查本身异常也必须 fail-closed
        logger.error("integrity=FAIL 检查异常：%s", exc)
        return False
    if problems:
        for problem in problems[:10]:
            logger.error("  %s", problem)
        if len(problems) > 10:
            logger.error("  ...另有 %d 项未列出", len(problems) - 10)
        logger.error("integrity=FAIL（末根/末桶不完整 %d 项）——暂停 lifecycle/verify", len(problems))
        return False
    logger.info("integrity=OK（1m 末根与全部分钟周期最后桶完整）")
    return True


def _is_blank_label(values: pd.Series) -> pd.Series:
    """标签列逐值判空：None/NaN/空串（含纯空白）都算缺失，非字符串按有值。"""
    return values.isna() | values.map(lambda value: isinstance(value, str) and not value.strip())


def _symbol_traceability_issues(
    symbol: str, today: date, loader: Callable[[str, str], pd.DataFrame | None]
) -> list[str]:
    """单品种最新交易日可追溯性检查：返回问题列表（空 = OK）。

    只检查**今天有数据**的周期：文件不存在/为空、或该周期今天没有行时跳过，
    不把停更/无源品种误判为 FAIL。NO_SOURCE 品种与完整性门禁同口径跳过。
    今天有行时要求 series 与 contract 均非空（缺列=全空，按缺失处理）。
    """
    if symbol.upper() in NO_SOURCE_SYMBOLS:
        return []
    issues: list[str] = []
    for interval in TRACEABILITY_INTERVALS:
        df = loader(symbol, interval)
        if df is None or df.empty or "ts" not in df.columns:
            continue
        ts = pd.to_datetime(df["ts"])
        rows = df.loc[ts.dt.normalize() == pd.Timestamp(today)]
        if rows.empty:
            continue
        for column in ("series", "contract"):
            if column not in rows.columns:
                issues.append(f"{symbol}: {interval} 今日 {len(rows)} 行缺 {column} 列")
                continue
            blank = _is_blank_label(rows[column])
            if bool(blank.any()):
                issues.append(f"{symbol}: {interval} 今日 {int(blank.sum())} 行 {column} 为空")
    return issues


def _check_traceability(
    today: date,
    symbols: list[str] | None = None,
    loader: Callable[[str, str], pd.DataFrame | None] = load_bars_df,
) -> list[str]:
    """全部品种最新交易日 series/contract 缺失问题（可注入 loader 便于单测）。"""
    problems: list[str] = []
    for symbol in symbols if symbols is not None else known_symbols():
        try:
            problems.extend(_symbol_traceability_issues(symbol, today, loader))
        except Exception as exc:  # noqa: BLE001 - 单品种坏文件不能拖垮整轮维护
            problems.append(f"{symbol}: 可追溯性检查异常 {exc}")
    return problems


def _traceability_gate(
    today: date,
    symbols: list[str] | None = None,
    loader: Callable[[str, str], pd.DataFrame | None] = load_bars_df,
) -> bool:
    """可追溯性门禁：最新交易日有数据行的 series/contract 缺失即 fail-closed。

    只读检查，不改变任何数据；语义与 ``_integrity_gate`` 一致——失败时由
    调用方跳过 lifecycle/verify，不在缺 series 的数据上继续派生/清理。
    """
    try:
        problems = _check_traceability(today, symbols=symbols, loader=loader)
    except Exception as exc:  # noqa: BLE001 - 检查本身异常也必须 fail-closed
        logger.error("traceability=FAIL 检查异常：%s", exc)
        return False
    if problems:
        for problem in problems[:10]:
            logger.error("  %s", problem)
        if len(problems) > 10:
            logger.error("  ...另有 %d 项未列出", len(problems) - 10)
        logger.error(
            "traceability=FAIL（最新交易日 series/contract 缺失 %d 项）——暂停 lifecycle/verify",
            len(problems),
        )
        return False
    logger.info("traceability=OK（最新交易日 1m/派生周期 series/contract 非空）")
    return True


def _derived_consistency_report(
    today: date,
    symbols: list[str] | None = None,
    loader: Callable[[str, str], pd.DataFrame | None] = load_bars_df,
) -> derived_consistency.ConsistencyReport:
    """交易日窗口一致性结构化报告（numeric/lineage/skipped 分开）。"""
    return derived_consistency.consistency_report(
        symbols if symbols is not None else known_symbols(),
        today,
        loader=loader,
    )


def _check_derived_consistency(
    today: date,
    symbols: list[str] | None = None,
    loader: Callable[[str, str], pd.DataFrame | None] = load_bars_df,
) -> list[str]:
    """薄委托：只返回 numeric 问题（lineage mismatch 不计入 FAIL）。"""
    return _derived_consistency_report(today, symbols=symbols, loader=loader).numeric_messages


def _persist_consistency_report(
    report: derived_consistency.ConsistencyReport,
    directory: Path | None = None,
) -> Path | None:
    """把完整一致性报告原子落盘；写失败只告警，不改变门禁结果。"""
    target_dir = directory or DERIVED_CONSISTENCY_REPORT_DIR
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
        path = target_dir / f"{report.day.isoformat()}.json"
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        payload = {
            "generated_at": datetime.now().isoformat(),
            **report.to_dict(),
        }
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
        return path
    except OSError as exc:
        logger.warning("一致性报告落盘失败（不影响门禁）：%s", exc)
        return None


def _symbol_affected_day_problems(
    symbol: str,
    entries: list[dict[str, Any]],
    loader: Callable[[str, str], pd.DataFrame | None] = load_bars_df,
) -> list[str]:
    """清 dirty 前的逐 affected-day 检查（lineage 不阻止清理）。

    必须同时看 ``numeric`` 与 ``skipped``：无交易日窗口/日历不可用/1m 无数据
    意味着修复未被验证，保留 dirty（skip 只会让 compare-delete 清标记，违反
    INV-D-6）；``NO_SOURCE`` 品种由 ``blocking_skipped`` 白名单排除。
    """
    problems: list[str] = []
    for affected_day in derived_consistency.entry_days(entries):
        try:
            report = derived_consistency.consistency_report([symbol], affected_day, loader=loader)
        except Exception as exc:  # noqa: BLE001 - 检查异常按保留 dirty 处理
            problems.append(f"{symbol}: {affected_day} 一致性检查异常 {exc}")
            continue
        problems.extend(report.clear_blocking_messages)
    return problems


def _derived_consistency_gate(
    today: date,
    symbols: list[str] | None = None,
    loader: Callable[[str, str], pd.DataFrame | None] = load_bars_df,
    report_dir: Path | None = None,
) -> bool:
    """派生内容一致性门禁：**numeric > 0 才 FAIL**，lineage 只 WARN。

    报告完整写入 ``DERIVED_CONSISTENCY_REPORT_DIR/<day>.json``（或注入目录）；
    日志只打印前 10 条，避免刷屏。失败时调用方跳过 lifecycle/verify，dirty
    key 保留待下次修复。
    """
    try:
        report = _derived_consistency_report(today, symbols=symbols, loader=loader)
    except Exception as exc:  # noqa: BLE001 - 检查本身异常也必须 fail-closed
        logger.error("consistency=FAIL 检查异常：%s", exc)
        return False
    report_path = _persist_consistency_report(report, report_dir)
    for issue in report.lineage[:10]:
        logger.warning("  %s", issue.message)
    if len(report.lineage) > 10:
        logger.warning("  ...另有 %d 项 lineage mismatch 未列出", len(report.lineage) - 10)
    if report.lineage:
        logger.warning(
            "consistency=WARN（lineage mismatch %d 项，不判 FAIL；完整清单见 %s）",
            len(report.lineage),
            report_path or "日志",
        )
    if report.numeric:
        for issue in report.numeric[:10]:
            logger.error("  %s", issue.message)
        if len(report.numeric) > 10:
            logger.error("  ...另有 %d 项未列出", len(report.numeric) - 10)
        logger.error(
            "consistency=FAIL（numeric %d 项，lineage %d 项）——暂停 lifecycle/verify；完整清单见 %s",
            len(report.numeric),
            len(report.lineage),
            report_path or "日志",
        )
        return False
    logger.info(
        "consistency=OK（numeric=0，lineage=%d；完整清单见 %s）",
        len(report.lineage),
        report_path or "日志",
    )
    return True


def run_tq_recent_repair(
    runner: Callable[[list[str]], bool],
    day: date,
) -> bool | None:
    """可选：修复最近 TQ 窗口的混源/tick 残留（env 开关，默认关闭）。

    返回 None 表示未启用；False 表示已启用但修复失败（调用方只告警，不阻断
    build）；Start-day 取 ``previous_trading_day(day)`` 覆盖前一交易日+当日。
    """
    if os.getenv(TQ_RECENT_REPAIR_ENV, "").strip().lower() not in {"1", "true", "yes", "on"}:
        return None
    try:
        start_day = previous_trading_day(day)
    except (TradingCalendarError, ValueError, TypeError):
        start_day = day - timedelta(days=4)
    ok = runner([*TQ_RECENT_REPAIR_COMMAND, start_day.isoformat()])
    if not ok:
        logger.warning("tq_recent=FAIL（最近 TQ 窗口回补失败，不阻断 build；保留现有数据，下次维护重试）")
    else:
        logger.info("tq_recent=OK（最近 TQ 窗口无非 TQ 残留或已完成回补）")
    return ok


def run_tq_contract_master_sync(runner: Callable[[list[str]], bool] | None = None) -> bool | None:
    """每交易日维护内同步 TQ 合约主数据（默认启用，关闭时返回 None）。

    复用既有 CLI：TQ API 拉取未下市期货并通过幂等 upsert 合并到
    ``contract_masters``（tick/乘数/到期/涨跌停/限仓字段）。在 tq_stream
    暂停窗口内执行，失败只告警、保留旧主数据，不阻断其他维护步骤；默认使用
    独立 180s 超时，避免 TQ 挂起拖长 tq_stream 暂停窗口。
    """
    if not _env_switch(CONTRACT_MASTER_SYNC_ENV):
        logger.info("contract_master_tq=SKIP（%s 关闭）", CONTRACT_MASTER_SYNC_ENV)
        return None
    ok = False
    with contextlib.suppress(Exception):
        if runner is None:
            ok = _run(list(CONTRACT_MASTER_SYNC_COMMAND), timeout=CONTRACT_MASTER_SYNC_TIMEOUT_SECONDS)
        else:
            ok = runner(list(CONTRACT_MASTER_SYNC_COMMAND))
    if not ok:
        logger.warning("contract_master_tq=FAIL（TQ 合约主数据同步失败；保留旧主数据，不阻断后续维护，下一交易日重试）")
        return False
    logger.info("contract_master_tq=OK（TQ 合约主数据已刷新）")
    return True


def run_finalize_once(runner: Callable[[list[str]], bool] = _run) -> bool:
    """执行一次无状态末根补拉；失败只返回 False（调用方决定是否阻断）。

    16:30 全量维护与收盘后短窗口重试共用；CLI 无目标退出 0，有失败非零退出
    并在此记 WARNING（调度可观测）；不写 pending/state，也不改变 TQ/CTP 选源口径。
    """
    ok = runner(list(FINALIZE_COMMAND))
    if not ok:
        logger.warning("finalize=FAIL（TQ 末根补拉失败；缺失由 integrity 门禁暴露，继续后续步骤）")
    return ok


def run_tq_day_fallback_once(runner: Callable[[list[str]], bool], day: date) -> bool:
    """roll_map 刷新成功后复查残留 day 缺口并跑有界 TQ 回退；失败只日志不阻断。"""
    cmd = [*TQ_DAY_FALLBACK_COMMAND, day.isoformat()]
    ok = False
    with contextlib.suppress(Exception):
        ok = runner(cmd)
    if not ok:
        logger.warning(
            "tq_day_fallback=FAIL（deferred，不影响核心维护，目标日 %s；runner 异常或返回失败）",
            day.isoformat(),
        )
        return False
    logger.info("tq_day_fallback=OK（目标日 %s 残留 day 缺口复查）", day.isoformat())
    return True


def _run_roll_detection(day: date, refresh_ok: bool) -> None:
    """16:30 换月判定入口：只建计划（WAITING_EXEC_BAR），不发任何订单。

    maintenance 是同步进程，DB/Redis 检测走 ``asyncio.run`` 一次性执行；
    失败只写 P1 风险事件/日志，不改变核心维护结果（设计 §14.1 第 6 项）。
    """
    from futures_trading.trading.application.roll import (  # noqa: PLC0415 - 函数内延迟导入 roll，避免 maintenance 顶层依赖应用层
        record_detection_failure,
        run_detection,
    )
    from futures_trading.trading.infrastructure.persistence.database import (  # noqa: PLC0415 - 函数内延迟导入 database，避免维护模块顶层建立 DB 依赖
        database as db,
    )

    async def _run() -> dict[str, object]:
        # 每次都 dispose：maintenance 长驻进程每天新建 event loop，全局 engine
        # 的连接池绑定首个 loop，跨 loop 复用会报 "Event loop is closed"。
        try:
            return await run_detection(day, refresh_ok=refresh_ok)
        finally:
            await db.dispose()

    try:
        summary = asyncio.run(_run())
    except Exception as exc:  # noqa: BLE001 - 换月判定失败不得拖垮每日维护
        error_text = str(exc)  # 绑定到闭包外，避免循环/异常变量晚绑定
        logger.error("roll_detect=FAIL（不影响核心维护）：%s", error_text)

        async def _record_failure() -> None:
            try:
                await record_detection_failure(day, error_text)
            finally:
                await db.dispose()

        try:
            asyncio.run(_record_failure())
        except Exception as inner:  # noqa: BLE001 - DB 不可用时只留日志
            logger.error("roll_detect=FAIL 写风险事件失败：%s", inner)
        return
    logger.info(
        "roll_detect=OK mode=%s checked=%s events=%s planned=%s reused=%s manual=%s observations=%s errors=%s",
        summary.get("mode"),
        summary.get("checked"),
        summary.get("events"),
        summary.get("planned"),
        summary.get("reused"),
        summary.get("manual"),
        summary.get("observations"),
        summary.get("errors"),
    )


def daily_maintenance(
    runner: Callable[[list[str]], bool] = _run,
    control: Callable[[str], None] = _publish_control,
    today: date | None = None,
    roll_detect: Callable[[date, bool], None] | None = None,
    dirty_reader: Callable[[], list[Any]] | None = None,
    dirty_clearer: Callable[[Any, str, list[dict[str, Any]]], int | None] | None = None,
    consistency_loader: Callable[[str, str], pd.DataFrame | None] = load_bars_df,
    redis_client: Any | None = None,
    build_lock_client: Any | None = None,
    build_lock_wait_seconds: float = derived_repair.GLOBAL_BUILD_LOCK_WAIT_SECONDS,
    universe_marker_path: Path | None = None,
) -> bool:
    """执行一次每日维护；runner/control/today/roll_detect 可注入以便单测替换。

    非交易日返回 True（无需维护，不算失败）；交易日历不可用返回 False（fail-closed）。
    换月映射刷新在 backfill/future 之后、build/contract_labels 之前执行；刷新失败或
    本次新增事件未验证时返回 False，且不调用 ``roll_detect``（不拿旧映射判定）。
    正常情况下 ``roll_detect`` 仅在核心维护成功后调用（传当日与 roll_map 结果）；
    默认 ``None`` 不调用，生产入口 ``main()`` 显式注入 ``_run_roll_detection``。
    ``dirty_reader/dirty_clearer/redis_client`` 供单测注入；默认调用共享服务
    ``derived_repair``（Redis 不可用时 dirty 读取/加锁/清理 fail-soft）。
    ``build_lock_client/build_lock_wait_seconds`` 供全量 build 的全局构建锁注入；
    拿不到锁或 Redis 不可用时 ``build`` 记 FAIL 并跳过 lifecycle/verify。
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
        # 2.1) TQ 合约主数据（tick/乘数/到期/涨跌停）：利用暂停订阅窗口，
        #      失败只告警，保留旧主数据，不阻断后续维护。
        run_tq_contract_master_sync(None if runner is _run else runner)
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
    # 4.1) 换月映射刷新（F-94，前置于 build/contract_labels/consistency）：
    #      映射最新 < 当前交易日即刷新，保证 contract 标签用当天映射修复。
    #      刷新失败或本次新增/变更事件未验证时 fail-closed：build 与 dirty
    #      repair 不依赖映射仍先执行，但 contract_labels 及之后必须跳过。
    results["roll_map"] = _refresh_roll_map(runner, day)
    roll_map_ok = results["roll_map"]
    if roll_map_ok:
        # 映射刷新后用严格目标日映射复查残留 day 缺口；失败只日志，不阻断核心维护。
        run_tq_day_fallback_once(runner, day)
    # 4.5) TQ 末根补拉（backfill 之后、build 之前）：只补本地缺的 session
    #      末根 1m，无状态、不落 pending；失败只日志，不阻断 build。
    #      日常末根由各收盘后短窗口重试补；这里是 16:30 兜底。
    results["finalize"] = run_finalize_once(runner)
    # 4.6) 可选最近 TQ 窗口修补：必须在全量 build 之前，避免派生基于 TDX/tick 残留。
    run_tq_recent_repair(runner, day)
    # 5) 大周期由 1m 本地聚合（3m/5m/15m/30m/60m/4h，按 session 边界，
    #    与实时 MultiIntervalAggregator 同口径）。全量 build 与逐品种修复共用
    #    全局构建锁：取锁 → 执行 → 释放；dirty repair 在其后另行取锁，不嵌套。
    #    锁不可用/超时/子进程失败一律 fail-closed，跳过 lifecycle/verify。
    results["build"] = derived_repair.run_full_build(
        runner,
        lock_client=build_lock_client if build_lock_client is not None else redis_client,
        wait_seconds=build_lock_wait_seconds,
    )
    if not results["build"]:
        logger.error("全量 build 失败或全局构建锁不可用/超时——跳过 lifecycle/verify（fail-closed）")
        _log_summary(results)
        logger.info("映射刷新已先行执行（见上）；核心维护在此中止")
        return False
    # 5.1) 迟到 1m 派生修复（build 之后、内容门禁之前）：共享服务逐 symbol
    #      获取跨进程锁后只重建拿锁成功的品种（maintenance 与 repair_worker
    #      互斥），按 dirty entry 最早 late_ts 日做 --replace-start，
    #      不整库 --replace。修复结果按 repaired/deferred/failed 分类；
    #      仅 repaired 品种在 integrity/traceability/consistency 全部通过后
    #      按本轮 entry 快照 compare-and-delete，保留期间 tq_stream 新写入。
    try:
        dirty_entries = dirty_reader() if dirty_reader is not None else derived_repair.read_dirty_entries()
    except Exception as exc:  # noqa: BLE001 - 注入实现异常也不能拖垮核心维护
        logger.warning("读取派生脏标记异常（fail-soft）：%s", exc)
        dirty_entries = []
    dirty_groups = derived_repair.group_dirty_entries(dirty_entries)
    repair_outcome = derived_repair.repair_symbols(
        derived_repair.dirty_symbols(dirty_entries),
        runner=runner,
        lock_client=redis_client,
        entries=dirty_entries,
    )
    if repair_outcome.deferred:
        logger.info(
            "derived_repair=DEFERRED（%d 品种本轮未重建：%s）",
            len(repair_outcome.deferred),
            ",".join(repair_outcome.deferred),
        )
    if repair_outcome.failed:
        logger.warning(
            "derived_repair=FAILED（%d 品种保留脏标记：%s）",
            len(repair_outcome.failed),
            ",".join(repair_outcome.failed),
        )
    # 5.2) contract 标签一致性门禁（build/dirty repair 之后、integrity 之前）。
    #      必须在 roll_map 刷新成功之后：映射失败时禁止用旧映射修标签。
    if not roll_map_ok:
        logger.error("roll_map=FAIL——跳过 contract_labels/integrity/lifecycle/verify（避免用旧映射修标签）")
        _log_summary(results)
        return False
    results["contract_labels"] = contract_labels.run_gate(runner)
    if not results["contract_labels"]:
        _log_summary(results)
        logger.info("映射刷新已先行执行（见上）；核心维护在此中止")
        return False
    # 5.3) series 修复/门禁（contract_labels 之后、integrity 之前）：
    #      只把“来源已知 + contract 非空”的空 series 补成 contract；
    #      legacy/无 contract 的历史空值跳过（不猜）。source 已知仍空即 FAIL。
    results["series"] = bar_series.run_gate(runner)
    if not results["series"]:
        _log_summary(results)
        logger.info("映射刷新已先行执行（见上）；核心维护在此中止")
        return False
    # 6) 末根/末桶完整性门禁（backfill + build 之后）：1m 末根或任一
    #    分钟周期最后桶缺失即 fail-closed，不在异常派生数据上继续清理。
    #    resume 已在 backfill 的 finally 中完成，此处失败不影响实时推送恢复。
    results["integrity"] = _integrity_gate(day)
    if not results["integrity"]:
        _log_summary(results)
        logger.info("映射刷新已先行执行（见上）；核心维护在此中止")
        return False
    # 6.1) 可追溯性门禁（build 之后、lifecycle 之前）：最新交易日 1m/派生
    #      周期若存在行，series 与 contract 必须非空。失败与 integrity 同语义，
    #      跳过 lifecycle/verify，不改变 integrity 本身的结果。
    results["traceability"] = _traceability_gate(day)
    if not results["traceability"]:
        _log_summary(results)
        logger.info("映射刷新已先行执行（见上）；核心维护在此中止")
        return False
    # 6.2) 派生内容一致性门禁：今日最后桶 OHLCV 必须与 1m 聚合一致。
    #      与 integrity/traceability 同语义 fail-closed，失败保留 dirty key。
    results["consistency"] = _derived_consistency_gate(day, loader=consistency_loader)
    if not results["consistency"]:
        _log_summary(results)
        logger.info("映射刷新已先行执行（见上）；核心维护在此中止")
        return False
    # 6.3) 所有内容门禁通过后才清理修复成功品种的 dirty entry；失败/中断
    #      路径（上方任一 early return）保留标记。按 entry 快照 compare-and-
    #      delete，保留修复期间 tq_stream 新写入的标记（不再整 key 删除）。
    if repair_outcome.repaired:
        clearer = dirty_clearer or derived_repair.clear_dirty_entries
        cleared = 0
        for symbol in repair_outcome.repaired:
            # 清 dirty 前必须逐 affected day 用 numeric 结果复核；lineage
            # mismatch 不阻止清理（12-07~09 历史 L8 血缘本就不同）。
            affected_problems = _symbol_affected_day_problems(
                symbol,
                dirty_groups.get(symbol, []),
                loader=consistency_loader,
            )
            if affected_problems:
                logger.warning(
                    "保留派生脏标记 %s（affected-day numeric 未通过 %d 项）：%s",
                    symbol,
                    len(affected_problems),
                    affected_problems[0],
                )
                continue
            try:
                removed = clearer(redis_client, symbol, dirty_groups.get(symbol, []))
            except Exception as exc:  # noqa: BLE001 - 清标记失败只保留，不影响核心维护
                logger.warning("清除派生脏标记异常 %s（保留待下次重试）：%s", symbol, exc)
                continue
            if removed is None:
                logger.warning("清除派生脏标记失败 %s（保留待下次重试）", symbol)
                continue
            if removed:
                cleared += 1
        logger.info(
            "derived_dirty=cleared（%d/%d 品种）",
            cleared,
            len(repair_outcome.repaired),
        )
    # 7) min1 生命周期清理（不清理 1m 主历史）
    results["lifecycle"] = runner(
        ["python3", "scripts/data/lifecycle.py", "--interval", "min1", "--days", "7", "--apply"]
    )
    # 8) canonical 换月事实表维护：历史（<2026-12-10）保留 TDX 推断事件，仅 2026-12-10 起用
    #    TQ mainmap 重建；TQ staging 绝不直接写 validated。失败则 core_ok=False，跳过 roll_detect。
    results["roll_canonical"] = runner(
        [
            "python3",
            "scripts/data/rebuild_roll_events_canonical.py",
            "--apply",
            "--preserve-before",
            ROLL_HISTORY_CUTOVER,
        ]
    )
    # 9) 数据质量自动校验（不依赖人工复查——问题清单进日志）
    results["verify"] = runner(["python3", "scripts/data/verify_data.py", "--cross"])
    # 滚动名单维护水位：core finalize/build + 内容门禁后数据已 final，即使 verify 失败也写
    # marker（verify_ok 记录真实结果）；仅原子写 marker，不改变 bar finalize/维护结论。
    try:
        write_maintenance_marker(
            day,
            verify_ok=bool(results.get("verify", False)),
            path=universe_marker_path,
            data_root=DATA_ROOT,
        )
        logger.info("universe_marker=OK date=%s verify_ok=%s", day.isoformat(), bool(results.get("verify", False)))
    except Exception:
        logger.exception("universe_marker=FAIL（不改变维护结论）")
    _log_summary(results)
    # finalize 是兜底补拉：失败不改变核心维护结论（仍由 integrity 门禁暴露缺失）。
    # verify 失败仍让维护返回 FAIL（不假绿），但不再阻断 roll_detect：
    # 单品种 day 缺口/数据质量告警与换月事件判定解耦（设计页 I3）。
    core_ok = all(ok for name, ok in results.items() if name != "finalize")
    core_without_verify = all(ok for name, ok in results.items() if name not in {"finalize", "verify"})
    if not core_without_verify:
        logger.info("核心维护失败（verify 之前步骤）；保留旧映射并跳过换月检测")
        return core_ok
    if not core_ok:
        logger.warning("verify=FAIL；核心维护其余步骤完成，继续换月检测（维护仍返回 FAIL）")
    # 10) 换月检测：只生成 WAITING_EXEC_BAR/MANUAL_REQUIRED 计划，不发单。
    #     映射刷新失败/roll_validate=FAIL 时上方已提前返回，不会用旧映射判定。
    if roll_detect is not None:
        try:
            roll_detect(day, roll_map_ok)
        except Exception as exc:  # noqa: BLE001 - 判定失败不影响 maintenance 主流程
            logger.error("roll_detect=FAIL（不影响核心维护）：%s", exc)
    return core_ok


def main() -> int:
    try:
        run_at = _configured_run_at()
    except ValueError as exc:
        logger.error("维护时刻配置非法，拒绝启动（fail-closed）：%s", exc)
        return 2
    logger.info(
        "maintenance 启动：每日 %02d:%02d 维护（%s）；收盘后 %s 短窗口重试末根（+%ds，失败重试 2/5/10/20/30 分钟）",
        *run_at,
        f"来源 {RUN_AT_ENV}" if os.getenv(RUN_AT_ENV) else "默认时刻",
        "/".join(f"{h:02d}:{m:02d}" for h, m in CLOSE_RETRY_TIMES),
        CLOSE_RETRY_OFFSETS[0].seconds,
    )
    logger.info(
        "TQ 合约主数据同步：每交易日维护暂停窗口内%s（%s）",
        "启用" if _env_switch(CONTRACT_MASTER_SYNC_ENV) else "已关闭",
        CONTRACT_MASTER_SYNC_ENV,
    )
    while True:
        now = datetime.now()
        close_at = _next_close_time(now)
        close_wait = ((close_at + CLOSE_RETRY_OFFSETS[0]) - now).total_seconds()
        maint_wait = _seconds_until_next_run(run_at, now)
        if maint_wait <= close_wait:
            logger.info("距下次维护 %.1f 小时（%02d:%02d）", maint_wait / 3600, *run_at)
            time.sleep(maint_wait)
            try:
                daily_maintenance(roll_detect=_run_roll_detection)
            except Exception as exc:  # noqa: BLE001 - 每日维护失败不得退出常驻调度循环（明天再试）
                logger.error("每日维护异常: %s", exc)
            continue
        # 15:00/15:15 相邻收盘窗口不重叠：本轮只跑到下一收盘首枪之前。
        stop_before = _next_close_time(close_at) + CLOSE_RETRY_OFFSETS[0]
        logger.info(
            "距下次收盘后补拉 %.1f 分钟（%02d:%02d 收盘 +%ds）",
            close_wait / 60,
            close_at.hour,
            close_at.minute,
            CLOSE_RETRY_OFFSETS[0].seconds,
        )
        time.sleep(close_wait)
        # 收盘窗口交易日门禁：非交易日/日历不可用时直接跳过本轮（不 sleep
        # 到窗口内、不建 TQ、不执行补拉），与 finalize_last_bar 的 session
        # anchor 同口径；周五夜盘延续的周六 02:30 按前一日交易日放行。
        if not _close_retry_applicable(close_at):
            continue
        try:
            run_close_retry_window(close_at, stop_before=stop_before)
        except Exception as exc:  # noqa: BLE001 - 收盘补拉单轮失败不得退出常驻调度循环
            logger.error("收盘后补拉异常: %s", exc)


if __name__ == "__main__":
    sys.exit(main())
