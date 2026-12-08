"""平台级保护单服务（M4-G-1：表/状态机/API）。

保护单只减仓；止损与止盈共用同一状态机。执行触发由 trade_gateway 后续接入，
本模块先保证归属、触发价、数量、状态合法。

W12-B（契约 §8.1.6 C07/C08/C09）在此补充：
- 新建/改价前必须确认该账号该合约存在对应方向持仓（柜台快照优先，快照不可用
  fail-closed），并按 tick_size 与持仓均价校验触发价；
- 移动止损已下线（R-08）：新请求 ``trailing_mode != NONE`` 一律 422，
  旧 trailing 行只读、可撤、不迁移；
- OCO 组改价在同一事务内完成，任一腿非 ARMED 即整体回滚；
- 策略维护的保护单（``instance_id`` 非空）禁止人工改价（C08/C09）；策略侧
  只能经 ``update_strategy_protective_order`` 更新本实例自身的 ARMED 单腿。

G-01-E3-C1～C4：原实现已按职责拆分到 ``models`` / ``query`` / ``closed`` / ``quantity_markers`` / ``create``
/ ``edit`` / ``strategy_update`` / ``trigger`` / ``flat_sweep`` / ``quantity_sync``
/ ``roll``；
本模块仅作为稳定公开命名空间 re-export，不保留任何业务定义。
"""

from __future__ import annotations

