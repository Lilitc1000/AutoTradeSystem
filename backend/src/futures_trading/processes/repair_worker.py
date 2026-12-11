"""repair_worker：消费迟到 1m 脏标记，在非交易窗口重建派生周期。

tq_stream 遇到迟到 1m 落入已 final 的派生桶时只写
``{prefix}:md:derived_dirty:{symbol}``（JSON list），不重写已收盘桶。
本进程独立轮询该标记，仅对**当前不在交易窗口**且拿到跨进程锁的品种
调用共享服务 ``processes.derived_repair`` 重建派生周期；修复成功后对
受影响日期做最后桶一致性检查，全部通过才按本轮 entry 快照
compare-and-delete 清 dirty（保留期间 tq_stream 新写入），失败保留到下一轮重试。

边界：
- 不读 TQ/CTP、不连 DB、不写 1m，只重建派生周期（3m/5m/15m/30m/60m/4h）；
- 1m/末桶未补齐时由共享服务 ``repair_symbols`` 前置检查直接 deferred：不 build、
  不清 dirty，等 backfill/实时补写后自动恢复（同一品种缺口日志 30 分钟最多一条）；
- 交易中的品种、锁被 maintenance/其它 worker 占用的品种延后，避免与
  实时聚合/落盘竞争；maintenance 全量 build 持有全局构建锁时整轮延后，不 build；
- 轮询间隔由 ``ATS_DERIVED_REPAIR_INTERVAL`` 覆盖（秒，默认 60）；
- SIGTERM/SIGINT 触发优雅退出，当前轮次完成后停止。
"""

from __future__ import annotations

import logging
import os
import signal
import sys
import threading
from collections.abc import Callable
from datetime import date, datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from redis.exceptions import RedisError

