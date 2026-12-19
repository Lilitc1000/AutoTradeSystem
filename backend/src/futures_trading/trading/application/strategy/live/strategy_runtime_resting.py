"""B-02 P1：CODE 回测的 resting LIMIT entry 管理（仅 BacktestBroker）。

本轮只支持 LIMIT 入场、TTL、按 client_order_id 撤单、换月撤单、成交后保护单；
不做 STOP/STOP_LIMIT、改单、多挂单、IR 或 LIVE/SIM。LIVE/SIM 的 SDK 动作由
``strategy_live_code_requests`` 显式拒绝（RESTING_ENTRY_LIVE_UNSUPPORTED）。

关键时序（防前视）：
- ``on_bar``：策略在 bar 收盘产生 OPEN_LIMIT，先入队；broker.on_bar 撮合完旧单后
  才 flush 新挂单 → 本 bar 不可能成交，下一 bar 起才可撮合；
- ``on_signal_bar``（多周期）：信号 bar 无 broker 撮合，flush 后等下一执行 bar；
- ``on_execution_bar``：先 broker.on_bar → 成交/保护单 → 到期/撤单检查（TTL 扣减）。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from .....common.contract_key import contract_key as _contract_key
from .....common.order_contract import Direction, PriceType
from .....strategy_sdk import Bar, IntentAction, OrderView
from ....domain.model.signal import Signal
from ..backtest.signal_pipeline import SignalOutcome
from .strategy_runtime_signal import _protection_price_to_raw


@dataclass
class _RestingEntry:
    client_order_id: str
    symbol: str
    contract: str
    direction: Direction
    limit_price: Decimal
    signal: Signal
    ttl_bars: int
    ttl_remaining: int
    order_id: str | None = None
    submitted: bool = False


class _RestingBase:
    instance_id: str
    pipeline: Any
    portfolio: Any
    broker: Any
    external_fills: bool
    recovering: bool
    draining: bool
    risk_per_trade_pct: Decimal
    stop_multiplier: Decimal
    _resting_entries: list[_RestingEntry]
    _resting_queue: list[_RestingEntry]
    _resting_used_ids: set[str]
    _resting_stats: dict[str, int]
    log: Callable[..., None]
    _order_contract: Callable[..., str]
    _atr: Callable[..., Decimal]
    position: Callable[..., Any]


class RestingMixin(_RestingBase):
    def _queue_resting_actions(
        self,
        actions: list[IntentAction],
        bar: Bar,
        *,
        raw_bar: Bar | None = None,
    ) -> None:
        """处理 SDK 的 OPEN_LIMIT / CANCEL_ORDER 声明（不立即提交 broker）。"""
        for action in actions:
            if action.action == "CANCEL_ORDER":
                self._cancel_resting(action.client_order_id, bar)
                continue
            if action.action != "OPEN_LIMIT":
                continue
            if action.error:
                self.log(
                    f"回测忽略非法限价挂单 {action.symbol}: {action.error}",
                    "WARNING",
                    bar.ts,
                )
                continue
            if self.external_fills or self.broker is None:
                self.log(
                    f"LIVE/SIM 不支持 resting LIMIT，忽略 {action.symbol} {action.client_order_id}",
                    "WARNING",
                    bar.ts,
                )
                continue
            if self.recovering or self.draining:
                self.log(
                    f"恢复/DRAINING 模式忽略限价挂单 {action.symbol} {action.client_order_id}",
                    "WARNING",
                    bar.ts,
                )
                continue
            client_id = action.client_order_id
            if not client_id or action.limit_price is None or action.ttl_bars is None or action.ttl_bars <= 0:
                self.log(f"限价挂单参数不完整 {action.symbol}，忽略", "WARNING", bar.ts)
                continue
            if client_id in self._resting_used_ids or any(
                entry.client_order_id == client_id for entry in self._resting_entries + self._resting_queue
            ):
                # 同一实例内 client_order_id 只能使用一次：否则 broker 幂等键
                # 会返回旧订单，导致撤单/成交归属错乱。
                self.log(f"client_order_id 重复 {client_id}，忽略", "WARNING", bar.ts)
                continue
            if any(entry.symbol == action.symbol for entry in self._resting_entries + self._resting_queue):
                self.log(
                    f"同品种已有活动 resting 挂单，忽略 {action.symbol} {client_id}",
                    "WARNING",
                    bar.ts,
                )
                continue
            if self.position(action.symbol) is not None:
                self.log(
                    f"已有持仓，忽略限价挂单 {action.symbol} {client_id}",
                    "WARNING",
                    bar.ts,
                )
                continue
            try:
                direction = Direction(str(action.direction))
            except ValueError:
                self.log(f"限价挂单方向非法 {action.direction!r}", "WARNING", bar.ts)
                continue
            limit_price = _protection_price_to_raw(action.limit_price, bar, raw_bar)
            if limit_price is None or limit_price <= 0:
                self.log(f"限价挂单价格非法 {action.limit_price}，忽略", "WARNING", bar.ts)
                continue
            lots = action.lots if isinstance(action.lots, int) and not isinstance(action.lots, bool) else None
            signal = Signal(
                instance_id=self.instance_id,
                symbol=action.symbol,
                direction=direction,
                ts=bar.ts,
                reason=f"{action.reason or 'open-limit'}:{client_id}",
                lots=lots,
                stop_loss=_protection_price_to_raw(action.stop_loss, bar, raw_bar),
                take_profit=_protection_price_to_raw(action.take_profit, bar, raw_bar),
            )
            contract = self._order_contract(signal, bar)
            self._resting_used_ids.add(client_id)
            self._resting_stats["queued"] = self._resting_stats.get("queued", 0) + 1
            self._resting_queue.append(
                _RestingEntry(
                    client_order_id=client_id,
                    symbol=action.symbol,
                    contract=contract,
                    direction=direction,
                    limit_price=limit_price,
                    signal=signal,
                    ttl_bars=action.ttl_bars,
                    ttl_remaining=action.ttl_bars,
                )
            )
            self.log(
                f"限价挂单入队 {action.symbol} {direction.value} limit={limit_price} "
                f"ttl={action.ttl_bars} id={client_id}",
                "INFO",
                bar.ts,
            )

    def _flush_resting_entries(self, bar: Bar) -> list[SignalOutcome]:
        """把本 bar 入队的挂单提交为 broker LIMIT 单；必须在 broker.on_bar 之后调用。"""
        queued = self._resting_queue
        self._resting_queue = []
        outcomes: list[SignalOutcome] = []
        deferred: list[_RestingEntry] = []
        for entry in queued:
            if entry.symbol != bar.symbol:
                deferred.append(entry)
                continue
            # 信号 bar 的复权价已换算为真实价；这里用真实 limit 价做风控 sizing
            # 与报单 limit，order_price_type 显式 LIMIT（不依赖引擎强制 MARKET）。
            outcome = self.pipeline.process(
                entry.signal,
                self.portfolio,
                {bar.symbol: bar},
                risk_per_trade_pct=self.risk_per_trade_pct,
                stop_multiplier=self.stop_multiplier,
                atr=self._atr(entry.symbol, bar.interval_minutes),
                price_type=PriceType.LIMIT,
                price=entry.limit_price,
                signal_id=entry.client_order_id,
            )
            outcomes.append(outcome)
            if outcome.status == "EXECUTED" and outcome.order_id:
                entry.order_id = outcome.order_id
                entry.submitted = True
                self._resting_entries.append(entry)
                self._resting_stats["submitted"] = self._resting_stats.get("submitted", 0) + 1
                self.log(
                    f"限价挂单已提交 {entry.symbol} id={entry.client_order_id} "
                    f"order={entry.order_id} limit={entry.limit_price}",
                    "INFO",
                    bar.ts,
                )
            else:
                self._resting_stats["rejected"] = self._resting_stats.get("rejected", 0) + 1
                self.log(
                    f"限价挂单未提交 {entry.symbol} id={entry.client_order_id} "
                    f"status={outcome.status} reason={outcome.reason}",
                    "WARNING",
                    bar.ts,
                )
        if deferred:
            self._resting_queue = deferred + self._resting_queue
        return outcomes

    def _expire_resting(self, bar: Bar) -> None:
        """每根执行 bar 收盘后扣 TTL；到期未成交则撤单（无费用、无仓位）。"""
        if self.broker is None:
            return
        bar_contract = _contract_key(getattr(bar, "contract", "") or "")
        for entry in list(self._resting_entries):
            if entry.symbol != bar.symbol:
                continue
            if bar_contract and _contract_key(entry.contract) != bar_contract:
                continue
            order = self.broker.orders.get(entry.order_id or "")
            if order is None or order.is_final:
                self._resting_entries.remove(entry)
                if order is not None:
                    raw_status = getattr(order.status, "value", str(order.status))
                    status_text = str(raw_status).upper()
                    if "FILLED" in status_text:
                        self._resting_stats["filled"] = self._resting_stats.get("filled", 0) + 1
                    elif "CANCEL" in status_text:
                        self._resting_stats["cancelled"] = self._resting_stats.get("cancelled", 0) + 1
                    elif "REJECT" in status_text:
                        self._resting_stats["rejected"] = self._resting_stats.get("rejected", 0) + 1
                    if "FILLED" not in status_text:
                        self.log(
                            f"限价挂单终态 {entry.client_order_id} status={order.status}",
                            "WARNING",
                            bar.ts,
                        )
                continue
            entry.ttl_remaining -= 1
            if entry.ttl_remaining <= 0:
                self.broker.cancel(order.order_id)
                self._resting_entries.remove(entry)
                self._resting_stats["expired"] = self._resting_stats.get("expired", 0) + 1
                self.log(
                    f"限价挂单 TTL 到期撤销 {entry.client_order_id} order={entry.order_id} ttl={entry.ttl_bars}",
                    "WARNING",
                    bar.ts,
                )

    def _cancel_resting(self, client_order_id: str | None, bar: Bar) -> bool:
        """按 client_order_id 撤单；只影响本实例本品种，不碰其他订单。"""
        if not client_order_id:
            self.log("撤单缺少 client_order_id", "WARNING", bar.ts)
            return False
        for entry in list(self._resting_queue):
            if entry.client_order_id == client_order_id:
                self._resting_queue.remove(entry)
                self._resting_stats["cancelled"] = self._resting_stats.get("cancelled", 0) + 1
                self.log(f"撤销未提交限价挂单 {client_order_id}", "INFO", bar.ts)
                return True
        for entry in list(self._resting_entries):
            if entry.client_order_id != client_order_id:
                continue
            order = self.broker.orders.get(entry.order_id or "") if self.broker is not None else None
            if order is not None and not order.is_final:
                self.broker.cancel(order.order_id)
            self._resting_entries.remove(entry)
            self._resting_stats["cancelled"] = self._resting_stats.get("cancelled", 0) + 1
            self.log(
                f"撤销限价挂单 {client_order_id} order={entry.order_id}",
                "INFO",
                bar.ts,
            )
            return True
        self.log(f"未找到限价挂单 {client_order_id}，忽略撤单", "WARNING", bar.ts)
        return False

    def _cancel_resting_for_symbol(self, symbol: str, reason: str) -> None:
        """换月/终止前清除该品种全部 resting 挂单（同步清理本地队列）。"""
        for entry in list(self._resting_queue):
            if entry.symbol == symbol:
                self._resting_queue.remove(entry)
        if self.broker is None:
            return
        for entry in list(self._resting_entries):
            if entry.symbol != symbol:
                continue
            order = self.broker.orders.get(entry.order_id or "")
            if order is not None and not order.is_final:
                self.broker.cancel(order.order_id)
            self._resting_entries.remove(entry)
            self._resting_stats["cancelled_by_roll"] = self._resting_stats.get("cancelled_by_roll", 0) + 1
            self.log(
                f"限价挂单因 {reason} 撤销 {entry.client_order_id} order={entry.order_id}",
                "WARNING",
                None,
            )

    @property
    def resting_stats(self) -> dict[str, int]:
        """B-02 P1 观测：挂单生命周期计数；报告写入 ``config['resting']``。"""
        keys = ("queued", "submitted", "filled", "expired", "cancelled", "cancelled_by_roll", "rejected")
        data = {key: int(self._resting_stats.get(key, 0)) for key in keys}
        data["active_at_end"] = len(self._resting_entries) + len(self._resting_queue)
        return data

    def resting_order_views(self) -> list[OrderView]:
        """``ctx.orders`` 回测视图：当前排队/活动 resting 挂单（不含已终态）。"""
        rows: list[OrderView] = []
        for entry in self._resting_queue + self._resting_entries:
            quantity = Decimal(0)
            if isinstance(entry.signal.lots, int):
                quantity = Decimal(entry.signal.lots)
            if entry.order_id and self.broker is not None:
                order = self.broker.orders.get(entry.order_id)
                if order is not None:
                    quantity = Decimal(order.quantity)
            rows.append(
                OrderView(
                    intent_id=entry.client_order_id,
                    intent_key=entry.client_order_id,
                    symbol=entry.symbol,
                    action="OPEN_LIMIT",
                    direction=entry.direction.value,
                    quantity=quantity,
                    status="RESTING" if entry.submitted else "PENDING_SUBMIT",
                    reason=entry.signal.reason,
                    limit_price=entry.limit_price,
                    ttl_bars=entry.ttl_bars,
                    client_order_id=entry.client_order_id,
                    order_id=entry.order_id,
                )
            )
        return rows
