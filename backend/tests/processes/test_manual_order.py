"""M3-e3 + P0 审计 + P1 平仓拆分测试：手动下单 API。

CLOSE 自动拆分走 trades 推导（db fixture 造仓，审计同样落真库）；
显式平今/平昨原样透传。OPEN 路径用 FakeDatabase/FakeBus（不碰 PG）。
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from futures_trading.trading.application import lock_guard
from futures_trading.trading.application.projections import (
    DerivedPosition,
    trading_day_start,
)
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.router import manual_order as manual_module

pytestmark = pytest.mark.asyncio


def _broker_position(
    *,
    contract: str = "rb2701",
    direction: str = "LONG",
    today: str = "1",
    yesterday: str = "2",
) -> DerivedPosition:
    return DerivedPosition(
        instance_id="broker",
        contract=contract,
        symbol="".join(ch for ch in contract if not ch.isdigit()),
        direction=direction,
        quantity=Decimal(today) + Decimal(yesterday),
        today_quantity=Decimal(today),
        yesterday_quantity=Decimal(yesterday),
        avg_price=None,
    )


def _snapshot(
    *positions: DerivedPosition,
    state: str = manual_module.SNAPSHOT_OK,
    checked_at: datetime | None = None,
    detail: str = "",
) -> manual_module.BrokerPositionSnapshot:
    return manual_module.BrokerPositionSnapshot(
        positions=list(positions),
        state=state,
        checked_at=checked_at or datetime.now(UTC),
        detail=detail,
    )


def _use_broker(
    monkeypatch: pytest.MonkeyPatch, snapshot: manual_module.BrokerPositionSnapshot
) -> None:
    async def broker(_account_id: int | None) -> manual_module.BrokerPositionSnapshot:
        return snapshot

    monkeypatch.setattr(manual_module, "_broker_positions", broker)


def _manual_order(**kwargs: Any) -> manual_module.ManualOrderIn:
    """构造手动单；P2-02 起 account_id 必填，默认用测试账号 1。"""
    kwargs.setdefault("account_id", 1)
    return manual_module.ManualOrderIn(**kwargs)


class FakeBus:
    def __init__(self) -> None:
        self.published: list[dict[str, Any]] = []

    async def publish_order_command(self, payload: dict[str, Any]) -> None:
        self.published.append(payload)

    async def close(self) -> None:
        return None


class _FakeSession:
    """只记录 add()（审计落库的最小契约）+ 账号环境读取。"""

    def __init__(self, sink: list[Any], accounts: dict[int, Any]) -> None:
        self._sink = sink
        self._accounts = accounts

    def add(self, obj: Any) -> None:
        self._sink.append(obj)

    async def get(self, model: Any, pk: Any) -> Any:
        if model is models.TradeAccount:
            return self._accounts.get(int(pk))
        return None


class FakeDatabase:
    """替身 database：session() 异步上下文管理器 + 审计收集。"""

    def __init__(self) -> None:
        self.audits: list[Any] = []
        self.accounts: dict[int, Any] = {}

    @asynccontextmanager
    async def session(self) -> AsyncIterator[_FakeSession]:
        yield _FakeSession(self.audits, self.accounts)


@pytest.fixture
def fake_bus(monkeypatch: pytest.MonkeyPatch) -> FakeBus:
    bus = FakeBus()
    monkeypatch.setattr(manual_module, "MessageBus", lambda *_a, **_k: bus)
    return bus


@pytest.fixture
def fake_db(monkeypatch: pytest.MonkeyPatch) -> FakeDatabase:
    db = FakeDatabase()
    # P2-02：下单必须显式账号；替身库预置测试账号 1（owner 也是 1）。
    db.accounts[1] = _fake_account(1)
    monkeypatch.setattr(manual_module, "database", db)

    # 锁仓校验属于真 DB 用例（TestManualLockGuard）；替身库场景直接放行，
    # 避免 lock_guard 的模块级 database 连接池跨事件循环复用。
    async def _allow(**_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(manual_module, "ensure_no_locked_position", _allow)
    return db


@pytest.fixture
def fake_user() -> models.WebUser:
    return models.WebUser(username="admin", password_hash="pbkdf2_sha256$1$aa$bb", role="admin")



def _skip_lock_check(monkeypatch: pytest.MonkeyPatch) -> None:
    """OPEN 校验不是本组测试目标：绕开真实 lock_guard DB 查询。"""

    async def _allow(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(manual_module, "ensure_no_locked_position", _allow)

def _fake_account(
    account_id: int, *, environment: str = "SIM", broker_id: str = "9999"
) -> models.TradeAccount:
    return models.TradeAccount(
        id=account_id,
        owner_id=1,
        name=f"acct-{account_id}",
        broker_id=broker_id,
        environment=environment,
        user_id=f"ctp-{account_id}",
        encrypted_password="x",
        app_id="",
        encrypted_auth_code="",
        md_front="tcp://md",
        trade_front="tcp://td",
    )


async def _seed_positions(
    db: Database,
    contract: str = "rb2701",
    lots_yesterday: str = "2",
    lots_today: str = "1",
) -> None:
    """造仓：昨 lots_yesterday 手 + 今 lots_today 手（rb2701 多 / i2701 多）。

    日期相对"现在"计算（21:00 交易日界），保证测试任何时刻跑都落在正确的今夕桶。
    """
    now = datetime.now(UTC)
    day_start = trading_day_start(now)
    async with db.session() as session:
        specs = [
            (lots_yesterday, day_start - timedelta(days=1), "3000"),
            (lots_today, day_start + timedelta(hours=1), "3100"),
        ]
        for lots, ts, price in specs:
            if Decimal(lots) <= 0:
                continue
            order = models.Order(
                order_id=f"seed-{contract}-{ts:%H%M%S}",
                idempotency_key=f"seed-{contract}-{ts:%H%M%S}",
                instance_id="manual",
                contract=contract,
                symbol="".join(ch for ch in contract if not ch.isdigit()),
                direction="LONG",
                offset="OPEN",
                quantity=Decimal(lots),
                price_type="LIMIT",
                limit_price=Decimal(price),
                status="FILLED",
                filled_quantity=Decimal(lots),
                avg_fill_price=Decimal(price),
            )
            session.add(order)
            await session.flush()
            session.add(models.Trade(order_pk=order.id, quantity=Decimal(lots), price=Decimal(price), ts=ts))


async def _seed_account_position(
    db: Database, *, direction: str = "LONG", quantity: str = "2", contract: str = "rb2701"
) -> tuple[int, models.WebUser]:
    """造一个带 owner 的激活账号 + 期货持仓（锁仓校验用）。"""
    async with db.session() as session:
        owner = models.WebUser(username=f"lock-{datetime.now(UTC).timestamp()}", password_hash="x")
        session.add(owner)
        await session.flush()
        account = models.TradeAccount(
            owner_id=owner.id,
            name="lock-account",
            broker_id="9999",
            user_id=f"lock-{owner.id}",
            encrypted_password="x",
            app_id="",
            encrypted_auth_code="",
            md_front="tcp://a",
            trade_front="tcp://a",
            is_active=True,
        )
        session.add(account)
        await session.flush()
        order = models.Order(
            order_id=f"lock-order-{account.id}",
            idempotency_key=f"lock-order-{account.id}",
            account_id=account.id,
            instance_id="manual",
            contract=contract,
            symbol="".join(ch for ch in contract if not ch.isdigit()),
            direction=direction,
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
                ts=datetime.now(UTC),
            )
        )
        user = models.WebUser(id=owner.id, username=owner.username, password_hash="x")
        return int(account.id), user


async def test_place_order_publishes_command(
    fake_bus: FakeBus, fake_db: FakeDatabase, fake_user: models.WebUser
) -> None:
    result = await manual_module.place_manual_order(
        _manual_order(
            contract="rb2701", direction="LONG", offset="OPEN", quantity=2, limit_price=Decimal("3067")
        ),
        fake_user,
    )
    assert result["accepted"] is True
    assert result["symbol"] == "rb"
    assert fake_bus.published[0]["contract"] == "rb2701"
    assert fake_bus.published[0]["quantity"] == "2"
    assert fake_bus.published[0]["limit_price"] == "3067"
    assert fake_bus.published[0]["instance_id"] == "manual"
    assert len(fake_db.audits) == 1  # P0：成功下单同时落审计


async def test_manual_orders_get_unique_signal_ids(
    fake_bus: FakeBus, fake_db: FakeDatabase, fake_user: models.WebUser
) -> None:
    """两笔完全相同的人工单必须生成不同 signal_id——否则幂等键冲突被出口丢弃。"""
    payload = _manual_order(
        contract="rb2701", direction="LONG", offset="OPEN", quantity=1, limit_price=Decimal("3067")
    )
    await manual_module.place_manual_order(payload, fake_user)
    await manual_module.place_manual_order(payload, fake_user)
    ids = [item["signal_id"] for item in fake_bus.published]
    assert len(ids) == 2
    assert all(ids)
    assert ids[0] != ids[1]
    assert fake_db.audits[0].detail["signal_id"] == ids[0]
    assert fake_db.audits[1].detail["signal_id"] == ids[1]


async def test_manual_signal_id_fits_orders_column(
    fake_bus: FakeBus,
    fake_db: FakeDatabase,  # noqa: ARG001 - fixture 负责把审计写入替身库
    fake_user: models.WebUser,
) -> None:
    """P0-1：orders.signal_id 是 varchar(32)，手动单 signal_id 必须 <= 32。

    旧实现 ``manual-{uuid4().hex}`` 为 39 字符，提交投影 INSERT 直接失败，
    三件套/挂单状态全部丢失（W1-03/05/06 根因）。
    """
    payload = _manual_order(
        contract="rb2701", direction="LONG", offset="OPEN", quantity=1, limit_price=Decimal("3067")
    )
    await manual_module.place_manual_order(payload, fake_user)
    await manual_module.place_manual_order(payload, fake_user)
    ids = [item["signal_id"] for item in fake_bus.published]
    assert len(ids) == 2
    assert all(len(signal_id) <= 32 for signal_id in ids)
    assert all(signal_id.startswith("manual-") for signal_id in ids)
    assert ids[0] != ids[1]


async def test_manual_order_writes_audit_log(
    fake_bus: FakeBus, fake_db: FakeDatabase, fake_user: models.WebUser
) -> None:
    """P0：人工下单全量审计，actor=当前登录用户（此前仅文档承诺、代码未落）。"""
    await manual_module.place_manual_order(
        _manual_order(
            contract="rb2701", direction="SHORT", offset="OPEN", quantity=3, limit_price=Decimal("3067")
        ),
        fake_user,
    )
    assert len(fake_db.audits) == 1
    audit = fake_db.audits[0]
    assert isinstance(audit, models.AuditLog)
    assert audit.action == "manual_order"
    assert audit.actor == "admin"
    assert audit.detail["contract"] == "rb2701"
    assert audit.detail["direction"] == "SHORT"
    assert audit.detail["quantity"] == "3"
    assert len(fake_bus.published) == 1


async def test_manual_order_audit_records_sim_environment_with_broker_warning(
    fake_bus: FakeBus,
    fake_db: FakeDatabase,
    fake_user: models.WebUser,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B-014：放行审计记录环境判定依据；broker 非提示集合只警告不阻断。"""
    fake_user.id = 1
    _skip_lock_check(monkeypatch)
    fake_db.accounts[7] = _fake_account(7, environment="SIM", broker_id="8888")

    await manual_module.place_manual_order(
        _manual_order(
            account_id=7,
            contract="rb2701", direction="LONG", offset="OPEN", quantity=1, limit_price=Decimal("3067")
        ),
        fake_user,
    )

    detail = fake_db.audits[0].detail
    assert detail["account_environment"] == "SIM"
    assert detail["effective_environment"] == "SIM"
    assert detail["environment_warning"] == "BROKER_NOT_IN_SIM_HINTS"
    assert detail["live_check"] == "SIM_NOT_REQUIRED"
    assert detail["owner_id"] == 1
    assert len(fake_bus.published) == 1


