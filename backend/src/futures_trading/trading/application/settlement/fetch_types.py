"""结算单自动拉取作业队列的共享类型、状态/错误码常量与时间 helper。

本模块是 ``fetch.py`` 拆分后的最低层：只依赖标准库、common 与持久化模型，
不 import 任何入队/窗口/状态机实现，供其余 ``fetch_*`` 模块单向复用。
``FetchJob.from_row`` 需要读取 ORM 行字段，因此这里保留对模型的类型依赖。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime, time

from ....common.beijing_time import now_cst, to_cst
from ...infrastructure.persistence.models import SettlementFetchJob

# 日志通道沿用原 fetch 模块名：caplog、运维过滤与既有告警规则都按该名匹配，
# 拆分不得改变可观测面。
logger = logging.getLogger("futures_trading.trading.application.settlement.fetch")

STATUS_PENDING = "PENDING"
STATUS_CLAIMED = "CLAIMED"
STATUS_SUCCESS = "SUCCESS"
STATUS_EMPTY = "EMPTY"
STATUS_EXHAUSTED = "EXHAUSTED"
STATUS_CANCELLED = "CANCELLED"
TERMINAL_STATUSES = (STATUS_SUCCESS, STATUS_EMPTY, STATUS_EXHAUSTED, STATUS_CANCELLED)

TRIGGER_SCHEDULE = "schedule"
TRIGGER_RESTART = "restart"
TRIGGER_LOGIN = "login"
TRIGGER_MANUAL = "manual"
PRIORITY_LOGIN = 10

# 有限失败枚举（设计 §7）。可重试失败回 PENDING；终态必须落 code。
ERROR_NETWORK = "NETWORK"
ERROR_AUTH = "AUTH"
ERROR_EMPTY = "EMPTY"
# 目标交易日柜台尚无新结算单（如当日无交易，柜台仍返回上一交易日结算单）。
# 与 EMPTY 同属“空类”：窗口内持续重试，只有过窗才收敛为 EMPTY，不算失败。
ERROR_NO_NEW_SETTLEMENT = "NO_NEW_SETTLEMENT"
ERROR_DATE_MISMATCH = "DATE_MISMATCH"
ERROR_TOO_LARGE = "TOO_LARGE"
ERROR_DECODE_FAILED = "DECODE_FAILED"
ERROR_PARSE_FAILED = "PARSE_FAILED"
ERROR_SESSION_CONFLICT = "SESSION_CONFLICT"
ERROR_GATEWAY_UNAVAILABLE = "GATEWAY_UNAVAILABLE"
ERROR_ACCOUNT_DELETED = "ACCOUNT_DELETED"
ERROR_ACCOUNT_CHANGED = "ACCOUNT_CHANGED"
ERROR_CREDENTIAL_INVALID = "CREDENTIAL_INVALID"
ERROR_DAY_UNKNOWN = "DAY_UNKNOWN"
# 账号 profile 不支持结算拉取（SIMNOW_7X24）。历史遗留 job 被 claim 后直接
# 取消，不发起任何会话；入队/人工 retry 阶段应更早跳过。
ERROR_UNSUPPORTED_PROFILE = "UNSUPPORTED_PROFILE"
# 当前不可直连（D 通道）：不在该 job 的精确结算窗口 / CTP 服务窗口内，或
# 运行态暂不满足。不建会话、回 PENDING 等到下一窗口。不是终态；终态仍由
# 窗口关闭扫描收敛。
ERROR_DEFERRED = "DEFERRED"
# 覆盖不可恢复的人工/账号类失败。
CANCEL_ERRORS = frozenset(
    {
        ERROR_ACCOUNT_DELETED,
        ERROR_ACCOUNT_CHANGED,
        ERROR_CREDENTIAL_INVALID,
        ERROR_DAY_UNKNOWN,
        ERROR_UNSUPPORTED_PROFILE,
    }
)
# 重试会造成重复放大或上游明确要求“最多 1 次”的失败。
SINGLE_RETRY_ERRORS = frozenset({ERROR_DECODE_FAILED, ERROR_PARSE_FAILED})
NON_RETRY_ERRORS = frozenset({ERROR_TOO_LARGE})
RETRYABLE_ERRORS = frozenset(
    {
        ERROR_NETWORK,
        ERROR_AUTH,
        ERROR_DATE_MISMATCH,
        ERROR_SESSION_CONFLICT,
        ERROR_GATEWAY_UNAVAILABLE,
        ERROR_DEFERRED,
    }
)
# 空类错误：窗口内不算失败、不因 attempts 提前收敛，只有窗口关闭才落 EMPTY。
EMPTY_LIKE_ERRORS = frozenset({ERROR_EMPTY, ERROR_NO_NEW_SETTLEMENT})

LEGACY_WINDOW_ELAPSED = "WINDOW_ELAPSED"
ALREADY_PRESENT_MSG = "already_present"
_ERROR_MSG_LIMIT = 256

# 人工复活（运维 CLI ``--retry``）拒绝原因：EXHAUSTED，或“无新结算单”的 EMPTY
# 可复活；其余终态一律拒绝。
RETRY_NOT_FOUND = "not_found"
RETRY_NOT_EXHAUSTED = "not_exhausted"
RETRY_WINDOW_CLOSED = "window_closed"
RETRY_UNSUPPORTED_PROFILE = "unsupported_profile"
RETRY_REASON_MESSAGES = {
    RETRY_NOT_FOUND: "作业不存在",
    RETRY_NOT_EXHAUSTED: "仅 EXHAUSTED 或 NO_NEW_SETTLEMENT 的 EMPTY 可人工复活",
    RETRY_WINDOW_CLOSED: "拉取窗口已全部关闭，无法复活",
    RETRY_UNSUPPORTED_PROFILE: "账号 CTP 服务窗口 profile 不支持结算拉取（SIMNOW_7X24）",
}


def _now(now: datetime | None = None) -> datetime:
    return now if now is not None else now_cst()


def _local(moment: datetime) -> datetime:
    """统一到 CST aware（仅做时区换算，不做 +8 平移）。"""
    return to_cst(moment)


def _truncate(text: str | None) -> str | None:
    if text is None:
        return None
    return text[:_ERROR_MSG_LIMIT]


@dataclass(frozen=True)
class WindowSpec:
    """``HH:MM-HH:MM`` 的本地时刻窗口（半开区间）。"""

    start: time
    end: time

    def contains(self, local: datetime) -> bool:
        moment = local.time().replace(tzinfo=None)
        return self.start <= moment < self.end


@dataclass(frozen=True)
class EnqueuePlan:
    next_attempt_at: datetime
    window_deadline: datetime


@dataclass(frozen=True)
class EnqueueResult:
    """一次批量入队的统计（终态行不复活、窗口已关闭/不支持跳过）。"""

    candidates: int
    written: int
    skipped_window: int
    skipped_unsupported: int = 0


@dataclass(frozen=True)
class FetchJob:
    """claim 返回的作业视图（脱离 session 后可安全传递）。"""

    id: int
    account_id: int
    trading_day: date
    source: str
    status: str
    priority: int
    attempts: int
    max_attempts: int
    next_attempt_at: datetime
    window_deadline: datetime
    lease_owner: str | None
    lease_expires_at: datetime | None
    trigger: str
    last_error_code: str | None
    last_error_msg: str | None

    @classmethod
    def from_row(cls, row: SettlementFetchJob) -> FetchJob:
        return cls(
            id=int(row.id),
            account_id=int(row.account_id),
            trading_day=row.trading_day,
            source=row.source,
            status=row.status,
            priority=int(row.priority),
            attempts=int(row.attempts),
            max_attempts=int(row.max_attempts),
            next_attempt_at=row.next_attempt_at,
            window_deadline=row.window_deadline,
            lease_owner=row.lease_owner,
            lease_expires_at=row.lease_expires_at,
            trigger=row.trigger,
            last_error_code=row.last_error_code,
            last_error_msg=row.last_error_msg,
        )


@dataclass(frozen=True)
class RetryResult:
    """人工复活结果（CLI 退出码/审计由调用方映射）。"""

    ok: bool
    reason: str | None = None
    job_id: int | None = None
    account_id: int | None = None
    trading_day: date | None = None
    previous_status: str | None = None

    @property
    def message(self) -> str | None:
        return RETRY_REASON_MESSAGES.get(self.reason) if self.reason else None
