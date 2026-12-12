"""CTP 行情 worker 回报消费：tick/订阅结果/会话状态回调。

依赖 ``CtpMarketData.__init__`` 建立的状态；本 mixin 不定义 ``__init__``，
也不直接 import 主类，避免环形依赖。
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import threading
from collections.abc import Callable
from queue import Empty
from typing import Any

from ....common.market_data_dto import Tick
from ..market_data.bar_aggregator import BarAggregator
from . import mapping
from .worker import DISCONNECTED, READY, SUBSCRIBE_RESULT, TICK, UNSUBSCRIBE_RESULT

# 与原 adapters 同一日志通道，保持 caplog/运维过滤不变。
logger = logging.getLogger("futures_trading.trading.infrastructure.ctp.adapters")


class CtpMarketCallbacksMixin:
    """行情回报消费（父进程侧）；主类提供队列、订阅表与监听器。"""

    bus: Any
    interval_minutes: int
    _aggregators: dict[str, BarAggregator]
    _contract_to_symbol: dict[str, str]
    _queue: asyncio.Queue[dict[str, Any] | None]
    _mp_queue: Any
    _ready: threading.Event
    _session_epoch: int
    _dropped_stale_ticks: int
    _tick_count: int
    _subscribed: list[str]
    _tick_listener: Callable[[str, int], Any] | None
    _subscription_listener: Callable[[str, str, bool, int, str], Any] | None
    _session_listener: Callable[[str], Any] | None
    _tick_observer: Callable[[str, Tick], Any] | None
    _missing_account_warned: bool
    config: Any

    @property
    def snapshot_account_id(self) -> int | None:
        """行情快照使用的账号；None/非法 = 不可写 CTP 快照（fail-closed）。"""
        account_id = self.config.account_id
        if isinstance(account_id, bool) or not isinstance(account_id, int) or account_id <= 0:
            return None
        return account_id

    async def _consume(self) -> None:
        """父进程侧消费：worker 子进程消息 → tick 映射 → 快照/总线。

        用协程轮询（get_nowait + sleep）而非阻塞线程取：tick 量小（rb 每秒
        2-4 笔），轮询开销可忽略，且彻底避开阻塞线程挂住事件循环的坑。
        """
        assert self._mp_queue is not None
        while True:
            try:
                item = self._mp_queue.get_nowait()
            except Empty:
                # 同时处理父进程内部队列（stop 的 sentinel 走这里）
                try:
                    inner = self._queue.get_nowait()
                except asyncio.QueueEmpty:
                    await asyncio.sleep(0.05)
                    continue
                if inner is None:
                    return
                continue
            if not isinstance(item, dict):
                continue
            kind = item.get("type")
            if kind == READY:
                self._ready.set()
                logger.info("CTP 行情 worker 登录就绪（md，父进程消费）")
                await self._notify_session("up")
            elif kind == DISCONNECTED:
                logger.warning("CTP 连接断开（worker 上报 reason=%s）", item.get("reason"))
                await self._notify_session("down")
            elif kind == TICK:
                if not self._ready.is_set():
                    # down 后队列里的残留 TICK：不得写快照/聚合/能力。
                    self._dropped_stale_ticks += 1
                    if self._dropped_stale_ticks % 50 == 1:
                        logger.warning(
                            "丢弃会话未就绪的残留 TICK（累计 %d 笔，epoch=%s）",
                            self._dropped_stale_ticks,
                            self._session_epoch,
                        )
                    continue
                await self._on_tick(item.get("data") or {}, epoch=self._session_epoch)
            elif kind in (SUBSCRIBE_RESULT, UNSUBSCRIBE_RESULT):
                await self._on_subscription_result(kind, item)

    async def _on_subscription_result(self, kind: str, item: dict[str, Any]) -> None:
        """柜台订阅/退订结果 → 能力探测回调（denied 与 no_tick 分开）。"""
        contract = str(item.get("contract") or "")
        if not contract:
            return
        error_id = int(item.get("error_id") or 0)
        error_msg = str(item.get("error_msg") or "")
        # 订阅/退订都以柜台 ErrorID 判定成败：error_id=0（含 "CTP:No Error"）即成功。
        # 旧实现要求 kind == SUBSCRIBE_RESULT，把成功的退订回执（error_id=0）判成失败，
        # 触发 mark_unsubscribe_failed → 每轮重试并写回 subscribed+unknown（C5 现场）。
        ok = error_id == 0
        action = "subscribe" if kind == SUBSCRIBE_RESULT else "unsubscribe"
        if ok:
            # F-80-C 可观测性：成功回执也留痕，便于核对订阅/退订实际生效。
            logger.info("CTP %s 成功 contract=%s error_id=0", action, contract)
        elif kind == SUBSCRIBE_RESULT:
            logger.error("CTP 订阅被拒 contract=%s error_id=%s: %s", contract, error_id, error_msg or "-")
        else:
            logger.warning("CTP 退订失败 contract=%s error_id=%s: %s", contract, error_id, error_msg or "-")
        callback = self._subscription_listener
        if callback is None:
            return
        result = callback(contract, action, ok, error_id, error_msg)
        if inspect.isawaitable(result):
            await result

    async def _notify_session(self, state: str) -> None:
        """会话状态回调（up/down）；down 递增 epoch 并清 ready（会话代次）。"""
        if state == "down":
            self._session_epoch += 1
            self._ready.clear()
        callback = self._session_listener
        if callback is None:
            return
        try:
            result = callback(state)
            if inspect.isawaitable(result):
                await result
        except Exception:
            logger.exception("CTP 行情会话状态回调失败 state=%s", state)

    async def _notify_tick(self, contract: str, epoch: int) -> None:
        callback = self._tick_listener
        if callback is None:
            return
        result = callback(contract, epoch)
        if inspect.isawaitable(result):
            await result

    async def _on_tick(self, payload: dict[str, Any], *, epoch: int | None = None) -> None:
        """tick → 映射 → 聚合 → 发布（原在 spi 回调线程内，现移到父进程）。"""
        contract = str(payload.get("InstrumentID", ""))
        if not contract:
            return
        symbol = self._contract_to_symbol.get(contract, contract)
        tick = mapping.ctp_depth_to_tick(payload, symbol=symbol)
        self._tick_count += 1
        if self._tick_count % 20 == 1:
            logger.debug("CTP tick 流: %s 第 %d 笔 last=%s", contract, self._tick_count, payload.get("LastPrice"))
        # 只维护 latest_bar 的端口读法，不发布 canonical md.bar（canonical 唯一源 TQ）
        agg = self._aggregators.get(symbol)
        if agg is None:
            agg = BarAggregator(symbol, self.interval_minutes)
            self._aggregators[symbol] = agg
        agg.on_tick(tick)
        # P1：原始 tick 上总线（五档/OHLC/昨收）+ Redis 快照（行情 API/REST 读取）
        tick_payload = mapping.tick_to_payload(tick)
        tick_payload["contract"] = contract
        tick_payload["source"] = "ctp"
        tick_payload["depth_levels"] = min(len(tick.bids), len(tick.asks))
        # CTP 快照按账号 + 合约隔离写 md:ctp:last，禁止写 TQ 的 md:last。
        # 无 account_id（.env 全局配置/测试替身）时 fail-closed：不写任何快照键。
        account_id = self.snapshot_account_id
        if account_id is None:
            if not self._missing_account_warned:
                logger.error("CTP 行情缺少合法 account_id，拒绝写快照（fail-closed，不写 md:last/md:ctp:last）")
                self._missing_account_warned = True
        else:
            tick_payload["account_id"] = account_id
            await self.bus.save_ctp_quote_snapshot(account_id, contract, tick_payload)
        await self.bus.publish_tick(tick_payload)
        # CTP-A：bar 源频道聚合（md.bar.ctp.*）；失败只告警，不影响行情主链路。
        observer = self._tick_observer
        if observer is not None:
            try:
                result = observer(contract, tick)
                if inspect.isawaitable(result):
                    await result
            except Exception:
                logger.exception("CTP tick 观察者回调失败 contract=%s", contract)
        # 合约匹配 tick 是唯一的能力验证依据（不假设有行情权限）。
        # 只对当前实际订阅的合约上报，避免柜台推送的漂移合约伪造 verified。
        if contract in self._subscribed:
            await self._notify_tick(contract, self._session_epoch if epoch is None else epoch)
