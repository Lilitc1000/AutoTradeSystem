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
from ..trading.domain.model.order import Direction, Offset, PriceType
from ..trading.infrastructure.ctp.mapping import ctp_to_order_status
from ..trading.infrastructure.messaging.bus import MessageBus
from ..trading.infrastructure.persistence.database import database
from ..trading.infrastructure.persistence.models import Order, Trade
from .base import ProcessBase

ORDER_CHANNEL = "trade.order"
STATUS_CHANNEL = "trade.order.status"
RECONCILE_KEY = f"{settings.redis_key_prefix}:trade:reconcile"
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


async def _local_snapshot() -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """读取 PG 本地委托/成交，并从成交投影持仓。"""
    async with database.session() as session:
        trade_rows = (
            await session.execute(select(Trade, Order).join(Order, Trade.order_pk == Order.id).order_by(Trade.ts))
        ).all()
        order_rows = (await session.execute(select(Order))).scalars().all()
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
    projection = project_trades(trades)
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

        from ..trading.application.execution import ExecutionService  # noqa: PLC0415
        from ..trading.infrastructure.ctp.adapters import (  # noqa: PLC0415 - CTP 扩展懒加载
            CtpConfig,
            CtpTradeGateway,
        )

        config = await CtpConfig.from_active_account()
        # 品种全集按注册表构造；品种订阅由 _ensure_symbol 按订单动态触发。
        instruments = {s: get_instrument(s) for s in known_symbols()}
        # 热切换：每个"连接会话"由三个协程组成（下单消费 / bar 消费 / 账号变更监听）。
        # 任一账号变更到达 → 取消本轮会话 → stop 旧连接 → 用新激活账号重连。
        try:
            while True:
                config = await CtpConfig.from_active_account()
                gateway = CtpTradeGateway(config, bus, instruments)
                self.logger.info("交易出口启动：账号=%s（品种按订单动态订阅）", config.user_id)
                await gateway.start()
                await self._reconcile_once(gateway)
                executor = ExecutionService(gateway, tick_provider, instruments)
                tasks = [
                    asyncio.create_task(
                        _consume_orders(
                            executor,
                            bus,
                            self.logger,
                            allowed=lambda: self._reconciled,
                            prepare=self._ensure_symbol,
                        ),
                        name="orders",
                    ),
                    asyncio.create_task(self._wait_changed(bus), name="account-switch"),
                    asyncio.create_task(self._reconcile_loop(gateway), name="reconcile"),
                    asyncio.create_task(self._settlement_loop(gateway), name="settlement"),
                ]
                try:
                    _done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                    for task in pending:
                        task.cancel()
                    for task in tasks:
                        with contextlib.suppress(asyncio.CancelledError):
                            await task
                finally:
                    self.logger.info("交易出口：断开当前连接（账号=%s）", config.user_id)
                    self._reconciled = False
                    self._settlement_day = None
                    await gateway.stop()
                if self._stopping:
                    break
                self.logger.info("交易出口：账号已切换，重连新账号 ...")
        finally:
            self._quote_redis.close()
            await bus.close()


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
