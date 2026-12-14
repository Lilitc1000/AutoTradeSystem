"""repair_worker：消费迟到 1m 脏标记，在非交易窗口重建派生周期。

tq_stream 遇到迟到 1m 落入已 final 的派生桶时只写
``{prefix}:md:derived_dirty:{symbol}``（JSON list），不重写已收盘桶。
本进程独立轮询该标记：先对全部 dirty symbol 做只读的受影响桶一致性校验
（含交易窗口内），一致则按 entry 快照 compare-and-delete 清 dirty、不 build；
否则再对非交易窗口且拿到跨进程锁的品种调用共享服务
``processes.derived_repair`` 重建派生周期，修复成功且最后桶检查通过才清
dirty（保留期间 tq_stream 新写入），失败保留到下一轮重试。

边界：
- 不读 TQ/CTP、不连 DB、不写 1m，只重建派生周期（3m/5m/15m/30m/60m/4h）；
- 1m/末桶未补齐时由共享服务 ``repair_symbols`` 前置检查归入 ``incomplete``：
  不 build、不清 dirty，等 backfill/实时补写后自动恢复（同一品种缺口日志
  30 分钟最多一条）；
- 日志正常只 DEBUG；真不一致/失败才 WARNING（见 ``repair_observability``）；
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
from futures_trading.processes.derived_bucket_consistency import entries_consistency_issues
from futures_trading.processes.derived_consistency import consistency_report, entry_days
from futures_trading.processes.derived_repair import (
    RepairOutcome,
    clear_dirty_entries,
    group_dirty_entries,
    read_dirty_entries,
    repair_symbols,
)
from futures_trading.processes.repair_observability import log_clear_unconfirmed, log_round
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


def _oldest_entry_age(
    grouped: dict[str, list[dict[str, Any]]],
    moment: datetime,
) -> tuple[int | None, datetime | None]:
    """返回 (最老 dirty 年龄秒数, 最老 created_at 时刻)；缺失/非法跳过，未来年龄按 0。"""
    ages: list[int] = []
    oldest: datetime | None = None
    for entry in (entry for entries in grouped.values() for entry in entries):
        try:
            created = datetime.fromisoformat(str(entry.get("created_at") or ""))
        except (TypeError, ValueError):
            continue
        ages.append(max(0, int((moment - created).total_seconds())))
        oldest = created if oldest is None or created < oldest else oldest
    return (max(ages) if ages else None, oldest)


def _default_affected_checker(moment: datetime) -> Callable[[str, list[dict[str, Any]]], list[str]]:
    def check(symbol: str, entries: list[dict[str, Any]]) -> list[str]:
        return entries_consistency_issues(symbol, entries, now=moment)

    return check


def repair_cycle(
    *,
    entries_reader: Callable[[], list[dict[str, Any]]] | None = None,
    window_checker: Callable[[list[str]], bool] | None = None,
    repairer: Callable[[list[str]], RepairOutcome] | None = None,
    consistency_checker: Callable[[list[str], date], list[str]] | None = None,
    clearer: Callable[[Any, str, list[dict[str, Any]]], int | None] | None = None,
    affected_checker: Callable[[str, list[dict[str, Any]]], list[str]] | None = None,
    now: datetime | None = None,
    redis_client: Any | None = None,
) -> dict[str, int | None]:
    """执行一轮修复并汇总计数（所有依赖可注入以便单测）。

    返回 ``symbols``（本轮读取的 dirty 品种数）、``entries``（dirty entry 数）、
    ``already_consistent``（前置受影响桶校验通过并直接清掉的品种数）、
    ``window_deferred``（交易窗口内延后）、``lock_deferred``（锁占用延后）、
    ``incomplete``（1m/末桶未补齐）、``repaired``、``failed``、
    ``consistency_failed``、``cleared`` 与 ``oldest_age``（最老 dirty
    entry 的年龄秒数，``created_at`` 缺失/非法为 None，未来时间按 0）；没有
    dirty 时也返回全零。

    前置**受影响桶一致性校验**（只读）：一致则清 dirty、不 build；不一致保留
    并继续原流程；校验异常 fail-closed（不清、不 build、CHECK_FAILED）。
    分类互不混入；修复失败/一致性失败都不清 dirty。清 dirty 走
    compare-and-delete，只删本轮 entry 快照、保留期间新写入；默认修复器以
    最早 late_ts 日期做 ``--replace-start``，不猜全量替换。

    ``NO_SOURCE`` 品种没有行情源，本不该有 dirty（与 ``derived_consistency``
    白名单同口径）：残留 dirty 直接 compare-and-delete 清掉（不 build、不计
    dirty/deferred），避免停更品种每轮空转/刷屏。
    """
    read = entries_reader or read_dirty_entries
    moment = now or datetime.now()
    in_window = window_checker or (lambda symbols: any(_defer_for_session(symbol, moment) for symbol in symbols))
    check_consistency = consistency_checker or _default_consistency_checker
    check_affected = affected_checker or _default_affected_checker(moment)
    clear = clearer or (lambda client, symbol, entries: clear_dirty_entries(client, symbol, entries))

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
        # NO_SOURCE 不计入 snapshot；清理未确认也不能留在 grouped（会混入
        # 后续校验/重建），保留在 Redis key 中由下一轮 read 重新读取重试。
        try:
            removed = clear(redis_client, symbol, no_source_entries)
        except (RedisError, OSError, ValueError, RuntimeError) as exc:
            logger.warning("清除 NO_SOURCE 品种脏标记异常 %s（保留待下次重试）：%s", symbol, exc)
            continue
        if removed is None or removed <= 0:
            log_clear_unconfirmed(symbol, removed, moment)
            continue
        cleared.append(symbol)

    # 本轮快照：symbols/entries/oldest_age 用快照；NO_SOURCE 不计入。
    snapshot = {symbol: list(items) for symbol, items in grouped.items()}

    # 前置受影响桶校验（只读）：一致直接清 dirty，不 build、不窗口等待。
    already_consistent: list[str] = []
    check_failed: list[str] = []
    check_failed_reasons: list[str] = []
    affected_problems: dict[str, list[str]] = {}
    for symbol in sorted(grouped):
        symbol_entries = grouped[symbol]
        try:
            affected_issues = check_affected(symbol, symbol_entries)
        except Exception as exc:  # noqa: BLE001 - 校验异常 fail-closed：不清、不 build
            check_failed.append(symbol)
            check_failed_reasons.append(f"{symbol}: {str(exc)[:160]}")
            grouped.pop(symbol)
            continue
        if affected_issues:
            affected_problems[symbol] = affected_issues
            continue
        try:
            removed = clear(redis_client, symbol, symbol_entries)
        except (RedisError, OSError, ValueError, RuntimeError) as exc:
            logger.warning("清除已一致脏标记异常 %s（保留待下次重试）：%s", symbol, exc)
            grouped.pop(symbol)
            continue
        # 0/None 不能证明已清（key 已无/解析失败/快照不匹配都返回 0）：
        # 不 pop、不计 already_consistent/cleared，保留 dirty 下一轮重试。
        if removed is None or removed <= 0:
            log_clear_unconfirmed(symbol, removed, moment)
            continue
        already_consistent.append(symbol)
        cleared.append(symbol)
        grouped.pop(symbol)

    if repairer is not None:
        repair = repairer
    else:

        def repair(symbols: list[str]) -> RepairOutcome:
            dirty = [entry for symbol in symbols for entry in grouped.get(symbol, [])]
            return repair_symbols(symbols, lock_client=redis_client, entries=dirty)

    # 未定稿桶不能 build/清 dirty：归入 incomplete，定稿后下一轮自动恢复。
    pending_unfinalized = {
        symbol for symbol, reasons in affected_problems.items() if any("未定稿" in reason for reason in reasons)
    }
    window_deferred: list[str] = []
    eligible: list[str] = []
    for symbol in sorted(grouped):
        if symbol in pending_unfinalized:
            continue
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
            logger.error("history_materialization=FAILED 派生修复异常（保留脏标记）：%s", exc)
            outcome = RepairOutcome(repaired=[], deferred=[], failed=sorted(eligible))

    repaired_set = set(outcome.repaired).intersection(eligible)
    lock_deferred = sorted(set(outcome.deferred).intersection(eligible))
    incomplete = sorted(set(pending_unfinalized) | set(outcome.incomplete).intersection(eligible))
    failed_symbols = sorted(set(outcome.failed).intersection(eligible))
    # 防御：注入实现漏报的 eligible 品种按失败处理，不清 dirty。
    unaccounted = set(eligible) - repaired_set - set(lock_deferred) - set(incomplete) - set(failed_symbols)
    failed_symbols.extend(sorted(unaccounted))

    if repaired_set:
        logger.debug(
            "history_materialization=REBUILT symbols=%s entries=%d",
            ",".join(sorted(repaired_set)),
            sum(len(grouped[symbol]) for symbol in repaired_set),
        )

    consistency_failed: list[str] = []
    consistency_reasons: list[str] = []
    for symbol in sorted(repaired_set):
        problems: list[str] = []
        for affected_day in entry_days(grouped[symbol]):
            try:
                problems.extend(check_consistency([symbol], affected_day))
            except Exception as exc:  # noqa: BLE001 - 检查异常按失败保留
                problems.append(f"{symbol}: {affected_day} 一致性检查异常 {exc}")
        if problems:
            consistency_failed.append(symbol)
            consistency_reasons.extend(problems)
            continue
        try:
            removed = clear(redis_client, symbol, grouped[symbol])
        except (RedisError, OSError, ValueError, RuntimeError) as exc:
            logger.warning("清除派生脏标记异常 %s（保留待下次重试）：%s", symbol, exc)
            continue
        # 同前置校验：0/None 语义不可区分，保留 dirty 下一轮重试。
        if removed is None or removed <= 0:
            log_clear_unconfirmed(symbol, removed, moment)
            continue
        cleared.append(symbol)

    oldest_age, oldest_created_at = _oldest_entry_age(snapshot, moment)
    counts: dict[str, int | None] = {
        "symbols": len(snapshot),
        "entries": sum(len(items) for items in snapshot.values()),
        "already_consistent": len(already_consistent),
        "window_deferred": len(window_deferred),
        "lock_deferred": len(lock_deferred),
        "incomplete": len(incomplete),
        "repaired": len(repaired_set),
        "failed": len(set(failed_symbols) | set(check_failed)),
        "consistency_failed": len(consistency_failed),
        "cleared": len(cleared),
        "oldest_age": oldest_age,
    }
    # 只有窗口外真正需要重建才 NEEDS_REBUILD WARNING；其余只走 DEBUG。
    rebuild_symbols = tuple(sorted(symbol for symbol in eligible if symbol in affected_problems))
    log_round(
        counts=counts,
        moment=moment,
        oldest_created_at=oldest_created_at,
        rebuild_symbols=rebuild_symbols,
        rebuild_entries=sum(len(grouped[symbol]) for symbol in rebuild_symbols),
        rebuild_reasons=[reason for symbol in rebuild_symbols for reason in affected_problems[symbol]],
        check_failed=check_failed,
        check_failed_reasons=check_failed_reasons,
        failed_symbols=failed_symbols,
        consistency_failed=consistency_failed,
        consistency_reasons=consistency_reasons,
    )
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
