"""repair_worker 轮次日志与节流：正常不刷 INFO，真不一致/失败才 WARNING。

日志口径（与 repair_worker 的计数解耦）：
- 已一致/窗口等待/成功重建 → 最多 DEBUG（``history_materialization=idle``）；
- 真不一致且本轮需要重建 → 同 symbols 状态按 ``ATS_DERIVED_REPAIR_SUMMARY_INTERVAL``
  （默认 600s）节流的 ``NEEDS_REBUILD`` WARNING；
- 校验异常 → ``CHECK_FAILED`` WARNING；build/一致性失败 → ``FAILED`` WARNING；
- compare-delete 返回 0/None（无法确认清除）→ ``CLEAR_UNCONFIRMED`` WARNING；
- 最老 dirty 超过 2 个交易日 → ``OLDEST_AGE_OVERDUE`` WARNING（按同一间隔节流）；
- 无 dirty 完全不输出，并清空节流状态。
"""

from __future__ import annotations

import logging
import os
from datetime import datetime
from typing import Any

from futures_trading.common.trading_calendar import TradingCalendarError, previous_trading_day, trading_day_of

logger = logging.getLogger("repair_worker")

# NEEDS_REBUILD WARNING 的同状态最小间隔（秒）；状态（symbol 集合）变化立即输出。
DEFAULT_SUMMARY_LOG_INTERVAL_SECONDS = 600
SUMMARY_LOG_INTERVAL_ENV = "ATS_DERIVED_REPAIR_SUMMARY_INTERVAL"
# 模块级节流状态：``signature`` 为上次 WARNING 的 symbols 状态，
# ``last_info_at`` 为上次 WARNING 的时刻。只假定由单线程主轮询更新。
_SUMMARY_THROTTLE: dict[str, Any] = {"signature": None, "last_info_at": None}
# 清理未确认/超龄告警的独立节流状态（不与 NEEDS_REBUILD 状态互相覆盖）。
_CLEAR_WARN_AT: dict[str, datetime] = {}
_OLDEST_WARN_AT: dict[str, datetime | None] = {"last_at": None}
# INV-DIRTY-02：最老 dirty 允许跨过的交易日数；超过即告警（2 个交易日内正常）。
OLDEST_AGE_ALLOWED_TRADING_DAYS = 2


def _configured_summary_interval() -> int:
    """读取 NEEDS_REBUILD 节流间隔（秒）；默认 600，非法/非正数回退默认。"""
    raw = os.getenv(SUMMARY_LOG_INTERVAL_ENV, "").strip()
    if not raw:
        return DEFAULT_SUMMARY_LOG_INTERVAL_SECONDS
    try:
        value = int(raw)
    except ValueError:
        value = 0
    if value <= 0:
        logger.warning("%s=%r 非法，回退默认 %ss", SUMMARY_LOG_INTERVAL_ENV, raw, DEFAULT_SUMMARY_LOG_INTERVAL_SECONDS)
        return DEFAULT_SUMMARY_LOG_INTERVAL_SECONDS
    return value


def reset_summary_throttle() -> None:
    """清空 WARNING 节流状态（测试注入 clock / 进程重启 / 无 dirty 轮次）。"""
    _SUMMARY_THROTTLE["signature"] = None
    _SUMMARY_THROTTLE["last_info_at"] = None
    _CLEAR_WARN_AT.clear()
    _OLDEST_WARN_AT["last_at"] = None


def log_clear_unconfirmed(symbol: str, removed: int | None, moment: datetime) -> None:
    """compare-delete 返回 0/None 时告警：保留 dirty，下一轮重试（按 symbol 节流）。

    0 不能证明“已清”：``clear_dirty_entries`` 在 key 已不存在、解析失败、
    快照不匹配时都返回 0，语义不可区分；按 fail-closed 保留 dirty。
    """
    previous = _CLEAR_WARN_AT.get(symbol)
    if previous is not None and 0 <= (moment - previous).total_seconds() < _configured_summary_interval():
        return
    _CLEAR_WARN_AT[symbol] = moment
    logger.warning(
        "history_materialization=CLEAR_UNCONFIRMED symbol=%s removed=%s（无法确认清除，保留 dirty 下一轮重试）",
        symbol,
        removed,
    )


def _is_oldest_age_overdue(oldest_created_at: datetime | None, moment: datetime) -> bool:
    """最老 dirty 是否超过 ``OLDEST_AGE_ALLOWED_TRADING_DAYS`` 个交易日。

    按交易日历比较，周末/节假日不计入；日历不可用/越界时 fail-soft 返回
    False（只影响告警，不影响修复/清 dirty）。
    """
    if oldest_created_at is None:
        return False
    try:
        oldest_day = trading_day_of(oldest_created_at)
        limit_day = trading_day_of(moment)
        for _ in range(OLDEST_AGE_ALLOWED_TRADING_DAYS):
            limit_day = previous_trading_day(limit_day)
    except (TradingCalendarError, TypeError, ValueError, OSError):
        return False
    return oldest_day < limit_day


