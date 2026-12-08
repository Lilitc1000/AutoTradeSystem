"""回测产物文件存储：权益曲线落 Parquet，PG 只存摘要与成交明细。

分钟级回测的权益曲线可能有几十万点，塞 JSONB 会显著放大报告体积，
也会拖慢任务列表/报告查询。这里按 run_id 单独落盘，API 按需降采样读取。
"""

from __future__ import annotations

import os
import re
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import pandas as pd

from ....common.errors import ValidationError
from ..market_data.parquet_store import DATA_ROOT

BACKTEST_ROOT = DATA_ROOT / "backtest"


def _safe_run_id(run_id: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", run_id)
    if not safe:
        raise ValidationError("run_id 不能为空")
    return safe


def _run_dir(run_id: str) -> Path:
    return BACKTEST_ROOT / _safe_run_id(run_id)


def equity_path(run_id: str) -> Path:
    return _run_dir(run_id) / "equity.parquet"


def save_equity_curve(run_id: str, points: list[tuple[datetime, Decimal]]) -> Path | None:
    """保存权益曲线（原子写）；空曲线返回 None。"""
    if not points:
        return None
    path = equity_path(run_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    frame = pd.DataFrame(
        [{"ts": ts, "equity": str(equity)} for ts, equity in points]
    )
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        frame.to_parquet(tmp, index=False)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
    return path


def load_equity_curve(run_id: str, max_points: int = 2000) -> list[dict[str, str]]:
    """读取权益曲线并按需等距降采样（保留首尾）。"""
    path = equity_path(run_id)
    if not path.exists():
        return []
    frame = pd.read_parquet(path).sort_values("ts")
    if frame.empty:
        return []
    limit = max(2, max_points)
    if len(frame) > limit:
        # 等距取 limit 个点并强制包含首尾，避免 step 采样多出一点或漏掉末端。
        indices = sorted(
            {round(i * (len(frame) - 1) / (limit - 1)) for i in range(limit)}
        )
        frame = frame.iloc[indices]
    return [
        {"ts": pd.Timestamp(row.ts).isoformat(), "equity": str(row.equity)}
        for row in frame.itertuples(index=False)
    ]


__all__ = ["BACKTEST_ROOT", "equity_path", "save_equity_curve", "load_equity_curve"]
