"""对账可观测性：失败分类、重试元数据与状态 payload（fail-closed 不变量不变）。

职责：
- 把对账/重启同步/启动预检的失败归类为稳定的 ``ReconcileFailureClass``，
  供 Redis 对账状态与 ``GET /api/trading/reconciliation`` 展示；
- 维护每账号的对账元数据（``last_sync_at`` / ``last_success_at`` /
  ``retry_count`` / ``next_retry_at``）；
- 构建对账 payload（保留旧字段，新增字段带当前默认值）。

边界：本模块**不做任何 I/O**（不碰 CTP/DB/Redis）；Redis 状态写入由
``reconcile_status_store`` 负责。分类只影响可观测性与重试节奏，不改变
``reconciled`` 门控——查询失败绝不能当成“柜台无数据”放行。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any

from pydantic import ValidationError as PydanticValidationError
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError

from ....common.errors import ValidationError

# 连续失败后的重试退避（秒）：2/4/8/16/30，最多 30s，避免故障期风暴。
RETRY_BACKOFF_SECONDS = 2.0
RETRY_BACKOFF_MAX_SECONDS = 30.0

# 启动预检失败后的重试间隔（秒）：进程不退出，degraded 状态下持续自检。
PREFLIGHT_RETRY_SECONDS = 10.0


class ReconcileFailureClass(StrEnum):
    """对账/同步失败分类（稳定字符串，前端与告警按此聚合）。"""

    NONE = "NONE"
    # 柜台查询/会话异常：超时、ErrorID!=0、未登录、连接断开。
    # 绝不能因为查询失败而把柜台当成“无订单/无持仓”。
    QUERY_UNAVAILABLE = "QUERY_UNAVAILABLE"
    # 本地 PostgreSQL 查询/写入异常（schema 已存在）。
    LOCAL_DB = "LOCAL_DB"
    # 本地 Redis 读写/ping 异常。
    LOCAL_REDIS = "LOCAL_REDIS"
    # 关键表/列缺失（启动预检或查询时发现），必须迁移后才能对账。
    SCHEMA_MISMATCH = "SCHEMA_MISMATCH"
    # 配置错误（账号/连接参数/加密设置校验失败）。
    CONFIG_ERROR = "CONFIG_ERROR"
    # 查询本身成功，但本地投影与柜台存在持仓/委托/成交差异。
    BROKER_DIFF = "BROKER_DIFF"
    # 对账通过且本轮从柜台补入了外部订单/成交（信息性，不是失败）。
    EXTERNAL_BACKFILL = "EXTERNAL_BACKFILL"
    UNKNOWN = "UNKNOWN"


class SchemaMismatchError(RuntimeError):
    """关键表/列缺失（启动预检或查询路径显式抛出，便于稳定分类）。"""


# 本地库关键结构（与 models.py 对齐；缺列时对账结果不可信）。
REQUIRED_SCHEMA_COLUMNS: dict[str, tuple[str, ...]] = {
    "orders": (
        "id",
        "order_id",
        "account_id",
        "contract",
        "direction",
        "offset",
        "quantity",
        "status",
        "filled_quantity",
        "order_ref",
        "front_id",
        "session_id",
    ),
    "trades": (
        "id",
        "order_pk",
        "account_id",
        "quantity",
        "price",
        "trade_id",
        "trade_date",
        "ts",
    ),
    "trade_accounts": (
        "id",
        "owner_id",
        "user_id",
        "encrypted_password",
        "is_active",
        "ctp_session_profile",
    ),
    # Trade Guard：配置/控制/尝试表缺表时不得静默放行报单（启动预检 fail-closed）。
    "account_trade_guards": (
        "account_id",
        "config",
        "programmatic_approved",
        "approval_reference",
        "approved_at",
        "approved_by",
        "updated_at",
        "updated_by",
    ),
    "trade_controls": (
        "scope_key",
        "mode",
        "reason",
        "updated_by",
        "updated_at",
        "version",
    ),
    "trade_order_attempts": (
        "id",
        "attempt_id",
        "account_id",
        "action",
        "status",
        "trading_day",
        "submitted_at",
        "contract",
        "symbol",
        "direction",
        "offset",
        "price_type",
        "price",
        "quantity",
        "order_id",
        "source",
    ),
    # 已读状态表：缺失时 GET /status 会失败；启动预检 fail-closed 提示先应用迁移。
    "trade_guard_event_acks": (
        "user_id",
        "risk_event_id",
        "account_id",
        "acknowledged_at",
    ),
    # 合约主数据：TradeGuard 出口校验依赖；缺表时启动 fail-closed 提示先应用迁移。
    "contract_masters": (
        "id",
        "exchange",
        "contract",
        "symbol",
        "tick_size",
        "multiplier",
        "open_date",
        "expire_date",
        "life_phase",
        "is_trading",
        "upper_limit",
        "lower_limit",
        "max_limit_order_volume",
        "min_limit_order_volume",
        "open_limit",
        "open_max_limit_order_volume",
        "open_min_limit_order_volume",
        "open_max_market_order_volume",
        "open_min_market_order_volume",
        "last_seen_ctp_at",
        "last_seen_tq_at",
        "tq_absent_count",
        "source",
        "source_ts",
        "updated_at",
    ),
}

_SCHEMA_KEYWORDS = ("column", "relation", "table", "列", "字段", "表")
_SCHEMA_MISSING_KEYWORDS = (
    "does not exist",
    "no such",
    "undefined",
    "unknown",
    "missing",
    "不存在",
)
_CONFIG_KEYWORDS = ("config", "setting", "配置", "设置", "encryption key")
# 柜台查询/会话异常文本特征（CTP 适配器抛 RuntimeError/TimeoutError）。
_QUERY_KEYWORDS = (
    "errorid",
    "query",
    "查询",
    "会话",
    "session",
    "connect",
    "连接",
    "登录",
    "login",
    "ready",
    "未就绪",
    "超时",
    "timeout",
)


def classify_reconcile_error(exc: BaseException | str | None) -> ReconcileFailureClass:
    """把异常归类为稳定错误分类；无法识别时返回 UNKNOWN（不掩盖异常）。"""
    if exc is None:
        return ReconcileFailureClass.NONE
    if isinstance(exc, SchemaMismatchError):
        return ReconcileFailureClass.SCHEMA_MISMATCH
    text = str(exc).lower()
    if _looks_like_schema_mismatch(text):
        return ReconcileFailureClass.SCHEMA_MISMATCH
    if not isinstance(exc, BaseException):
        # 仅有错误文本（旧调用/Restore 场景）：只能按关键词分类。
        if any(word in text for word in _CONFIG_KEYWORDS):
            return ReconcileFailureClass.CONFIG_ERROR
        if any(word in text for word in _QUERY_KEYWORDS):
            return ReconcileFailureClass.QUERY_UNAVAILABLE
        return ReconcileFailureClass.UNKNOWN
    if _is_redis_error(exc):
        return ReconcileFailureClass.LOCAL_REDIS
    if _is_db_error(exc):
        return ReconcileFailureClass.LOCAL_DB
    if _is_config_error(exc, text):
        return ReconcileFailureClass.CONFIG_ERROR
    if _is_query_error(exc, text):
        return ReconcileFailureClass.QUERY_UNAVAILABLE
    return ReconcileFailureClass.UNKNOWN


def _looks_like_schema_mismatch(text: str) -> bool:
    return any(word in text for word in _SCHEMA_KEYWORDS) and any(word in text for word in _SCHEMA_MISSING_KEYWORDS)


def _is_redis_error(exc: BaseException) -> bool:
    return isinstance(exc, RedisError)


def _is_db_error(exc: BaseException) -> bool:
    return isinstance(exc, SQLAlchemyError)


def _is_config_error(exc: BaseException, text: str) -> bool:
    if isinstance(exc, (ValidationError, PydanticValidationError)):
        return True
    return any(word in text for word in _CONFIG_KEYWORDS)


def _is_query_error(exc: BaseException, text: str) -> bool:
    if isinstance(exc, (TimeoutError, ConnectionError, OSError)):
        return True
    return any(word in text for word in _QUERY_KEYWORDS)


def classify_reconcile_outcome(*, ok: bool, backfill_stats: Mapping[str, int] | None = None) -> ReconcileFailureClass:
    """把对账结论归类：差异 → BROKER_DIFF；外部补账 → EXTERNAL_BACKFILL。"""
    if not ok:
        return ReconcileFailureClass.BROKER_DIFF
    if backfill_stats:
        external_orders = int(backfill_stats.get("external_orders", 0) or 0)
        external_trades = int(backfill_stats.get("external_trades", 0) or 0)
        if external_orders > 0 or external_trades > 0:
            return ReconcileFailureClass.EXTERNAL_BACKFILL
    return ReconcileFailureClass.NONE


def retry_delay(retry_count: int) -> float:
    """第 N 次连续失败后的退避秒数（N<=0 视为首次）。"""
    exponent = max(int(retry_count) - 1, 0)
    return min(RETRY_BACKOFF_MAX_SECONDS, RETRY_BACKOFF_SECONDS * float(2**exponent))


def coerce_failure_class(value: ReconcileFailureClass | str) -> ReconcileFailureClass:
    """字符串/枚举 → 稳定分类；未知字符串不猜测、归 UNKNOWN。"""
    try:
        return ReconcileFailureClass(str(value))
    except ValueError:
        return ReconcileFailureClass.UNKNOWN


def report_checked_at(value: object, fallback: datetime) -> datetime:
    """解析 report 的 checked_at（ISO）；缺失/非法回退当前时间。"""
    if isinstance(value, datetime):
        return value
    if isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return fallback
        return parsed
    return fallback


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


@dataclass
class ReconcileMeta:
    """单个账号（或旧全局键）的对账元数据。"""

    last_sync_at: str | None = None
    last_success_at: str | None = None
    retry_count: int = 0
    next_retry_at: str | None = None


class ReconcileStatusTracker:
    """进程内对账元数据（按账号隔离；None 表示旧全局键，仅作回源）。

    只记录时间戳与重试计数，不参与 ``reconciled`` 判定——真正的门控在
    trade_gateway 的会话内存状态与 Redis 键读取方。
    """

    def __init__(self) -> None:
        self._meta: dict[int | None, ReconcileMeta] = {}

    def record(
        self,
        *,
        ok: bool,
        checked_at: datetime,
        account_id: int | None = None,
        retry_delay_seconds: float | None = None,
        next_retry_at: datetime | None = None,
    ) -> ReconcileMeta:
        """记录一次对账尝试，返回最新元数据。

        ``next_retry_at`` 必须与**实际调度**一致（P2）：
        - 调用方可显式给 ``next_retry_at``（最精确）；
        - 或给 ``retry_delay_seconds``（周期对账 60s、启动预检 10/20/30s、
          resync 2/4/8/16/30s）；
        - 都不给时回退默认 2/4/8/16/30s 退避（旧调用不传参数时走此分支）。
        """
        meta = self._meta.setdefault(None if account_id is None else int(account_id), ReconcileMeta())
        stamp = _as_utc(checked_at).isoformat()
        meta.last_sync_at = stamp
        if ok:
            meta.last_success_at = stamp
            meta.retry_count = 0
            meta.next_retry_at = None
        else:
            meta.retry_count += 1
            if next_retry_at is not None:
                meta.next_retry_at = _as_utc(next_retry_at).isoformat()
            else:
                delay = float(retry_delay_seconds) if retry_delay_seconds is not None else retry_delay(meta.retry_count)
                meta.next_retry_at = (_as_utc(checked_at) + timedelta(seconds=delay)).isoformat()
        return meta

    def set_next_retry_at(self, account_id: int | None, next_retry_at: datetime | None) -> ReconcileMeta | None:
        """调度真正变化时纠正 ``next_retry_at``（不增加 retry_count）。"""
        meta = self.get(account_id)
        if meta is None:
            return None
        meta.next_retry_at = _as_utc(next_retry_at).isoformat() if next_retry_at is not None else None
        return meta

    def get(self, account_id: int | None = None) -> ReconcileMeta | None:
        return self._meta.get(None if account_id is None else int(account_id))

    def reset(self) -> None:
        self._meta.clear()


def build_reconcile_payload(
    *,
    ok: bool,
    checked_at: datetime,
    error: str | None,
    error_class: ReconcileFailureClass,
    position_diffs: Sequence[str] = (),
    order_diffs: Sequence[str] = (),
    trade_diffs: Sequence[str] = (),
    warnings: Sequence[str] = (),
    meta: ReconcileMeta | None = None,
    backfill_stats: Mapping[str, int] | None = None,
    status: str | None = None,
) -> dict[str, Any]:
    """构建对账状态 payload（旧字段保持不变，仅追加新字段）。"""
    stats = dict(backfill_stats) if backfill_stats else None
    return {
        "ok": bool(ok),
        "status": status or ("ready" if ok else "error"),
        "checked_at": _as_utc(checked_at).isoformat(),
        "error": error,
        "error_class": str(error_class),
        "diffs": [*position_diffs, *order_diffs, *trade_diffs],
        "position_diffs": list(position_diffs),
        "order_diffs": list(order_diffs),
        "trade_diffs": list(trade_diffs),
        "warnings": list(warnings),
        # 与 Redis block 键同源：非 ok 即阻断（旧 payload 由读取方按 ok 推导）。
        "block": not bool(ok),
        "last_sync_at": meta.last_sync_at if meta is not None else None,
        "last_success_at": meta.last_success_at if meta is not None else None,
        "retry_count": meta.retry_count if meta is not None else 0,
        "next_retry_at": meta.next_retry_at if meta is not None else None,
        "external_orders": (int(stats.get("external_orders", 0) or 0) if stats is not None else None),
        "external_trades": (int(stats.get("external_trades", 0) or 0) if stats is not None else None),
        "backfill_stats": stats,
    }


__all__ = [
    "PREFLIGHT_RETRY_SECONDS",
    "REQUIRED_SCHEMA_COLUMNS",
    "RETRY_BACKOFF_MAX_SECONDS",
    "RETRY_BACKOFF_SECONDS",
    "ReconcileFailureClass",
    "ReconcileMeta",
    "ReconcileStatusTracker",
    "SchemaMismatchError",
    "build_reconcile_payload",
    "classify_reconcile_error",
    "classify_reconcile_outcome",
    "coerce_failure_class",
    "report_checked_at",
    "retry_delay",
]
