"""滚动名单回测逐日 artifact 存储：``data/backtest/{run_id}/universe_timeline.json.gz``。

- 原子写（临时文件 + ``os.replace``）；gzip ``mtime=0`` + 规范化 JSON（键排序、
  紧凑分隔符）保证同一 payload 重跑字节级可复现；
- 读取缺失返回 ``None``（路由 404，不伪造/不回退旧报告）；static/旧报告不产生该文件；
- 与 ``timeline.parquet`` 同目录（``backtest_store.BACKTEST_ROOT``），不写 DB。
"""

from __future__ import annotations

import gzip
import json
import os
from pathlib import Path
from typing import Any

from .....common.errors import ValidationError
from ....infrastructure.backtest.backtest_store import BACKTEST_ROOT, _safe_run_id

UNIVERSE_TIMELINE_FILENAME = "universe_timeline.json.gz"


def universe_timeline_path(run_id: str) -> Path:
    return BACKTEST_ROOT / _safe_run_id(run_id) / UNIVERSE_TIMELINE_FILENAME


def _canonical_bytes(payload: dict[str, Any]) -> bytes:
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return text.encode("utf-8")


def save_universe_timeline(run_id: str, payload: dict[str, Any]) -> Path:
    """规范化 JSON → gzip（mtime=0）原子写；返回落盘路径。"""
    path = universe_timeline_path(run_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = _canonical_bytes(payload)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with tmp.open("wb") as raw, gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as handle:
            handle.write(data)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
    return path


def load_universe_timeline(run_id: str) -> dict[str, Any] | None:
    """读取 artifact；缺失/损坏/非对象返回 None（路由按 404 处理，不伪造）。"""
    path = universe_timeline_path(run_id)
    if not path.is_file():
        return None
    try:
        with gzip.open(path, "rb") as handle:
            raw = handle.read()
        payload = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, EOFError):
        return None
    if not isinstance(payload, dict):
        return None
    return payload


def delete_universe_timeline(run_id: str) -> bool:
    """清理重跑/失败任务的旧 artifact；返回是否实际删除。"""
    try:
        path = universe_timeline_path(run_id)
    except ValidationError:
        return False
    if not path.exists():
        return False
    path.unlink(missing_ok=True)
    return True


__all__ = [
    "UNIVERSE_TIMELINE_FILENAME",
    "delete_universe_timeline",
    "load_universe_timeline",
    "save_universe_timeline",
    "universe_timeline_path",
]
