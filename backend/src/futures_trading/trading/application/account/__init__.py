"""账号域公开接口（G-08-C）。

跨域 / router / processes 只从本包根导入；子模块是实现细节：

- ``service``：账号 CRUD、连接测试、切换/预检（原 ``account_service.py``）；
- ``runtime``：active/retained 运行态判定（原 ``account_runtime.py``）；
- ``write_scope``：账号写作用域（原 ``account_write_scope.py``）；
- ``quota``：用户配额（原 ``quota_service.py``）；
- ``users``：用户生命周期（原 ``user_service.py``）；
- ``environment``：账号环境业务判定（原 ``account_environment.py`` 业务部分）。

保留 ``_quota_dict`` 等内部函数不在此列出；跨域配额检查统一调用包根公开函数。
"""

from __future__ import annotations

from .environment import (
    BROKER_NOT_IN_SIM_HINTS,
    SIM_BROKER_HINT_IDS,
    effective_environment,
    environment_warning,
)
from .quota import (
    DEFAULT_QUOTA,
    QUOTA_FIELDS,
    ensure_backtest_create,
    ensure_instance_create,
    ensure_instance_start,
    ensure_strategy_create,
    ensure_version_create,
    get_quota,
    lock_user_quota,
)
from .runtime import (
    RETAINED_ACTIVE,
    RETAINED_OPEN_ORDERS,
    RETAINED_PENDING,
    RETAINED_POSITION,
    RETAINED_PROTECTIVE,
    SOURCE_ACCOUNTS,
    SOURCE_OPEN_ORDERS,
    SOURCE_PENDING,
    SOURCE_POSITION,
    SOURCE_PROTECTIVE,
    AccountRuntimeRegistry,
    AccountRuntimeSnapshot,
)
from .service import (
    ACCOUNT_DELETED_STOPPED_MESSAGE,
    ACTIVE_ORDER_STATUSES,
    SWITCH_DRAINING_MESSAGE,
    AccountCapacityError,
    AccountEnvironmentLockedError,
    AccountRuntimeUnavailableError,
    AccountService,
    ActiveInstancesRunningError,
    record_account_write_denied,
)
from .users import (
    UserService,
    configure_user_service,
    create_user,
    delete_user,
    get_user_quota,
    list_users,
    reset_password,
    update_quota,
    update_user,
)
from .write_scope import (
    CROSS_OWNER_SCOPE_REQUIRED,
    GLOBAL_SCOPE_ADMIN_ONLY,
    READ_ONLY_OWNER_SCOPE,
    SCOPE_CONFLICT,
    AccountWriteScopeError,
    WriteScope,
)

__all__ = [
    "ACCOUNT_DELETED_STOPPED_MESSAGE",
    "ACTIVE_ORDER_STATUSES",
    "BROKER_NOT_IN_SIM_HINTS",
    "CROSS_OWNER_SCOPE_REQUIRED",
    "DEFAULT_QUOTA",
    "GLOBAL_SCOPE_ADMIN_ONLY",
    "QUOTA_FIELDS",
    "READ_ONLY_OWNER_SCOPE",
    "RETAINED_ACTIVE",
    "RETAINED_OPEN_ORDERS",
    "RETAINED_PENDING",
    "RETAINED_POSITION",
    "RETAINED_PROTECTIVE",
    "SCOPE_CONFLICT",
    "SIM_BROKER_HINT_IDS",
    "SOURCE_ACCOUNTS",
    "SOURCE_OPEN_ORDERS",
    "SOURCE_PENDING",
    "SOURCE_POSITION",
    "SOURCE_PROTECTIVE",
    "SWITCH_DRAINING_MESSAGE",
    "AccountCapacityError",
    "AccountEnvironmentLockedError",
    "AccountRuntimeRegistry",
    "AccountRuntimeSnapshot",
    "AccountRuntimeUnavailableError",
    "AccountService",
    "AccountWriteScopeError",
    "ActiveInstancesRunningError",
    "UserService",
    "WriteScope",
    "configure_user_service",
    "create_user",
    "delete_user",
    "effective_environment",
    "ensure_backtest_create",
    "ensure_instance_create",
    "ensure_instance_start",
    "ensure_strategy_create",
    "ensure_version_create",
    "environment_warning",
    "get_quota",
    "get_user_quota",
    "list_users",
    "lock_user_quota",
    "record_account_write_denied",
    "reset_password",
    "update_quota",
    "update_user",
]
