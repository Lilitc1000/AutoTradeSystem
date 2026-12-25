"""``POST /api/universe/preview`` 用例：ready 判定 + stored/computed + 不落库。

- 只读 DB/文件/交易日历；不写 snapshot/instance/application/audit；
- as_of 省略时：最新 ``universe/maintenance_finalized.json`` → 否则最新快照 as_of
  → 都没有 422 ``UNIVERSE_DATA_NOT_READY``；
- 显式 as_of 必须是交易日且 ≤ 最新 finalized 日（无 marker 时以最新快照日为准）；
- 同 ``(policy_hash, as_of)`` 已有快照：直接回 stored 响应（预览=实际应用）；
  否则用 shared resolver 计算并回 source=computed（不落库）。
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

from .....common import trading_calendar
from .....common.trading_calendar import TradingCalendarError
from ....domain.universe import (
    UniverseError,
    normalize_auto_universe,
    universe_policy_hash,
)
from ....domain.universe.policy import is_auto_universe
from ....infrastructure.market_data import parquet_store
from ....infrastructure.persistence.database import database
from . import resolver as universe_resolver
from . import snapshots as snapshot_store

MARKER_RELATIVE_PATH = Path("universe") / "maintenance_finalized.json"


def _data_root() -> Path:
    return Path(parquet_store.DATA_ROOT)


def read_finalized_marker(data_root: Path | None = None) -> date | None:
    """读取 ``DATA_ROOT/universe/maintenance_finalized.json`` 的 ``trading_day``。

    缺失返回 None；存在但损坏/字段非法 → 503 ``UNIVERSE_DATA_UNAVAILABLE``
    （不把坏 marker 当无 marker 猜测）。
    """
    root = data_root if data_root is not None else _data_root()
    path = root / MARKER_RELATIVE_PATH
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("marker 不是 JSON 对象")
        trading_day = raw.get("trading_day")
        if not isinstance(trading_day, str) or not trading_day.strip():
            raise ValueError("marker 缺少 trading_day")
        return date.fromisoformat(trading_day.strip())
    except (OSError, ValueError, TypeError) as exc:
        raise UniverseError(
            "UNIVERSE_DATA_UNAVAILABLE",
            f"maintenance_finalized marker 不可用：{type(exc).__name__}: {exc}",
            status_code=503,
        ) from exc


def _parse_as_of(value: str | None) -> date | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError as exc:
        raise UniverseError(
            "UNIVERSE_AS_OF_INVALID",
            "as_of_trading_day 必须是 YYYY-MM-DD 合法日期",
            status_code=422,
            path="/as_of_trading_day",
        ) from exc


async def preview_universe(
    *,
    policy: object,
    as_of_trading_day: str | None = None,
) -> dict[str, Any]:
    """预览自动跟踪参考名单；不落库、不排期、不返回 owner/account 字段。"""
    normalized = normalize_auto_universe(policy, path="/policy")
    if not is_auto_universe(normalized):
        raise UniverseError("UNIVERSE_POLICY_INVALID", "只有 auto_turnover policy 可以预览", path="/policy")
    policy_hash = universe_policy_hash(normalized)
    explicit = _parse_as_of(as_of_trading_day)
    root = _data_root()
    if not root.is_dir():
        raise UniverseError(
            "UNIVERSE_DATA_UNAVAILABLE",
            "行情数据根不可用，无法预览自动跟踪名单",
            status_code=503,
        )
    marker_date = read_finalized_marker(root)

    async with database.session() as session:
        latest_as_of = await snapshot_store.latest_snapshot_as_of(session)
        # 最新 finalized 日：marker 优先；无 marker 时以最新快照日为上界（默认取该日）。
        ceiling = marker_date if marker_date is not None else latest_as_of
        if ceiling is None:
            raise UniverseError(
                "UNIVERSE_DATA_NOT_READY",
                "尚无 finalized 行情日或历史快照，自动跟踪名单暂不可预览",
                status_code=422,
            )
        as_of = explicit if explicit is not None else ceiling
        try:
            trading = bool(trading_calendar.is_trading_day(as_of))
        except TradingCalendarError as exc:
            raise UniverseError(
                "UNIVERSE_DATA_UNAVAILABLE",
                f"交易日历不可用：{exc}",
                status_code=503,
            ) from exc
        if not trading or as_of > ceiling:
            raise UniverseError(
                "UNIVERSE_AS_OF_INVALID",
                "as_of_trading_day 必须是已 finalized 的交易日且不晚于最新 finalized 日",
                status_code=422,
                context={
                    "as_of_trading_day": as_of.isoformat(),
                    "latest_finalized_day": ceiling.isoformat(),
                },
                path="/as_of_trading_day",
            )
        existing = await snapshot_store.get_snapshot_by_policy_as_of(session, policy_hash, as_of)
        if existing is not None:
            items = await snapshot_store.load_snapshot_items(session, int(existing.id))
            return snapshot_store.preview_from_snapshot(existing, items)

    # 未命中既有快照：shared resolver 计算（不落库）。
    resolution = universe_resolver.resolve_universe(normalized, as_of, data_root=root)
    return resolution.to_preview_dict(source="computed")


__all__ = ["MARKER_RELATIVE_PATH", "preview_universe", "read_finalized_marker"]
