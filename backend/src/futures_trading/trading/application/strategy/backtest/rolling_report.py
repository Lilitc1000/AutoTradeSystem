"""滚动名单回测的报告摘要与逐日 artifact 组装（auto_turnover）。

- 报告 ``config["universe"]`` 只放摘要（policy/hash/timeline_hash/成员并集/调整次数/
  blocked 窗口/degraded 日/warmup/gate/exit_only_held_at_end）；逐日完整成员
  （含分数、原因、变更）写入 ``{DATA_ROOT}/backtest/{run_id}/universe_timeline.json.gz``；
- static 回测不调用本模块（报告/请求逐位不变）；
- 摘要不含墙钟时间，artifact 的逐日内容由 timeline_hash 覆盖，重跑可复现。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from .rolling_plan import RollingTimeline

NON_PIT_NOTE = (
    "历史重建使用当前注册表、资格分组映射与当前合约乘数（v1 非 PIT）；存在幸存者/资格/乘数偏差，不构成 PIT 历史结论。"
)


def build_universe_summary(
    timeline: RollingTimeline,
    *,
    warmup_records: Sequence[Mapping[str, Any]] = (),
    warmup_bars: int = 0,
    gate_stats: Mapping[str, int] | None = None,
    exit_only_held_at_end: Sequence[Mapping[str, Any]] = (),
    exit_only_released: Sequence[Mapping[str, Any]] = (),
    memory: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """报告/artifact 共用的 universe 摘要（确定性；不含 evaluated_at/时钟）。"""
    summary = timeline.summary()
    records = [dict(row) for row in warmup_records]
    summary["warmup"] = {
        "requested_bars": int(warmup_bars),
        "entries": records,
        "expected_total": sum(int(row.get("expected", warmup_bars)) for row in records),
        "actual_total": sum(int(row.get("actual", 0)) for row in records),
        "insufficient": any(int(row.get("actual", 0)) < int(row.get("expected", warmup_bars)) for row in records),
    }
    summary["gate"] = {str(key): int(value) for key, value in sorted((gate_stats or {}).items())}
    summary["exit_only_held_at_end"] = [dict(row) for row in exit_only_held_at_end]
    summary["exit_only_released"] = [dict(row) for row in exit_only_released]
    summary["memory"] = dict(memory or {})
    summary["non_pit_note"] = NON_PIT_NOTE
    summary["artifact"] = "universe_timeline.json.gz"
    return summary


def build_universe_artifact(
    *,
    run_id: str,
    timeline: RollingTimeline,
    summary: Mapping[str, Any],
) -> dict[str, Any]:
    """写入 ``backend/data/backtest/{run_id}/universe_timeline.json.gz`` 的完整 payload。"""
    return {
        "schema_version": 1,
        "run_id": run_id,
        "universe_policy": dict(timeline.policy),
        "policy_hash": timeline.policy_hash,
        "range": {"start_date": timeline.start_date.isoformat(), "end_date": timeline.end_date.isoformat()},
        "timeline_hash": timeline.timeline_hash,
        "summary": dict(summary),
        "days": [day.to_dict() for day in timeline.days],
    }


__all__ = ["NON_PIT_NOTE", "build_universe_artifact", "build_universe_summary"]
