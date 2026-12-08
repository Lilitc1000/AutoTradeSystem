"""G-04B：离线行情/柜台事件回放注入夹具。

设计原则：夹具只**构造输入事件/快照**并注入生产的读取接口，不替换业务
判定（stale、合约确认、触发、对账差异、fail-closed 均由生产代码执行）。
这样测试可以在无真实 CTP / 无开盘时段的情况下重复回放：

- :class:`TickReplay`：tick 序列逐帧推进、断线（无行情）与重连；
- :class:`BrokerEventReplay`：柜台订单/成交/持仓事件；``reconnect`` 的
  ``catch_up_*`` 表示断线期间柜台发生、重连后补拉的事件（只出现在柜台侧，
  本地投影不自动补齐，用于验证对账能否发现差异）；
- :func:`broker_position_payload`：生成 trade_gateway 写入 Redis 的柜台持仓
  快照 JSON（可指定 ``checked_at`` 构造 stale 场景）。

夹具不依赖数据库、Redis、网络或交易时段。
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from futures_trading.trading.application.execution.reconciliation import (
    BrokerOrder,
    BrokerPosition,
    BrokerTrade,
)


@dataclass(frozen=True)
class TickEvent:
    """一帧行情，字段对齐 ``TradeGateway._quote_payload`` 的消费口径。"""

    symbol: str
    contract: str
    last: str
    ts: datetime
    volume: int = 1
    pre_settlement: str | None = None

    def quote_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ts": self.ts.isoformat(),
            "last": self.last,
            "contract": self.contract,
            "volume": self.volume,
        }
        if self.pre_settlement is not None:
            payload["pre_settlement"] = self.pre_settlement
        return payload


class TickReplay:
    """有状态的 tick 回放源。

    ``quote_payload`` 的签名与 ``TradeGateway._quote_payload`` 一致，测试可
    ``monkeypatch.setattr(gateway, "_quote_payload", replay.quote_payload)``；
    也可以直接读取 ``current`` 构造 ``Tick``。过期判断故意不在夹具里做，
    由生产 ``_tick_stale`` 判定。

    - ``advance()``：推进到下一帧（到末尾后保持最后一帧，模拟行情源停更）；
    - ``disconnect()/reconnect()``：断开时 ``quote_payload`` 返回 ``None``，
      等价于生产“行情缺失”路径。
    """

    def __init__(self, frames: Iterable[TickEvent] = ()) -> None:
        self._frames = list(frames)
        self._index = 0
        self._connected = True
        self.reads: list[tuple[str, str | None, int | None]] = []

    def __len__(self) -> int:
        return len(self._frames)

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def index(self) -> int:
        return self._index

    @property
    def current(self) -> TickEvent:
        if not self._frames:
            raise IndexError("TickReplay 没有可回放的 tick")
        return self._frames[self._index]

    def push(self, *frames: TickEvent) -> None:
        self._frames.extend(frames)

    def advance(self) -> TickEvent:
        """推进一帧；到末尾后保持最后一帧（行情断流时生产会判 stale）。"""
        if not self._frames:
            raise IndexError("TickReplay 没有可回放的 tick")
        if self._index < len(self._frames) - 1:
            self._index += 1
        return self.current

    def disconnect(self) -> None:
        self._connected = False

    def reconnect(self) -> None:
        self._connected = True

    def quote_payload(
        self, symbol: str, contract: str | None = None, account_id: int | None = None
    ) -> dict[str, Any] | None:
        self.reads.append((symbol, contract, account_id))
        if not self._connected:
            return None
        return self.current.quote_payload()


@dataclass(frozen=True)
class BrokerOrderEvent:
    """柜台委托事件。

    ``local_status`` 同时作为本地投影与柜台快照的状态口径；``raw_status``
    用于需要区分 CTP 原始 OrderStatus 的 B7 场景（默认留空）。
    """

    order_ref: str
    contract: str
    quantity: str
    filled: str = "0"
    local_status: str = "SUBMITTED"
    direction: str = "0"
    offset: str = "0"
    front_id: int = 1
    session_id: int = 2
    raw_status: str = ""
    order_id: str | None = None
    limit_price: str = "3000"
    insert_time: str | None = None
    trading_day: str | None = None

    def to_local(self) -> dict[str, Any]:
        return {
            "order_id": self.order_id or f"local-{self.order_ref}",
            "contract": self.contract,
            "status": self.local_status,
            "quantity": self.quantity,
            "filled_quantity": self.filled,
            "order_ref": self.order_ref,
            "front_id": self.front_id,
            "session_id": self.session_id,
            "direction": self.direction,
            "offset": self.offset,
        }

    def to_broker(self) -> BrokerOrder:
        return BrokerOrder(
            order_ref=self.order_ref,
            contract=self.contract,
            status=self.local_status,
            quantity=Decimal(self.quantity),
            filled_quantity=Decimal(self.filled),
            front_id=self.front_id,
            session_id=self.session_id,
            raw_status=self.raw_status,
        )

    def to_ctp(self) -> dict[str, Any]:
        """CTP ReqQryOrder 快照行（供 ``apply_broker_snapshot`` 类路径复用）。"""
        return {
            "OrderRef": self.order_ref,
            "InstrumentID": self.contract,
            "FrontID": self.front_id,
            "SessionID": self.session_id,
            "Direction": self.direction,
            "CombOffsetFlag": self.offset,
            "VolumeTotalOriginal": self.quantity,
            "VolumeTraded": self.filled,
            "LimitPrice": self.limit_price,
            "OrderStatus": self.raw_status or "3",
            "OrderSubmitStatus": "2",
            "InsertTime": self.insert_time or "",
            "TradingDay": self.trading_day or "",
        }


@dataclass(frozen=True)
class BrokerTradeEvent:
    """柜台成交事件（``Direction``/``OffsetFlag`` 用 CTP 原始编码）。"""

    trade_id: str
    order_ref: str
    contract: str
    quantity: str
    direction: str = "0"
    offset: str = "0"
    price: str = "3000"
    trade_date: str | None = None
    ts: datetime | None = None

    def to_local(self) -> dict[str, Any]:
        return {
            "trade_id": self.trade_id,
            "order_ref": self.order_ref,
            "contract": self.contract,
            "direction": self.direction,
            "offset": self.offset,
            "quantity": self.quantity,
            "price": self.price,
            "trade_date": self.trade_date,
            "ts": self.ts,
        }

    def to_broker(self) -> BrokerTrade:
        return BrokerTrade(
            trade_id=self.trade_id,
            order_ref=self.order_ref,
            contract=self.contract,
            direction="LONG" if self.direction in {"0", "2", "LONG", "BUY", "B"} else "SHORT",
            offset="OPEN" if self.offset in {"0", "OPEN"} else "CLOSE",
            quantity=Decimal(self.quantity),
            trade_date=self.trade_date,
        )

    def to_ctp(self) -> dict[str, Any]:
        return {
            "TradeID": self.trade_id,
            "OrderRef": self.order_ref,
            "InstrumentID": self.contract,
            "Direction": self.direction,
            "OffsetFlag": self.offset,
            "Volume": self.quantity,
            "Price": self.price,
            "TradeDate": self.trade_date or "",
        }


@dataclass(frozen=True)
class BrokerPositionEvent:
    """柜台持仓事件（CTP PosiDirection：2=多、3=空）。"""

    contract: str
    direction: str
    quantity: str
    today: str = "0"
    yesterday: str = "0"

    def to_local(self) -> dict[str, Any]:
        return {
            "contract": self.contract,
            "direction": "LONG" if self.direction in {"2", "LONG"} else "SHORT",
            "quantity": self.quantity,
            "today_quantity": self.today,
            "yesterday_quantity": self.yesterday,
        }

    def to_broker(self) -> BrokerPosition:
        return BrokerPosition(
            contract=self.contract,
            direction="LONG" if self.direction in {"2", "LONG"} else "SHORT",
            quantity=Decimal(self.quantity),
            today_quantity=Decimal(self.today),
            yesterday_quantity=Decimal(self.yesterday),
        )

    def to_ctp(self) -> dict[str, str]:
        return {
            "InstrumentID": self.contract,
            "PosiDirection": "2" if self.direction in {"2", "LONG"} else "3",
            "Position": self.quantity,
            "TodayPosition": self.today,
            "YdPosition": self.yesterday,
        }


@dataclass
class BrokerEventReplay:
    """柜台事件回放：基线事件双侧一致，断线补拉只进柜台侧。

    - ``local_*`` 只来自构造时的基线事件（本地投影）；
    - ``broker_*`` 来自基线 + ``reconnect(catch_up_*)`` 补拉事件；
    - ``snapshot()`` 输出 CTP 查询快照结构，便于后续接入 broker_sync 路径。
    """

    orders: Sequence[BrokerOrderEvent] = ()
    trades: Sequence[BrokerTradeEvent] = ()
    positions: Sequence[BrokerPositionEvent] = ()
    _broker_only_orders: list[BrokerOrderEvent] = field(default_factory=list, init=False)
    _broker_only_trades: list[BrokerTradeEvent] = field(default_factory=list, init=False)
    _broker_only_positions: list[BrokerPositionEvent] = field(default_factory=list, init=False)
    _connected: bool = field(default=True, init=False)

    @property
    def connected(self) -> bool:
        return self._connected

    def disconnect(self) -> None:
        self._connected = False

    def reconnect(
        self,
        *,
        catch_up_orders: Iterable[BrokerOrderEvent] = (),
        catch_up_trades: Iterable[BrokerTradeEvent] = (),
        catch_up_positions: Iterable[BrokerPositionEvent] = (),
    ) -> None:
        """重连并补拉断线期间柜台侧发生的事件（不补本地投影）。"""
        self._connected = True
        self._broker_only_orders.extend(catch_up_orders)
        self._broker_only_trades.extend(catch_up_trades)
        self._broker_only_positions.extend(catch_up_positions)

    def local_orders(self) -> list[dict[str, Any]]:
        return [event.to_local() for event in self.orders]

    def local_trades(self) -> list[dict[str, Any]]:
        return [event.to_local() for event in self.trades]

    def local_positions(self) -> list[dict[str, Any]]:
        return [event.to_local() for event in self.positions]

    def broker_orders(self) -> list[BrokerOrder]:
        return [
            event.to_broker()
            for event in (*self.orders, *self._broker_only_orders)
        ]

    def broker_trades(self) -> list[BrokerTrade]:
        return [
            event.to_broker()
            for event in (*self.trades, *self._broker_only_trades)
        ]

    def broker_positions(self) -> list[BrokerPosition]:
        return [
            event.to_broker()
            for event in (*self.positions, *self._broker_only_positions)
        ]

    def snapshot(self) -> dict[str, list[dict[str, Any]]]:
        """柜台查询快照（订单/成交/持仓），按断线补拉后的完整柜台侧生成。"""
        return {
            "orders": [
                event.to_ctp()
                for event in (*self.orders, *self._broker_only_orders)
            ],
            "trades": [
                event.to_ctp()
                for event in (*self.trades, *self._broker_only_trades)
            ],
            "positions": [
                event.to_ctp()
                for event in (*self.positions, *self._broker_only_positions)
            ],
        }


def broker_position_payload(
    positions: Iterable[Mapping[str, Any]] = (),
    *,
    checked_at: datetime | None = None,
    ok: bool = True,
) -> str:
    """生成 ``trade:broker_positions:<account_id>`` 的 JSON 快照。

    传入过期 ``checked_at`` 即可复现“断线后快照不再刷新”的 stale 场景。
    """
    moment = checked_at or datetime.now(UTC)
    return json.dumps(
        {
            "checked_at": moment.isoformat(),
            "ok": ok,
            "positions": list(positions),
            "account": {},
        },
        ensure_ascii=False,
    )
