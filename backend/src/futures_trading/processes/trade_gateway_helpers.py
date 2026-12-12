"""trade_gateway 的模块级常量、纯辅助与启动预检（LF6 拆分，行为不变）。

为什么独立：``trade_gateway`` 主线只保留 TradeGateway 进程状态机；常量、
合约/行情转换、纯函数与 DB/schema/Redis 启动预检放这里，便于单测且不改变
日志通道与 fail-closed 语义。函数体逐字迁移自原模块。
"""

from __future__ import annotations

import contextlib
from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import redis.asyncio as redis_async
from sqlalchemy import inspect, text
from sqlalchemy.exc import NoSuchTableError

from ..common.beijing_time import to_cst
from ..common.market_data_dto import Tick
from ..common.settings import settings
from ..common.types import Price, Quantity
from ..trading.application.execution import reconcile_status_store
from ..trading.application.execution.reconcile_status import (
    REQUIRED_SCHEMA_COLUMNS,
    ReconcileFailureClass,
    SchemaMismatchError,
    classify_reconcile_error,
)
from ..trading.infrastructure.market_data.quote_reader import QuoteUnavailableReason
from ..trading.infrastructure.persistence.database import database

# 换月执行循环间隔：低频扫描非终态计划；执行时点由品种 session/行情门控，
# 不靠本循环精度（设计 §4.3）。
ROLL_LOOP_INTERVAL_SECONDS = 30.0
# 无交易所涨跌停字段时的保护单价差兜底带宽（昨结/最新价 ±20%）。
ROLL_PRICE_LIMIT_BAND = Decimal("0.2")


# 结算单拉取的网关只读通道。请求由独立 fetcher（B 批）发布；网关只
# 复用现有 td 会话执行查询并回传短 TTL 结果，不落库、不建新会话、不降级直连。
SETTLEMENT_FETCH_REQUEST_CHANNEL = "settlement.fetch.request"
SETTLEMENT_FETCH_DONE_CHANNEL = "settlement.fetch.done"
SETTLEMENT_FETCH_RESULT_KEY = f"{settings.redis_key_prefix}:settlement.fetch.result"
SETTLEMENT_FETCH_TIMEOUT_SECONDS = 30.0
SETTLEMENT_FETCH_RESULT_TTL_SECONDS = 120
# 单进程串行处理（worker cmd_q 本身串行）；慢查询只排队，不影响订单消费。
SETTLEMENT_FETCH_MAX_INFLIGHT = 1
# 只读通道异常（Redis 断连/订阅失败）后的重试间隔，避免任务退出拖垮 gateway。
SETTLEMENT_FETCH_RETRY_SECONDS = 5.0
# 账号停用后保留旧会话一段时间，用于接收切换前挂单的延迟成交回报；
# 期间 Router 拒绝该账号的新订单，到点后再断连。
INACTIVE_DRAIN_SECONDS = 300.0
# 成交后即时持仓快照失败的风险事件（P2；用户可见持仓短暂滞后）。
# 同一账号按 PROTECTIVE_LOG_INTERVAL_SECONDS 限频，不刷屏。
MANUAL_CLOSE_SNAPSHOT_STALE = "MANUAL_CLOSE_SNAPSHOT_STALE"
# RC-D：缓存资金摘要只用于偏差披露；超过该时长（与 Redis 快照 TTL 一致）
# 视为陈旧，不参与 MARGIN_ESTIMATE_DRIFT 判断（柜台实时值才是权威）。
BROKER_ACCOUNT_MAX_AGE_SECONDS = 180.0


def _resync_retry_delay(retry_count: int) -> float:
    """resync 退避：2/4/8/16/30s（与 _resync_done 实际 sleep 同源）。"""
    count = max(int(retry_count), 1)
    return min(30.0, RESYNC_BACKOFF_SECONDS * float(2 ** min(count - 1, 4)))