from .closed import (
    _closed_projection_state as _closed_projection_state,
)
from .closed import (
    _closed_quantity as _closed_quantity,
)
from .closed import (
    list_residual_protective_orders as list_residual_protective_orders,
)
from .closed import (
    protective_closed_quantity as protective_closed_quantity,
)
from .closed import (
    protective_parent_remaining as protective_parent_remaining,
)
from .create import (
    _upsert_bracket as _upsert_bracket,
)
from .create import (
    _UpsertBracketValues as _UpsertBracketValues,
)
from .create import (
    advance_trailing_stop as advance_trailing_stop,
)
from .create import (
    create_protective_order as create_protective_order,
)
from .create import (
    upsert_bracket_from_fill as upsert_bracket_from_fill,
)
from .edit import (
    cancel_protective_order as cancel_protective_order,
)
from .edit import (
    update_oco_group as update_oco_group,
)
from .edit import (
    update_protective_order as update_protective_order,
)
from .flat_sweep import (
    AUDIT_PROTECTIVE_AUTO_CANCEL as AUDIT_PROTECTIVE_AUTO_CANCEL,
)
from .flat_sweep import (
    AUTO_CANCEL_REASON_BROKER_FLAT_CONFIRMED as AUTO_CANCEL_REASON_BROKER_FLAT_CONFIRMED,
)
from .flat_sweep import (
    AUTO_CANCEL_SKIP_ROLL_IN_PROGRESS as AUTO_CANCEL_SKIP_ROLL_IN_PROGRESS,
)
from .flat_sweep import (
    AUTO_CANCEL_SKIP_ROLL_ROW as AUTO_CANCEL_SKIP_ROLL_ROW,
)
from .flat_sweep import (
    AUTO_CANCEL_SOURCE_FILL_SNAPSHOT as AUTO_CANCEL_SOURCE_FILL_SNAPSHOT,
)
from .flat_sweep import (
    AUTO_CANCEL_SOURCE_RECONCILE_SNAPSHOT as AUTO_CANCEL_SOURCE_RECONCILE_SNAPSHOT,
)
from .flat_sweep import (
    _normalized_scopes as _normalized_scopes,
)
from .flat_sweep import (
    _roll_skip_index as _roll_skip_index,
)
from .flat_sweep import (
    _scope_filter as _scope_filter,
)
from .flat_sweep import (
    cancel_flat_armed_protectives as cancel_flat_armed_protectives,
)
from .models import (
    ACTIVE_STATUSES as ACTIVE_STATUSES,
)
from .models import (
    BROKER_SNAPSHOT_FUTURE_TOLERANCE_SECONDS as BROKER_SNAPSHOT_FUTURE_TOLERANCE_SECONDS,
)
from .models import (
    BROKER_SNAPSHOT_MAX_AGE_SECONDS as BROKER_SNAPSHOT_MAX_AGE_SECONDS,
)
from .models import (
    KINDS as KINDS,
)
from .models import (
    PROTECTIVE_FLAT_SWEEP_MIN_AGE_SECONDS as PROTECTIVE_FLAT_SWEEP_MIN_AGE_SECONDS,
)
from .models import (
    PROTECTIVE_RISK_RULE_PREFIX as PROTECTIVE_RISK_RULE_PREFIX,
)
from .models import (
    PROTECTIVE_RISK_SEVERITY as PROTECTIVE_RISK_SEVERITY,
)
from .models import (
    SNAPSHOT_MISSING as SNAPSHOT_MISSING,
)
from .models import (
    SNAPSHOT_OK as SNAPSHOT_OK,
)
from .models import (
    SNAPSHOT_STALE as SNAPSHOT_STALE,
)
from .models import (
    SNAPSHOT_UNRELIABLE as SNAPSHOT_UNRELIABLE,
)
from .models import (
    STATUSES as STATUSES,
)
from .models import (
    TRAILING_MODES as TRAILING_MODES,
)
from .models import (
    ProtectiveError as ProtectiveError,
)
from .models import (
    _check_tick_alignment as _check_tick_alignment,
)
from .models import (
    _check_trigger_range as _check_trigger_range,
)
from .models import (
    _ensure_not_strategy_managed as _ensure_not_strategy_managed,
)
from .models import (
    _fmt as _fmt,
)
from .models import (
    _normalize_contract as _normalize_contract,
)
from .models import (
    _tick_size as _tick_size,
)
from .models import (
    _trigger_when as _trigger_when,
)
from .models import (
    _validate as _validate,
)
from .models import (
    _view as _view,
)
from .quantity_markers import (
    AUDIT_PROTECTIVE_QUANTITY_SYNC as AUDIT_PROTECTIVE_QUANTITY_SYNC,
)
from .quantity_markers import (
    PROTECTIVE_MARKER_REDIS_TIMEOUT_SECONDS as PROTECTIVE_MARKER_REDIS_TIMEOUT_SECONDS,
)
from .quantity_markers import (
    PROTECTIVE_QTY_EXPANDED_MARKER_TTL_SECONDS as PROTECTIVE_QTY_EXPANDED_MARKER_TTL_SECONDS,
)
from .quantity_markers import (
    PROTECTIVE_QUANTITY_SYNC_RULE as PROTECTIVE_QUANTITY_SYNC_RULE,
)
from .quantity_markers import (
    PROTECTIVE_QUANTITY_SYNC_SEVERITY as PROTECTIVE_QUANTITY_SYNC_SEVERITY,
)
from .quantity_markers import (
    PROTECTIVE_QUANTITY_SYNC_THROTTLE_SECONDS as PROTECTIVE_QUANTITY_SYNC_THROTTLE_SECONDS,
)
from .quantity_markers import (
    QUANTITY_SYNC_DEFERRED_GROUP as QUANTITY_SYNC_DEFERRED_GROUP,
)
from .quantity_markers import (
    QUANTITY_SYNC_DEFERRED_INSTANCE_INVALID as QUANTITY_SYNC_DEFERRED_INSTANCE_INVALID,
)
from .quantity_markers import (
    QUANTITY_SYNC_DEFERRED_INSTANCE_UNAVAILABLE as QUANTITY_SYNC_DEFERRED_INSTANCE_UNAVAILABLE,
)
from .quantity_markers import (
    QUANTITY_SYNC_DEFERRED_MARKER_UNAVAILABLE as QUANTITY_SYNC_DEFERRED_MARKER_UNAVAILABLE,
)
from .quantity_markers import (
    QUANTITY_SYNC_DEFERRED_SCOPE_INVALID as QUANTITY_SYNC_DEFERRED_SCOPE_INVALID,
)
from .quantity_markers import (
    QUANTITY_SYNC_DEFERRED_SCOPE_UNAVAILABLE as QUANTITY_SYNC_DEFERRED_SCOPE_UNAVAILABLE,
)
from .quantity_markers import (
    QUANTITY_SYNC_SKIP_FLAT as QUANTITY_SYNC_SKIP_FLAT,
)
from .quantity_markers import (
    QUANTITY_SYNC_SKIP_GROUP_BLOCKED as QUANTITY_SYNC_SKIP_GROUP_BLOCKED,
)
from .quantity_markers import (
    QUANTITY_SYNC_SKIP_NEW_ORDER_GRACE as QUANTITY_SYNC_SKIP_NEW_ORDER_GRACE,
)
from .quantity_markers import (
    QUANTITY_SYNC_SKIP_OCO_NOT_ARMED as QUANTITY_SYNC_SKIP_OCO_NOT_ARMED,
)
from .quantity_markers import (
    _mark_quantity_expanded as _mark_quantity_expanded,
)
from .quantity_markers import (
    _marker_redis_client as _marker_redis_client,
)
from .quantity_markers import (
    _note_quantity_sync_deferred as _note_quantity_sync_deferred,
)
from .quantity_markers import (
    _parse_authoritative_quantity as _parse_authoritative_quantity,
)
from .quantity_markers import (
    _protective_order_within_new_order_grace as _protective_order_within_new_order_grace,
)
from .quantity_markers import (
    _quantity_expanded_marker_key as _quantity_expanded_marker_key,
)
from .quantity_markers import (
    _quantity_text as _quantity_text,
)
from .quantity_markers import (
    _read_quantity_expanded_markers as _read_quantity_expanded_markers,
)
from .quantity_markers import (
    _warn_marker_issue as _warn_marker_issue,
)
from .quantity_sync import (
    _quantity_sync_row_detail as _quantity_sync_row_detail,
)
from .quantity_sync import (
    _QuantitySyncLeg as _QuantitySyncLeg,
)
from .quantity_sync import (
    sync_armed_protective_quantities as sync_armed_protective_quantities,
)
from .query import (
    _account as _account,
)
from .query import (
    _broker_position_snapshot as _broker_position_snapshot,
)
from .query import (
    _get as _get,
)
from .query import (
    _latest_p0_risks as _latest_p0_risks,
)
from .query import (
    _local_avg_price as _local_avg_price,
)
from .query import (
    _require_position_and_price as _require_position_and_price,
)
from .query import (
    list_armed_protective_orders as list_armed_protective_orders,
)
from .query import (
    list_protective_orders as list_protective_orders,
)
from .query import (
    list_stuck_protective_orders as list_stuck_protective_orders,
)
from .query import (
    protective_order_statuses as protective_order_statuses,
)
from .roll import (
    MIGRATED_REASON as MIGRATED_REASON,
)
from .roll import (
    cancel_for_roll as cancel_for_roll,
)
from .roll import (
    create_roll_protectives as create_roll_protectives,
)
from .roll import (
    list_roll_protectives as list_roll_protectives,
)
from .roll import (
    restore_for_roll as restore_for_roll,
)
from .strategy_update import (
    PROTECTIVE_STRATEGY_IDENTITY_MISMATCH as PROTECTIVE_STRATEGY_IDENTITY_MISMATCH,
)
from .strategy_update import (
    PROTECTIVE_STRATEGY_UPDATE_RULE as PROTECTIVE_STRATEGY_UPDATE_RULE,
)
from .strategy_update import (
    PROTECTIVE_STRATEGY_UPDATE_THROTTLE_SECONDS as PROTECTIVE_STRATEGY_UPDATE_THROTTLE_SECONDS,
)
from .strategy_update import (
    _strategy_update_error as _strategy_update_error,
)
from .strategy_update import (
    record_strategy_protective_update_rejection as record_strategy_protective_update_rejection,
)
from .strategy_update import (
    update_strategy_protective_order as update_strategy_protective_order,
)
from .trigger import (
    PROTECTIVE_CANCEL_NO_POSITION_REASON as PROTECTIVE_CANCEL_NO_POSITION_REASON,
)
from .trigger import (
    cancel_armed_protective_without_position as cancel_armed_protective_without_position,
)
from .trigger import (
    claim_triggered as claim_triggered,
)
from .trigger import (
    mark_triggered_result as mark_triggered_result,
)
from .trigger import (
    rearm_protective as rearm_protective,
)

__all__ = [
    "ACTIVE_STATUSES",
    "KINDS",
    "ProtectiveError",
    "STATUSES",
    "TRAILING_MODES",
    "cancel_for_roll",
    "cancel_flat_armed_protectives",
    "cancel_protective_order",
    "create_protective_order",
    "create_roll_protectives",
    "advance_trailing_stop",
    "list_roll_protectives",
    "restore_for_roll",
    "update_oco_group",
    "cancel_armed_protective_without_position",
    "claim_triggered",
    "list_armed_protective_orders",
    "list_protective_orders",
    "list_residual_protective_orders",
    "list_stuck_protective_orders",
    "mark_triggered_result",
    "protective_closed_quantity",
    "protective_order_statuses",
    "protective_parent_remaining",
    "rearm_protective",
    "record_strategy_protective_update_rejection",
    "sync_armed_protective_quantities",
    "update_protective_order",
    "update_strategy_protective_order",
    "upsert_bracket_from_fill",
]
