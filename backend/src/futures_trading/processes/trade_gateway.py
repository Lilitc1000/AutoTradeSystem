"""trade_gateway：交易出口进程（M3-e2）——**单一 CTP 交易连接**。

为什么独立成进程（方案 C）：
- 手动下单（前端）与策略信号（strategy_core）都经 Redis `trade.order`
  频道进来，由 ExecutionService 统一执行——同一条链路（追单/滑点/风控），
  手动单不是二等公民
- 只有一个 td 连接（SimNow 并发限制下必须），策略进程崩溃不影响交易
  出口（挂单/持仓状态存活——7×24 无人值守的关键分层）
- 成交回报由 CtpTradeGateway 自动发 `trade.fill`（strategy_core 消费）
- 执行结果另发 `trade.order.status`（新频道）供前端追踪手动单

行情：只订阅 md.bar.* 缓存最新 bar 作为定价基准（不做聚合——那是
md_gateway 的职责）。

--dry-run：不连 CTP，只消费指令并打印（验证总线链路/调试，不占连接）。
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import redis as redis_sync
import redis.asyncio as redis_async
from sqlalchemy import select

from ..common.instrument_registry import get_instrument, known_symbols
from ..common.settings import settings
from ..common.types import Price, Quantity
from ..trading.application.dtos import OrderCommand, Tick
from ..trading.application.projections import project_trades, trading_day_start
from ..trading.application.protective_order_service import (
    advance_trailing_stop,
    claim_triggered,
    list_armed_protective_orders,
    mark_triggered_result,
)
from ..trading.application.reconciliation import (
    broker_order,
    broker_position,
    broker_trade,
    reconcile,
)
from ..trading.application.settlement import (
    SettlementPosition,
    import_settlement,
    should_snapshot,
)
from ..trading.domain.model.instrument import SHFE_LIKE_EXCHANGES
from ..trading.domain.model.order import Direction, Offset, PriceType
from ..trading.infrastructure.ctp.mapping import ctp_to_order_status
from ..trading.infrastructure.messaging.bus import MessageBus
from ..trading.infrastructure.persistence.database import database
from ..trading.infrastructure.persistence.models import Order, Trade
from .base import ProcessBase

ORDER_CHANNEL = "trade.order"
STATUS_CHANNEL = "trade.order.status"
RECONCILE_KEY = f"{settings.redis_key_prefix}:trade:reconcile"
BROKER_POSITIONS_KEY = f"{settings.redis_key_prefix}:trade:broker_positions"
# 账号停用后保留旧会话一段时间，用于接收切换前挂单的延迟成交回报；
# 期间 Router 拒绝该账号的新订单，到点后再断连。
INACTIVE_DRAIN_SECONDS = 300.0
RECONCILE_BLOCK_KEY = f"{settings.redis_key_prefix}:trade:reconcile:block"
CST = ZoneInfo("Asia/Shanghai")


def _symbol_of(contract: str) -> str:
    """合约代码 → 品种符号（rb2601 → rb）。"""
    return "".join(ch for ch in contract if not ch.isdigit())


def _payload_to_command(payload: dict[str, object]) -> OrderCommand:
    """总线 JSON → OrderCommand（协议见 bus.py：trade.order）。"""
    limit = payload.get("limit_price")
    return OrderCommand(
        instance_id=str(payload.get("instance_id", "")),
        contract=str(payload.get("contract", "")),
        symbol=str(payload.get("symbol", "")) or _symbol_of(str(payload.get("contract", ""))),
        direction=Direction(str(payload.get("direction", "LONG"))),
        offset=Offset(str(payload.get("offset", "OPEN"))),
        quantity=Quantity(Decimal(str(payload.get("quantity", "0")))),
        price_type=PriceType(str(payload.get("price_type", "LIMIT"))),
        limit_price=Price(Decimal(str(limit))) if limit else None,
        signal_id=(str(payload["signal_id"]) if payload.get("signal_id") else None),
        account_id=(int(str(payload["account_id"])) if payload.get("account_id") else None),
    )


async def _consume_orders(
    executor: object,
    bus: MessageBus,
    logger: object,
    *,
    dry_run: bool = False,
    allowed: Callable[[], bool] | None = None,
    prepare: Callable[[str], Awaitable[None]] | None = None,
) -> None:
    """订阅 trade.order → 执行 → 结果发 trade.order.status。"""
    if not dry_run:
        assert hasattr(executor, "execute")
    async for _channel, payload in bus.subscribe(ORDER_CHANNEL):
        try:
            command = _payload_to_command(payload)
        except (ValueError, ArithmeticError) as exc:
            logger.warning("指令解析失败，丢弃: %s payload=%s", exc, payload)  # type: ignore[attr-defined]
            continue
        logger.info(  # type: ignore[attr-defined]
            "执行指令: contract=%s dir=%s offset=%s qty=%s type=%s",
            command.contract, command.direction.value, command.offset.value,
            command.quantity, command.price_type.value,
        )
        if dry_run:
            logger.info("[dry-run] 不下单：%s", command.contract)  # type: ignore[attr-defined]
            continue
        if allowed is not None and not allowed():
            logger.warning("对账未通过，拒绝报单：%s", command.contract)  # type: ignore[attr-defined]
            await bus.publish(
                STATUS_CHANNEL,
                {
                    "contract": command.contract,
                    "symbol": command.symbol,
                    "instance_id": command.instance_id,
                    "signal_id": command.signal_id,
                    "account_id": command.account_id,
                    "status": "ERROR",
                    "msg": "本地与柜台对账未通过，已阻断报单",
                },
            )
            continue
        try:
            if prepare is not None:
                await prepare(command.symbol)
            result = await executor.execute(command)  # type: ignore[attr-defined]
        except Exception as exc:  # noqa: BLE001 - 单笔失败不拖垮出口
            logger.exception("指令执行异常: %s", exc)  # type: ignore[attr-defined]
            await bus.publish(
                STATUS_CHANNEL,
                {
                    "contract": command.contract,
                    "symbol": command.symbol,
                    "instance_id": command.instance_id,
                    "signal_id": command.signal_id,
                    "account_id": command.account_id,
                    "status": "ERROR",
                    "msg": str(exc),
                },
            )
            continue
        await bus.publish(
            STATUS_CHANNEL,
            {
                "contract": command.contract,
                "symbol": command.symbol,
                "instance_id": command.instance_id,
                "signal_id": command.signal_id,
                "account_id": command.account_id,
                "status": "FILLED" if result.completed else "PARTIAL",
                "requested": str(result.requested),
                "filled": str(result.filled),
                "remaining": str(result.remaining),
                "avg_price": str(result.avg_price) if result.avg_price else None,
                "attempts": result.attempts,
            },
        )
        logger.info(  # type: ignore[attr-defined]
            "指令完成: filled=%s/%s avg=%s attempts=%s",
            result.filled, result.requested, result.avg_price, result.attempts,
        )


async def _local_snapshot(
    account_id: int | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """读取指定账号的本地委托/成交，并从成交投影持仓。"""
    async with database.session() as session:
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
    day_start = trading_day_start(datetime.now(UTC))
    today_trades = [
        trade
        for trade in trades
        if trade["ts"] and datetime.fromisoformat(str(trade["ts"])) >= day_start
    ]
    return positions, orders, today_trades


def _position_direction(payload: dict[str, Any]) -> str:
    """CTP 持仓方向：2=多、3=空；兼容测试/旧快照的 LONG/SHORT。"""
    raw = str(payload.get("PosiDirection") or payload.get("Direction") or "2").upper()
    return "SHORT" if raw in {"3", "SHORT", "SELL", "S"} else "LONG"


async def _instance_position(
    instance_id: str, contract: str, direction: str
) -> tuple[Decimal, Decimal, Decimal]:
    """策略实例在指定合约上的 (total, today, yesterday) 持仓。"""
    async with database.session() as session:
        rows = (
            await session.execute(
                select(Trade, Order)
                .join(Order, Trade.order_pk == Order.id)
                .where(Order.instance_id == instance_id)
                .order_by(Trade.ts)
            )
        ).all()
    trades: list[dict[str, object]] = [
        {
            "instance_id": order.instance_id,
            "contract": order.contract,
            "symbol": order.symbol,
            "direction": order.direction,
            "offset": order.offset,
            "quantity": str(trade.quantity),
            "price": str(trade.price),
            "ts": trade.ts.isoformat(),
        }
        for trade, order in rows
    ]
    positions = [
        p
        for p in project_trades(trades).positions
        if p.contract == contract and str(p.direction) == direction
    ]
    total = sum((Decimal(str(p.quantity)) for p in positions), Decimal("0"))
    today = sum((Decimal(str(p.today_quantity)) for p in positions), Decimal("0"))
    yesterday = sum((Decimal(str(p.yesterday_quantity)) for p in positions), Decimal("0"))
    return total, today, yesterday


async def _write_reconcile_status(report: object | None, error: str | None = None) -> None:
    client = redis_async.from_url(settings.redis_url, decode_responses=True)
    try:
        if report is None:
            payload = {"ok": False, "checked_at": datetime.now(UTC).isoformat(), "error": error or "unknown"}
        else:
            payload = report.to_dict()  # type: ignore[attr-defined]
        await client.set(RECONCILE_KEY, json.dumps(payload, ensure_ascii=False), ex=120)
        await client.set(RECONCILE_BLOCK_KEY, "0" if payload.get("ok") else "1", ex=120)
    finally:
        await client.aclose()


async def _write_broker_positions(
    account_id: int, positions: list[dict[str, Any]], report: Any, account: dict[str, Any] | None = None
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
        await client.set(
            f"{BROKER_POSITIONS_KEY}:{account_id}",
            json.dumps(payload, ensure_ascii=False, default=str),
            ex=180,
        )
    finally:
        await client.aclose()


@dataclass
class GatewaySession:
    """一个激活交易账号的独立 CTP 交易会话。"""

    account_id: int
    owner_id: int | None
    user_id: str
    gateway: Any
    executor: Any
    reconciled: bool = False
    settlement_day: str | None = None
    requested_symbols: set[str] = field(default_factory=set)
    active: bool = True
    deactivated_at: float | None = None


class _ScopedBus:
    """给 CtpTradeGateway 的成交回报补 account_id（同进程多账号隔离）。"""

    def __init__(self, bus: MessageBus, account_id: int) -> None:
        self._bus = bus
        self._account_id = account_id

    async def publish(self, channel: str, payload: dict[str, Any]) -> None:
        if channel == "trade.fill":
            payload = {**payload, "account_id": self._account_id}
        await self._bus.publish(channel, payload)


class _AccountRouter:
    """按 order.account_id 把指令路由到对应账号的 ExecutionService。"""

    def __init__(
        self,
        sessions: dict[int, GatewaySession],
        prepare: Callable[[str], Awaitable[None]],
    ) -> None:
        self._sessions = sessions
        self._prepare = prepare

    async def execute(self, command: Any) -> Any:
        account_id = getattr(command, "account_id", None)
        if account_id is None:
            raise RuntimeError("订单缺少 account_id，已拒绝（F-3 账号隔离）")
        session = self._sessions.get(int(account_id))
        if session is None:
            raise RuntimeError(f"交易账号 {account_id} 未激活或未连接")
        if not session.active:
            raise RuntimeError(f"交易账号 {account_id} 已停用，拒绝新报单")
        if not session.reconciled:
            raise RuntimeError(f"交易账号 {account_id} 对账未通过，拒绝报单")
        await self._prepare(command.symbol)
        return await session.executor.execute(command)


class TradeGateway(ProcessBase):
    """交易出口：订阅 trade.order → ExecutionService → CTP（单连接 + 账号热切换）。"""

    name = "trade_gateway"

    def __init__(self, symbols: list[str], *, dry_run: bool = False) -> None:
        super().__init__()
        self._symbols = symbols
        self._dry_run = dry_run
        self._stopping = False
        self._reconciled = False
        self._settlement_day: str | None = None
        self._requested_symbols: set[str] = set()
        self._bus: MessageBus | None = None
        self._quote_redis = redis_sync.Redis.from_url(
            settings.redis_url, decode_responses=True, socket_timeout=0.5
        )

    async def _wait_changed(self, bus: MessageBus) -> None:
        """等待激活账号变更广播（trade.account）——收到即结束当前连接会话。"""
        async for _channel, payload in bus.subscribe("trade.account"):
            self.logger.info("收到账号变更广播：%s —— 准备重连", payload)
            return

    async def _reconcile_once(self, gateway: object) -> None:
        """对比本地 PG 投影与柜台快照；失败时 fail-closed 阻断报单。"""
        try:
            snapshot = await gateway.reconciliation_snapshot()  # type: ignore[attr-defined]
            local_positions, local_orders, local_trades = await _local_snapshot()
            broker_positions = [broker_position(row) for row in snapshot["positions"]]
            broker_orders = [
                broker_order(
                    row,
                    str(
                        ctp_to_order_status(
                            str(row.get("OrderStatus", "")),
                            str(row.get("OrderSubmitStatus", "0")),
                        )
                    ),
                )
                for row in snapshot["orders"]
            ]
            broker_trades = [broker_trade(row) for row in snapshot["trades"]]
            report = reconcile(
                local_positions=local_positions,
                broker_positions=broker_positions,
                local_orders=local_orders,
                broker_orders=broker_orders,
                local_trades=local_trades,
                broker_trades=broker_trades,
            )
            self._reconciled = report.ok
            await _write_reconcile_status(report)
            if not report.ok:
                self.logger.warning(
                    "CTP 对账未通过：持仓 %d，委托 %d，成交 %d",
                    len(report.position_diffs),
                    len(report.order_diffs),
                    len(report.trade_diffs),
                )
            else:
                self.logger.info("CTP 对账通过：持仓/委托/成交一致")
        except Exception as exc:  # noqa: BLE001 - 对账失败必须 fail-closed
            self._reconciled = False
            await _write_reconcile_status(None, str(exc))
            self.logger.warning("CTP 对账异常，已阻断报单: %s", exc)

    async def _reconcile_loop(self, gateway: object) -> None:
        while not self._stopping:
            await asyncio.sleep(60)
            await self._reconcile_once(gateway)

    async def _settlement_once(
        self, gateway: object, *, force: bool = False, now: datetime | None = None
    ) -> dict[str, object]:
        """抓一次 CTP 日终持仓/权益，写结算快照（每日一次）。"""
        now = now or datetime.now(CST)
        if not force and not should_snapshot(now):
            return {"ok": False, "reason": "before 15:05"}
        day_key = now.date().isoformat()
        if not force and self._settlement_day == day_key:
            return {"ok": True, "reason": "already_snapshotted", "date": day_key}
        snapshot = await gateway.reconciliation_snapshot()  # type: ignore[attr-defined]
        positions = [
            SettlementPosition(
                contract=row.contract,
                direction=row.direction,
                quantity=row.quantity,
            )
            for row in (broker_position(item) for item in snapshot["positions"])
            if row.quantity > 0
        ]
        equity = await asyncio.to_thread(gateway.balance_snapshot)  # type: ignore[attr-defined]
        user_id = str(getattr(getattr(gateway, "config", None), "user_id", "ctp"))
        result = await import_settlement(
            date=datetime(now.year, now.month, now.day, tzinfo=CST),
            source=f"ctp:{user_id}"[:32],
            positions=positions,
            equity=Decimal(str(equity)),
        )
        self._settlement_day = day_key
        self.logger.info(
            "日终结算快照 %s：持仓 %d，ok=%s",
            day_key,
            len(positions),
            result["ok"],
        )
        return result

    async def _settlement_loop(self, gateway: object) -> None:
        while not self._stopping:
            try:
                await self._settlement_once(gateway)
            except Exception as exc:  # noqa: BLE001 - 快照失败不阻断交易
                self.logger.warning("日终结算快照失败: %s", exc)
            await asyncio.sleep(60)

    async def _ensure_symbol(self, symbol: str) -> None:
        """按需请求 tq_stream 订阅品种，并等待 md:last 快照。"""
        if symbol in self._requested_symbols:
            return
        self._requested_symbols.add(symbol)
        if self._bus is not None:
            await self._bus.publish(
                "md.subscribe",
                {"symbols": [symbol], "intervals": ["1m", "5m", "15m", "60m"]},
            )
        key = f"{settings.redis_key_prefix}:md:last:{symbol}"
        for _ in range(20):
            if self._quote_redis.exists(key):
                return
            await asyncio.sleep(0.1)

    def _tick_from_snapshot(self, contract: str) -> Tick | None:
        symbol = _symbol_of(contract)
        raw = self._quote_redis.get(f"{settings.redis_key_prefix}:md:last:{symbol}")
        if not raw:
            return None
        try:
            payload = json.loads(raw)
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

    async def _run(self) -> None:
        bus = MessageBus()
        self._bus = bus

        def tick_provider(contract: str) -> Tick | None:
            return self._tick_from_snapshot(contract)

        if self._dry_run:
            self.logger.info("dry-run 模式：订阅 %s（不连 CTP）", ORDER_CHANNEL)
            await _consume_orders(None, bus, self.logger, dry_run=True)
            return

        instruments = {s: get_instrument(s) for s in known_symbols()}
        sessions: dict[int, GatewaySession] = {}
        router = _AccountRouter(sessions, self._ensure_symbol)
        tasks: list[asyncio.Task] = []
        try:
            await self._sync_sessions(sessions, instruments, tick_provider, bus)
            tasks = [
                asyncio.create_task(
                    _consume_orders(router, bus, self.logger), name="orders"
                ),
                asyncio.create_task(
                    self._account_sync_loop(sessions, instruments, tick_provider, bus),
                    name="account-sync",
                ),
                asyncio.create_task(
                    self._reconcile_all_loop(sessions), name="reconcile"
                ),
                asyncio.create_task(
                    self._settlement_all_loop(sessions), name="settlement"
                ),
                asyncio.create_task(
                    self._protective_loop(sessions), name="protective-orders"
                ),
            ]
            _done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
            for task in tasks:
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            for task in _done:
                exc = task.exception()
                if exc is not None:
                    raise exc
        finally:
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            for session in list(sessions.values()):
                with contextlib.suppress(Exception):
                    await session.gateway.stop()
            sessions.clear()
            self._quote_redis.close()
            await bus.close()

    async def _active_configs(self) -> list[dict[str, Any]]:
        from ..trading.application.account_service import AccountService  # noqa: PLC0415

        configs = await AccountService().active_configs()
        if configs:
            return configs
        # 迁移期兼容：数据库没有激活账号时，沿用 .env 的 SimNow 配置。
        from ..trading.infrastructure.ctp.adapters import CtpConfig  # noqa: PLC0415

        fallback = CtpConfig.from_settings()
        if not fallback.user_id:
            return []
        return [
            {
                "account_id": 0,
                "owner_id": None,
                "user_id": fallback.user_id,
                "broker_id": fallback.broker_id,
                "password": fallback.password,
                "app_id": fallback.app_id,
                "auth_code": fallback.auth_code,
                "md_front": fallback.md_front,
                "trade_front": fallback.trade_front,
            }
        ]

    async def _sync_sessions(
        self,
        sessions: dict[int, GatewaySession],
        instruments: dict[str, Any],
        tick_provider: Callable[[str], Tick | None],
        bus: MessageBus,
    ) -> None:
        from ..trading.application.execution import ExecutionService  # noqa: PLC0415
        from ..trading.infrastructure.ctp.adapters import CtpConfig, CtpTradeGateway  # noqa: PLC0415

        configs = await self._active_configs()
        active_ids = {int(item["account_id"]) for item in configs}
        now = asyncio.get_running_loop().time()
        for account_id, session in list(sessions.items()):
            if account_id not in active_ids:
                if session.active:
                    session.active = False
                    session.deactivated_at = now
                    self.logger.info(
                        "账号 %s 已停用，保留旧会话 %.0fs 接收延迟回报；新订单将被拒绝",
                        account_id,
                        INACTIVE_DRAIN_SECONDS,
                    )
                if now - float(session.deactivated_at or now) >= INACTIVE_DRAIN_SECONDS:
                    self.logger.info("账号 %s 延迟回报窗口结束，断开旧会话", account_id)
                    with contextlib.suppress(Exception):
                        await session.gateway.stop()
                    sessions.pop(account_id, None)
            elif not session.active:
                session.active = True
                session.deactivated_at = None
                self.logger.info("账号 %s 重新激活，复用现有交易会话", account_id)
        for item in configs:
            account_id = int(item["account_id"])
            if account_id in sessions:
                continue
            config_values = {
                key: item[key]
                for key in (
                    "broker_id", "user_id", "password", "app_id", "auth_code",
                    "md_front", "trade_front",
                )
            }
            ctp_config = CtpConfig(
                **config_values,
                flow_dir=f"/tmp/futures_ctp/{account_id}",
            )
            scoped = _ScopedBus(bus, account_id)
            gateway = CtpTradeGateway(ctp_config, scoped, instruments)
            try:
                await gateway.start()
            except Exception as exc:  # noqa: BLE001 - 单账号失败不拖垮其它账号
                self.logger.error("交易账号 %s 连接失败: %s", account_id, exc)
                with contextlib.suppress(Exception):
                    await gateway.stop()
                continue
            session = GatewaySession(
                account_id=account_id,
                owner_id=item.get("owner_id"),
                user_id=str(item.get("user_id", "")),
                gateway=gateway,
                executor=ExecutionService(gateway, tick_provider, instruments),
            )
            await self._reconcile_session(session)
            sessions[account_id] = session
            self.logger.info(
                "交易出口已连接账号 %s（owner=%s，user=%s）",
                account_id,
                session.owner_id,
                session.user_id,
            )

    async def _account_sync_loop(
        self,
        sessions: dict[int, GatewaySession],
        instruments: dict[str, Any],
        tick_provider: Callable[[str], Tick | None],
        bus: MessageBus,
    ) -> None:
        while not self._stopping:
            await asyncio.sleep(5)
            try:
                await self._sync_sessions(sessions, instruments, tick_provider, bus)
            except Exception as exc:  # noqa: BLE001 - 同步失败不杀出口
                self.logger.warning("账号会话同步失败: %s", exc)

    async def _reconcile_session(self, session: GatewaySession) -> None:
        try:
            snapshot = await session.gateway.reconciliation_snapshot()
            local_positions, local_orders, local_trades = await _local_snapshot(
                session.account_id
            )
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
                            )
                        ),
                    )
                    for row in snapshot["orders"]
                ],
                local_trades=local_trades,
                broker_trades=[broker_trade(row) for row in snapshot["trades"]],
            )
            session.reconciled = report.ok
            await _write_reconcile_status(report)
            try:
                account = await asyncio.to_thread(session.gateway.account_snapshot)
            except Exception:  # noqa: BLE001 - 资金快照失败不影响持仓展示
                account = {}
            await _write_broker_positions(session.account_id, snapshot["positions"], report, account)
            if report.ok:
                self.logger.info("账号 %s CTP 对账通过", session.account_id)
            else:
                self.logger.warning(
                    "账号 %s CTP 对账未通过：持仓 %d，委托 %d，成交 %d",
                    session.account_id,
                    len(report.position_diffs),
                    len(report.order_diffs),
                    len(report.trade_diffs),
                )
        except Exception as exc:  # noqa: BLE001 - fail-closed
            session.reconciled = False
            await _write_reconcile_status(None, str(exc))
            self.logger.warning("账号 %s 对账异常，已阻断报单: %s", session.account_id, exc)
        self._reconciled = session.reconciled

    async def _reconcile_all_loop(self, sessions: dict[int, GatewaySession]) -> None:
        while not self._stopping:
            await asyncio.sleep(60)
            for session in list(sessions.values()):
                if session.active:
                    await self._reconcile_session(session)
            self._reconciled = any(item.reconciled for item in sessions.values())

    async def _settlement_session(self, session: GatewaySession) -> None:
        now = datetime.now(CST)
        if not should_snapshot(now):
            return
        day_key = now.date().isoformat()
        if session.settlement_day == day_key:
            return
        snapshot = await session.gateway.reconciliation_snapshot()
        positions = [
            SettlementPosition(
                contract=row.contract,
                direction=row.direction,
                quantity=row.quantity,
            )
            for row in (broker_position(item) for item in snapshot["positions"])
            if row.quantity > 0
        ]
        equity = await asyncio.to_thread(session.gateway.balance_snapshot)
        result = await import_settlement(
            date=datetime(now.year, now.month, now.day, tzinfo=CST),
            source=f"ctp:{session.account_id}"[:32],
            positions=positions,
            equity=Decimal(str(equity)),
        )
        session.settlement_day = day_key
        self.logger.info(
            "账号 %s 日终结算快照 %s：持仓 %d，ok=%s",
            session.account_id,
            day_key,
            len(positions),
            result["ok"],
        )

    async def _settlement_all_loop(self, sessions: dict[int, GatewaySession]) -> None:
        while not self._stopping:
            for session in list(sessions.values()):
                if not session.active:
                    continue
                try:
                    await self._settlement_session(session)
                except Exception as exc:  # noqa: BLE001
                    self.logger.warning("账号 %s 日终快照失败: %s", session.account_id, exc)
            await asyncio.sleep(60)


    async def _protective_loop(self, sessions: dict[int, GatewaySession]) -> None:
        while not self._stopping:
            try:
                await self._check_protectives(sessions)
            except Exception as exc:  # noqa: BLE001 - 保护单异常不能拖垮出口
                self.logger.exception("保护单检查异常: %s", exc)
            await asyncio.sleep(1)

    async def _check_protectives(self, sessions: dict[int, GatewaySession]) -> None:
        rows = await list_armed_protective_orders()
        for row in rows:
            session = sessions.get(row.account_id)
            if session is None or not session.active or not session.reconciled:
                continue
            tick = self._tick_from_snapshot(row.contract)
            if tick is None:
                continue
            last = Decimal(str(tick.last_price))
            trigger_price = row.trigger_price
            if row.trailing_mode != "NONE":
                instrument = get_instrument(row.symbol)
                advanced = await advance_trailing_stop(
                    row.id, last_price=last, tick_size=Decimal(str(instrument.tick_size))
                )
                if advanced is not None:
                    trigger_price = Decimal(str(advanced["trigger_price"]))
            if row.trigger_when == "LTE" and last > trigger_price:
                continue
            if row.trigger_when == "GTE" and last < trigger_price:
                continue
            if not await claim_triggered(row.id):
                continue
            await self._execute_protective(session, row)

    async def _execute_protective(self, session: GatewaySession, row: Any) -> None:
        try:
            if row.instance_id:
                total, today, yesterday = await _instance_position(
                    row.instance_id, row.contract, row.position_direction
                )
            else:
                # CTP 持仓查询可能短暂滞后（TickTrader 也会先显示 0）；重试几次
                # 再判定无持仓，避免把真实保护单误标 REJECTED。
                wanted = "LONG" if row.position_direction == "LONG" else "SHORT"
                total = today = yesterday = Decimal("0")
                for attempt in range(3):
                    positions = await asyncio.to_thread(session.gateway.position_snapshot)
                    relevant = [
                        item
                        for item in positions
                        if str(item.get("InstrumentID", "")) == row.contract
                        and _position_direction(item) == wanted
                    ]
                    total = sum((Decimal(str(item.get("Position", "0") or 0)) for item in relevant), Decimal("0"))
                    today = sum(
                        (Decimal(str(item.get("TodayPosition", "0") or 0)) for item in relevant),
                        Decimal("0"),
                    )
                    yesterday = sum(
                        (Decimal(str(item.get("YdPosition", "0") or 0)) for item in relevant),
                        Decimal("0"),
                    )
                    if total > 0 or attempt == 2:
                        break
                    await asyncio.sleep(0.5)
            if total <= 0:
                await mark_triggered_result(
                    row.id, status="REJECTED", error="触发时无持仓"
                )
                return
            remaining: Decimal = Decimal(str(row.quantity))
            if total < remaining:
                remaining = total
            instrument = get_instrument(row.symbol)
            plans: list[tuple[Offset, Decimal]] = []
            if instrument.exchange in SHFE_LIKE_EXCHANGES and today + yesterday > 0:
                if today > 0:
                    close_today: Decimal = today if today < remaining else remaining
                    plans.append((Offset.CLOSE_TODAY, close_today))
                    remaining -= close_today
                if remaining > 0 and yesterday > 0:
                    close_yesterday: Decimal = yesterday if yesterday < remaining else remaining
                    plans.append((Offset.CLOSE_YESTERDAY, close_yesterday))
            else:
                plans.append((Offset.CLOSE, remaining))
            if not plans:
                plans.append((Offset.CLOSE, remaining))
            await mark_triggered_result(row.id, status="EXECUTING")
            direction = Direction.SHORT if row.position_direction == "LONG" else Direction.LONG
            filled = Decimal("0")
            signal_id = f"protective-{row.protective_id}"
            for offset, lots in plans:
                command = OrderCommand(
                    instance_id=row.instance_id or "protective",
                    contract=row.contract,
                    symbol=row.symbol,
                    direction=direction,
                    offset=offset,
                    quantity=Quantity(lots),
                    price_type=PriceType.MARKET,
                    signal_id=signal_id,
                    account_id=row.account_id,
                )
                result = await session.executor.execute(command)
                filled += Decimal(str(result.filled))
            if filled > 0:
                await mark_triggered_result(row.id, status="FILLED", order_id=signal_id)
            else:
                await mark_triggered_result(
                    row.id, status="REJECTED", error="平仓未成交"
                )
            self.logger.warning(
                "保护单触发 %s account=%s %s %s qty=%s filled=%s",
                row.protective_id,
                row.account_id,
                row.contract,
                row.kind,
                row.quantity,
                filled,
            )
        except Exception as exc:  # noqa: BLE001 - 单保护单失败不拖垮其它
            self.logger.exception("保护单执行失败 %s: %s", row.protective_id, exc)
            with contextlib.suppress(Exception):
                await mark_triggered_result(row.id, status="REJECTED", error=str(exc))

def main() -> None:
    parser = argparse.ArgumentParser(description="交易出口（订阅 trade.order 统一执行）")
    parser.add_argument("--symbols", default="", help="兼容旧参数；品种改按订单动态订阅")
    parser.add_argument(
        "--dry-run", action="store_true", help="不连 CTP，只消费指令并打印（调试/验证总线）"
    )
    args = parser.parse_args()
    symbols = [s.strip() for s in args.symbols.split(",") if s.strip()]
    TradeGateway(symbols, dry_run=args.dry_run).run()


if __name__ == "__main__":
    main()