from futures_trading.common.instrument_registry import NO_SOURCE_SYMBOLS
from futures_trading.processes.derived_consistency import consistency_report, entry_days
from futures_trading.processes.derived_repair import (
    RepairOutcome,
    clear_dirty_entries,
    group_dirty_entries,
    read_dirty_entries,
    repair_symbols,
)
from futures_trading.trading.infrastructure.trading_sessions import (
    is_tradable,
    static_sessions,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [repair_worker] %(message)s")
logger = logging.getLogger("repair_worker")

DEFAULT_REPAIR_INTERVAL_SECONDS = 60
REPAIR_INTERVAL_ENV = "ATS_DERIVED_REPAIR_INTERVAL"


def _configured_interval() -> int:
    """读取轮询间隔（秒）；未设置默认 60，非法/非正数 fail-closed。"""
    raw = os.getenv(REPAIR_INTERVAL_ENV, "").strip()
    if not raw:
        return DEFAULT_REPAIR_INTERVAL_SECONDS
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{REPAIR_INTERVAL_ENV}={raw!r} 非法（应为正整数秒）") from exc
    if value <= 0:
        raise ValueError(f"{REPAIR_INTERVAL_ENV}={raw!r} 越界（必须 > 0）")
    return value


def _default_consistency_checker(symbols: list[str], day: date) -> list[str]:
    """默认一致性检查：numeric + 未检查（NO_SOURCE 白名单除外）。

    只返回 numeric 会漏掉 ``skipped``（无交易日窗口/日历不可用/1m 无数据）：
    修复结果未被验证却仍 compare-delete，违反 INV-D-6。``NO_SOURCE`` 品种
    由 ``ConsistencyReport.blocking_skipped`` 排除。
    """
    return consistency_report(symbols, day).clear_blocking_messages


def _defer_for_session(symbol: str, moment: datetime) -> bool:
    """精确 session 判定：是否应延后修复（True = 交易中/未知/异常）。

    不能用宽窗口 ``in_trading_window``（15:00–15:05 仍判交易中）；必须
    ``static_sessions`` 非空 + ``is_tradable``。未知品种与判断异常一律保守
    延后，避免与实时聚合/落盘竞争。
    """
    try:
        if not static_sessions(symbol):
            return True
        return bool(is_tradable(symbol, moment))
    except Exception as exc:  # noqa: BLE001 - 窗口未知保守延后
        logger.warning("精确 session 判断失败 %s（本轮延后）：%s", symbol, exc)
        return True


def repair_cycle(
    *,
    entries_reader: Callable[[], list[dict[str, Any]]] | None = None,
    window_checker: Callable[[list[str]], bool] | None = None,
    repairer: Callable[[list[str]], RepairOutcome] | None = None,
    consistency_checker: Callable[[list[str], date], list[str]] | None = None,
    clearer: Callable[[Any, str, list[dict[str, Any]]], int | None] | None = None,
    now: datetime | None = None,
    redis_client: Any | None = None,
) -> dict[str, int]:
    """执行一轮修复并汇总计数（所有依赖可注入以便单测）。

    返回 ``dirty/deferred/repaired/repair_failed/consistency_failed/cleared``
    计数；没有 dirty 时也返回全零。交易窗口内、锁被其它进程占用、Redis
    不可用或 1m/末桶未补齐都计入 ``deferred``；修复失败或一致性失败都不清
    dirty。清 dirty 走 compare-and-delete，只删本轮读取到的 entry 快照，
    保留期间新写入。默认修复器会把本轮 dirty entry 交给共享服务，以最早
    late_ts 日期做 ``--replace-start``，不猜全量替换。

    ``NO_SOURCE`` 品种没有行情源，本不该有 dirty（与 ``derived_consistency``
    白名单同口径）：残留 dirty 直接 compare-and-delete 清掉（不 build、不计
    dirty/deferred），避免停更品种每轮空转/刷屏。
    """
    read = entries_reader or read_dirty_entries
    moment = now or datetime.now()
    in_window = window_checker or (
        lambda symbols: any(_defer_for_session(symbol, moment) for symbol in symbols)
    )
    check_consistency = consistency_checker or _default_consistency_checker
    clear = clearer or (
        lambda client, symbol, entries: clear_dirty_entries(client, symbol, entries)
    )

    entries = read()
    grouped = group_dirty_entries(entries)

    # NO_SOURCE 品种没有行情源、长期无 1m：本不该有 dirty（历史遗留也应
    # 清掉）。直接 compare-and-delete，不 build、不计入 dirty/deferred，
    # 避免每轮对停更品种空转/刷屏。
    cleared: list[str] = []
    for symbol in sorted(grouped):
        if symbol.upper() not in NO_SOURCE_SYMBOLS:
            continue
        no_source_entries = grouped.pop(symbol)
        try:
            removed = clear(redis_client, symbol, no_source_entries)
        except (RedisError, OSError, ValueError, RuntimeError) as exc:
            logger.warning(
                "清除 NO_SOURCE 品种脏标记异常 %s（保留待下次重试）：%s", symbol, exc
            )
            continue
        if removed is None:
            logger.warning(
                "清除 NO_SOURCE 品种脏标记失败 %s（保留待下次重试）", symbol
            )
            continue
        cleared.append(symbol)
    if repairer is not None:
        repair = repairer
    else:

        def repair(symbols: list[str]) -> RepairOutcome:
            dirty = [
                entry
                for symbol in symbols
                for entry in grouped.get(symbol, [])
            ]
            return repair_symbols(
                symbols, lock_client=redis_client, entries=dirty
            )
    window_deferred: list[str] = []
    eligible: list[str] = []
    for symbol in sorted(grouped):
        try:
            trading = in_window([symbol])
        except Exception as exc:  # noqa: BLE001 - 窗口未知时保守延后
            logger.warning("交易窗口判断失败 %s（本轮延后）：%s", symbol, exc)
            trading = True
        if trading:
            window_deferred.append(symbol)
        else:
            eligible.append(symbol)

    outcome = RepairOutcome(repaired=[], deferred=[], failed=[])
    if eligible:
        try:
            outcome = repair(eligible)
        except Exception as exc:  # noqa: BLE001 - 修复异常保留 dirty，下轮重试
            logger.error("派生修复异常（保留脏标记）：%s", exc)
            outcome = RepairOutcome(repaired=[], deferred=[], failed=sorted(eligible))

    repaired_set = set(outcome.repaired).intersection(eligible)
    lock_deferred = sorted(set(outcome.deferred).intersection(eligible))
    repair_failed = sorted(set(outcome.failed).intersection(eligible))
    # 防御：注入实现漏报的 eligible 品种按失败处理，不清 dirty。
    unaccounted = set(eligible) - repaired_set - set(lock_deferred) - set(repair_failed)
    repair_failed.extend(sorted(unaccounted))

    consistency_failed: list[str] = []
    for symbol in sorted(repaired_set):
        problems: list[str] = []
        for affected_day in entry_days(grouped[symbol]):
            try:
                problems.extend(check_consistency([symbol], affected_day))
            except Exception as exc:  # noqa: BLE001 - 检查异常按失败保留
                problems.append(f"{symbol}: {affected_day} 一致性检查异常 {exc}")
        if problems:
            consistency_failed.append(symbol)
            for problem in problems[:3]:
                logger.warning("  %s", problem)
            if len(problems) > 3:
                logger.warning("  ...另有 %d 项未列出", len(problems) - 3)
            continue
        try:
            removed = clear(redis_client, symbol, grouped[symbol])
        except (RedisError, OSError, ValueError, RuntimeError) as exc:
            logger.warning("清除派生脏标记异常 %s（保留待下次重试）：%s", symbol, exc)
            continue
        if removed is None:
            logger.warning("清除派生脏标记失败 %s（保留待下次重试）", symbol)
            continue
        cleared.append(symbol)

    deferred = sorted(set(window_deferred) | set(lock_deferred))
    counts = {
        "dirty": len(grouped),
        "deferred": len(deferred),
        "repaired": len(repaired_set),
        "repair_failed": len(repair_failed),
        "consistency_failed": len(consistency_failed),
        "cleared": len(cleared),
    }
    summary = (
        "repair_worker round: dirty={dirty} deferred={deferred} repaired={repaired}"
        " repair_failed={repair_failed} consistency_failed={consistency_failed}"
        " cleared={cleared}"
    ).format(**counts)
    if counts["repair_failed"] or counts["consistency_failed"]:
        logger.warning(summary)
    elif counts["repaired"] or counts["cleared"] or counts["deferred"]:
        logger.info(summary)
    else:
        logger.debug(summary)
    return counts


def main() -> int:
    """进程入口：轮询修复直到 SIGTERM/SIGINT。"""
    try:
        interval = _configured_interval()
    except ValueError as exc:
        logger.error("修复轮询配置非法，拒绝启动（fail-closed）：%s", exc)
        return 2

    stop = threading.Event()

    def _request_stop(signum: int, _frame: object) -> None:
        logger.info("收到信号 %s，当前轮次完成后退出", signum)
        stop.set()

    signal.signal(signal.SIGTERM, _request_stop)
    signal.signal(signal.SIGINT, _request_stop)
    logger.info(
        "repair_worker 启动：轮询间隔 %ss（来源 %s）",
        interval,
        REPAIR_INTERVAL_ENV if os.getenv(REPAIR_INTERVAL_ENV) else "默认",
    )
    # 常驻模式需要 Redis 做跨进程锁与 NO_SOURCE dirty 清理；连接失败仍继续
    # 正常修复（加锁/清理 fail-soft，由共享服务降级为 deferred）。
    redis_client: Any | None = None
    try:
        import redis

        from futures_trading.common.settings import settings

        redis_client = redis.from_url(settings.redis_url, decode_responses=True)
    except (OSError, RuntimeError, ValueError) as exc:
        logger.warning("repair_worker 初始 Redis 连接失败（锁/清理降级）：%s", exc)
    while not stop.is_set():
        try:
            repair_cycle(redis_client=redis_client)
        except Exception as exc:  # noqa: BLE001 - 单轮失败不退出，下一轮重试
            logger.error("修复轮次异常（下一轮重试）：%s", exc)
        stop.wait(interval)
    logger.info("repair_worker 已退出")
    return 0


if __name__ == "__main__":
    sys.exit(main())
