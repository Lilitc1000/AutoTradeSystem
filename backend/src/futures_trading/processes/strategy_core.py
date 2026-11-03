"""strategy_core：策略引擎进程。

默认 `--from-db`：作为 supervisor 从 PG 加载活动 StrategyInstance，
加载用户策略代码/state/持仓，预热历史后订阅 Redis md.bar.*；
崩溃由 compose 重启后自动恢复（只恢复，不要求用户重配）。

无 `--from-db` 时保留旧的 ShadowEngine CLI 调试链路。
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
from datetime import UTC, datetime
from decimal import Decimal

import redis.asyncio as redis

from ..common.errors import ValidationError
from ..common.instrument_registry import get_instrument
from ..common.settings import settings
from ..common.types import Price, Quantity
from ..sandbox import SandboxError, SandboxProcess
from ..sandbox_protocol import bar_to_payload
from ..trading.application.account_service import AccountService
from ..trading.application.day_roll import rollover_daily_pnl
from ..trading.application.dtos import Bar
from ..trading.application.shadow import ShadowConfig, ShadowEngine
from ..trading.application.strategy_runtime import HISTORY_LIMIT, StrategyRuntimeError, _minutes
from ..trading.application.strategy_service import (
    get_active_instances,
    get_instance_status,
    heartbeat,
    load_runtime_payload,
    log_message,
    record_audit,
    save_state,
    set_instance_status,
)
from ..trading.domain.model.order import Direction, Offset
from ..trading.infrastructure.messaging.bus import MessageBus
from ..trading.infrastructure.messaging.bus_order_port import BusOrderPort, command_to_payload
from ..trading.infrastructure.parquet_store import load_bars
from .base import ProcessBase


def _payload_to_bar(payload: dict) -> Bar:
    return Bar(
        symbol=str(payload["symbol"]),
        interval_minutes=int(payload["interval_minutes"]),
        ts=datetime.fromisoformat(str(payload["ts"])),
        open=Price(Decimal(str(payload["open"]))),
        high=Price(Decimal(str(payload["high"]))),
        low=Price(Decimal(str(payload["low"]))),
        close=Price(Decimal(str(payload["close"]))),
        volume=Quantity(Decimal(str(payload["volume"]))),
        open_interest=Quantity(Decimal(str(payload.get("open_interest", 0)))),
        contract=str(payload.get("contract", "")),
    )


async def _heartbeat() -> None:
    """Redis 心跳（healthz 监控用，与 ProcessBase 同款 key/TTL）+ 内存采样。"""
    client = redis.from_url(settings.redis_url, decode_responses=True)
    key = f"{settings.redis_key_prefix}:proc:strategy_core:hb"
    mem_key = f"{settings.redis_key_prefix}:proc:strategy_core:mem"
    try:
        while True:
            await client.set(key, datetime.now(UTC).isoformat(), ex=15)
            rss = ProcessBase._rss_kb()
            if rss is not None:
                await client.set(mem_key, rss, ex=15)
            await asyncio.sleep(5)
    finally:
        await client.aclose()


class StrategyCore(ProcessBase):
    name = "strategy_core"

    async def _run(self) -> None:
        self.logger.info("策略引擎就绪（调试/空跑模式）")
        while not self.stopped:
            await asyncio.sleep(1)


class StrategySupervisor(ProcessBase):
    """从 PG 加载全部活动策略实例，每个实例一个 bwrap 沙箱 worker。"""

    name = "strategy_core"

    async def _rollover_loop(self) -> None:
        while not self.stopped:
            try:
                result = await rollover_daily_pnl()
                if result["rolled"]:
                    self.logger.info("日切完成：%s 个实例写入 DailyPnl", result["rolled"])
            except Exception as exc:  # noqa: BLE001 - 日切失败不杀 supervisor
                self.logger.warning("日切失败，60 秒后重试: %s", exc)
            await asyncio.sleep(60)

    async def _run(self) -> None:
        self.logger.info("策略 supervisor 就绪（--from-db，多实例）")
        rollover_task = asyncio.create_task(self._rollover_loop(), name="day-roll")
        tasks: dict[str, asyncio.Task] = {}
        failures: dict[str, int] = {}
        retry_at: dict[str, float] = {}
        loop = asyncio.get_running_loop()
        try:
            while not self.stopped:
                active = await get_active_instances()
                active_ids = {str(row["instance_id"]) for row in active}
                for instance_id, task in list(tasks.items()):
                    if instance_id not in active_ids:
                        task.cancel()
                        tasks.pop(instance_id, None)
                        failures.pop(instance_id, None)
                        retry_at.pop(instance_id, None)
                for instance_id in active_ids:
                    existing = tasks.get(instance_id)
                    if existing is not None:
                        if existing.done():
                            tasks.pop(instance_id, None)
                        continue
                    if loop.time() < retry_at.get(instance_id, 0):
                        continue
                    tasks[instance_id] = asyncio.create_task(
                        self._run_instance_guarded(instance_id, failures, retry_at),
                        name=f"instance-{instance_id}",
                    )
                await asyncio.sleep(2)
        finally:
            for task in tasks.values():
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks.values(), return_exceptions=True)
            rollover_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await rollover_task

    async def _run_instance_guarded(
        self,
        instance_id: str,
        failures: dict[str, int],
        retry_at: dict[str, float],
    ) -> None:
        """单实例任务兜底：异常置 RECOVERING + 退避，不拖垮其它实例。"""
        try:
            await self._run_instance(instance_id)
            failures.pop(instance_id, None)
            retry_at.pop(instance_id, None)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 单实例隔离
            count = failures.get(instance_id, 0) + 1
            failures[instance_id] = count
            delay = min(30.0, 2.0 * (2 ** min(count, 4)))
            retry_at[instance_id] = asyncio.get_running_loop().time() + delay
            if isinstance(exc, StrategyRuntimeError):
                self.logger.error("策略实例 %s 运行异常: %s", instance_id, exc)
            else:
                self.logger.exception("策略实例 %s 未处理异常: %s", instance_id, exc)
            with contextlib.suppress(Exception):
                await set_instance_status(instance_id, "RECOVERING", str(exc))
            with contextlib.suppress(Exception):
                await record_audit(
                    "strategy.crash",
                    "system",
                    {"instance_id": instance_id, "error": str(exc)},
                )
            self.logger.warning("策略实例 %s 将在 %.1fs 后重试", instance_id, delay)

    async def _run_instance(self, instance_id: str) -> None:
        payload = await load_runtime_payload(instance_id)
        if payload is None:
            return
        status = str(payload.get("status", "STOPPED"))
        if status not in {"STARTING", "RECOVERING", "RUNNING"}:
            return
        recovering = status in {"RECOVERING", "RUNNING"}

        bars_payload: list[dict[str, object]] = []
        for item in payload.get("subscriptions") or []:
            symbol = str(item["symbol"])
            interval = str(item["interval"])
            bars = load_bars(symbol, interval)
            if bars:
                bars_payload.append(
                    {
                        "symbol": symbol,
                        "interval": interval,
                        "interval_minutes": _minutes(interval),
                        "bars": [bar_to_payload(bar) for bar in bars[-HISTORY_LIMIT:]],
                    }
                )
            else:
                await log_message(instance_id, f"无历史行情预热：{symbol} {interval}", "WARNING")

        sandbox = SandboxProcess(instance_id=instance_id)
        bus = MessageBus()
        tasks: list[asyncio.Task] = []
        try:
            await sandbox.start(
                {
                    "instance_id": instance_id,
                    "strategy_code": str(payload.get("code", "")),
                    "params": dict(payload.get("params") or {}),
                    "subscriptions": list(payload.get("subscriptions") or []),
                    "mode": str(payload.get("mode", "SHADOW")),
                    "capital_slice": str(payload.get("capital_slice", "1000000")),
                    "slice_peak": str(payload.get("slice_peak", "1000000")),
                    "daily_pnl": str(payload.get("daily_pnl", "0")),
                    "state": dict(payload.get("state") or {}),
                    "positions": list(payload.get("positions") or []),
                    "recovering": recovering,
                    "bars": bars_payload,
                }
            )
            tasks = [
                asyncio.create_task(
                    self._consume_worker(
                        sandbox,
                        instance_id,
                        bus,
                        recovering,
                        owner_id=payload.get("owner_id"),
                        mode=str(payload.get("mode", "SHADOW")),
                    ),
                    name=f"worker-{instance_id}",
                ),
                asyncio.create_task(
                    self._consume_bars(sandbox, instance_id, payload),
                    name=f"bars-{instance_id}",
                ),
                asyncio.create_task(
                    self._monitor(sandbox, instance_id),
                    name=f"monitor-{instance_id}",
                ),
                asyncio.create_task(
                    self._watchdog(sandbox),
                    name=f"watchdog-{instance_id}",
                ),
            ]
            if str(payload.get("mode", "SHADOW")).upper() != "SHADOW":
                tasks.append(
                    asyncio.create_task(
                        self._consume_fills(sandbox, instance_id, bus),
                        name=f"fills-{instance_id}",
                    )
                )
            done, _pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                exc = task.exception()
                if exc is not None:
                    raise exc
        finally:
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            await sandbox.stop()
            await sandbox.close()
            await bus.close()

    async def _consume_worker(
        self,
        sandbox: SandboxProcess,
        instance_id: str,
        bus: MessageBus,
        recovering: bool,
        *,
        owner_id: int | None,
        mode: str,
    ) -> None:
        async for message in sandbox.messages():
            kind = str(message.get("type", ""))
            if kind == "error":
                raise SandboxError(str(message.get("error", "sandbox worker error")))
            orders = list(message.get("orders") or [])
            account_id: int | None = None
            if orders:
                account_id = (
                    await AccountService().get_active_id(owner_id=owner_id)
                    if owner_id is not None
                    else None
                )
                if mode.upper() != "SHADOW" and account_id is None:
                    raise SandboxError("策略实例所属用户没有激活交易账号，拒绝报单")
                if account_id is not None:
                    self.logger.info(
                        "实例 %s 订单绑定账号 %s（%d 笔）", instance_id, account_id, len(orders)
                    )
            for order in orders:
                payload = dict(order)
                if account_id is not None:
                    payload["account_id"] = account_id
                await bus.publish_order_command(payload)
            for log in message.get("logs") or []:
                ts = datetime.fromisoformat(str(log["ts"])) if log.get("ts") else None
                await log_message(
                    instance_id,
                    str(log.get("message", "")),
                    str(log.get("level", "INFO")),
                    ts,
                )
            for outcome in message.get("outcomes") or []:
                await bus.publish_outcome(dict(outcome))
            if "state" in message:
                last_bar_ts = (
                    datetime.fromisoformat(str(message["last_bar_ts"]))
                    if message.get("last_bar_ts")
                    else None
                )
                try:
                    await save_state(
                        instance_id,
                        dict(message.get("state") or {}),
                        last_bar_ts,
                        daily_pnl=Decimal(str(message.get("daily_pnl", "0"))),
                    )
                except ValidationError:
                    self.logger.info("实例 %s 已删除，停止保存最终状态", instance_id)
            if kind == "ready":
                if recovering:
                    await log_message(
                        instance_id,
                        "检测到中断，已恢复持仓/状态/历史并进入保护模式",
                        "WARNING",
                    )
                    await record_audit(
                        "strategy.recover",
                        "system",
                        {"instance_id": instance_id, "last_bar_ts": message.get("last_bar_ts")},
                    )
                await set_instance_status(instance_id, "RUNNING")
                self.logger.info("策略实例 %s 已在沙箱运行（恢复=%s）", instance_id, recovering)

    async def _consume_bars(
        self, sandbox: SandboxProcess, instance_id: str, payload: dict
    ) -> None:
        subscriptions = {
            (str(item["symbol"]), _minutes(str(item["interval"])))
            for item in payload.get("subscriptions") or []
        }
        symbols = sorted({symbol for symbol, _ in subscriptions})
        last_hb = 0.0
        loop = asyncio.get_running_loop()
        bus = MessageBus()
        try:
            async for _channel, raw in bus.subscribe(*[f"md.bar.{s}" for s in symbols]):
                try:
                    bar = _payload_to_bar(raw)
                except (KeyError, ValueError, ArithmeticError):
                    continue
                if (bar.symbol, bar.interval_minutes) not in subscriptions:
                    continue
                await sandbox.send({"type": "bar", "payload": bar_to_payload(bar)})
                now = loop.time()
                if now - last_hb > 10:
                    last_hb = now
                    await heartbeat(instance_id)
        finally:
            await bus.close()

    async def _consume_fills(self, sandbox: SandboxProcess, instance_id: str, bus: MessageBus) -> None:
        async for _channel, payload in bus.subscribe("trade.fill"):
            if str(payload.get("instance_id", "")) != instance_id:
                continue
            await sandbox.send({"type": "fill", "payload": dict(payload)})

    async def _monitor(self, sandbox: SandboxProcess, instance_id: str) -> None:
        while not self.stopped:
            status = await get_instance_status(instance_id)
            if status not in {"STARTING", "RECOVERING", "RUNNING"}:
                await sandbox.stop()
                return
            await asyncio.sleep(5)

    async def _watchdog(self, sandbox: SandboxProcess) -> None:
        while not self.stopped:
            sandbox.ensure_healthy()
            await asyncio.sleep(2)


async def run_shadow(symbols: list[str], config: ShadowConfig, mode: str = "shadow") -> None:
    """影子模式（虚拟成交）或 SIM 模式（SimNow 真实成交）。

    SIM 模式差异：
    - order_port = CtpTradeGateway（真实报单，成交由柜台异步回报）
    - engine.external_fills=True：on_bar 不做同步撮合
    - 订阅 trade.fill：把柜台成交应用到持仓（apply_fill）
    """
    instruments = {s: get_instrument(s) for s in symbols}
    # M3-e2b：sim 模式不再自持 CTP 连接——指令经 Redis trade.order 发往
    # trade_gateway（单一交易出口）。避免与出口进程双 td 连接撞 SimNow
    # 并发限制，且策略崩溃不再影响挂单/持仓状态（7×24 分层）。
    bus_port: BusOrderPort | None = None
    if mode == "sim":
        bus_port = BusOrderPort()
    engine = ShadowEngine(config, instruments, order_port=bus_port, external_fills=(mode == "sim"))
    bus = MessageBus()
    print(f"[strategy_core] {mode} 实例 {config.instance_id} 就绪，订阅 {len(symbols)} 个品种", flush=True)
    bar_count = 0
    outcome_count = 0
    heartbeat_task = asyncio.create_task(_heartbeat())
    fill_task = asyncio.create_task(_consume_fills(engine, bus)) if mode == "sim" else None
    drain_task = (
        asyncio.create_task(_drain_orders(bus_port, bus)) if bus_port is not None else None
    )
    try:
        async for _channel, payload in bus.subscribe(*[f"md.bar.{s}" for s in symbols]):
            bar = _payload_to_bar(payload)
            results = engine.on_bar(bar)
            bar_count += 1
            for outcome in results:
                outcome_count += 1
                await bus.publish_outcome(
                    {
                        "instance_id": outcome.signal.instance_id,
                        "symbol": outcome.signal.symbol,
                        "direction": str(outcome.signal.direction),
                        "status": outcome.status,
                        "reason": outcome.reason,
                        "lots": outcome.lots,
                        "binding_layer": outcome.binding_layer,
                        "order_id": outcome.order_id,
                        "ts": bar.ts.isoformat(),
                    }
                )
                print(
                    f"[strategy_core] {outcome.status:9} {outcome.signal.symbol} "
                    f"lots={outcome.lots} {outcome.reason or ''}",
                    flush=True,
                )
            # SIM 模式：按柜台资金快照更新权益（持仓由 fill 消费协程应用）
            # M3-e2b：CtpAccount 依赖本地 gateway——已移除；
            # 权益更新改由 trade_gateway 的资金回报/DB 侧提供（TODO: M3-e3）

            if bar_count % 50 == 0:
                print(
                    f"[strategy_core] 已处理 {bar_count} 根 bar，信号 {outcome_count} 个，"
                    f"权益 {engine.portfolio.equity}",
                    flush=True,
                )
    finally:
        heartbeat_task.cancel()
        if fill_task is not None:
            fill_task.cancel()
        if drain_task is not None:
            drain_task.cancel()
        await bus.close()


async def _consume_fills(engine: ShadowEngine, bus: MessageBus) -> None:
    """SIM 模式：消费 trade.fill（trade_gateway 广播）→ 应用到持仓。

    M3-e2b：订单状态在 trade_gateway 侧（本地无 gateway.query）——直接
    用 fill payload 还原成轻量订单对象（字段与 adapters._on_trade 发布
    的一致）。
    """
    async for _channel, payload in bus.subscribe("trade.fill"):
        order_id = str(payload.get("order_id", ""))
        order = _fill_payload_to_order(payload)
        if order is not None:
            engine.apply_fill(order)
            print(f"[strategy_core] 成交应用 {order_id} {order.status}", flush=True)


class _FillOrder:
    """成交回报还原的轻量订单（仅 _apply_fills 需要的字段）。"""

    def __init__(self, payload: dict[str, object]) -> None:
        self.contract = str(payload.get("contract", ""))
        self.symbol = "".join(ch for ch in self.contract if not ch.isdigit())
        self.direction = Direction(str(payload.get("direction", "LONG")))
        self.offset = Offset(str(payload.get("offset", "OPEN")))
        self.filled_quantity = int(Decimal(str(payload.get("filled_quantity", payload.get("quantity", "0")))))
        avg = payload.get("avg_fill_price")
        self.avg_fill_price = Decimal(str(avg)) if avg else None
        self.status = str(payload.get("status", ""))


def _fill_payload_to_order(payload: dict[str, object]) -> _FillOrder | None:
    try:
        return _FillOrder(payload)
    except (ValueError, ArithmeticError):
        return None


async def _drain_orders(bus_port: BusOrderPort, bus: MessageBus) -> None:
    """把待发指令发布到 trade.order（由 trade_gateway 执行）。"""
    while True:
        try:
            for command in bus_port.drain():
                await bus.publish_order_command(command_to_payload(command))
                print(
                    f"[strategy_core] 指令已发 {command.contract} "
                    f"{command.direction} {command.offset} {command.quantity}",
                    flush=True,
                )
        except Exception as exc:  # noqa: BLE001 - 发布失败不杀死主循环
            print(f"[strategy_core] 指令发布失败: {exc}", flush=True)
        await asyncio.sleep(0.1)


def main() -> None:
    parser = argparse.ArgumentParser(description="策略引擎（shadow 影子 / sim SimNow 真实成交）")
    parser.add_argument("--symbols", default="rb")
    parser.add_argument("--instance-id", default="shadow-1")
    parser.add_argument("--mode", default="shadow", choices=["shadow", "sim"])
    parser.add_argument("--risk-per-trade-pct", default="0.01")
    parser.add_argument("--params", default="{}", help='JSON，如 {"fast_window":5,"slow_window":30}')
    parser.add_argument("--from-db", action="store_true", help="从 PG 加载活动策略实例（supervisor）")
    args = parser.parse_args()

    if args.from_db:
        StrategySupervisor().run()
        return

    config = ShadowConfig(
        instance_id=args.instance_id,
        params=json.loads(args.params),
        risk_per_trade_pct=Decimal(args.risk_per_trade_pct),
    )
    asyncio.run(run_shadow([s.strip() for s in args.symbols.split(",") if s.strip()], config, args.mode))


if __name__ == "__main__":
    main()
