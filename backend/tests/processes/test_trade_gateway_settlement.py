"""trade_gateway 结算、对账交易日与对账日志用例。

由 ``test_trade_gateway.py`` 按场景拆出；仅移动定义与 import，
测试函数体/断言/parametrize/fixture 语义不变。
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select

from futures_trading.processes import trade_gateway as tg_module
from futures_trading.processes import trade_gateway_helpers as tg_helpers
from futures_trading.processes import trade_gateway_reconcile as tg_reconcile
from futures_trading.processes.trade_gateway import GatewaySession, TradeGateway
from futures_trading.trading.application.execution import broker_sync as broker_sync_module
from futures_trading.trading.application.execution import reconciliation_service as reconciliation_service_module
from futures_trading.trading.application.settlement import import_service as settlement_module
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database

from ._outbox_gateway_support import patch_gateway_db
from ._trade_gateway_resync_support import (
    _RECONCILE_LOG_LOGGER,
    _old_trade_day,
    _reconcile_logging_session,
    _reconcile_ok_snapshot,
    _ResyncGateway,
    _seed_resync_account,
    _seed_trade_with_date,
    _seed_unidentified_trade,
    _silence_redis,
)


async def test_settlement_session_equity_uses_balance(db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    """日终结算快照 equity 取 Balance，不取 Available；按账号落库。"""
    patch_gateway_db(monkeypatch, db)
    monkeypatch.setattr(settlement_module, "database", db)
    monkeypatch.setattr(tg_reconcile, "should_snapshot", lambda _now: True)
    account_id = await _seed_resync_account(db)

    class _SettlementGateway:
        session_epoch = 1

        async def reconciliation_snapshot(self) -> dict[str, Any]:
            return {"positions": [], "orders": [], "trades": []}

        def balance_snapshot(self) -> Decimal:
            return Decimal("123456.78")

        def account_snapshot(self) -> dict[str, Any]:
            return {"Balance": "123456.78", "Available": "80000.00"}

    gateway = TradeGateway([], dry_run=True)
    session = GatewaySession(
        account_id=account_id,
        owner_id=None,
        user_id="u",
        gateway=_SettlementGateway(),
        executor=None,
        reconciled=True,
    )
    try:
        await gateway._settlement_session(session)
    finally:
        gateway._quote_redis.close()
    async with db.session() as db_session:
        row = (await db_session.execute(select(models.Settlement))).scalars().one()
    assert row.account_id == account_id
    assert row.source == f"ctp:{account_id}"
    assert row.diff_summary["equity"] == "123456.78"


# ---- P0：对账成交按柜台交易日（7x24 虚拟交易日） ----


async def test_local_snapshot_returns_trade_date_and_skips_natural_day_filter(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """传入柜台交易日时返回全部成交（带 trade_date），不再按自然日截断。"""
    patch_gateway_db(monkeypatch, db)
    account_id = await _seed_resync_account(db)
    trade_date, ts = _old_trade_day()
    await _seed_trade_with_date(db, account_id, trade_date=trade_date, ts=ts, trade_id="TR-LOCAL-DATE")
    _positions, _orders, legacy_trades, _skipped = await reconciliation_service_module.local_snapshot(
        account_id, database=db
    )
    assert legacy_trades == []  # 旧逻辑：两天前的成交不在“当前自然日”
    _positions, _orders, trades, _skipped = await reconciliation_service_module.local_snapshot(
        account_id, trade_date=trade_date, database=db
    )
    assert len(trades) == 1
    assert trades[0]["trade_date"] == trade_date
    assert Decimal(trades[0]["quantity"]) == Decimal("2")


async def test_reconcile_uses_broker_trade_date_not_natural_day(db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    """根因回归：柜台 TradeDate=两天前、本地 trade_date 一致 → 对账通过。"""
    patch_gateway_db(monkeypatch, db)
    await _silence_redis(monkeypatch)
    account_id = await _seed_resync_account(db)
    trade_date, ts = _old_trade_day()
    await _seed_trade_with_date(db, account_id, trade_date=trade_date, ts=ts, trade_id="TR-OLD-DAY")
    snapshot = {
        "positions": [
            {
                "InstrumentID": "rb2701",
                "PosiDirection": "2",
                "Position": "2",
                "TodayPosition": "0",
                "YdPosition": "2",
            }
        ],
        "orders": [],
        "trades": [
            {
                "OrderRef": "999",
                "InstrumentID": "rb2701",
                "TradeID": "TR-OLD-DAY",
                "Volume": "2",
                "Price": "3000",
                "Direction": "0",
                "OffsetFlag": "0",
                "TradeDate": trade_date,
                "TradeTime": "16:36:00",
            }
        ],
    }
    fake = _ResyncGateway(snapshot)
    session = GatewaySession(
        account_id=account_id,
        owner_id=None,
        user_id="u",
        gateway=fake,
        executor=None,
        reconciled=True,
        epoch=fake.session_epoch,
        resync_complete=True,
        active=True,
    )
    gateway = TradeGateway([], dry_run=True)
    try:
        await gateway._reconcile_session(session)
    finally:
        gateway._quote_redis.close()
    assert session.reconciled is True


async def test_reconcile_falls_back_when_broker_trade_date_missing(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """柜台 TradeDate 为空：回退旧的自然日过滤（并记录告警），不得崩溃。"""
    patch_gateway_db(monkeypatch, db)
    await _silence_redis(monkeypatch)
    account_id = await _seed_resync_account(db)
    trade_date, ts = _old_trade_day()
    await _seed_trade_with_date(db, account_id, trade_date=trade_date, ts=ts, trade_id="TR-NO-DATE")
    snapshot = {
        "positions": [],
        "orders": [],
        "trades": [
            {
                "OrderRef": "999",
                "InstrumentID": "rb2701",
                "TradeID": "TR-NO-DATE",
                "Volume": "2",
                "Price": "3000",
                "Direction": "0",
                "OffsetFlag": "0",
                "TradeTime": "16:36:00",
            }
        ],
    }
    fake = _ResyncGateway(snapshot)
    session = GatewaySession(
        account_id=account_id,
        owner_id=None,
        user_id="u",
        gateway=fake,
        executor=None,
        reconciled=True,
        epoch=fake.session_epoch,
        resync_complete=True,
        active=True,
    )
    gateway = TradeGateway([], dry_run=True)
    try:
        await gateway._reconcile_session(session)
    finally:
        gateway._quote_redis.close()
    # 回退旧逻辑：本地自然日过滤后无成交，仍报告差异（fail-closed）
    assert session.reconciled is False


async def test_local_snapshot_skips_unidentifiable_legacy_trades(db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    """无 trade_date/trade_id 的历史成交无法对账定位，不得永久阻断当日对账。"""
    patch_gateway_db(monkeypatch, db)
    account_id = await _seed_resync_account(db)
    trade_date, ts = _old_trade_day()
    await _seed_trade_with_date(db, account_id, trade_date=trade_date, ts=ts, trade_id="TR-IDENTIFIED")
    await _seed_unidentified_trade(db, account_id, ts=ts)
    _positions, _orders, trades, skipped = await reconciliation_service_module.local_snapshot(
        account_id, trade_date=trade_date, database=db
    )
    assert [trade["trade_id"] for trade in trades] == ["TR-IDENTIFIED"]
    assert skipped == 1


async def test_reconcile_success_log_once_per_trade_day(
    db: Database, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """同一交易日连续两次成功对账只输出一次汇总（60s 循环不刷屏）。"""
    trade_date, ts = _old_trade_day()
    account_id, _fake, session, gateway = await _reconcile_logging_session(
        db, monkeypatch, _reconcile_ok_snapshot(trade_date)
    )
    await _seed_trade_with_date(db, account_id, trade_date=trade_date, ts=ts, trade_id="TR-LOG")
    try:
        with caplog.at_level("INFO", logger=_RECONCILE_LOG_LOGGER):
            await gateway._reconcile_session(session)
            await gateway._reconcile_session(session)
    finally:
        gateway._quote_redis.close()
    messages = [record.getMessage() for record in caplog.records]
    assert sum("CTP 对账通过" in message for message in messages) == 1
    assert session.reconciled is True


async def test_reconcile_success_log_repeats_after_trade_day_rolls(
    db: Database, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """跨交易日重置节流：新交易日再次成功会输出新的首轮汇总。"""
    trade_date, ts = _old_trade_day()
    snapshot = _reconcile_ok_snapshot(trade_date)
    account_id, fake, session, gateway = await _reconcile_logging_session(db, monkeypatch, snapshot)
    await _seed_trade_with_date(db, account_id, trade_date=trade_date, ts=ts, trade_id="TR-LOG")
    next_day = (datetime.strptime(trade_date, "%Y%m%d") + timedelta(days=1)).strftime("%Y%m%d")
    next_snapshot = _reconcile_ok_snapshot(trade_date)
    next_snapshot["trading_day"] = next_day
    try:
        with caplog.at_level("INFO", logger=_RECONCILE_LOG_LOGGER):
            await gateway._reconcile_session(session)
            fake._snapshot = next_snapshot
            await gateway._reconcile_session(session)
    finally:
        gateway._quote_redis.close()
    messages = [record.getMessage() for record in caplog.records]
    assert sum("CTP 对账通过" in message for message in messages) == 2
    assert session.reconciled is True


async def test_reconcile_failure_log_once_until_diff_changes_then_recovery(
    db: Database, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """成功→失败→同差异持续失败→差异变化→恢复：失败按签名输出、恢复一次。"""
    trade_date, ts = _old_trade_day()
    ok_snapshot = _reconcile_ok_snapshot(trade_date)
    account_id, fake, session, gateway = await _reconcile_logging_session(db, monkeypatch, ok_snapshot)
    await _seed_trade_with_date(db, account_id, trade_date=trade_date, ts=ts, trade_id="TR-LOG")
    failing = _reconcile_ok_snapshot(trade_date)
    failing["positions"][0]["Position"] = "1"
    try:
        with caplog.at_level("INFO", logger=_RECONCILE_LOG_LOGGER):
            await gateway._reconcile_session(session)
            fake._snapshot = failing
            await gateway._reconcile_session(session)
            await gateway._reconcile_session(session)  # 同差异
            changed = _reconcile_ok_snapshot(trade_date)
            changed["positions"][0]["Position"] = "0"
            fake._snapshot = changed
            await gateway._reconcile_session(session)  # 差异变化
            fake._snapshot = _reconcile_ok_snapshot(trade_date)
            await gateway._reconcile_session(session)
    finally:
        gateway._quote_redis.close()
    messages = [record.getMessage() for record in caplog.records]
    assert sum("CTP 对账未通过" in message for message in messages) == 2
    assert sum("CTP 对账恢复通过" in message for message in messages) == 1
    assert session.reconciled is True


async def test_reconcile_legacy_skip_log_once_per_trade_day(
    db: Database, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """同交易日 legacy 历史成交跳过提示只输出一次（未来同类数据不刷屏）。"""
    trade_date, ts = _old_trade_day()
    # 柜台持仓 3 手 = 可识别成交 2 手 + legacy 投影 1 手；成交快照只对齐
    # 可识别的那笔（legacy 按设计被排除，不参与成交对账）。
    snapshot = _reconcile_ok_snapshot(trade_date, quantity="3")
    snapshot["trades"][0]["Volume"] = "2"
    account_id, _fake, session, gateway = await _reconcile_logging_session(db, monkeypatch, snapshot)
    await _seed_trade_with_date(db, account_id, trade_date=trade_date, ts=ts, trade_id="TR-LOG")
    await _seed_unidentified_trade(db, account_id, ts=ts)
    try:
        with caplog.at_level("INFO", logger=_RECONCILE_LOG_LOGGER):
            await gateway._reconcile_session(session)
            await gateway._reconcile_session(session)
    finally:
        gateway._quote_redis.close()
    messages = [record.getMessage() for record in caplog.records]
    assert sum("对账跳过" in message for message in messages) == 1


# ---- 周期对账把柜台撤单终态落 CANCELLED ----


async def test_reconcile_applies_broker_cancelled_snapshot_and_passes(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """本地活动 + 柜台 5/3 → 对账前落 CANCELLED，order_diffs 为空且不阻断。"""
    patch_gateway_db(monkeypatch, db)
    monkeypatch.setattr(broker_sync_module, "database", db)
    await _silence_redis(monkeypatch)
    account_id = await _seed_resync_account(db)
    async with db.session() as session:
        order = models.Order(
            order_id="manual-stale",
            idempotency_key="ctp:manual-stale",
            account_id=account_id,
            instance_id="manual",
            contract="rb2701",
            symbol="rb",
            direction="LONG",
            offset="OPEN",
            quantity=Decimal("1"),
            price_type="LIMIT",
            limit_price=Decimal("2950"),
            status="SUBMITTED",
            filled_quantity=Decimal("0"),
            order_ref="799708664",
            front_id=1,
            session_id=907630615,
        )
        session.add(order)
    snapshot = {
        "positions": [],
        "orders": [
            {
                "OrderRef": "799708664",
                "InstrumentID": "rb2701",
                "OrderStatus": "5",
                "OrderSubmitStatus": "3",
                "StatusMsg": "",
                "VolumeTotalOriginal": "1",
                "VolumeTraded": "0",
                "Direction": "0",
                "CombOffsetFlag": "0",
                "LimitPrice": "2950",
                "FrontID": "1",
                "SessionID": "907630615",
            }
        ],
        "trades": [],
    }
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
    try:
        await gateway._reconcile_session(session)
    finally:
        gateway._quote_redis.close()
    assert session.reconciled is True
    async with db.session() as db_session:
        row = (
            (await db_session.execute(select(models.Order).where(models.Order.order_id == "manual-stale")))
            .scalars()
            .one()
        )
        audits = (
            (
                await db_session.execute(
                    select(models.AuditLog).where(models.AuditLog.action == "order.cancelled_from_broker_snapshot")
                )
            )
            .scalars()
            .all()
        )
    assert row.status == "CANCELLED"
    assert len(audits) == 1


# ---------------------------------------------------------------- RC-D 缓存资金新鲜度
def test_broker_snapshot_fresh_rejects_stale_or_invalid() -> None:
    """P1：Redis 资金快照超过 180s/缺失/非法/未来时间均视为不可用。"""
    now = datetime(2026, 11, 21, 10, 0, tzinfo=UTC)
    assert tg_helpers._broker_snapshot_fresh((now - timedelta(seconds=179)).isoformat(), now=now)
    assert not tg_helpers._broker_snapshot_fresh((now - timedelta(seconds=181)).isoformat(), now=now)
    assert not tg_helpers._broker_snapshot_fresh(None, now=now)
    assert not tg_helpers._broker_snapshot_fresh("not-a-time", now=now)
    assert not tg_helpers._broker_snapshot_fresh((now + timedelta(seconds=1)).isoformat(), now=now)


async def test_cached_broker_account_skips_stale_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1：陈旧快照不返回资金摘要，偏差预检随之跳过（不做 100% 噪音告警）。"""
    payloads = {
        "fresh": json.dumps(
            {
                "checked_at": datetime.now(UTC).isoformat(),
                "account": {"Balance": "1000000", "CurrMargin": "1"},
            }
        ),
        "stale": json.dumps(
            {
                "checked_at": (datetime.now(UTC) - timedelta(minutes=10)).isoformat(),
                "account": {"Balance": "1000000", "CurrMargin": "1"},
            }
        ),
    }
    current = {"key": "fresh"}

    class _FakeRedis:
        async def get(self, _key: str) -> str | None:
            return payloads[current["key"]]

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr(tg_reconcile.redis_async, "from_url", lambda *_a, **_k: _FakeRedis())
    gateway = object.__new__(tg_module.TradeGateway)
    fresh = await gateway._cached_broker_account(7)
    assert fresh["Balance"] == "1000000"
    current["key"] = "stale"
    assert await gateway._cached_broker_account(7) == {}
