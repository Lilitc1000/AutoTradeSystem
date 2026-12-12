"""tq_stream 派生重建标记与缺口后处理：data_gap → derived_dirty、迟到 1m。

从 ``tq_stream`` 抽出，保持原样迁移（零行为变化）：

- ``_merge_derived_dirty_entries``/``_record_derived_dirty``：薄委托，dirty
  list 合并/写回唯一实现在 ``derived_repair``（tq_stream 不维护第二份）；
- ``_gap_dirty_marks``：缺根/late_final 的 data_gap 需要写 dirty 的周期；
- ``_report_seed_observations``：启动 seed 的截断缺口/历史迟到只记日志，
  从签名上杜绝写 dirty（2026-12-11 启动 repair 噪音回归）；
- ``_record_late_bars``：实时 tick final / TQ final 迟到统一写 dirty 再汇总日志。

日志名沿用 ``tq_stream``：既有巡检/测试按该 logger 过滤（不得改渠道）。
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from typing import Any

from futures_trading.processes.derived_repair import (
    DERIVED_DIRTY_MAX_ENTRIES,
    DERIVED_DIRTY_TTL_SECONDS,
    is_derived_interval,
    merge_dirty_entries,
    record_dirty_entries,
)
from futures_trading.processes.tick_final import LateBarLogReporter
from futures_trading.trading.infrastructure.market_data.bar_aggregation import (
    GapInfo,
)

logger = logging.getLogger("tq_stream")


def _merge_derived_dirty_entries(
    existing_raw: str | None,
    entry: Mapping[str, Any],
    *,
    limit: int = DERIVED_DIRTY_MAX_ENTRIES,
) -> list[dict[str, Any]]:
    """薄委托：dirty list 合并唯一实现在 ``derived_repair.merge_dirty_entries``。

    保留本函数名供既有单测/调用方使用；tq_stream 不再维护第二份合并逻辑。
    """
    return merge_dirty_entries(existing_raw, entry, limit=limit)


def _record_derived_dirty(
    client: Any,
    key: str,
    entry: Mapping[str, Any],
    *,
    ttl: int = DERIVED_DIRTY_TTL_SECONDS,
) -> list[dict[str, Any]]:
    """薄委托：dirty 写回唯一实现在 ``derived_repair.record_dirty_entries``。"""
    return record_dirty_entries(client, key, entry, ttl=ttl)


def _gap_dirty_marks(
    payload: Mapping[str, Any],
) -> list[tuple[str, datetime, str]]:
    """缺根/late_final data_gap 需要写 dirty 的 (interval, bucket_ts, reason)。

    ``_mark_data_gap`` 是嵌套闭包，把“哪些 gap 需要触发派生重建”抽成纯函数
    便于单测；1m/day 等非派生周期不写（1m 由 backfill 补，day 不在修复链）。
    """
    interval = str(payload.get("interval") or "1m")
    if not is_derived_interval(interval):
        return []
    raw = payload.get("gap_start")
    if not raw:
        return []
    try:
        bucket_ts = datetime.fromisoformat(str(raw))
    except ValueError:
        logger.warning("data_gap 的 gap_start 非法（不写 dirty）：%r", raw)
        return []
    reason = "late_final" if payload.get("late_final") else "data_gap"
    return [(interval, bucket_ts, reason)]


def _report_seed_observations(
    symbol: str,
    gaps: Sequence[GapInfo],
    late: Sequence[tuple[str, datetime]],
    *,
    reporter: LateBarLogReporter,
) -> None:
    """启动 seed 的截断缺口/历史迟到只记日志，不写 derived_dirty。

    seed 已用启动 1m 序列补写水位之后的大周期 final；落在水位之前（已
    final 桶）的迟到 1m 以 backfill/build 的官方 K 为准，写 dirty 只会让
    每次重启立即触发 repair 噪音（2026-12-11 实测 16 key/6000 条
    ``seed_late_1m``）。真正实时迟到仍走 ``_record_late_bars``（tick final
    / aggregation 主循环），此处不接收 dirty 写入回调，从签名上杜绝回归。
    日志按 symbol+自然日限频（``LateBarLogReporter``）。
    """
    for gap in gaps:
        if is_derived_interval(gap.interval) and not gap.late:
            logger.info(
                "%s seed 启动截断桶 %s %s 缺 %d 根（等 backfill/build，不写 dirty）",
                symbol,
                gap.interval,
                gap.bucket_ts.isoformat(),
                gap.missing_minutes,
            )
    reporter.report(symbol, "seed", late, dirty=False)


def _record_late_bars(
    symbol: str,
    source: str,
    late: Sequence[tuple[str, datetime]],
    *,
    mark_dirty: Callable[[str, str, datetime], None],
    reporter: LateBarLogReporter,
) -> None:
    """迟到 1m 统一后处理：先逐桶写 derived_dirty，再交日志汇总。

    仅用于**实时** tick final / TQ final 两条路径；启动 seed 的历史迟到走
    ``_report_seed_observations``（只记日志，不写 dirty）。保证“先标记待
    重建、后汇总日志”顺序一致；标记失败由 ``mark_dirty`` 自行降级（不得
    打断行情主循环）。只有 ``DERIVED_INTERVALS``（3m/5m/15m/30m/60m/4h）
    才写 dirty——day 由 backfill 提供、不在修复链内，day 迟到只保留日志，
    不能写 dirty 后又被一致性门禁清掉造成永久缺数据。``late`` 为空时不写
    任何 key，reporter 也不会产生日志。
    """
    for interval, ts in late:
        if not is_derived_interval(interval):
            continue
        mark_dirty(symbol, interval, ts)
    reporter.report(symbol, source, late)