# 保护单触发必须使用触发判断时的 tick；行情快照超过该时长视为
# 过期（如午休/收盘后残留），此时不发单（继续 ARMED），避免执行链路
# 取不到参考价而把 MARKET 直发成 LimitPrice=0。
PROTECTIVE_TICK_MAX_AGE_SECONDS = 120.0
# CTP-D（设计 §8.1）：MD 不健康时 TQ 回退保护单的最大行情年龄。TQ 不是
# 执行源，只允许“新鲜到可视为当前价”的 reduce-only 回退；超过即 P0 保持 ARMED。
PROTECTIVE_TQ_FALLBACK_MAX_AGE_SECONDS = 5.0
# 保护单触发行情来源（与 migration CHECK 的允许集合一致）。
PROTECTIVE_QUOTE_SOURCE_CTP = "ctp"
PROTECTIVE_QUOTE_SOURCE_TQ_FALLBACK = "tq_fallback"
# CTP-D：TQ 回退“有快照但不可用”的原因集合——写 P1 PROTECTIVE_FALLBACK_REJECTED，
# 与完全无行情（TQ_NO_SNAPSHOT/REDIS_UNAVAILABLE → P0）区分，便于告警分流。
PROTECTIVE_FALLBACK_REJECTED_REASONS = frozenset(
    {
        QuoteUnavailableReason.TQ_STALE,
        QuoteUnavailableReason.MARKET_CLOSED,
        QuoteUnavailableReason.CONTRACT_MISMATCH,
        QuoteUnavailableReason.INVALID_PAYLOAD,
    }
)
# resync 失败退避基数（秒）；指数退避上限 30s。
RESYNC_BACKOFF_SECONDS = 2.0
# resync 持续失败超过该时长必须写风险事件/告警（保护单被无限延后）。
RESYNC_STALL_ALERT_SECONDS = 300.0
# 保护单等待/过期类日志限频（秒），避免每单每秒刷 info。
PROTECTIVE_LOG_INTERVAL_SECONDS = 60.0
# 执行完成后等待成交投影（api_dashboard FillWriter）落库的最长时间。
# DB 成交投影是“本单已平量”的唯一权威来源，不能用账户总持仓差代替。
PROTECTIVE_FILL_PROJECTION_WAIT_SECONDS = 1.0
# 重新武装前撤残留活动订单的确认窗口；确认不了就不自动 rearm。
PROTECTIVE_CANCEL_CONFIRM_SECONDS = 2.0
# rearm 失败退避（指数增长，上限 60s）与最大连续失败次数，
# 避免零成交/撤单未确认时每秒重复发单。
PROTECTIVE_REARM_COOLDOWN_SECONDS = 5.0
PROTECTIVE_REARM_MAX_ATTEMPTS = 3


def _normalize_contract(contract: str) -> str:
    """合约归一化：tq_stream 形如 ``SHFE.rb2701``，执行侧只认 ``rb2701``。"""
    value = str(contract).strip()
    return value.split(".")[-1] if "." in value else value


def _current_main_contract(symbol: str) -> str:
    """当前主力合约（TQ 快照 → 本地配置 → 交易所规则）；无法确认时返回空串。
    不能用 ``get_instrument(symbol).contract``：注册表的 contract 是
    ``{symbol}9999`` 静态占位，恒不等于真实合约，会把无 contract 的
    payload 全部误判为非主力。``resolve()`` 的兜底占位同样不视为主力。
    """
    if not symbol:
        return ""
    try:
        # 延迟导入：main_contract_service 依赖 pandas，避免进程启动即加载。
        from ..trading.application.market_data import resolve as resolve_main

        resolved = _normalize_contract(resolve_main(symbol))
    except Exception:  # noqa: BLE001 - 解析失败按“合约不可确认”降级
        return ""
    if not resolved or resolved == f"{symbol}9999":
        return ""
    return resolved


def _tick_from_payload(payload: dict[str, Any], contract: str) -> Tick | None:
    """md 快照 payload → Tick；字段缺失/非法/价格为 0 返回 None。"""
    try:
        ts = datetime.fromisoformat(str(payload["ts"]))
        last = Decimal(str(payload.get("last", "0")))
        if last <= 0:
            return None
        return Tick(
            symbol=contract,
            ts=ts,
            last_price=Price(last),
            volume=Quantity(Decimal(str(payload.get("volume", "0") or 0))),
            open_interest=Quantity(Decimal(str(payload.get("open_interest", "0") or 0))),
            bid_price=Price(Decimal(str(payload["bid1"]))) if payload.get("bid1") else None,
            ask_price=Price(Decimal(str(payload["ask1"]))) if payload.get("ask1") else None,
        )
    except (KeyError, ValueError, ArithmeticError, TypeError):
        return None