async def test_manual_order_audit_records_unknown_as_live(
    fake_bus: FakeBus,  # noqa: ARG001 - fixture 提供总线替身，断言只查审计
    fake_db: FakeDatabase,
    fake_user: models.WebUser,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B-014：未分类账号的放行审计必须体现 UNKNOWN 按 LIVE 处理。"""
    fake_user.id = 1
    _skip_lock_check(monkeypatch)
    fake_db.accounts[7] = _fake_account(7, environment="UNKNOWN", broker_id="9999")

    await manual_module.place_manual_order(
        _manual_order(
            account_id=7,
            contract="rb2701", direction="LONG", offset="OPEN", quantity=1, limit_price=Decimal("3067")
        ),
        fake_user,
    )

    detail = fake_db.audits[0].detail
    assert detail["account_environment"] == "UNKNOWN"
    assert detail["effective_environment"] == "LIVE"
    assert detail["environment_warning"] is None
    assert detail["live_check"] == "LIVE_REQUIRED"
    assert detail["owner_id"] == 1


async def test_close_today_passes_through(
    fake_bus: FakeBus,
    fake_db: FakeDatabase,
    fake_user: models.WebUser,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SHFE 平今标志必须透传到出口（M2 平仓拆分的延续）。

    W2-13：显式平今也必须先有可用柜台快照，并按柜台今仓校验。
    """
    fake_user.id = 1
    fake_db.accounts[7] = _fake_account(7)
    _use_broker(monkeypatch, _snapshot(_broker_position(today="1", yesterday="0")))

    async def local_positions(_account_id: int | None) -> list[DerivedPosition]:
        return []

    monkeypatch.setattr(manual_module, "_account_positions", local_positions)
    await manual_module.place_manual_order(
        _manual_order(
            account_id=7,
            contract="rb2701",
            direction="SHORT",
            offset="CLOSE_TODAY",
            quantity=1,
            limit_price=Decimal("3067"),
        ),
        fake_user,
    )
    assert fake_bus.published[0]["offset"] == "CLOSE_TODAY"
    assert len(fake_db.audits) == 1
    assert fake_db.audits[0].detail["offset"] == "CLOSE_TODAY"
    assert fake_db.audits[0].detail["position_source"] == "broker"


async def test_unknown_contract_rejected(fake_bus: FakeBus, fake_db: FakeDatabase, fake_user: models.WebUser) -> None:
    from fastapi import HTTPException

    with pytest.raises(HTTPException, match="未知合约"):
        await manual_module.place_manual_order(
            _manual_order(contract="zz9999", direction="LONG", quantity=1, limit_price=Decimal("1")),
            fake_user,
        )
    assert fake_bus.published == []
    assert fake_db.audits == []  # 校验失败不落审计


async def test_limit_without_price_rejected(
    fake_bus: FakeBus, fake_db: FakeDatabase, fake_user: models.WebUser
) -> None:
    from fastapi import HTTPException

    with pytest.raises(HTTPException, match="限价单必须提供"):
        await manual_module.place_manual_order(
            _manual_order(contract="rb2701", direction="LONG", quantity=1),
            fake_user,
        )
    assert fake_bus.published == []
    assert fake_db.audits == []  # 校验失败不落审计


async def test_market_with_price_rejected(fake_bus: FakeBus, fake_db: FakeDatabase, fake_user: models.WebUser) -> None:
    from fastapi import HTTPException

    with pytest.raises(HTTPException, match="市价单不带限价"):
        await manual_module.place_manual_order(
            _manual_order(
                contract="rb2701",
                direction="LONG",
                quantity=1,
                price_type="MARKET",
                limit_price=Decimal("3067"),
            ),
            fake_user,
        )
    assert fake_bus.published == []
    assert fake_db.audits == []  # 校验失败不落审计


class TestBrokerSnapshotFreshness:
    """W2-13：快照 ok/checked_at/新鲜度门控（直接测 Redis 读取逻辑）。"""

    class _FakeRedis:
        def __init__(self, values: dict[str, str | None]) -> None:
            self.values = values

        async def get(self, key: str) -> str | None:
            for suffix, value in self.values.items():
                if key.endswith(suffix):
                    return value
            return None

        async def aclose(self) -> None:
            return None

    def _patch_redis(
        self,
        monkeypatch: pytest.MonkeyPatch,
        broker_raw: str | None,
        *,
        reconcile_ok: bool | None = True,
    ) -> None:
        import redis.asyncio as redis_async

        values: dict[str, str | None] = {":trade:broker_positions:1": broker_raw}
        if reconcile_ok is not None:
            values[":trade:reconcile:1"] = json.dumps({"ok": reconcile_ok})
        fake = self._FakeRedis(values)
        monkeypatch.setattr(redis_async, "from_url", lambda *_a, **_k: fake)

    async def test_fresh_ok_snapshot_is_usable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._patch_redis(
            monkeypatch,
            json.dumps(
                {
                    "ok": True,
                    "checked_at": datetime.now(UTC).isoformat(),
                    "positions": [
                        {
                            "InstrumentID": "rb2701",
                            "PosiDirection": "2",
                            "Position": "3",
                            "TodayPosition": "1",
                            "YdPosition": "2",
                        }
                    ],
                }
            ),
        )
        snapshot = await manual_module._broker_positions(1)
        assert snapshot.state == manual_module.SNAPSHOT_OK
        assert snapshot.checked_at is not None
        assert [(p.contract, p.today_quantity, p.yesterday_quantity) for p in snapshot.positions] == [
            ("rb2701", Decimal("1"), Decimal("2"))
        ]

    async def test_missing_snapshot_is_not_usable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._patch_redis(monkeypatch, None)
        snapshot = await manual_module._broker_positions(1)
        assert snapshot.state == manual_module.SNAPSHOT_MISSING

    async def test_stale_snapshot_is_not_usable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stale = datetime.now(UTC) - timedelta(
            seconds=manual_module.BROKER_SNAPSHOT_MAX_AGE_SECONDS + 1
        )
        self._patch_redis(
            monkeypatch,
            json.dumps({"ok": True, "checked_at": stale.isoformat(), "positions": []}),
        )
        snapshot = await manual_module._broker_positions(1)
        assert snapshot.state == manual_module.SNAPSHOT_STALE
        assert "过期" in snapshot.detail

    async def test_not_ok_snapshot_is_not_usable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._patch_redis(
            monkeypatch,
            json.dumps(
                {
                    "ok": False,
                    "checked_at": datetime.now(UTC).isoformat(),
                    "positions": [],
                }
            ),
        )
        snapshot = await manual_module._broker_positions(1)
        assert snapshot.state == manual_module.SNAPSHOT_UNRELIABLE

    async def test_missing_checked_at_is_not_usable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._patch_redis(monkeypatch, json.dumps({"ok": True, "positions": []}))
        snapshot = await manual_module._broker_positions(1)
        assert snapshot.state == manual_module.SNAPSHOT_UNRELIABLE
        assert "checked_at" in snapshot.detail

    async def test_corrupt_snapshot_is_not_usable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._patch_redis(monkeypatch, "{not-json")
        snapshot = await manual_module._broker_positions(1)
        assert snapshot.state == manual_module.SNAPSHOT_UNRELIABLE

    async def test_reconcile_failure_makes_snapshot_unusable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """W2-13：最近一次对账失败时，旧快照不得继续放行平仓。"""
        self._patch_redis(
            monkeypatch,
            json.dumps(
                {
                    "ok": True,
                    "checked_at": datetime.now(UTC).isoformat(),
                    "positions": [],
                }
            ),
            reconcile_ok=False,
        )
        snapshot = await manual_module._broker_positions(1)
        assert snapshot.state == manual_module.SNAPSHOT_UNRELIABLE
        assert "对账未通过" in snapshot.detail

    async def test_missing_reconcile_state_makes_snapshot_unusable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """W2-13：账号级对账状态缺失（同步停止/过期）同样 fail-closed。"""
        self._patch_redis(
            monkeypatch,
            json.dumps(
                {
                    "ok": True,
                    "checked_at": datetime.now(UTC).isoformat(),
                    "positions": [],
                }
            ),
            reconcile_ok=None,
        )
        snapshot = await manual_module._broker_positions(1)
        assert snapshot.state == manual_module.SNAPSHOT_UNRELIABLE
        assert "对账状态不可用" in snapshot.detail


@pytest.fixture
async def owner_account(db: Database) -> int:
    """P2-02：close-split 用例的下单账号 1（owner=1，与调用方 user.id 一致）。"""
    async with db.session() as session:
        session.add(
            models.WebUser(
                id=1, username="manual-owner", password_hash="x", role="user"
            )
        )
        await session.flush()
        session.add(_fake_account(1))
        await session.flush()
    return 1


class TestCloseAutoSplit:
    """P1：offset=CLOSE 自动拆分（先开先平；SHFE 拆平昨+平今）。

    W2-13：平仓计划只认柜台持仓快照；本地 trades 仅诊断，不得回退。
    """

    @pytest.fixture
    def wired(
        self,
        db: Database,
        owner_account: int,  # noqa: ARG002 - 确保下单账号 1 已落库
        monkeypatch: pytest.MonkeyPatch,
    ) -> FakeBus:
        """真 PG（审计落库）+ FakeBus + 可用柜台快照（默认空仓）。"""
        monkeypatch.setattr(manual_module, "database", db)
        bus = FakeBus()
        monkeypatch.setattr(manual_module, "MessageBus", lambda *_a, **_k: bus)
        _use_broker(monkeypatch, _snapshot())
        return bus

    async def test_shfe_close_splits_yesterday_first(
        self, wired: FakeBus, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """柜台昨2+今1 的 rb 多仓，SHFE 平 3 手 → 平昨 2 + 平今 1（先开先平）。"""
        await _seed_positions(db)
        _use_broker(
            monkeypatch,
            _snapshot(_broker_position(today="1", yesterday="2")),
        )
        result = await manual_module.place_manual_order(
            _manual_order(
                contract="rb2701", direction="SHORT", offset="CLOSE", quantity=3, limit_price=Decimal("3067")
            ),
            models.WebUser(id=1, username="admin", password_hash="x"),
        )
        plans = [(p["offset"], p["quantity"]) for p in result["plans"]]
        assert plans == [("CLOSE_YESTERDAY", "2"), ("CLOSE_TODAY", "1")]
        assert len(wired.published) == 2
        assert wired.published[0]["offset"] == "CLOSE_YESTERDAY"
        assert wired.published[0]["quantity"] == "2"
        assert wired.published[1]["offset"] == "CLOSE_TODAY"
        assert wired.published[1]["quantity"] == "1"
        # 审计记录拆单计划与柜台来源
        async with db.session() as session:
            audits = (
                (await session.execute(select(models.AuditLog).where(models.AuditLog.action == "manual_order")))
                .scalars()
                .all()
            )
        assert len(audits) == 1
        assert audits[0].detail["plans"] == [["CLOSE_YESTERDAY", "2"], ["CLOSE_TODAY", "1"]]
        assert audits[0].detail["position_source"] == "broker"
        assert audits[0].detail["broker_snapshot_checked_at"]

    async def test_non_shfe_close_single(
        self, wired: FakeBus, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """i（大商所）不拆——单笔 CLOSE。"""
        _use_broker(
            monkeypatch,
            _snapshot(_broker_position(contract="i2701", today="1", yesterday="2")),
        )
        result = await manual_module.place_manual_order(
            _manual_order(
                contract="i2701", direction="SHORT", offset="CLOSE", quantity=3, limit_price=Decimal("800")
            ),
            models.WebUser(id=1, username="admin", password_hash="x"),
        )
        plans = [(p["offset"], p["quantity"]) for p in result["plans"]]
        assert plans == [("CLOSE", "3")]
        assert len(wired.published) == 1

    async def test_over_close_rejected_with_closeable(
        self, wired: FakeBus, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """可平不足 → 400 并告知柜台可平量（今/昨拆分）。"""
        from fastapi import HTTPException

        _use_broker(
            monkeypatch,
            _snapshot(_broker_position(today="1", yesterday="2")),
        )
        with pytest.raises(HTTPException, match="可平量不足") as exc_info:
            await manual_module.place_manual_order(
                _manual_order(
                    contract="rb2701", direction="SHORT", offset="CLOSE", quantity=5, limit_price=Decimal("3067")
                ),
                models.WebUser(id=1, username="admin", password_hash="x"),
            )
        assert "柜台可平 3 手" in str(exc_info.value.detail)
        assert "今 1 / 昨 2" in str(exc_info.value.detail)
        assert wired.published == []

    async def test_no_position_rejected(
        self, wired: FakeBus, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """柜台无持仓平仓 → 400。"""
        from fastapi import HTTPException

        _use_broker(monkeypatch, _snapshot())
        with pytest.raises(HTTPException, match="可平量不足"):
            await manual_module.place_manual_order(
                _manual_order(
                    contract="rb2701", direction="SHORT", offset="CLOSE", quantity=1, limit_price=Decimal("3067")
                ),
                models.WebUser(id=1, username="admin", password_hash="x"),
            )
        assert wired.published == []

    async def test_close_uses_broker_when_local_zero(
        self, wired: FakeBus, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """本地 trades 为 0、柜台有仓时仍可平（外部终端持仓盲区）。"""
        _use_broker(
            monkeypatch,
            _snapshot(_broker_position(today="1", yesterday="2")),
        )
        result = await manual_module.place_manual_order(
            _manual_order(
                contract="rb2701", direction="SHORT", offset="CLOSE", quantity=3, limit_price=Decimal("3067")
            ),
            models.WebUser(id=1, username="admin", password_hash="x"),
        )
        plans = [(p["offset"], p["quantity"]) for p in result["plans"]]
        assert plans == [("CLOSE_YESTERDAY", "2"), ("CLOSE_TODAY", "1")]
        assert len(wired.published) == 2

    async def test_close_does_not_fall_back_to_local(
        self, wired: FakeBus, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """本地有 3 手但柜台只有 1 手：按柜台拒绝，不静默用本地量。"""
        from fastapi import HTTPException

        await _seed_positions(db)  # 本地昨2+今1
        _use_broker(
            monkeypatch,
            _snapshot(_broker_position(today="0", yesterday="1")),
        )
        with pytest.raises(HTTPException, match="柜台可平 1 手") as exc_info:
            await manual_module.place_manual_order(
                _manual_order(
                    contract="rb2701", direction="SHORT", offset="CLOSE", quantity=2, limit_price=Decimal("3067")
                ),
                models.WebUser(id=1, username="admin", password_hash="x"),
            )
        assert exc_info.value.status_code == 400
        assert wired.published == []

    async def test_close_rejected_when_snapshot_missing(
        self, wired: FakeBus, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """W2-13：无柜台快照 → 409 fail-closed，不报单。"""
        from fastapi import HTTPException

        _use_broker(
            monkeypatch,
            _snapshot(
                _broker_position(today="1", yesterday="2"),
                state=manual_module.SNAPSHOT_MISSING,
                detail="没有柜台持仓快照",
            ),
        )
        with pytest.raises(HTTPException) as exc_info:
            await manual_module.place_manual_order(
                _manual_order(
                    contract="rb2701", direction="SHORT", offset="CLOSE", quantity=1, limit_price=Decimal("3067")
                ),
                models.WebUser(id=1, username="admin", password_hash="x"),
            )
        assert exc_info.value.status_code == 409
        assert "柜台同步中/快照不可用" in str(exc_info.value.detail)
        assert wired.published == []

    async def test_close_rejected_when_snapshot_stale(
        self, wired: FakeBus, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """W2-13：快照过期 → 409 fail-closed，不报单。"""
        from fastapi import HTTPException

        _use_broker(
            monkeypatch,
            _snapshot(
                _broker_position(today="1", yesterday="2"),
                state=manual_module.SNAPSHOT_STALE,
                detail="快照已过期 200s",
            ),
        )
        with pytest.raises(HTTPException) as exc_info:
            await manual_module.place_manual_order(
                _manual_order(
                    contract="rb2701", direction="SHORT", offset="CLOSE", quantity=1, limit_price=Decimal("3067")
                ),
                models.WebUser(id=1, username="admin", password_hash="x"),
            )
        assert exc_info.value.status_code == 409
        assert "柜台同步中/快照不可用" in str(exc_info.value.detail)
        assert "过期" in str(exc_info.value.detail)
        assert wired.published == []

    async def test_close_rejected_when_snapshot_not_ok(
        self, wired: FakeBus, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """W2-13：对账失败（ok=false）→ 409 fail-closed，不报单。"""
        from fastapi import HTTPException

        _use_broker(
            monkeypatch,
            _snapshot(
                _broker_position(today="1", yesterday="2"),
                state=manual_module.SNAPSHOT_UNRELIABLE,
                detail="柜台对账未通过",
            ),
        )
        with pytest.raises(HTTPException) as exc_info:
            await manual_module.place_manual_order(
                _manual_order(
                    contract="rb2701", direction="SHORT", offset="CLOSE", quantity=1, limit_price=Decimal("3067")
                ),
                models.WebUser(id=1, username="admin", password_hash="x"),
            )
        assert exc_info.value.status_code == 409
        assert "柜台同步中/快照不可用" in str(exc_info.value.detail)
        assert wired.published == []

    async def test_explicit_close_today_uses_broker_today_bucket(
        self, wired: FakeBus, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """显式平今按柜台今仓校验：今 1 手时平 2 拒绝、平 1 通过。"""
        from fastapi import HTTPException

        _use_broker(
            monkeypatch,
            _snapshot(_broker_position(today="1", yesterday="2")),
        )
        with pytest.raises(HTTPException, match="今仓可平 1 手"):
            await manual_module.place_manual_order(
                _manual_order(
                    contract="rb2701", direction="SHORT", offset="CLOSE_TODAY", quantity=2,
                    limit_price=Decimal("3067"),
                ),
                models.WebUser(id=1, username="admin", password_hash="x"),
            )
        assert wired.published == []
        await manual_module.place_manual_order(
            _manual_order(
                contract="rb2701", direction="SHORT", offset="CLOSE_TODAY", quantity=1,
                limit_price=Decimal("3067"),
            ),
            models.WebUser(id=1, username="admin", password_hash="x"),
        )
        assert wired.published[0]["offset"] == "CLOSE_TODAY"

    async def test_explicit_close_yesterday_uses_broker_yesterday_bucket(
        self, wired: FakeBus, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """显式平昨按柜台昨仓校验：昨 2 手时平 3 拒绝、平 2 通过。"""
        from fastapi import HTTPException

        _use_broker(
            monkeypatch,
            _snapshot(_broker_position(today="1", yesterday="2")),
        )
        with pytest.raises(HTTPException, match="昨仓可平 2 手"):
            await manual_module.place_manual_order(
                _manual_order(
                    contract="rb2701", direction="SHORT", offset="CLOSE_YESTERDAY", quantity=3,
                    limit_price=Decimal("3067"),
                ),
                models.WebUser(id=1, username="admin", password_hash="x"),
            )
        assert wired.published == []
        await manual_module.place_manual_order(
            _manual_order(
                contract="rb2701", direction="SHORT", offset="CLOSE_YESTERDAY", quantity=2,
                limit_price=Decimal("3067"),
            ),
            models.WebUser(id=1, username="admin", password_hash="x"),
        )
        assert wired.published[0]["offset"] == "CLOSE_YESTERDAY"


class TestManualLockGuard:
    """决策 B：手动入口已有反向持仓时拒绝反向开仓，平仓放行。"""

    @pytest.fixture
    def wired(self, db: Database, monkeypatch: pytest.MonkeyPatch) -> FakeBus:
        monkeypatch.setattr(manual_module, "database", db)
        monkeypatch.setattr(lock_guard, "database", db)
        bus = FakeBus()
        monkeypatch.setattr(manual_module, "MessageBus", lambda *_a, **_k: bus)

        async def no_broker(_account_id: int):
            return [], lock_guard.SNAPSHOT_MISSING

        monkeypatch.setattr(lock_guard, "broker_positions", no_broker)
        _use_broker(monkeypatch, _snapshot())
        return bus

    async def test_opposite_open_rejected(
        self, wired: FakeBus, db: Database
    ) -> None:
        from fastapi import HTTPException

        account_id, user = await _seed_account_position(db, direction="LONG", quantity="2")
        with pytest.raises(HTTPException) as exc_info:
            await manual_module.place_manual_order(
                _manual_order(
                    account_id=account_id,
                    contract="rb2701", direction="SHORT", offset="OPEN", quantity=1,
                    limit_price=Decimal("3000"),
                ),
                user,
            )
        assert exc_info.value.status_code == 409
        assert "锁仓" in str(exc_info.value.detail)
        assert "已有反向持仓" in str(exc_info.value.detail)
        assert wired.published == []

    async def test_close_allowed_with_opposite_position(
        self, wired: FakeBus, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        account_id, user = await _seed_account_position(db, direction="LONG", quantity="2")
        _use_broker(
            monkeypatch,
            _snapshot(_broker_position(direction="LONG", today="0", yesterday="2")),
        )
        result = await manual_module.place_manual_order(
            _manual_order(
                account_id=account_id,
                contract="rb2701", direction="SHORT", offset="CLOSE", quantity=1,
                limit_price=Decimal("3000"),
            ),
            user,
        )
        assert result["accepted"] is True
        assert result["plans"]
        assert wired.published

    async def test_same_direction_open_allowed(
        self, wired: FakeBus, db: Database
    ) -> None:
        account_id, user = await _seed_account_position(db, direction="LONG", quantity="2")
        result = await manual_module.place_manual_order(
            _manual_order(
                account_id=account_id,
                contract="rb2701", direction="LONG", offset="OPEN", quantity=1,
                limit_price=Decimal("3000"),
            ),
            user,
        )
        assert result["accepted"] is True
        assert wired.published


async def test_account_positions_nets_cross_instance(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """平仓诊断的本地持仓按账号级投影：保护/手工平仓不得留下反向腿。"""
    monkeypatch.setattr(manual_module, "database", db)
    async with db.session() as session:
        account = models.TradeAccount(
            name="diag-account",
            broker_id="9999",
            user_id=f"diag-{datetime.now(UTC).timestamp()}",
            encrypted_password="x",
            app_id="",
            encrypted_auth_code="",
            md_front="tcp://a",
            trade_front="tcp://a",
        )
        session.add(account)
        await session.flush()
        for tag, instance_id in (
            ("a", "strategy-a"),
            ("b", "strategy-b"),
            ("c", "strategy-c"),
        ):
            order = models.Order(
                order_id=f"diag-{tag}",
                idempotency_key=f"diag-{tag}",
                account_id=account.id,
                instance_id=instance_id,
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
                    ts=datetime(2026, 11, 2, 10, 0, tzinfo=UTC),
                )
            )
        close_order = models.Order(
            order_id="diag-close",
            idempotency_key="diag-close",
            account_id=account.id,
            instance_id="manual",
            contract="rb2701",
            symbol="rb",
            direction="SHORT",
            offset="CLOSE",
            quantity=Decimal("3"),
            price_type="LIMIT",
            limit_price=Decimal("3010"),
            status="FILLED",
            filled_quantity=Decimal("3"),
            avg_fill_price=Decimal("3010"),
        )
        session.add(close_order)
        await session.flush()
        session.add(
            models.Trade(
                order_pk=close_order.id,
                quantity=Decimal("3"),
                price=Decimal("3010"),
                ts=datetime(2026, 11, 2, 10, 5, tzinfo=UTC),
            )
        )
        await session.flush()
        positions = await manual_module._account_positions(int(account.id))
    assert positions == []


async def test_account_positions_uses_coalesce_owner_for_mismatched_trade(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """诊断持仓账号过滤用 coalesce(Trade.account_id, Order.account_id)。"""
    monkeypatch.setattr(manual_module, "database", db)
    async with db.session() as session:
        accounts = []
        for suffix in ("a", "b"):
            account = models.TradeAccount(
                name=f"coalesce-{suffix}",
                broker_id="9999",
                user_id=f"coalesce-{suffix}-{datetime.now(UTC).timestamp()}",
                encrypted_password="x",
                app_id="",
                encrypted_auth_code="",
                md_front="tcp://a",
                trade_front="tcp://a",
            )
            session.add(account)
            accounts.append(account)
        await session.flush()
        order_owner, trade_owner = (int(account.id) for account in accounts)
        order = models.Order(
            order_id="manual-mismatch",
            idempotency_key="manual-mismatch",
            account_id=order_owner,
            instance_id="strategy-a",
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
                account_id=trade_owner,
                quantity=Decimal("1"),
                price=Decimal("3000"),
                ts=datetime(2026, 11, 2, 10, 0, tzinfo=UTC),
            )
        )
        await session.flush()

    assert await manual_module._account_positions(order_owner) == []
    positions = await manual_module._account_positions(trade_owner)
    assert [(p.contract, p.direction, p.quantity) for p in positions] == [
        ("rb2701", "LONG", Decimal("1"))
    ]


# ---------------------------------------------------------------------------
# O4-C：旧同步 CLOSE 分支退役开关（manual_close_sync_legacy_enabled）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("offset", ["CLOSE", "CLOSE_TODAY", "CLOSE_YESTERDAY"])
async def test_legacy_close_disabled_rejects_before_side_effects(
    fake_bus: FakeBus,
    fake_db: FakeDatabase,
    fake_user: models.WebUser,
    monkeypatch: pytest.MonkeyPatch,
    offset: str,
) -> None:
    """开关 false：CLOSE* 一律 409，且在 audit/outbox/publish/快照之前拒绝。"""
    monkeypatch.setattr(
        manual_module.settings, "manual_close_sync_legacy_enabled", False
    )

    # 故意不注入柜台快照：若代码先读快照会得到“快照不可用”而失败，
    # 以此证明拒绝发生在持仓读取之前。
    with pytest.raises(HTTPException) as exc_info:
        await manual_module.place_manual_order(
            _manual_order(
                contract="rb2701",
                direction="SHORT",
                offset=offset,
                quantity=1,
                limit_price=Decimal("3067"),
            ),
            fake_user,
        )

    assert exc_info.value.status_code == 409
    detail = str(exc_info.value.detail)
    assert "LEGACY_CLOSE_DISABLED" in detail
    assert "/api/trading/close-tasks" in detail
    assert fake_bus.published == []
    assert fake_db.audits == []


async def test_legacy_close_enabled_keeps_old_publish_behavior(
    fake_bus: FakeBus,
    fake_db: FakeDatabase,
    fake_user: models.WebUser,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """开关 true（默认兼容）：旧 CLOSE 路径逐字节不变（仍 publish + 审计）。"""
    monkeypatch.setattr(
        manual_module.settings, "manual_close_sync_legacy_enabled", True
    )
    fake_user.id = 1
    fake_db.accounts[7] = _fake_account(7)
    _use_broker(monkeypatch, _snapshot(_broker_position(today="1", yesterday="0")))

    async def local_positions(_account_id: int | None) -> list[DerivedPosition]:
        return []

    monkeypatch.setattr(manual_module, "_account_positions", local_positions)
    await manual_module.place_manual_order(
        _manual_order(
            account_id=7,
            contract="rb2701",
            direction="SHORT",
            offset="CLOSE_TODAY",
            quantity=1,
            limit_price=Decimal("3067"),
        ),
        fake_user,
    )

    assert len(fake_bus.published) == 1
    assert fake_bus.published[0]["offset"] == "CLOSE_TODAY"
    assert len(fake_db.audits) == 1
    assert fake_db.audits[0].detail["position_source"] == "broker"
