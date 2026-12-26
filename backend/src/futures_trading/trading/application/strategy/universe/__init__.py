"""滚动品种范围（Rolling Universe）应用服务公开入口（A 批）。

- ``catalog_payload``：GET /api/universe/catalog 元数据；
- ``preview_universe``：POST /api/universe/preview（stored/computed，不落库）；
- ``list_snapshots`` / ``get_snapshot_detail``：快照历史/明细；
- ``get_instance_universe`` / ``get_instance_universe_history``：实例 DB 状态；
- ``resolve_universe`` / ``store_resolution`` / ``create_instance_universe_state``：
  供 B/C 批（回测/调度/初始化）复用的共享入口。
"""

from __future__ import annotations

from .catalog import catalog_payload
from .instance import (
    APPLICATION_STATUSES,
    STATUS_ACTIVE,
    STATUS_BLOCKED,
    STATUS_EMPTY,
    STATUS_STAGED,
    STATUS_UNINITIALIZED,
    UNIVERSE_SNAPSHOT_MISSING,
    create_instance_universe_state,
    get_instance_universe,
    get_instance_universe_history,
    instance_universe_status,
    load_instance_universe_states,
)
from .member_limit import auto_member_limit, limit_member_dicts, limit_member_symbols
from .preview import MARKER_RELATIVE_PATH, preview_universe, read_finalized_marker
from .resolver import (
    build_catalog_snapshot,
    load_strict_catalog,
    load_symbol_day_bars,
    resolve_catalog_snapshot,
    resolve_universe,
)
from .snapshots import (
    get_snapshot_by_policy_as_of,
    get_snapshot_detail,
    latest_snapshot_as_of,
    list_snapshots,
    store_resolution,
)

__all__ = [
    "APPLICATION_STATUSES",
    "auto_member_limit",
    "MARKER_RELATIVE_PATH",
    "STATUS_ACTIVE",
    "STATUS_BLOCKED",
    "STATUS_EMPTY",
    "STATUS_STAGED",
    "STATUS_UNINITIALIZED",
    "UNIVERSE_SNAPSHOT_MISSING",
    "build_catalog_snapshot",
    "catalog_payload",
    "create_instance_universe_state",
    "get_instance_universe",
    "get_instance_universe_history",
    "get_snapshot_by_policy_as_of",
    "get_snapshot_detail",
    "instance_universe_status",
    "latest_snapshot_as_of",
    "limit_member_dicts",
    "limit_member_symbols",
    "list_snapshots",
    "load_instance_universe_states",
    "load_strict_catalog",
    "load_symbol_day_bars",
    "preview_universe",
    "read_finalized_marker",
    "resolve_catalog_snapshot",
    "resolve_universe",
    "store_resolution",
]
