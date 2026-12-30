"""trade_gateway resync/对账测试共享助手（从冻结测试文件拆出）。

由 ``test_trade_gateway.py`` 按场景拆出；仅移动定义与 import，
测试函数体/断言/parametrize/fixture 语义不变。
"""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from futures_trading.processes.trade_gateway import GatewaySession, TradeGateway
from futures_trading.trading.application.execution import reconcile_status_store as reconcile_status_store_module
from futures_trading.trading.application.execution import reconciliation_service as reconciliation_service_module
from futures_trading.trading.infrastructure.ctp import adapters as adapters_module
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database

from ._outbox_gateway_support import patch_gateway_db

# ---- 重启同步 ----

_BEIJING = ZoneInfo("Asia/Shanghai")


async def _seed_resync_account(db: Database, *, user_id: str = "resync-user", trade_front: str = "tcp://a") -> int:
    async with db.session() as session:
        account = models.TradeAccount(
            name="resync-account",
            broker_id="9999",
            user_id=user_id,
            encrypted_password="x",
            app_id="",
            encrypted_auth_code="",
            md_front="tcp://a",
            trade_front=trade_front,
        )
        session.add(account)
        await session.flush()
        return int(account.id)


async def _wait_until(predicate: Any, *, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("等待条件超时")


def _account_snapshot(*, order_ref: str, trade_id: str) -> dict[str, Any]:
    """单账号柜台快照（订单/成交/持仓一致，时间落在当前交易日）。"""
    snapshot = _broker_snapshot()
    snapshot["orders"][0]["OrderRef"] = order_ref
    snapshot["trades"][0]["OrderRef"] = order_ref
    snapshot["trades"][0]["TradeID"] = trade_id
    return snapshot


async def _seed_trade_with_date(
    db: Database,
    account_id: int,
    *,
    trade_date: str,
    ts: datetime,
    quantity: str = "2",
    trade_id: str = "TR-OLD-DAY",
) -> int:
    """造一笔“柜台交易日 ≪ 本地自然日”的成交（复现 7x24 虚拟交易日）。"""
    async with db.session() as session:
        order = models.Order(
            order_id=f"old-{trade_id}",
            idempotency_key=f"old-{trade_id}",
            account_id=account_id,
            instance_id="manual",
            contract="rb2701",
            symbol="rb",
            direction="LONG",
            offset="OPEN",
            quantity=Decimal(quantity),
            price_type="LIMIT",
            limit_price=Decimal("3000"),
            status="FILLED",
            filled_quantity=Decimal(quantity),
            avg_fill_price=Decimal("3000"),
        )
        session.add(order)
        await session.flush()
        session.add(
            models.Trade(
                order_pk=order.id,
                quantity=Decimal(quantity),
                price=Decimal("3000"),
                trade_id=trade_id,
                trade_date=trade_date,
                ts=ts,
            )
        )
        return int(order.id)


async def _seed_unidentified_trade(db: Database, account_id: int, *, ts: datetime) -> int:
    """之前的旧成交：trade_date/trade_id 都为空。"""
    async with db.session() as session:
        order = models.Order(
            order_id=f"legacy-{ts.timestamp()}",
            idempotency_key=f"legacy-{ts.timestamp()}",
            account_id=account_id,
            instance_id="manual",
            contract="rb2701",
            symbol="rb",
            direction="LONG",
            offset="OPEN",
            quantity=Decimal("1"),
            price_type="LIMIT",
            limit_price=Decimal("3000"),
            status="FILLED",
            filled_quantity=Decimal("1"),
            avg_fill_price=Decimal("3000"),
        )
        session.add(order)
        await session.flush()
        session.add(
            models.Trade(
                order_pk=order.id,
                quantity=Decimal("1"),
                price=Decimal("3000"),
                ts=ts,
            )
        )
        return int(order.id)


def _old_trade_day() -> tuple[str, datetime]:
    """两天前的柜台交易日 + 北京时间 16:36（属于该交易日的日盘）。"""
    day = (datetime.now(_BEIJING) - timedelta(days=2)).date()
    return (
        day.strftime("%Y%m%d"),
        datetime(day.year, day.month, day.day, 16, 36, tzinfo=_BEIJING).astimezone(UTC),
    )


def _broker_snapshot() -> dict[str, Any]:
    """柜台快照：重启期间出现的外部订单 + 成交 + 持仓（订单/成交一致）。

    成交时间固定落在“当前交易日”内（21:00 界起点 + 1 小时），避免测试
    在 21:00 前后因今昨仓口径变化而假失败。
    """
    from futures_trading.trading.application.execution.projections import trading_day_start

    moment = (trading_day_start(datetime.now(UTC)) + timedelta(hours=1)).astimezone(_BEIJING)
    trade_date = moment.strftime("%Y%m%d")
    return {
        "positions": [
            {
                "InstrumentID": "rb2701",
                "PosiDirection": "2",
                "Position": "2",
                "TodayPosition": "2",
                "YdPosition": "0",
            }
        ],
        "orders": [
            {
                "OrderRef": "101",
                "InstrumentID": "rb2701",
                "OrderStatus": "0",
                "OrderSubmitStatus": "0",
                "StatusMsg": "",
                "VolumeTotalOriginal": "2",
                "VolumeTraded": "2",
                "Direction": "0",
                "CombOffsetFlag": "0",
                "LimitPrice": "3067",
                "FrontID": "1",
                "SessionID": "2",
            }
        ],
        "trades": [
            {
                "OrderRef": "101",
                "InstrumentID": "rb2701",
                "TradeID": "TR-1",
                "Volume": "2",
                "Price": "3067",
                "Direction": "0",
                "OffsetFlag": "0",
                "TradeDate": trade_date,
                "TradeTime": moment.strftime("%H:%M:%S"),
            }
        ],
    }


class _ResyncGateway:
    """重启同步用 gateway 替身（只提供查询/代理接口）。"""

    def __init__(self, snapshot: dict[str, Any] | Exception, *, epoch: int = 2) -> None:
        self._snapshot = snapshot
        self.session_epoch = epoch
        self.ready = True

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    async def reconciliation_snapshot(self) -> dict[str, Any]:
        if isinstance(self._snapshot, Exception):
            raise self._snapshot
        return self._snapshot

    def account_snapshot(self) -> dict[str, Any]:
        return {"Available": "100000"}

    def restore_orders(self, rows: list[dict[str, Any]]) -> None:
        self.restored = rows

    def position_snapshot(self) -> list[dict[str, Any]]:
        if isinstance(self._snapshot, Exception):
            raise self._snapshot
        return list(self._snapshot.get("positions") or [])


async def _silence_redis(monkeypatch: pytest.MonkeyPatch) -> None:
    async def noop(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(reconcile_status_store_module, "write_reconcile_status", noop)
    monkeypatch.setattr(reconciliation_service_module, "write_broker_positions", noop)
    monkeypatch.setattr(reconcile_status_store_module, "rewrite_reconcile_schedule", noop)


# ---- CTP 服务窗口（trade_gateway）----


class _WindowGateway:
    """窗口门控测试用的交易会话替身（记录 start/stop）。"""

    session_epoch = 0

    def __init__(self) -> None:
        self.started = False
        self.stopped = False

    async def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.stopped = True


def _window_config(profile: str = "SIMNOW_7X24") -> dict[str, Any]:
    return {
        "account_id": 318,
        "owner_id": None,
        "environment": "SIM",
        "ctp_session_profile": profile,
        "user_id": "window-user",
        "broker_id": "9999",
        "password": "x",
        "app_id": "",
        "auth_code": "",
        "md_front": "tcp://a",
        "trade_front": "tcp://a",
    }


def _patch_window_gateway(
    monkeypatch: pytest.MonkeyPatch,
    gateway: TradeGateway,
) -> list[_WindowGateway]:
    """替换 CTP 网关工厂并跳过首连 resync（窗口测试不建真实 PG 行）。"""
    created: list[_WindowGateway] = []

    def factory(*_args: Any, **_kwargs: Any) -> _WindowGateway:
        item = _WindowGateway()
        created.append(item)
        return item

    async def skip_resync(_session: Any, *, sessions: Any = None) -> bool:
        del sessions
        return True

    monkeypatch.setattr(adapters_module, "CtpTradeGateway", factory)
    monkeypatch.setattr(gateway, "_resync_session", skip_resync)
    return created


# ---- 新 P0：resync 门控不得被周期对账绕过 ----


class _FlakyResyncGateway:
    """按顺序返回快照/异常的重连同步网关替身。"""

    def __init__(self, snapshots: list[Any], *, epoch: int = 2) -> None:
        self._snapshots = list(snapshots)
        self.session_epoch = epoch
        self.ready = True
        self.snapshot_calls = 0
        self.restored: list[dict[str, Any]] = []

    async def reconciliation_snapshot(self) -> dict[str, Any]:
        self.snapshot_calls += 1
        item = self._snapshots.pop(0) if len(self._snapshots) > 1 else self._snapshots[0]
        if isinstance(item, Exception):
            raise item
        return item

    def account_snapshot(self) -> dict[str, Any]:
        return {"Available": "100000"}

    def restore_orders(self, rows: list[dict[str, Any]]) -> None:
        self.restored = rows

    def position_snapshot(self) -> list[dict[str, Any]]:
        return []


def _consistent_snapshot(*, contract: str = "rb2701", quantity: str = "2") -> dict[str, Any]:
    """与本地 seed（2 手多仓、今日成交）一致的柜台快照（周期对账会 ok）。"""
    trade_date = datetime.now(_BEIJING).strftime("%Y%m%d")
    return {
        "positions": [
            {
                "InstrumentID": contract,
                "PosiDirection": "2",
                "Position": quantity,
                "TodayPosition": quantity,
                "YdPosition": "0",
            }
        ],
        "orders": [],
        "trades": [
            {
                "OrderRef": "999",
                "InstrumentID": contract,
                "TradeID": "TR-CONSISTENT",
                "Volume": quantity,
                "Price": "3000",
                "Direction": "0",
                "OffsetFlag": "0",
                "TradeDate": trade_date,
                "TradeTime": "10:00:00",
            }
        ],
    }


class _EpochChangingGateway:
    """第一次同步期间 epoch 变化（模拟同步中再次 READY），随后成功。"""

    def __init__(self) -> None:
        self.session_epoch = 2
        self.ready = True
        self.calls = 0
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def reconciliation_snapshot(self) -> dict[str, Any]:
        self.calls += 1
        if self.calls == 1:
            self.started.set()
            await self.release.wait()
        return {"positions": [], "orders": [], "trades": []}

    def account_snapshot(self) -> dict[str, Any]:
        return {"Available": "100000"}

    def restore_orders(self, _rows: list[dict[str, Any]]) -> None:
        return None

    def position_snapshot(self) -> list[dict[str, Any]]:
        return []


# ---- 周期对账日志节流：60s 循环不重复刷屏，fail-closed 语义不变 ----

_RECONCILE_LOG_LOGGER = "trade_gateway"


def _reconcile_ok_snapshot(trade_date: str, *, quantity: str = "2") -> dict[str, Any]:
    """与 _seed_trade_with_date 本地投影一致的柜台快照（对账通过）。"""
    return {
        "positions": [
            {
                "InstrumentID": "rb2701",
                "PosiDirection": "2",
                "Position": quantity,
                "TodayPosition": "0",
                "YdPosition": quantity,
            }
        ],
        "orders": [],
        "trades": [
            {
                "OrderRef": "999",
                "InstrumentID": "rb2701",
                "TradeID": "TR-LOG",
                "Volume": quantity,
                "Price": "3000",
                "Direction": "0",
                "OffsetFlag": "0",
                "TradeDate": trade_date,
                "TradeTime": "16:36:00",
            }
        ],
    }


async def _reconcile_logging_session(
    db: Database,
    monkeypatch: pytest.MonkeyPatch,
    snapshot: dict[str, Any],
) -> tuple[int, Any, GatewaySession, TradeGateway]:
    """建好账号/本地成交/对账会话与 gateway，供日志节流用例复用。"""
    patch_gateway_db(monkeypatch, db)
    await _silence_redis(monkeypatch)
    account_id = await _seed_resync_account(db)
    fake = _ResyncGateway(snapshot)
    session = GatewaySession(
        account_id=account_id,
        owner_id=None,
        user_id="u",
        gateway=fake,
        executor=None,
        reconciled=False,
        epoch=fake.session_epoch,
        resync_complete=True,
        active=True,
    )
    gateway = TradeGateway([], dry_run=True)
    return account_id, fake, session, gateway
