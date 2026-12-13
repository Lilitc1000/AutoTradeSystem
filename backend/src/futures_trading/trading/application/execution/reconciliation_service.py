"""对账编排服务：本地快照 → 柜台比对 → 状态/持仓快照 → 保护单收敛。

职责：
- ``local_snapshot`` 读取本地 PG 委托/成交并投影持仓（账号级跨实例聚合）；
- ``reconcile_once`` 单账号路径的对账编排；
- ``reconcile_session`` 会话级对账编排（epoch/resync/阻断/日志节流）；
- ``reconcile_all`` 周期对账主体（遍历 active 会话并汇总 reconciled）；
- ``write_broker_positions`` 把柜台持仓快照写 Redis（API 展示权威）。

边界：本模块不 import ``processes``。broker 快照、保护单收敛与会话状态通过
Protocol/回调注入；Redis/DB 写入顺序与 ``trade_gateway`` 原实现逐字等价。
查询失败必须 fail-closed（``reconciled=False`` + QUERY_UNAVAILABLE），不得当成
“柜台无数据”放行；Redis 写失败仍由 ``reconcile_status_store`` 进 pending 补偿。
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from typing import Any, Protocol

import redis.asyncio as redis_async
from sqlalchemy import select

from ....common.broker_snapshot import (
    BROKER_ACCOUNT_SNAPSHOT_KEY,
    BROKER_ACCOUNT_SNAPSHOT_TTL_SECONDS,
)
from ....common.settings import settings
from ...infrastructure.ctp.mapping import ctp_to_order_status
from ...infrastructure.persistence.database import Database
from ...infrastructure.persistence.database import database as default_database
from ...infrastructure.persistence.models import Order, Trade
from ..risk_protection import AUTO_CANCEL_SOURCE_RECONCILE_SNAPSHOT
from . import reconcile_status_store
from .broker_sync import apply_cancelled_orders_from_snapshot
from .projections import project_trades, trading_day_start
from .reconcile_status import ReconcileFailureClass, classify_reconcile_error
from .reconciliation import (
    broker_order,
    broker_position,
    broker_trade,
    reconcile,
    reconcile_failure_signature,
    reconcile_log_day,
    reconcile_trade_date,
    reconcile_warning_signature,
)

BROKER_POSITIONS_KEY = f"{settings.redis_key_prefix}:trade:broker_positions"
# 柜台持仓快照 TTL：与 trade_gateway 原实现一致（180s）。
BROKER_POSITIONS_TTL_SECONDS = 180

# 保护单收敛回调：trade_gateway._converge_protectives 的绑定方法，关键字参数
# 为 source / gateway_session；application 不得直接依赖 processes 类型。
ConvergeProtectivesFn = Callable[..., Awaitable[None]]


class BrokerGatewayPort(Protocol):
    """对账所需的柜台查询能力（由 processes 的 CTP gateway 适配）。"""

    session_epoch: int

    async def reconciliation_snapshot(self) -> dict[str, Any]:
        """返回 {positions, orders, trades, trading_day?} 柜台快照。"""

    def account_snapshot(self) -> dict[str, Any]:
        """返回资金账户摘要（同步 CTP 查询）。"""


class ReconcileSessionPort(Protocol):
    """对账所需的会话状态（由 processes 的 GatewaySession 适配）。"""

    account_id: int
    gateway: BrokerGatewayPort
    resync_complete: bool
    epoch: int
    reconciled: bool
    active: bool
    # 周期对账日志节流状态（只影响日志，不影响 reconciled/阻断/Redis/DB 写入）。
    reconcile_log_day: str
    reconcile_log_ok: bool | None
    reconcile_fail_signature: str | None
    reconcile_warn_signature: str | None
    legacy_skip_logged: bool


def _reset_reconcile_log_state(session: ReconcileSessionPort, day: str) -> None:
    """跨交易日重置对账日志节流状态（不动 reconciled/epoch 等业务状态）。"""
    if session.reconcile_log_day == day:
        return
    session.reconcile_log_day = day
    session.reconcile_log_ok = None
    session.reconcile_fail_signature = None
    session.reconcile_warn_signature = None
    session.legacy_skip_logged = False


async def local_snapshot(
    account_id: int | None = None,
    *,
    trade_date: str | None = None,
    database: Database | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], int]:
    """读取指定账号的本地委托/成交，并从成交投影持仓。

    ``trade_date`` 非空（柜台当前交易日 TradingDay）时返回全部可识别成交，
    交由 ``compare_trades`` 按柜台交易日过滤；为空时回退旧行为（本地自然日
    过滤）。不能用成交快照的 TradeDate 当口径：那只是单笔成交所属日。

    返回值第 4 项是“无 trade_date/trade_id 的历史成交”跳过条数。这里只统计
    不打印：日志由调用方按账号/交易日节流输出，避免 60s 周期重复刷屏。
    """
    db = database if database is not None else default_database
    async with db.session() as session:
        trade_stmt = select(Trade, Order).join(Order, Trade.order_pk == Order.id).order_by(Trade.ts)
        order_stmt = select(Order)
        if account_id is not None:
            trade_stmt = trade_stmt.where(Order.account_id == account_id)
            order_stmt = order_stmt.where(Order.account_id == account_id)
        trade_rows = (await session.execute(trade_stmt)).all()
        order_rows = (await session.execute(order_stmt)).scalars().all()
    orders: list[dict[str, Any]] = [
        {
            "order_id": row.order_id,
            "contract": row.contract,
            "status": row.status,
            "quantity": str(row.quantity),
            "filled_quantity": str(row.filled_quantity),
            # M3：对账/撤单必须按三件套，不能用 order_id 尾号
            "order_ref": row.order_ref,
            "front_id": row.front_id,
            "session_id": row.session_id,
            # legacy_duplicate 标记行不参与活动委托对账。
            "reject_reason": row.reject_reason,
        }
        for row in order_rows
    ]
    trades: list[dict[str, Any]] = [
        {
            "instance_id": order.instance_id,
            "contract": order.contract,
            "direction": order.direction,
            "offset": order.offset,
            "quantity": str(trade.quantity),
            "price": str(trade.price),
            # 本地 trade_date 来自 CTP 成交 TradeDate，用于匹配柜台交易日；
            # 空值由 compare_trades 回退交易日起点。
            "trade_date": trade.trade_date,
            # 历史成交的 trade_id/trade_date 都为空时无法与柜台成交做任何
            # 归属判断（早期旧数据），不计入柜台交易日对账。
            "trade_id": trade.trade_id,
            "ts": trade.ts.isoformat() if trade.ts else "",
        }
        for trade, order in trade_rows
    ]
    # 账户级对账必须跨策略实例聚合：保护单平仓的 instance_id 是
    # "protective"/父实例，不能和开仓实例分组后再比较（否则本地持仓虚高）。
    projection = project_trades([{**trade, "instance_id": "__account__"} for trade in trades])
    positions: list[dict[str, Any]] = [
        {
            "contract": row.contract,
            "direction": row.direction,
            "quantity": str(row.quantity),
            "today_quantity": str(row.today_quantity),
            "yesterday_quantity": str(row.yesterday_quantity),
        }
        for row in projection.positions
    ]
    if trade_date:
        # 柜台交易日已知：不在本地按自然日截断，compare_trades 统一过滤。
        # 完全无标识（trade_date/trade_id 都空）的历史成交无法对账定位，
        # 排除并显式告警，避免旧数据永久阻断当日对账。
        identifiable = [
            trade
            for trade in trades
            if str(trade.get("trade_date") or "").strip() or str(trade.get("trade_id") or "").strip()
        ]
        skipped = len(trades) - len(identifiable)
        return positions, orders, identifiable, skipped
    day_start = trading_day_start(datetime.now(UTC))
    today_trades = [trade for trade in trades if trade["ts"] and datetime.fromisoformat(str(trade["ts"])) >= day_start]
    return positions, orders, today_trades, 0


async def write_broker_positions(
    account_id: int,
    positions: list[dict[str, Any]],
    report: Any,
    account: dict[str, Any] | None = None,
) -> None:
    """把柜台持仓快照写 Redis（API 展示权威账户持仓；不直接查 CTP）。"""
    client = redis_async.from_url(settings.redis_url, decode_responses=True)
    try:
        payload = {
            "account_id": account_id,
            "checked_at": datetime.now(UTC).isoformat(),
            "ok": bool(report.ok),
            "positions": positions,
            "account": account or {},
        }
        checked_at = payload["checked_at"]
        await client.set(
            f"{BROKER_POSITIONS_KEY}:{account_id}",
            json.dumps(payload, ensure_ascii=False, default=str),
            ex=BROKER_POSITIONS_TTL_SECONDS,
        )
        # 长 TTL 的最后已知资金快照：只给展示层用，绝不用于平仓/锁仓判断。
        # 只保留有资金字段的快照；空 account（查询失败）不得覆盖上一份有效值。
        if account and any(account.get(key) is not None for key in ("Balance", "Available", "CurrMargin")):
            await client.set(
                f"{BROKER_ACCOUNT_SNAPSHOT_KEY}:{account_id}",
                json.dumps({"account": account, "checked_at": checked_at}, ensure_ascii=False, default=str),
                ex=BROKER_ACCOUNT_SNAPSHOT_TTL_SECONDS,
            )
    finally:
        await client.aclose()


async def reconcile_once(
    gateway: Any,
    *,
    account_id: int | None,
    logger: logging.Logger,
    converge_protectives: ConvergeProtectivesFn,
    database: Database | None = None,
) -> bool:
    """单账号路径对账：对比本地投影与柜台快照，失败 fail-closed。

    account_id 为空仅保留给单账号调用；多账号必须逐会话走
    ``reconcile_session``。返回本轮是否 reconciled。
    """
    try:
        snapshot = await gateway.reconciliation_snapshot()
        # 对账口径 = 柜台资金快照 TradingDay；成交 TradeDate 仅作回退。
        broker_trade_rows = list(snapshot["trades"])
        trade_date = reconcile_trade_date(snapshot, broker_trade_rows)
        if trade_date is None and broker_trade_rows:
            logger.warning("柜台成交快照缺少 TradeDate，回退本地自然日过滤")
        (
            local_positions,
            local_orders,
            local_trades,
            legacy_skipped,
        ) = await local_snapshot(account_id, trade_date=trade_date, database=database)
        if legacy_skipped:
            logger.warning(
                "对账跳过 %d 条无 trade_date/trade_id 的历史成交（无法定位柜台归属）",
                legacy_skipped,
            )
        broker_positions = [broker_position(row) for row in snapshot["positions"]]
        broker_orders = [
            broker_order(
                row,
                str(
                    ctp_to_order_status(
                        str(row.get("OrderStatus", "")),
                        str(row.get("OrderSubmitStatus", "0")),
                        authoritative=True,
                    )
                ),
            )
            for row in snapshot["orders"]
        ]
        broker_trades = [broker_trade(row) for row in broker_trade_rows]
        report = reconcile(
            local_positions=local_positions,
            broker_positions=broker_positions,
            local_orders=local_orders,
            broker_orders=broker_orders,
            local_trades=local_trades,
            broker_trades=broker_trades,
            trade_date=trade_date,
        )
        await reconcile_status_store.write_reconcile_status(report, account_id=account_id)
        # 单账号路径同样以成功柜台快照 sweep 归零保护单。
        if account_id is not None:
            await converge_protectives(
                account_id,
                snapshot["positions"],
                source=AUTO_CANCEL_SOURCE_RECONCILE_SNAPSHOT,
            )
        if report.position_warnings:
            logger.warning(
                "今昨仓诊断告警（不阻断报单）：%s",
                "；".join(report.position_warnings),
            )
        if not report.ok:
            logger.warning(
                "CTP 对账未通过：持仓 %d，委托 %d，成交 %d",
                len(report.position_diffs),
                len(report.order_diffs),
                len(report.trade_diffs),
            )
        else:
            logger.info("CTP 对账通过：持仓/委托/成交一致")
        return bool(report.ok)
    except Exception as exc:  # noqa: BLE001 - 对账失败必须 fail-closed
        await reconcile_status_store.write_reconcile_status(
            None,
            str(exc),
            account_id=account_id,
            error_class=classify_reconcile_error(exc),
        )
        logger.warning("CTP 对账异常，已阻断报单: %s", exc)
        return False


async def reconcile_session(
    session: ReconcileSessionPort,
    *,
    logger: logging.Logger,
    converge_protectives: ConvergeProtectivesFn,
    database: Database | None = None,
    from_resync: bool = False,
    backfill_stats: Mapping[str, int] | None = None,
) -> bool | None:
    """会话级对账一次（epoch/resync/阻断/日志节流语义与进程内原实现一致）。

    ``backfill_stats`` 仅重启同步路径传入（apply_broker_snapshot 统计），
    用于在状态 payload 中区分外部补账（EXTERNAL_BACKFILL）与本地一致。

    周期对账只能在 resync 已完成且 epoch 对齐的会话上放行；
    resync 未完成/会话重建时必须保持 fail-closed，绝不能把
    ``reconciled`` 置 True 或推进 epoch（否则 60s 后的成功对账会绕过
    重连同步，造成开仓放行但保护单仍延后）。
    """
    gateway = session.gateway
    start_epoch = int(getattr(gateway, "session_epoch", session.epoch))
    # Redis 恢复后，本轮对账立即补写 pending dirty 状态。
    await reconcile_status_store.flush_pending_reconcile_status()
    if not from_resync:
        if not session.resync_complete:
            session.reconciled = False
            await reconcile_status_store.write_reconcile_status(
                None,
                "重启同步未完成，保持阻断",
                account_id=session.account_id,
                error_class=ReconcileFailureClass.QUERY_UNAVAILABLE,
            )
            return None
        if start_epoch != int(session.epoch):
            session.reconciled = False
            session.resync_complete = False
            await reconcile_status_store.write_reconcile_status(
                None,
                "会话已重建，等待重启同步",
                account_id=session.account_id,
                error_class=ReconcileFailureClass.QUERY_UNAVAILABLE,
            )
            return None
    try:
        snapshot = await session.gateway.reconciliation_snapshot()
        # 柜台快照明确撤单终态（OrderStatus=5 & OrderSubmitStatus=3）
        # 就地落 CANCELLED，不依赖 pending_cancel 内存标志；否则本地会
        # 长期停在 SUBMITTED，且与柜台同源映射形成对账盲区。
        db = database if database is not None else default_database
        async with db.session() as db_session:
            await apply_cancelled_orders_from_snapshot(
                db_session,
                snapshot,
                account_id=session.account_id,
            )
        # 柜台资金快照 TradingDay 才是成交对账口径；成交 TradeDate
        # 只是单笔所属日（SimNow 快照可能保留上一交易日成交）。
        broker_trade_rows = list(snapshot["trades"])
        trade_date = reconcile_trade_date(snapshot, broker_trade_rows)
        if trade_date is None and broker_trade_rows:
            logger.warning(
                "账号 %s 柜台成交快照缺少 TradeDate，回退本地自然日过滤",
                session.account_id,
            )
        (
            local_positions,
            local_orders,
            local_trades,
            legacy_skipped,
        ) = await local_snapshot(session.account_id, trade_date=trade_date, database=database)
        report = reconcile(
            local_positions=local_positions,
            broker_positions=[broker_position(row) for row in snapshot["positions"]],
            local_orders=local_orders,
            broker_orders=[
                broker_order(
                    row,
                    str(
                        ctp_to_order_status(
                            str(row.get("OrderStatus", "")),
                            str(row.get("OrderSubmitStatus", "0")),
                            authoritative=True,
                        )
                    ),
                )
                for row in snapshot["orders"]
            ],
            local_trades=local_trades,
            broker_trades=[broker_trade(row) for row in broker_trade_rows],
            trade_date=trade_date,
        )
        # 对账期间会话又变化：本轮快照属于旧会话，结论作废，不得放行。
        if int(getattr(gateway, "session_epoch", start_epoch)) != start_epoch:
            session.reconciled = False
            await reconcile_status_store.write_reconcile_status(
                None,
                "对账期间会话重建，结论作废",
                account_id=session.account_id,
                error_class=ReconcileFailureClass.QUERY_UNAVAILABLE,
            )
            return None
        session.reconciled = report.ok
        await reconcile_status_store.write_reconcile_status(
            report,
            account_id=session.account_id,
            backfill_stats=backfill_stats,
        )
        try:
            account = await asyncio.to_thread(session.gateway.account_snapshot)
        except Exception:  # noqa: BLE001 - 资金快照失败不影响持仓展示
            account = {}
        await write_broker_positions(session.account_id, snapshot["positions"], report, account)
        # 周期对账拿到成功柜台快照后，按归零 scope sweep 保护单。
        # 重新激活（retained→active）/断线重连走 _resync_session →
        # reconcile_session(from_resync=True)，同样会到这里 sweep，故不另设
        # retained 周期轮询入口。
        await converge_protectives(
            session.account_id,
            snapshot["positions"],
            source=AUTO_CANCEL_SOURCE_RECONCILE_SNAPSHOT,
            gateway_session=session,
        )
        # 日志节流只影响输出，不改 reconciled/阻断/Redis/DB：
        # - 成功：每账号每交易日只输出一次首轮汇总（失败恢复时再输出一次）；
        # - 失败：进入失败或差异签名变化时输出，持续相同差异不重复；
        # - 今昨仓诊断：每交易日或诊断内容变化时输出一次；
        # - legacy 跳过：每账号每交易日最多提示一次。
        _reset_reconcile_log_state(session, reconcile_log_day(str(snapshot.get("trading_day") or "")))
        if legacy_skipped and not session.legacy_skip_logged:
            session.legacy_skip_logged = True
            logger.warning(
                "账号 %s 对账跳过 %d 条无 trade_date/trade_id 的历史成交（无法定位柜台归属）",
                session.account_id,
                legacy_skipped,
            )
        warning_signature = reconcile_warning_signature(report)
        if report.position_warnings:
            # 今昨仓不一致仅诊断，不阻断；柜台快照是今昨仓权威。
            if warning_signature != session.reconcile_warn_signature:
                session.reconcile_warn_signature = warning_signature
                logger.warning(
                    "账号 %s 今昨仓诊断告警（不阻断报单）：%s",
                    session.account_id,
                    "；".join(report.position_warnings),
                )
        else:
            session.reconcile_warn_signature = None
        if report.ok:
            if session.reconcile_log_ok is not True:
                legacy_note = f"，legacy 跳过 {legacy_skipped} 条" if legacy_skipped else ""
                if session.reconcile_log_ok is False:
                    logger.info(
                        "账号 %s CTP 对账恢复通过：持仓/委托/成交一致%s",
                        session.account_id,
                        legacy_note,
                    )
                else:
                    logger.info(
                        "账号 %s CTP 对账通过：持仓/委托/成交一致%s",
                        session.account_id,
                        legacy_note,
                    )
                session.reconcile_log_ok = True
                session.reconcile_fail_signature = None
        else:
            signature = reconcile_failure_signature(report)
            if session.reconcile_log_ok is not False or signature != session.reconcile_fail_signature:
                logger.warning(
                    "账号 %s CTP 对账未通过：持仓 %d，委托 %d，成交 %d",
                    session.account_id,
                    len(report.position_diffs),
                    len(report.order_diffs),
                    len(report.trade_diffs),
                )
                session.reconcile_fail_signature = signature
            session.reconcile_log_ok = False
    except Exception as exc:  # noqa: BLE001 - 对账异常即置不可信并写失败状态，禁止放行交易
        session.reconciled = False
        await reconcile_status_store.write_reconcile_status(
            None,
            str(exc),
            account_id=session.account_id,
            error_class=classify_reconcile_error(exc),
        )
        # 异常同样按状态变化节流：同一异常签名不每 60s 重复刷堆栈。
        # 异常时可能拿不到 TradingDay，按北京自然日作为日志跨日键。
        _reset_reconcile_log_state(session, reconcile_log_day(None))
        signature = f"{type(exc).__name__}: {exc}"
        if session.reconcile_log_ok is not False or signature != session.reconcile_fail_signature:
            logger.warning("账号 %s 对账异常，已阻断报单: %s", session.account_id, exc)
            session.reconcile_fail_signature = signature
        session.reconcile_log_ok = False
    # 对账期间若又发生重启/断线，本轮结论过期：不推进 epoch，保持阻断。
    if int(getattr(session.gateway, "session_epoch", start_epoch)) != start_epoch:
        session.reconciled = False
    else:
        session.epoch = start_epoch
    return session.reconciled


async def reconcile_all(
    sessions: Mapping[int, ReconcileSessionPort],
    *,
    reconcile_session_fn: Callable[..., Awaitable[None]],
) -> bool:
    """周期对账主体：补写 pending，遍历 active 会话，返回任一 reconciled。

    循环壳（sleep/停止信号）留在 processes；本函数只做一轮编排。
    """
    # Redis 恢复后立即补写 pending，不等下一轮 60s。
    await reconcile_status_store.flush_pending_reconcile_status()
    for session in list(sessions.values()):
        if session.active:
            await reconcile_session_fn(session)
    return any(item.reconciled for item in sessions.values())


__all__ = [
    "BROKER_POSITIONS_KEY",
    "BROKER_POSITIONS_TTL_SECONDS",
    "BrokerGatewayPort",
    "ConvergeProtectivesFn",
    "ReconcileSessionPort",
    "local_snapshot",
    "reconcile_all",
    "reconcile_once",
    "reconcile_session",
    "write_broker_positions",
]
