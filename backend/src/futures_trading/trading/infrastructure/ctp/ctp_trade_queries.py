"""CTP 交易适配器的账户/持仓/委托/成交/结算单查询通道。

查询响应走独立队列 + request_id 关联；超时/柜台错误直接抛异常，禁止把
“没查到”当“柜台无数据”。本 mixin 依赖主类的 ``_send_cmd`` 与 config。
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable
from datetime import date, datetime
from decimal import Decimal
from queue import Empty
from typing import Any

from ....common.types import Money
from .ctp_adapter_types import SETTLEMENT_QUERY_TIMEOUT_SECONDS, _ctp_trading_day, logger
from .worker import (
    ACCOUNT,
    ACCOUNT_DONE,
    INSTRUMENT_SNAPSHOT,
    INSTRUMENT_SNAPSHOT_DONE,
    ORDER_SNAPSHOT,
    ORDER_SNAPSHOT_DONE,
    POSITION,
    POSITION_DONE,
    QUERY_ERROR,
    SETTLEMENT_INFO,
    TRADE_SNAPSHOT,
    TRADE_SNAPSHOT_DONE,
)


class CtpTradeQueryMixin:
    """交易适配器的查询簇；主类提供 worker/cmd_queue 与配置。"""

    config: Any
    _query_queue: Any
    _query_lock: Any
    _query_stale: list[dict[str, Any]]
    _request_id: int
    _worker: Any
    _ready: threading.Event
    _account: dict[str, Any]
    _balance: Decimal
    _positions: list[Any]
    _send_cmd: Callable[[str, dict[str, Any]], None]

    @property
    def ready(self) -> bool:
        """当前 CTP 会话是否可用于报单/查询（worker 存活且已登录）。"""
        return self._worker is not None and self._worker.is_alive() and self._ready.is_set()

    def _next_request_id(self) -> int:
        self._request_id += 1
        return self._request_id

    def _query(
        self,
        action: str,
        item_type: str,
        done_type: str,
        *,
        timeout: float = 10.0,
        values: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """同步查询柜台并收集响应（独立查询队列 + request_id 关联）。"""
        if not self.ready:
            raise RuntimeError("交易会话未就绪")
        if self._query_queue is None:
            raise RuntimeError("交易 worker 缺少查询响应队列")
        # 绑定本次查询的队列对象。worker 重启会换新队列，本查询继续
        # 等旧队列 → 明确超时失败，绝不会读到新会话的响应造成串响应。
        queue = self._query_queue
        request_id = self._next_request_id()
        with self._query_lock:
            self._send_cmd(action, {**(values or {}), "request_id": request_id})
            collected: list[dict[str, Any]] = []
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                try:
                    item = queue.get(timeout=0.2)
                except Empty:
                    continue
                if not isinstance(item, dict):
                    continue
                item_request = int(item.get("request_id") or 0)
                if item_request and item_request != request_id:
                    # 迟到的旧查询响应：记录 + 有上限缓存，不静默吞掉 POSITION。
                    if len(self._query_stale) >= 100:
                        self._query_stale.pop(0)
                    self._query_stale.append(item)
                    logger.warning(
                        "收到过期柜台查询响应 type=%s request_id=%s（当前 %s）",
                        item.get("type"),
                        item_request,
                        request_id,
                    )
                    continue
                kind = item.get("type")
                if kind == QUERY_ERROR:
                    raise RuntimeError(f"柜台查询失败 {action} ErrorID={item.get('error_id')} {item.get('error_msg')}")
                if kind == item_type:
                    collected.append(item.get("data") or {})
                elif kind == done_type:
                    return collected
            raise TimeoutError(f"柜台查询超时 {action}（{timeout:.0f}s 未收到 {done_type}）")

    def account_snapshot(self) -> dict[str, Any]:
        """查询完整资金快照（Available/Balance/CurrMargin/PositionProfit/CloseProfit）。"""
        rows = self._query("query_account", ACCOUNT, ACCOUNT_DONE)
        if not rows:
            raise RuntimeError("柜台资金查询返回空快照")
        data = rows[-1]
        self._account = dict(data)
        # Balance = 客户权益；Available = 可用资金。P2：缺失 Balance 时
        # 只保留上次已知 Balance，绝不回落 Available 冒充权益。
        balance = data.get("Balance")
        if balance not in (None, ""):
            self._balance = Decimal(str(balance))
        return dict(self._account)

    def balance_snapshot(self) -> Money:
        """查询客户权益 Balance（同步，10 秒超时）。

        旧实现返回 Available（可用资金），展示的 equity 偏小；
        可用资金请用 ``available_snapshot`` 或 ``account_snapshot()["Available"]``。
        Balance 缺失时抛错（fail-closed），不得静默回落 Available
        或 0；调用方不得写结算权益。
        """
        account = self.account_snapshot()
        raw = account.get("Balance")
        if raw in (None, ""):
            raise RuntimeError("柜台资金快照缺少 Balance（客户权益），拒绝用 Available 代替")
        return Money(Decimal(str(raw)))

    def available_snapshot(self) -> Money:
        """查询可用资金 Available（同步，10 秒超时）。"""
        account = self.account_snapshot()
        return Money(Decimal(str(account.get("Available", "0") or "0")))

    def position_snapshot(self) -> list[Any]:
        """查询持仓（独立查询通道，同步，10 秒超时）。"""
        rows = self._query("query_position", POSITION, POSITION_DONE)
        self._positions = list(rows)
        return list(rows)

    def instrument_snapshot(self, *, timeout: float = 15.0) -> list[dict[str, Any]]:
        """查询柜台全量合约主数据（ReqQryInstrument，独立查询队列，同步）。"""
        return self._query(
            "query_instruments",
            INSTRUMENT_SNAPSHOT,
            INSTRUMENT_SNAPSHOT_DONE,
            timeout=timeout,
        )

    def _reconciliation_snapshot_sync(self) -> dict[str, Any]:
        """同步查询柜台委托/成交/持仓 + 资金 TradingDay（供对账与重启同步复用）。

        查询逐项记录发起/完成与数量，日志可证明不是只查持仓；
        任一查询超时/ErrorID!=0 直接抛错，由调用方保持 fail-closed。

        资金查询只为取 ``TradingDay``（柜台当前交易日）：成交快照的
        ``TradeDate`` 是单笔成交所属日，不能代表当前交易日（SimNow 7x24
        快照可能保留上一交易日成交），对账口径必须用 TradingDay。
        """
        account = self.config.user_id
        # 每轮对账（每账号 30s）都会发起四类查询；发起/完成明细只用于排障，
        # 放 DEBUG 避免刷屏。失败仍由 _query 抛错并由上层记 ERROR/WARNING。
        logger.debug("柜台查询发起：ReqQryOrder（account=%s）", account)
        orders = self._query(
            "query_order",
            ORDER_SNAPSHOT,
            ORDER_SNAPSHOT_DONE,
            values={"BrokerID": self.config.broker_id, "InvestorID": self.config.user_id},
        )
        logger.debug("柜台查询完成：ReqQryOrder 返回 %d 笔（account=%s）", len(orders), account)
        logger.debug("柜台查询发起：ReqQryTrade（account=%s）", account)
        trades = self._query(
            "query_trade",
            TRADE_SNAPSHOT,
            TRADE_SNAPSHOT_DONE,
            values={"BrokerID": self.config.broker_id, "InvestorID": self.config.user_id},
        )
        logger.debug("柜台查询完成：ReqQryTrade 返回 %d 笔（account=%s）", len(trades), account)
        logger.debug("柜台查询发起：ReqQryInvestorPosition（account=%s）", account)
        positions = self._query("query_position", POSITION, POSITION_DONE)
        logger.debug(
            "柜台查询完成：ReqQryInvestorPosition 返回 %d 行（account=%s）",
            len(positions),
            account,
        )
        logger.debug("柜台查询发起：ReqQryTradingAccount（account=%s）", account)
        account_rows = self._query("query_account", ACCOUNT, ACCOUNT_DONE)
        trading_day = ""
        for row in account_rows:
            trading_day = str(row.get("TradingDay") or "").strip()
            if trading_day:
                break
        logger.debug(
            "柜台查询完成：ReqQryTradingAccount 返回 %d 行，TradingDay=%s（account=%s）",
            len(account_rows),
            trading_day or "<空>",
            account,
        )
        return {
            "positions": positions,
            "orders": orders,
            "trades": trades,
            "trading_day": trading_day,
        }

    async def reconciliation_snapshot(self) -> dict[str, Any]:
        """查询柜台持仓/委托/成交快照 + 当前交易日（对账用，独立查询队列）。"""
        if not self.ready:
            raise RuntimeError("交易会话未就绪")
        return await asyncio.to_thread(self._reconciliation_snapshot_sync)

    async def sync_state(self) -> dict[str, Any]:
        """主动拉取柜台四类快照（重启/重连修复通道的查询步骤）。

        本方法只查询，不写本地账本——应用修复由 application 层
        ``apply_broker_snapshot`` 完成（复用同一入口）。
        """
        return await self.reconciliation_snapshot()

    def _query_settlement_sync(self, trading_day: str | date | datetime | None, *, timeout: float) -> dict[str, Any]:
        """同步查询正式结算单（只读通道，独立查询队列 + request_id）。

        与 ``_query`` 同构，但 SETTLEMENT_INFO 是一条终态消息（worker 在
        bIsLast 时一次性发出），因此收到即返回；status 交由上层分类
        （ok/empty/too_large/decode_failed），柜台 ErrorID!=0 仍抛异常。
        """
        if not self.ready:
            raise RuntimeError("交易会话未就绪")
        if self._query_queue is None:
            raise RuntimeError("交易 worker 缺少查询响应队列")
        queue = self._query_queue
        request_id = self._next_request_id()
        values: dict[str, Any] = {
            "BrokerID": self.config.broker_id,
            "InvestorID": self.config.user_id,
            # job 的 DATE/ISO 在入口规范为 YYYYMMDD；char[9] 不接受 ISO。
            "TradingDay": _ctp_trading_day(trading_day),
        }
        with self._query_lock:
            self._send_cmd("query_settlement", {**values, "request_id": request_id})
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                try:
                    item = queue.get(timeout=0.2)
                except Empty:
                    continue
                if not isinstance(item, dict):
                    continue
                item_request = int(item.get("request_id") or 0)
                if item_request and item_request != request_id:
                    if len(self._query_stale) >= 100:
                        self._query_stale.pop(0)
                    self._query_stale.append(item)
                    logger.warning(
                        "收到过期结算单查询响应 request_id=%s（当前 %s）",
                        item_request,
                        request_id,
                    )
                    continue
                kind = item.get("type")
                if kind == QUERY_ERROR:
                    raise RuntimeError(f"柜台结算单查询失败 ErrorID={item.get('error_id')} {item.get('error_msg')}")
                if kind == SETTLEMENT_INFO:
                    return item
            raise TimeoutError(f"柜台结算单查询超时（{timeout:.0f}s 未收到 {SETTLEMENT_INFO}）")

    async def query_settlement(
        self,
        trading_day: str | date | datetime | None = None,
        *,
        timeout: float = SETTLEMENT_QUERY_TIMEOUT_SECONDS,
    ) -> dict[str, Any]:
        """查询正式结算单（异步；worker 查询在独立线程，不阻塞事件循环）。

        返回 worker 的 SETTLEMENT_INFO 消息（status/packets/trading_day/
        raw_b64）；网关只做只读中转，不落库、不改订单路径。
        """
        return await asyncio.to_thread(self._query_settlement_sync, trading_day, timeout=timeout)