def _should_log_oldest_warning(moment: datetime) -> bool:
    """超龄告警按同一间隔节流（不恢复每分钟 INFO）。"""
    last = _OLDEST_WARN_AT.get("last_at")
    if isinstance(last, datetime) and 0 <= (moment - last).total_seconds() < _configured_summary_interval():
        return False
    _OLDEST_WARN_AT["last_at"] = moment
    return True


def _should_log_rebuild_warning(symbols: tuple[str, ...], moment: datetime) -> bool:
    """NEEDS_REBUILD 是否输出 WARNING：symbol 集合变化立即输出，否则按时间节流。"""
    last = _SUMMARY_THROTTLE.get("last_info_at")
    if (
        _SUMMARY_THROTTLE.get("signature") == symbols
        and isinstance(last, datetime)
        and 0 <= (moment - last).total_seconds() < _configured_summary_interval()
    ):
        return False
    _SUMMARY_THROTTLE["signature"] = symbols
    _SUMMARY_THROTTLE["last_info_at"] = moment
    return True


def _format_reasons(reasons: list[str], *, limit: int = 3, width: int = 200) -> str:
    """把原因列表压成单行（最多 ``limit`` 条，超出只报数量）。"""
    text = "; ".join(reason[:width] for reason in reasons[:limit])
    if len(reasons) > limit:
        text = f"{text}; ...另有 {len(reasons) - limit} 项"
    return text or "n/a"


def log_round(
    *,
    counts: dict[str, int | None],
    moment: datetime,
    oldest_created_at: datetime | None = None,
    rebuild_symbols: tuple[str, ...],
    rebuild_entries: int,
    rebuild_reasons: list[str],
    check_failed: list[str],
    check_failed_reasons: list[str],
    failed_symbols: list[str],
    consistency_failed: list[str],
    consistency_reasons: list[str],
) -> None:
    """输出一轮日志；正常轮次只 DEBUG，无 dirty 不输出并清空节流。"""
    if rebuild_symbols and _should_log_rebuild_warning(rebuild_symbols, moment):
        logger.warning(
            "history_materialization=NEEDS_REBUILD symbols=%s entries=%d reasons=%s",
            ",".join(rebuild_symbols),
            rebuild_entries,
            _format_reasons(rebuild_reasons),
        )
    if _is_oldest_age_overdue(oldest_created_at, moment) and _should_log_oldest_warning(moment):
        oldest_age = counts.get("oldest_age")
        logger.warning(
            "history_materialization=OLDEST_AGE_OVERDUE oldest_age=%ss oldest_created_at=%s"
            "（超过 %d 个交易日未收敛，符合 INV-DIRTY-02 告警）",
            oldest_age if oldest_age is not None else "n/a",
            oldest_created_at.isoformat() if oldest_created_at is not None else "n/a",
            OLDEST_AGE_ALLOWED_TRADING_DAYS,
        )
    if check_failed:
        logger.warning(
            "history_materialization=CHECK_FAILED symbols=%s reasons=%s",
            ",".join(check_failed),
            _format_reasons(check_failed_reasons),
        )
    if failed_symbols or consistency_failed:
        reasons = [f"{symbol}: 重建/修复失败" for symbol in failed_symbols] + consistency_reasons
        logger.warning(
            "history_materialization=FAILED symbols=%s failed=%d consistency_failed=%d reasons=%s",
            ",".join(sorted(set(failed_symbols) | set(consistency_failed))),
            len(failed_symbols),
            len(consistency_failed),
            _format_reasons(reasons),
        )
        return
    if not counts["symbols"]:
        reset_summary_throttle()
        return
    oldest_text = f"{counts['oldest_age']}s" if counts["oldest_age"] is not None else "n/a"
    logger.debug(
        "history_materialization=idle symbols=%d entries=%d already_consistent=%d"
        " window_deferred=%d lock_deferred=%d incomplete=%d repaired=%d failed=%d"
        " consistency_failed=%d cleared=%d oldest_age=%s",
        int(counts["symbols"] or 0),
        int(counts["entries"] or 0),
        int(counts["already_consistent"] or 0),
        int(counts["window_deferred"] or 0),
        int(counts["lock_deferred"] or 0),
        int(counts["incomplete"] or 0),
        int(counts["repaired"] or 0),
        int(counts["failed"] or 0),
        int(counts["consistency_failed"] or 0),
        int(counts["cleared"] or 0),
        oldest_text,
    )
