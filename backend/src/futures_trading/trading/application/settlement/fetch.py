"""结算单自动拉取作业队列（docs/agents/settlement-fetch-design.md §5）。

职责边界：
- 只维护 ``settlement_fetch_jobs`` 的入队 / 抢占 / 释放 / 收敛 / 汇总；
- **不**建立 CTP 会话、不发布 Redis 请求、不导入结算单（由
  ``processes/settlement_fetcher.py`` 编排双通道）；
- 幂等键 = ``UNIQUE(account_id, trading_day, source)``；终态
  ``SUCCESS/EMPTY/EXHAUSTED/CANCELLED`` 不被租约/重试覆盖；
- 时间一律 aware（DB timestamptz / ``now_cst()``），不做 +8 平移；
- 作业表只存调度元数据，不得含原文、客户号或凭证（INV-S3-01）。

状态机（设计 §5）：

``PENDING -> CLAIMED -> SUCCESS | EMPTY | EXHAUSTED | CANCELLED``；
``CLAIMED(lease 过期) -> PENDING``（attempts 已计，不重复计）；
可重试失败回 ``PENDING`` + ``last_error_code``，不设 ``FAILED`` 行状态；
``STANDARD`` 的 ``NO_NEW_SETTLEMENT`` 过主窗口后先扩展到下一交易日补拉窗口，
到补拉窗口结束仍无新单才转 ``EMPTY``；其余空类滞留过窗转 ``EMPTY``，非空类
转 ``EXHAUSTED(window_elapsed)``。
"""

from __future__ import annotations

from .fetch_queue import enqueue, enqueue_login_backfill, enqueue_many
from .fetch_retry import retry_exhausted
from .fetch_state import (
    claim,
    close_stale_windows,
    fail,
    mark_cancelled,
    mark_empty,
    mark_success,
    release,
    release_expired_leases,
    summarize,
)
from .fetch_types import (
    ALREADY_PRESENT_MSG,
    CANCEL_ERRORS,
    EMPTY_LIKE_ERRORS,
    ERROR_ACCOUNT_CHANGED,
    ERROR_ACCOUNT_DELETED,
    ERROR_AUTH,
    ERROR_CREDENTIAL_INVALID,
    ERROR_DATE_MISMATCH,
    ERROR_DAY_UNKNOWN,
    ERROR_DECODE_FAILED,
    ERROR_DEFERRED,
    ERROR_EMPTY,
    ERROR_GATEWAY_UNAVAILABLE,
    ERROR_NETWORK,
    ERROR_NO_NEW_SETTLEMENT,
    ERROR_PARSE_FAILED,
    ERROR_SESSION_CONFLICT,
    ERROR_TOO_LARGE,
    ERROR_UNSUPPORTED_PROFILE,
    LEGACY_WINDOW_ELAPSED,
    NON_RETRY_ERRORS,
    PRIORITY_LOGIN,
    RETRY_NOT_EXHAUSTED,
    RETRY_NOT_FOUND,
    RETRY_REASON_MESSAGES,
    RETRY_UNSUPPORTED_PROFILE,
    RETRY_WINDOW_CLOSED,
    RETRYABLE_ERRORS,
    SINGLE_RETRY_ERRORS,
    STATUS_CANCELLED,
    STATUS_CLAIMED,
    STATUS_EMPTY,
    STATUS_EXHAUSTED,
    STATUS_PENDING,
    STATUS_SUCCESS,
    TERMINAL_STATUSES,
    TRIGGER_LOGIN,
    TRIGGER_MANUAL,
    TRIGGER_RESTART,
    TRIGGER_SCHEDULE,
    EnqueuePlan,
    EnqueueResult,
    FetchJob,
    RetryResult,
)
from .fetch_window import (
    DAY_ONLY_BACKFILL_WINDOW,
    STANDARD_BACKFILL_WINDOW,
    STANDARD_PRIMARY_WINDOW,
    WindowSpec,
    active_window,
    backfill_window,
    format_ctp_trading_day,
    in_any_window,
    normalize_trading_day,
    parse_ctp_trading_day,
    parse_window_spec,
    plan_enqueue,
    primary_window,
    recent_trading_days,
)

__all__ = [
    "ALREADY_PRESENT_MSG",
    "CANCEL_ERRORS",
    "EMPTY_LIKE_ERRORS",
    "EnqueuePlan",
    "EnqueueResult",
    "ERROR_ACCOUNT_CHANGED",
    "ERROR_ACCOUNT_DELETED",
    "ERROR_AUTH",
    "ERROR_CREDENTIAL_INVALID",
    "ERROR_DATE_MISMATCH",
    "ERROR_DAY_UNKNOWN",
    "ERROR_DECODE_FAILED",
    "ERROR_DEFERRED",
    "ERROR_EMPTY",
    "ERROR_GATEWAY_UNAVAILABLE",
    "ERROR_NETWORK",
    "ERROR_NO_NEW_SETTLEMENT",
    "ERROR_PARSE_FAILED",
    "ERROR_SESSION_CONFLICT",
    "ERROR_TOO_LARGE",
    "ERROR_UNSUPPORTED_PROFILE",
    "FetchJob",
    "LEGACY_WINDOW_ELAPSED",
    "NON_RETRY_ERRORS",
    "PRIORITY_LOGIN",
    "RETRYABLE_ERRORS",
    "RETRY_NOT_EXHAUSTED",
    "RETRY_NOT_FOUND",
    "RETRY_REASON_MESSAGES",
    "RETRY_UNSUPPORTED_PROFILE",
    "RETRY_WINDOW_CLOSED",
    "RetryResult",
    "SINGLE_RETRY_ERRORS",
    "STANDARD_BACKFILL_WINDOW",
    "STANDARD_PRIMARY_WINDOW",
    "DAY_ONLY_BACKFILL_WINDOW",
    "STATUS_CANCELLED",
    "STATUS_CLAIMED",
    "STATUS_EMPTY",
    "STATUS_EXHAUSTED",
    "STATUS_PENDING",
    "STATUS_SUCCESS",
    "TERMINAL_STATUSES",
    "TRIGGER_LOGIN",
    "TRIGGER_MANUAL",
    "TRIGGER_RESTART",
    "TRIGGER_SCHEDULE",
    "WindowSpec",
    "active_window",
    "claim",
    "close_stale_windows",
    "enqueue",
    "enqueue_login_backfill",
    "enqueue_many",
    "fail",
    "format_ctp_trading_day",
    "in_any_window",
    "mark_cancelled",
    "mark_empty",
    "mark_success",
    "normalize_trading_day",
    "parse_ctp_trading_day",
    "parse_window_spec",
    "plan_enqueue",
    "primary_window",
    "backfill_window",
    "recent_trading_days",
    "release",
    "release_expired_leases",
    "retry_exhausted",
    "summarize",
]
