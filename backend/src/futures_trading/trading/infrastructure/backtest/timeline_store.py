"""回测状态时间线：``timeline.parquet`` 读写（B8-B）。

时间线与实盘 ``strategy_state_events`` 使用同一 event_type/字段 schema
（INV-OBS-06），但回测是内存运行，产物只落
``data/backtest/{run_id}/timeline.parquet``，**不写入** ``strategy_state_events``
（禁止用 ``instance_id=run_id`` 混入实盘事件表），报告 JSONB 只存摘要
（避免时间线撑爆报告）。

- 写入原子替换（临时文件 + ``os.replace``），与权益曲线一致；
- 读取按 ``seq`` 升序，支持 ``symbol/rule_id/event_type`` 过滤与分页；
- 无文件（LEGACY/旧回测）返回空集合，不报错。
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd

from ....common.errors import ValidationError
from .backtest_store import BACKTEST_ROOT, _safe_run_id

# 回测运行时产生的 bar 时间戳是本地 naive 时间（同容器 TZ=Asia/Shanghai）；
# 与 DB ``strategy_state_events``/权益曲线口径一致，输出统一补 +08:00。
LOCAL_TZ = "Asia/Shanghai"

TIMELINE_COLUMNS: tuple[str, ...] = (
    "seq",
    "ts",
    "bar_close_ts",
    "symbol",
    "rule_id",
    "timeframe",
    "event_type",
    "severity",
    "machine_state",
    "phase",
    "intent_id",
    "intent_status",
    "reason",
    "payload_json",
)


def timeline_path(run_id: str) -> Path:
    return BACKTEST_ROOT / _safe_run_id(run_id) / "timeline.parquet"


def delete_timeline(run_id: str) -> bool:
    """删除回测时间线残留（重跑/失败清理）；返回是否实际删除文件。

    回测事件只落 Parquet，不写入 ``strategy_state_events``；因此重跑幂等与
    失败清理都由本函数负责，绝不借用 ``instance_id=run_id`` 混入实盘事件表。
    """
    path = timeline_path(run_id)
    if not path.exists():
        return False
    path.unlink(missing_ok=True)
    return True


def save_timeline(run_id: str, events: list[dict[str, Any]]) -> Path | None:
    """保存时间线（原子写）；空事件删除旧文件并返回 ``None``。"""
    path = timeline_path(run_id)
    if not events:
        path.unlink(missing_ok=True)
        return None
    rows = []
    for event in events:
        payload = event.get("payload")
        payload_json = event.get("payload_json")
        if payload_json is None:
            payload_json = json.dumps(payload or {}, ensure_ascii=False, default=str)
        rows.append(
            {
                "seq": int(event.get("seq") or 0),
                "ts": _localize(event.get("ts")),
                "bar_close_ts": _localize(event.get("bar_close_ts")),
                "symbol": event.get("symbol"),
                "rule_id": event.get("rule_id"),
                "timeframe": event.get("timeframe"),
                "event_type": str(event.get("event_type") or ""),
                "severity": str(event.get("severity") or "INFO"),
                "machine_state": event.get("machine_state"),
                "phase": event.get("phase"),
                "intent_id": event.get("intent_id"),
                "intent_status": event.get("intent_status"),
                "reason": event.get("reason"),
                "payload_json": str(payload_json),
            }
        )
    frame = pd.DataFrame(rows, columns=list(TIMELINE_COLUMNS))
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        frame.to_parquet(tmp, index=False)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
    return path


def load_timeline(
    run_id: str,
    *,
    offset: int = 0,
    limit: int = 500,
    symbol: str | None = None,
    rule_id: str | None = None,
    event_type: str | None = None,
) -> dict[str, Any]:
    """分页读取时间线；返回 ``{items,total,has_more}``。"""
    if offset < 0 or limit <= 0:
        raise ValidationError("offset 必须 ≥0 且 limit 必须为正")
    path = timeline_path(run_id)
    if not path.exists():
        return {"items": [], "total": 0, "has_more": False}
    frame = pd.read_parquet(path)
    if frame.empty:
        return {"items": [], "total": 0, "has_more": False}
    if symbol:
        frame = frame[frame["symbol"] == symbol]
    if rule_id:
        frame = frame[frame["rule_id"] == rule_id]
    if event_type:
        frame = frame[frame["event_type"] == event_type]
    frame = frame.sort_values("seq")
    total = int(len(frame))
    page = frame.iloc[offset : offset + limit]
    items = [_row_to_event(row) for row in page.itertuples(index=False)]
    return {"items": items, "total": total, "has_more": offset + len(items) < total}


def _row_to_event(row: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {}
    raw_payload = getattr(row, "payload_json", None)
    if isinstance(raw_payload, str) and raw_payload:
        try:
            parsed = json.loads(raw_payload)
        except json.JSONDecodeError:
            parsed = {}
        if isinstance(parsed, dict):
            payload = parsed
    return {
        "seq": int(row.seq),
        "ts": _iso(row.ts),
        "bar_close_ts": _iso(row.bar_close_ts),
        "symbol": _none(row.symbol),
        "rule_id": _none(row.rule_id),
        "timeframe": _none(row.timeframe),
        "event_type": str(row.event_type),
        "severity": str(row.severity),
        "machine_state": _none(row.machine_state),
        "phase": _none(row.phase),
        "intent_id": _none(row.intent_id),
        "intent_status": _none(row.intent_status),
        "reason": _none(row.reason),
        "payload": payload,
    }


def _localize(value: Any) -> Any:
    """naive 事件时间按项目本地时区补 +08:00，与 DB/equity 落盘口径一致。"""
    if isinstance(value, datetime) and value.tzinfo is None:
        return value.replace(tzinfo=ZoneInfo(LOCAL_TZ))
    return value


def _iso(value: Any) -> str | None:
    """Parquet 时间 → ISO 字符串；naive 按项目本地时区补 +08:00。"""
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return None
    if pd.isna(value):
        return None
    timestamp = pd.Timestamp(value)
    if timestamp.tzinfo is None:
        timestamp = timestamp.tz_localize(LOCAL_TZ)
    return str(timestamp.isoformat())


def _none(value: Any) -> Any:
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    return value


__all__ = [
    "TIMELINE_COLUMNS",
    "delete_timeline",
    "load_timeline",
    "save_timeline",
    "timeline_path",
]