def _quote_ts_for_storage(tick: Tick) -> datetime | None:
    """触发报价时间按北京时间落库（naive 视为容器本地时间，aware 转 CST）。

    只用于 ``protective_orders.trigger_quote_ts``；不改变 tick 本身的比较口径
    （``_tick_stale`` 另行处理 naive/aware），禁止在别处自行 +8。
    """
    ts = tick.ts
    if ts is None:  # pragma: no cover - Tick.ts 必填，防御旧回放源
        return None
    return to_cst(ts)


async def _preflight_database() -> None:
    """DB 可用性：SELECT 1（连接失败/迁移未就绪都在这里暴露）。"""
    async with database.session() as session:
        await session.execute(text("SELECT 1"))


async def _preflight_redis() -> None:
    """Redis 可用性：ping（对账状态/总线/心跳都依赖它）。"""
    client = redis_async.from_url(settings.redis_url, decode_responses=True)
    try:
        await client.ping()
    finally:
        with contextlib.suppress(Exception):
            await client.aclose()


def _missing_schema_columns(existing: Mapping[str, set[str]]) -> list[str]:
    """按 ``REQUIRED_SCHEMA_COLUMNS`` 计算缺失列（纯函数，便于单测）。"""
    missing: list[str] = []
    for table, columns in REQUIRED_SCHEMA_COLUMNS.items():
        present = set(existing.get(table) or ())
        missing.extend(f"{table}.{column}" for column in columns if column not in present)
    return missing


async def _preflight_schema() -> None:
    """关键表/列 schema 检查；缺列时对账查询/写入不可信，必须阻断。"""
    async with database.engine.connect() as conn:

        def _load(sync_conn: Any) -> dict[str, set[str]]:
            inspector = inspect(sync_conn)
            columns: dict[str, set[str]] = {}
            for table in REQUIRED_SCHEMA_COLUMNS:
                try:
                    columns[table] = {str(item["name"]) for item in inspector.get_columns(table)}
                except NoSuchTableError:
                    columns[table] = set()
            return columns

        existing = await conn.run_sync(_load)
    missing = _missing_schema_columns(existing)
    if missing:
        raise SchemaMismatchError("本地库关键列缺失：" + "，".join(missing))


async def _run_startup_preflight() -> reconcile_status_store.StartupPreflight:
    """执行 DB → schema → Redis 预检；失败项保留分类供日志/Redis 展示。"""
    checked_at = datetime.now(UTC)
    failures: list[tuple[ReconcileFailureClass, str]] = []
    db_ok = True
    try:
        await _preflight_database()
    except Exception as exc:  # noqa: BLE001 - 预检失败必须转为 degraded 状态
        db_ok = False
        failures.append((classify_reconcile_error(exc), f"DB SELECT 1 失败: {exc}"))
    if db_ok:
        try:
            await _preflight_schema()
        except Exception as exc:  # noqa: BLE001 - 缺列必须保持 fail-closed
            failures.append((classify_reconcile_error(exc), f"schema 检查失败: {exc}"))
    try:
        await _preflight_redis()
    except Exception as exc:  # noqa: BLE001 - Redis 故障必须转为 degraded 状态
        failures.append((classify_reconcile_error(exc), f"Redis ping 失败: {exc}"))
    return reconcile_status_store.StartupPreflight(ok=not failures, checked_at=checked_at, failures=tuple(failures))


def _broker_snapshot_fresh(checked_at: object, *, now: datetime | None = None) -> bool:
    """Redis 资金/持仓快照是否新鲜（缺失/非法/未来时间一律视为陈旧）。"""
    if not checked_at:
        return False
    try:
        moment = datetime.fromisoformat(str(checked_at))
    except (TypeError, ValueError):
        return False
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    age = ((now or datetime.now(UTC)) - moment).total_seconds()
    return 0 <= age <= BROKER_ACCOUNT_MAX_AGE_SECONDS
