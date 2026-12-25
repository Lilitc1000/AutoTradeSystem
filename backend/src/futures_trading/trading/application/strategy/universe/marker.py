"""滚动名单维护完成水位：``DATA_ROOT/universe/maintenance_finalized.json`` 原子读写。

C 批由 ``processes.maintenance`` 在当日 core finalize/build 成功且数据已 final 后
原子写（``verify`` 失败也写，``verify_ok`` 记录真实结果）；``strategy_core`` 的
universe 协调器只认 ``trading_day == trading_day_of(now)`` 的当日 marker，无 marker
/旧 marker/周末绝不拿旧数据当今日评估（设计 §6）。

本模块只做文件 IO（同目录临时文件 + ``os.replace`` 原子替换），无 DB/业务状态。
"""

from __future__ import annotations

import contextlib
import json
import os
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from ....infrastructure.market_data import parquet_store

MARKER_SCHEMA_VERSION = 1
MARKER_RELPATH = Path("universe") / "maintenance_finalized.json"


@dataclass(frozen=True)
class MaintenanceMarker:
    """维护完成水位：交易日、完成时间、verify 是否通过。"""

    trading_day: date
    finalized_at: datetime
    verify_ok: bool


def default_marker_path(data_root: Path | str | None = None) -> Path:
    """默认 marker 路径；``data_root`` 缺省取 ``parquet_store.DATA_ROOT``（同源注入）。"""
    if data_root is None:
        data_root = parquet_store.DATA_ROOT
    return Path(data_root) / MARKER_RELPATH


def write_maintenance_marker(
    trading_day: date,
    *,
    verify_ok: bool,
    finalized_at: datetime | None = None,
    path: Path | str | None = None,
    data_root: Path | str | None = None,
) -> Path:
    """原子写当日 marker：同目录临时文件 → flush/fsync → ``os.replace``。

    失败直接抛异常由调用方记日志；不留下半写 JSON（读取方只接受合法 schema）。
    """
    target = Path(path) if path is not None else default_marker_path(data_root)
    target.parent.mkdir(parents=True, exist_ok=True)
    moment = finalized_at if finalized_at is not None else datetime.now()
    payload = {
        "schema_version": MARKER_SCHEMA_VERSION,
        "trading_day": trading_day.isoformat(),
        "finalized_at": moment.isoformat(),
        "verify_ok": bool(verify_ok),
    }
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, target)
    finally:
        with contextlib.suppress(OSError):
            if tmp.exists():
                tmp.unlink()
    return target


def parse_maintenance_marker(payload: object) -> MaintenanceMarker | None:
    """解析 marker 对象；任何字段缺失/非法返回 None（调用方视为无 marker）。"""
    if not isinstance(payload, dict):
        return None
    raw_day = payload.get("trading_day")
    raw_at = payload.get("finalized_at")
    raw_verify = payload.get("verify_ok")
    if not isinstance(raw_day, str) or not isinstance(raw_at, str) or not isinstance(raw_verify, bool):
        return None
    try:
        day = date.fromisoformat(raw_day)
        at = datetime.fromisoformat(raw_at)
    except ValueError:
        return None
    return MaintenanceMarker(trading_day=day, finalized_at=at, verify_ok=raw_verify)


def read_maintenance_marker(
    path: Path | str | None = None, *, data_root: Path | str | None = None
) -> MaintenanceMarker | None:
    """读 marker：不存在/损坏/字段非法一律 None（不抛异常，由协调器告警/重试）。"""
    target = Path(path) if path is not None else default_marker_path(data_root)
    try:
        text = target.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    try:
        payload = json.loads(text)
    except ValueError:
        return None
    return parse_maintenance_marker(payload)


__all__ = [
    "MARKER_RELPATH",
    "MARKER_SCHEMA_VERSION",
    "MaintenanceMarker",
    "default_marker_path",
    "parse_maintenance_marker",
    "read_maintenance_marker",
    "write_maintenance_marker",
]
