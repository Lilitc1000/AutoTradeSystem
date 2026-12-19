"""策略应用 facade：稳定的公开命名空间。

拆分后本模块只做 re-export，不再保留任何业务定义。实现分别位于
``catalog`` / ``version`` / ``instance`` / ``state`` / ``live`` 子包。
本文件是 ``application/strategy`` 的公开门面，只 re-export 稳定 API；
新增业务必须写进对应子模块，禁止在此扩展。
"""

from __future__ import annotations

from ....common.account_ports import (
    DRAINING_STATUS as DRAINING_STATUS,
)
from ....common.account_ports import (
    PERMISSION_ACCOUNT_ENV_UNKNOWN,
    PERMISSION_LIVE_DISABLED,
    PERMISSION_OWNER_MISSING,
    PERMISSION_REVOKED_RULE,
    PERMISSION_USER_DELETED,
    PERMISSION_USER_DISABLED,
)
from .catalog import (
    create_strategy,
    delete_strategy,
    get_default_strategy,
    get_strategy,
    list_strategies,
    seed_default_strategy,
)
from .contract.prepare import normalize_strategy_mode as normalize_strategy_mode
from .contract.prepare import parse_subscriptions, plan_subscriptions
from .contract.schema import RISK_PARAMS_SCHEMA, StrategyContractError
from .instance.batch import (
    list_permission_revoked_owners,
    start_strategy_instances,
    stop_instances_by_owner,
    stop_strategy_instances,
)
from .instance.lifecycle import (
    start_instance,
    stop_instance,
)
from .instance.query import ACTIVE_STATUSES, ONLINE_STATUSES
from .instance.query import (
    load_version_snapshot_for_dry_run as load_version_snapshot_for_dry_run,
)
from .instance.service import (
    create_instance,
    delete_instance,
    list_instances,
)
from .live.strategy_runtime_observation import (
    get_active_instances,
    get_instance_status,
    heartbeat,
    list_logs,
    load_runtime_payload,
    log_message,
    owner_exists,
    record_audit,
    record_risk_event,
    set_instance_status,
)
from .state.payload import get_instance_state, list_instance_events, list_instance_resting_orders
from .state.service import (
    append_state_event,
    ensure_risk_limits_frozen,
    set_symbol_phase,
    set_symbol_reason,
)
from .version import (
    add_version,
    delete_version,
    switch_current_version,
)

__all__ = [
    "ACTIVE_STATUSES",
    "DRAINING_STATUS",
    "ONLINE_STATUSES",
    "RISK_PARAMS_SCHEMA",
    "PERMISSION_ACCOUNT_ENV_UNKNOWN",
    "PERMISSION_LIVE_DISABLED",
    "PERMISSION_OWNER_MISSING",
    "PERMISSION_REVOKED_RULE",
    "PERMISSION_USER_DELETED",
    "PERMISSION_USER_DISABLED",
    "StrategyContractError",
    "add_version",
    "append_state_event",
    "create_instance",
    "create_strategy",
    "delete_instance",
    "delete_strategy",
    "ensure_risk_limits_frozen",
    "delete_version",
    "get_active_instances",
    "get_default_strategy",
    "get_instance_state",
    "get_instance_status",
    "get_strategy",
    "heartbeat",
    "list_instance_events",
    "list_instance_resting_orders",
    "list_instances",
    "list_logs",
    "list_permission_revoked_owners",
    "list_strategies",
    "load_runtime_payload",
    "load_version_snapshot_for_dry_run",
    "log_message",
    "normalize_strategy_mode",
    "owner_exists",
    "parse_subscriptions",
    "plan_subscriptions",
    "record_audit",
    "record_risk_event",
    "seed_default_strategy",
    "set_instance_status",
    "set_symbol_phase",
    "set_symbol_reason",
    "start_instance",
    "start_strategy_instances",
    "stop_instance",
    "stop_strategy_instances",
    "switch_current_version",
    "stop_instances_by_owner",
]
