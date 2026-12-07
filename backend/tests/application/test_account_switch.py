"""B-016：交易账号受控切换与切换预检。

覆盖：
- 有活动实例时默认 409（ActiveInstancesRunningError），active/实例/PENDING 不变；
- stop_instances=true 时同事务停实例 + 取消 PENDING（含 EXECUTING）+ 切 active，
  不自动重启；
- 目标已 active 幂等，不要求停实例；
- switch-preflight 只读返回活动实例与旧账号持仓/挂单数（持仓柜台快照优先，
  快照不可用时回退本地投影且 positions_available=False）；
- 删除 active 账号前先停绑定实例并取消 PENDING。
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from futures_trading.common.security import hash_password
from futures_trading.common.settings import settings
from futures_trading.trading.application import (
    account_runtime as account_runtime_module,
)
from futures_trading.trading.application import (
    account_service as account_service_module,
)
from futures_trading.trading.application import (
    quota_service,
    strategy_catalog,
    strategy_instance_batch,
    strategy_instance_lifecycle,
    strategy_instance_query,
    strategy_instance_service,
    strategy_intent_service,
    strategy_runtime_observation,
    strategy_service,
    strategy_state_payload,
    strategy_state_service,
    strategy_version_service,
)
from futures_trading.trading.application.account_runtime import AccountRuntimeSnapshot
from futures_trading.trading.application.account_service import (
    AccountCapacityError,
    AccountRuntimeUnavailableError,
    AccountService,
    ActiveInstancesRunningError,
)
from futures_trading.trading.application.account_write_scope import WriteScope
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import (
    AuditLog,
    Order,
    ProtectiveOrder,
    Strategy,
    StrategyInstance,
    StrategyOrderIntent,
    Trade,
    TradeAccount,
    WebUser,
)
from tests.support.replay import BrokerPositionEvent, broker_position_payload

pytestmark = pytest.mark.asyncio


def _user_scope(user: WebUser) -> WriteScope:
    """普通用户 self 写作用域（B3-C）：只能写本人账号。"""
    return WriteScope(mode="self", actor_id=int(user.id), actor_role=str(user.role))

SIGNAL_TS = datetime(2026, 1, 5, 14, 45)


@pytest.fixture
async def services(db: Database, monkeypatch: pytest.MonkeyPatch) -> Database:
    monkeypatch.setattr(account_service_module, "database", db)
    monkeypatch.setattr(strategy_catalog, "database", db)
    monkeypatch.setattr(strategy_instance_batch, "database", db)
    monkeypatch.setattr(strategy_instance_query, "database", db)
    monkeypatch.setattr(strategy_instance_lifecycle, "database", db)
    monkeypatch.setattr(strategy_instance_service, "database", db)
    monkeypatch.setattr(strategy_runtime_observation, "database", db)
    monkeypatch.setattr(strategy_state_payload, "database", db)
    monkeypatch.setattr(strategy_state_service, "database", db)
    monkeypatch.setattr(strategy_version_service, "database", db)
    monkeypatch.setattr(quota_service, "database", db)
    monkeypatch.setattr(account_runtime_module, "database", db)
    monkeypatch.setattr(strategy_intent_service, "database", db)

    async def no_broker_positions(
        account_ids: list[int],
    ) -> tuple[dict[int, list[dict[str, object]]], str, bool, bool, None]:
        # retained 判定不依赖真实 Redis；预检测试仍通过 redis_async patch 注入快照。
        return (
            {int(account_id): [] for account_id in account_ids},
            datetime.now(UTC).isoformat(),
            True,
            True,
            None,
        )

    monkeypatch.setattr(
        account_runtime_module, "read_broker_position_snapshot", no_broker_positions
    )
    return db


class _FakeRedis:
    """只实现预检用到的 GET；避免单测依赖真实 Redis 中的运行态快照。"""

    def __init__(self, data: dict[str, str]) -> None:
        self._data = data

    async def get(self, key: str) -> str | None:
        return self._data.get(key)

    async def aclose(self) -> None:
        return None


class _BrokenRedis(_FakeRedis):
    async def get(self, key: str) -> str | None:  # noqa: ARG002
        raise RuntimeError("redis down")


def _install_broker_snapshots(
    monkeypatch: pytest.MonkeyPatch,
    snapshots: dict[int, str | None],
    *,
    broken: bool = False,
) -> None:
    """注入柜台持仓快照（``None`` 表示无该账号快照）。"""
    import redis.asyncio as redis_async

    prefix = settings.redis_key_prefix
    data = {
        f"{prefix}:trade:broker_positions:{account_id}": raw
        for account_id, raw in snapshots.items()
        if raw is not None
    }
    fake = _BrokenRedis(data) if broken else _FakeRedis(data)
    monkeypatch.setattr(redis_async, "from_url", lambda *_a, **_k: fake)


def _broker_payload(*positions: dict[str, str]) -> str:
    return json.dumps(
        {
            "account_id": 101,
            "checked_at": datetime.now(UTC).isoformat(),
            "ok": True,
            "positions": list(positions),
            "account": {},
        },
        ensure_ascii=False,
    )


async def _seed_user(
    db: Database, *, username: str = "switch-user", live_enabled: bool = True
) -> WebUser:
    async with db.session() as session:
        user = WebUser(
            username=username,
            password_hash=hash_password("password8"),
            role="user",
            live_enabled=live_enabled,
        )
        session.add(user)
        await session.flush()
        return user


async def _seed_account(
    db: Database,
    account_id: int,
    *,
    owner_id: int,
    environment: str,
    is_active: bool,
) -> None:
    async with db.session() as session:
        session.add(
            TradeAccount(
                id=account_id,
                owner_id=owner_id,
                name=f"acct-{account_id}",
                broker_id="9999",
                environment=environment,
                user_id=f"u-{account_id}",
                encrypted_password="x",
                md_front="tcp://md",
                trade_front=f"tcp://td-{account_id}",
                is_active=is_active,
            )
        )


async def _seed_instance(
    db: Database,
    *,
    instance_id: str = "si-switch",
    owner_id: int,
    account_id: int | None,
    environment: str | None,
    status: str = "RUNNING",
) -> None:
    async with db.session() as session:
        strategy = Strategy(
            strategy_id=f"stg-{instance_id}",
            name=instance_id,
            owner_id=owner_id,
            type="USER",
            universe=["rb"],
            status="READY",
        )
        session.add(strategy)
        await session.flush()
        session.add(
            StrategyInstance(
                instance_id=instance_id,
                owner_id=owner_id,
                strategy_pk=strategy.id,
                param_version=1,
                mode="SIM",
                account_id=account_id,
                execution_environment=environment,
                status=status,
                subscriptions=[{"symbol": "rb", "interval": "15m"}],
                state={},
                capital_slice=Decimal("1000000"),
                slice_peak=Decimal("1000000"),
                daily_pnl=Decimal("0"),
            )
        )


async def _seed_pending(
    db: Database,
    *,
    instance_id: str,
    owner_id: int,  # noqa: ARG001 - 仅保留调用点语义，intent 行由实例关联 owner
    account_id: int,
    pending_id: str,
    state: str = "PENDING",
    contract: str = "rb2510",
    intent_hint: str = "OPEN",
    symbol: str = "rb",
) -> None:
    action = "CLOSE" if intent_hint.strip().upper() == "CLOSE" else "OPEN"
    now = datetime.now(UTC)
    async with db.session() as session:
        session.add(
            StrategyOrderIntent(
                intent_id=f"int-{pending_id}",
                intent_key=f"key-{pending_id}",
                instance_id=instance_id,
                account_id=account_id,
                rule_id="rule-1",
                symbol=symbol,
                contract=contract,
                action=action,
                direction="LONG",
                quantity_mode="RISK",
                requested_lots=None,
                signal_bar_close_ts=SIGNAL_TS,
                signal_bar_close=Decimal("3500"),
                signal_timeframe="15m",
                execution_timeframe="1m",
                execution_open_ts=now,
                status=state,
            )
        )


async def _seed_protective(
    db: Database, *, account_id: int, owner_id: int
) -> None:
    async with db.session() as session:
        session.add(
            ProtectiveOrder(
                protective_id=f"po-{account_id}",
                owner_id=owner_id,
                account_id=account_id,
                contract="rb2701",
                symbol="rb",
                position_direction="LONG",
                kind="STOP_LOSS",
                trigger_price=Decimal("2900"),
                trigger_when="LTE",
                quantity=Decimal("1"),
                trailing_mode="NONE",
                status="ARMED",
            )
        )


async def _seed_order(
    db: Database,
    *,
    account_id: int,
    suffix: str,
    status: str,
    quantity: str = "2",
) -> None:
    async with db.session() as session:
        order = Order(
            order_id=f"switch-o-{suffix}",
            idempotency_key=f"switch-k-{suffix}",
            account_id=account_id,
            instance_id="si-switch",
            contract="rb2701",
            symbol="rb",
            direction="LONG",
            offset="OPEN",
            quantity=Decimal(quantity),
            price_type="LIMIT",
            limit_price=Decimal("3000"),
            status=status,
            filled_quantity=Decimal(quantity) if status == "FILLED" else Decimal("0"),
            avg_fill_price=Decimal("3000") if status == "FILLED" else None,
        )
        session.add(order)
        await session.flush()
        if status == "FILLED":
            session.add(
                Trade(
                    order_pk=order.id,
                    account_id=account_id,
                    quantity=Decimal(quantity),
                    price=Decimal("3000"),
                    trade_id=f"switch-t-{suffix}",
                    ts=datetime(2026, 11, 2, 10, 0, tzinfo=UTC),
                )
            )


async def _get_instance(db: Database, instance_id: str = "si-switch") -> StrategyInstance:
    async with db.session() as session:
        return (
            await session.execute(
                select(StrategyInstance).where(
                    StrategyInstance.instance_id == instance_id
                )
            )
        ).scalar_one()


async def _pending(
    db: Database, instance_id: str = "si-switch"
) -> list[StrategyOrderIntent]:
    async with db.session() as session:
        return list(
            (
                await session.execute(
                    select(StrategyOrderIntent)
                    .where(StrategyOrderIntent.instance_id == instance_id)
                    .order_by(StrategyOrderIntent.id)
                )
            )
            .scalars()
            .all()
        )


async def _active_id(db: Database, owner_id: int) -> int | None:
    async with db.session() as session:
        value = (
            await session.execute(
                select(TradeAccount.id).where(
                    TradeAccount.owner_id == owner_id,
                    TradeAccount.is_active.is_(True),
                )
            )
        ).scalars().first()
        return int(value) if value is not None else None


class TestControlledSwitch:
    async def test_default_rejects_when_instance_running(self, services: Database) -> None:
        user = await _seed_user(services)
        await _seed_account(services, 101, owner_id=user.id, environment="SIM", is_active=True)
        await _seed_account(services, 102, owner_id=user.id, environment="SIM", is_active=False)
        await _seed_instance(
            services,
            owner_id=user.id,
            account_id=101,
            environment="SIM",
            status="RUNNING",
        )
        await _seed_pending(
            services,
            instance_id="si-switch",
            owner_id=user.id,
            account_id=101,
            pending_id="sig-keep",
        )
        with pytest.raises(ActiveInstancesRunningError) as exc_info:
            await AccountService().activate(102, scope=_user_scope(user))
        assert exc_info.value.instance_ids == ["si-switch"]
        assert await _active_id(services, user.id) == 101
        assert (await _get_instance(services)).status == "RUNNING"
        assert [row.status for row in await _pending(services)] == ["PENDING"]

    async def test_stop_instances_drains_cancels_open_and_switches(
        self, services: Database
    ) -> None:
        user = await _seed_user(services)
        await _seed_account(services, 101, owner_id=user.id, environment="SIM", is_active=True)
        await _seed_account(services, 102, owner_id=user.id, environment="SIM", is_active=False)
        await _seed_instance(
            services,
            owner_id=user.id,
            account_id=101,
            environment="SIM",
            status="RUNNING",
        )
        # 减仓意图：切换后必须保留，由 DRAINING 实例继续执行。
        await _seed_pending(
            services,
            instance_id="si-switch",
            owner_id=user.id,
            account_id=101,
            pending_id="sig-pending",
            state="PENDING",
            intent_hint="CLOSE",
        )
        await _seed_protective(services, account_id=101, owner_id=user.id)
        # 开仓意图（含 EXECUTING）：切换时取消/不执行，已发订单不撤。
        await _seed_pending(
            services,
            instance_id="si-switch",
            owner_id=user.id,
            account_id=101,
            pending_id="sig-executing",
            state="EXECUTING",
            contract="rb2605",
            intent_hint="OPEN",
            symbol="hc",
        )

        result = await AccountService().activate(
            102, scope=_user_scope(user), stop_instances=True, actor="tester"
        )
        assert result["changed"] is True
        assert result["draining_instance_ids"] == ["si-switch"]
        # 旧账号仍有 CLOSE PENDING → 交易会话必须 retained（不被 300s 关闭）。
        assert result["retained_previous_ids"] == [101]
        assert await _active_id(services, user.id) == 102

        instance = await _get_instance(services)
        assert instance.status == "DRAINING"
        assert instance.last_error == account_service_module.SWITCH_DRAINING_MESSAGE
        # 不自动重启、不迁移绑定：仍保留最后绑定账号，但状态已转 DRAINING。
        assert instance.account_id == 101
        pending_rows = await _pending(services)
        assert [row.status for row in pending_rows] == ["PENDING", "CANCELLED"]
        # 不迁移旧账号数据：PENDING 快照账号仍是旧账号。
        assert {row.account_id for row in pending_rows} == {101}

        async with services.session() as session:
            actions = list(
                (
                    await session.execute(
                        select(AuditLog.action).where(
                            AuditLog.action.in_(["account.switch", "strategy.draining"])
                        )
                    )
                ).scalars().all()
            )
        assert actions.count("account.switch") == 1
        assert actions.count("strategy.draining") == 1

        # 保护单不因切换取消：旧账号 retained 会话继续负责触发/减仓。
        async with services.session() as session:
            protective_status = (
                await session.execute(
                    select(ProtectiveOrder.status).where(
                        ProtectiveOrder.account_id == 101
                    )
                )
            ).scalar_one()
        assert protective_status == "ARMED"

    async def test_target_already_active_is_idempotent(self, services: Database) -> None:
        user = await _seed_user(services)
        await _seed_account(services, 101, owner_id=user.id, environment="SIM", is_active=True)
        await _seed_instance(
            services,
            owner_id=user.id,
            account_id=101,
            environment="SIM",
            status="RUNNING",
        )
        result = await AccountService().activate(
            101, scope=_user_scope(user), stop_instances=True, actor="tester"
        )
        assert result["changed"] is False
        assert result["draining_instance_ids"] == []
        assert (await _get_instance(services)).status == "RUNNING"


class TestStopCancelsPending:
    async def test_stop_instance_cancels_pending_and_executing(
        self, services: Database
    ) -> None:
        user = await _seed_user(services)
        await _seed_account(services, 101, owner_id=user.id, environment="SIM", is_active=True)
        await _seed_instance(
            services,
            owner_id=user.id,
            account_id=101,
            environment="SIM",
            status="RUNNING",
        )
        await _seed_pending(
            services,
            instance_id="si-switch",
            owner_id=user.id,
            account_id=101,
            pending_id="sig-stop-pending",
            state="PENDING",
        )
        await _seed_pending(
            services,
            instance_id="si-switch",
            owner_id=user.id,
            account_id=101,
            pending_id="sig-stop-executing",
            state="EXECUTING",
            contract="rb2605",
            symbol="hc",
        )
        await strategy_service.stop_instance(
            "si-switch", actor_id=user.id, actor_name=user.username, is_admin=False
        )
        assert (await _get_instance(services)).status == "STOPPED"
        assert [row.status for row in await _pending(services)] == [
            "CANCELLED",
            "CANCELLED",
        ]


class TestRouterContract:
    async def test_activate_returns_409_when_instances_running(
        self, services: Database
    ) -> None:
        from types import SimpleNamespace

        from fastapi import HTTPException

        from futures_trading.trading.router import accounts

        user = await _seed_user(services)
        await _seed_account(services, 101, owner_id=user.id, environment="SIM", is_active=True)
        await _seed_account(services, 102, owner_id=user.id, environment="SIM", is_active=False)
        await _seed_instance(
            services,
            owner_id=user.id,
            account_id=101,
            environment="SIM",
            status="RUNNING",
        )
        current = SimpleNamespace(
            id=user.id, role="user", username=user.username, live_enabled=True
        )
        with pytest.raises(HTTPException) as exc_info:
            await accounts.activate_account(102, current, None)
        assert exc_info.value.status_code == 409
        assert exc_info.value.detail["active_instance_ids"] == ["si-switch"]
        assert "请先停止" in exc_info.value.detail["message"]


class TestSwitchPreflight:
    @pytest.fixture(autouse=True)
    def _no_broker_snapshot(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """默认无柜台快照，避免单测读到开发环境 Redis 中的运行态数据。"""
        _install_broker_snapshots(monkeypatch, {})

    async def test_counts_instances_orders_and_positions_read_only(
        self, services: Database
    ) -> None:
        user = await _seed_user(services)
        await _seed_account(services, 101, owner_id=user.id, environment="SIM", is_active=True)
        await _seed_account(services, 102, owner_id=user.id, environment="SIM", is_active=False)
        await _seed_instance(
            services,
            owner_id=user.id,
            account_id=101,
            environment="SIM",
            status="RUNNING",
        )
        await _seed_pending(
            services,
            instance_id="si-switch",
            owner_id=user.id,
            account_id=101,
            pending_id="sig-preflight",
        )
        await _seed_order(services, account_id=101, suffix="pos", status="FILLED")
        await _seed_order(services, account_id=101, suffix="live-order", status="SUBMITTED")
        await _seed_order(services, account_id=102, suffix="other", status="SUBMITTED")

        result = await AccountService().switch_preflight(
            102, owner_id=user.id, is_admin=False
        )
        assert result["current_account_id"] == 101
        assert result["target_account_id"] == 102
        assert result["active_instances"] == [
            {"instance_id": "si-switch", "status": "RUNNING"}
        ]
        assert result["current_positions_count"] == 1
        assert result["current_orders_count"] == 1
        # 无柜台快照：回退本地投影，但必须显式标注不可用（不能伪装成权威口径）。
        assert result["positions_available"] is False
        assert result["orders_available"] is True

        # 只读：active/实例/PENDING 均不变。
        assert await _active_id(services, user.id) == 101
        assert (await _get_instance(services)).status == "RUNNING"
        assert [row.status for row in await _pending(services)] == ["PENDING"]

    async def test_prefers_broker_positions_over_empty_local_projection(
        self, services: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """F-10：柜台有 2 条持仓、本地无成交时，预检必须报 2 而非 0。"""
        user = await _seed_user(services)
        await _seed_account(services, 101, owner_id=user.id, environment="SIM", is_active=True)
        await _seed_account(services, 102, owner_id=user.id, environment="SIM", is_active=False)
        _install_broker_snapshots(
            monkeypatch,
            {
                101: _broker_payload(
                    {
                        "InstrumentID": "rb2701",
                        "PosiDirection": "2",
                        "Position": "2",
                        "TodayPosition": "2",
                        "YdPosition": "0",
                    },
                    {
                        "InstrumentID": "rb2705",
                        "PosiDirection": "3",
                        "Position": "1",
                        "TodayPosition": "1",
                        "YdPosition": "0",
                    },
                    # 零持仓行不计数。
                    {
                        "InstrumentID": "IF2612",
                        "PosiDirection": "2",
                        "Position": "0",
                        "TodayPosition": "0",
                        "YdPosition": "0",
                    },
                )
            },
        )

        result = await AccountService().switch_preflight(
            102, owner_id=user.id, is_admin=False
        )
        assert result["current_positions_count"] == 2
        assert result["positions_available"] is True

    async def test_falls_back_to_local_projection_when_snapshot_missing(
        self, services: Database
    ) -> None:
        """柜台无快照时回退本地投影计数，但 positions_available 必须为 False。"""
        user = await _seed_user(services)
        await _seed_account(services, 101, owner_id=user.id, environment="SIM", is_active=True)
        await _seed_account(services, 102, owner_id=user.id, environment="SIM", is_active=False)
        await _seed_order(services, account_id=101, suffix="local-pos", status="FILLED")

        result = await AccountService().switch_preflight(
            102, owner_id=user.id, is_admin=False
        )
        assert result["current_positions_count"] == 1
        assert result["positions_available"] is False

    async def test_corrupt_snapshot_is_not_reported_as_zero_available(
        self, services: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """损坏快照不得返回“0 且 available=True”；本地也无仓时为 0 + False。"""
        user = await _seed_user(services)
        await _seed_account(services, 101, owner_id=user.id, environment="SIM", is_active=True)
        await _seed_account(services, 102, owner_id=user.id, environment="SIM", is_active=False)
        _install_broker_snapshots(monkeypatch, {101: "{not-json"})

        result = await AccountService().switch_preflight(
            102, owner_id=user.id, is_admin=False
        )
        assert result["current_positions_count"] == 0
        assert result["positions_available"] is False

    async def test_stale_broker_snapshot_fails_closed(
        self, services: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """G-04B：断线后快照停更（超过 180s）不得当成权威 0 仓。

        预检必须回退本地投影并显式 ``positions_available=False``，为切换
        决策保留“柜台数据不可用”的信号；夹具仅注入 stale 快照内容。
        """
        user = await _seed_user(services)
        await _seed_account(services, 101, owner_id=user.id, environment="SIM", is_active=True)
        await _seed_account(services, 102, owner_id=user.id, environment="SIM", is_active=False)
        await _seed_order(services, account_id=101, suffix="stale-pos", status="FILLED")
        _install_broker_snapshots(
            monkeypatch,
            {
                101: broker_position_payload(
                    [BrokerPositionEvent("rb2701", "LONG", "2", today="2").to_ctp()],
                    checked_at=datetime.now(UTC) - timedelta(seconds=200),
                )
            },
        )

        result = await AccountService().switch_preflight(
            102, owner_id=user.id, is_admin=False
        )
        assert result["current_positions_count"] == 1
        assert result["positions_available"] is False

    async def test_redis_unavailable_falls_back_without_500(
        self, services: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Redis 不可用只让 positions_available=False，不抛 500、不阻断切换。"""
        user = await _seed_user(services)
        await _seed_account(services, 101, owner_id=user.id, environment="SIM", is_active=True)
        await _seed_account(services, 102, owner_id=user.id, environment="SIM", is_active=False)
        _install_broker_snapshots(monkeypatch, {}, broken=True)

        result = await AccountService().switch_preflight(
            102, owner_id=user.id, is_admin=False
        )
        assert result["current_account_id"] == 101
        assert result["target_account_id"] == 102
        assert result["current_positions_count"] == 0
        assert result["positions_available"] is False

    async def test_no_active_account_skips_old_account_counts(
        self, services: Database
    ) -> None:
        user = await _seed_user(services)
        await _seed_account(services, 101, owner_id=user.id, environment="SIM", is_active=False)
        result = await AccountService().switch_preflight(
            101, owner_id=user.id, is_admin=False
        )
        assert result["current_account_id"] is None
        assert result["current_positions_count"] == 0
        assert result["current_orders_count"] == 0


class TestDeleteAccount:
    async def test_delete_active_stops_instance_and_cancels_pending(
        self, services: Database
    ) -> None:
        user = await _seed_user(services)
        await _seed_account(services, 101, owner_id=user.id, environment="SIM", is_active=True)
        await _seed_instance(
            services,
            owner_id=user.id,
            account_id=101,
            environment="SIM",
            status="RUNNING",
        )
        # 已停止的历史实例也绑定了该账号：删除后同样会被 FK SET NULL，审计必须覆盖。
        await _seed_instance(
            services,
            instance_id="si-switch-old",
            owner_id=user.id,
            account_id=101,
            environment="SIM",
            status="STOPPED",
        )
        await _seed_pending(
            services,
            instance_id="si-switch",
            owner_id=user.id,
            account_id=101,
            pending_id="sig-delete",
            state="EXECUTING",
        )

        await AccountService().delete_account(101, scope=_user_scope(user))

        instance = await _get_instance(services)
        assert instance.status == "STOPPED"
        assert instance.last_error == account_service_module.ACCOUNT_DELETED_STOPPED_MESSAGE
        assert instance.account_id is None  # FK ON DELETE SET NULL
        assert [row.status for row in await _pending(services)] == ["CANCELLED"]
        async with services.session() as session:
            assert (
                await session.execute(select(TradeAccount).where(TradeAccount.id == 101))
            ).scalar_one_or_none() is None
            audits = list(
                (
                    await session.execute(
                        select(AuditLog).where(
                            AuditLog.action.in_(
                                ["strategy.stop", "strategy.instance.account_cleared"]
                            )
                        )
                    )
                ).scalars().all()
            )
        stops = [row for row in audits if row.action == "strategy.stop"]
        cleared = [
            row for row in audits if row.action == "strategy.instance.account_cleared"
        ]
        assert len(stops) == 1  # 只停 ACTIVE，不重复处理已停止实例
        assert len(cleared) == 1
        assert sorted(cleared[0].detail["instance_ids"]) == [
            "si-switch",
            "si-switch-old",
        ]
        assert cleared[0].detail["active_instance_ids"] == ["si-switch"]


class TestSwitchCapacityGuard:
    async def test_activate_rejects_when_capacity_exceeded(
        self, services: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        user = await _seed_user(services)
        await _seed_account(services, 101, owner_id=user.id, environment="SIM", is_active=True)
        await _seed_account(services, 102, owner_id=user.id, environment="SIM", is_active=False)
        await _seed_instance(
            services,
            owner_id=user.id,
            account_id=101,
            environment="SIM",
            status="RUNNING",
        )
        snapshot = AccountRuntimeSnapshot(
            active_ids=(101,),
            retained_ids=(101, 201, 202, 203),
            accounts_available=True,
            known_ids=(101, 102, 201, 202, 203),
        )

        class _FakeRegistry:
            async def snapshot(self, **_kwargs):
                return snapshot

        monkeypatch.setattr(
            account_service_module, "AccountRuntimeRegistry", lambda: _FakeRegistry()
        )
        with pytest.raises(AccountCapacityError, match="超过上限"):
            await AccountService().activate(
                102, scope=_user_scope(user), stop_instances=True
            )
        # 事务回滚：active 与实例状态都不变。
        assert await _active_id(services, user.id) == 101
        assert (await _get_instance(services)).status == "RUNNING"

    async def test_activate_rejects_when_runtime_unavailable(
        self, services: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        user = await _seed_user(services)
        await _seed_account(services, 101, owner_id=user.id, environment="SIM", is_active=True)
        await _seed_account(services, 102, owner_id=user.id, environment="SIM", is_active=False)
        snapshot = AccountRuntimeSnapshot(accounts_available=False)

        class _FakeRegistry:
            async def snapshot(self, **_kwargs):
                return snapshot

        monkeypatch.setattr(
            account_service_module, "AccountRuntimeRegistry", lambda: _FakeRegistry()
        )
        with pytest.raises(AccountRuntimeUnavailableError):
            await AccountService().activate(102, scope=_user_scope(user))
        assert await _active_id(services, user.id) == 101

    async def test_router_maps_capacity_and_unknown_to_409_422(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from types import SimpleNamespace

        from fastapi import HTTPException

        from futures_trading.trading.router import accounts

        current = SimpleNamespace(id=1, role="user", username="u", live_enabled=True)

        async def capacity(*_a, **_k):
            raise AccountCapacityError(5, 4)

        monkeypatch.setattr(accounts._service, "activate", capacity)
        with pytest.raises(HTTPException) as exc_info:
            await accounts.activate_account(102, current, None)
        assert exc_info.value.status_code == 409
        assert exc_info.value.detail["blocked_reason"] == "MD_CAPACITY"

        async def unavailable(*_a, **_k):
            raise AccountRuntimeUnavailableError()

        monkeypatch.setattr(accounts._service, "activate", unavailable)
        with pytest.raises(HTTPException) as exc_info:
            await accounts.activate_account(102, current, None)
        assert exc_info.value.status_code == 422
        assert exc_info.value.detail["blocked_reason"] == "UNKNOWN"


class TestPreflightRuntimeUnavailable:
    async def test_unknown_runtime_blocks_capacity_instead_of_underestimating(
        self, services: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        user = await _seed_user(services)
        await _seed_account(services, 101, owner_id=user.id, environment="SIM", is_active=True)
        await _seed_account(services, 102, owner_id=user.id, environment="SIM", is_active=False)
        snapshot = AccountRuntimeSnapshot(accounts_available=False)

        class _FakeRegistry:
            async def snapshot(self, **_kwargs):
                return snapshot

        monkeypatch.setattr(
            account_service_module, "AccountRuntimeRegistry", lambda: _FakeRegistry()
        )
        result = await AccountService().switch_preflight(
            102, owner_id=user.id, is_admin=False
        )
        assert result["blocked_reason"] == "UNKNOWN"
        assert result["capacity_ok"] is False
        assert result["projected_md_sessions"] is None
        assert result["retained_after_switch"] is True


class TestPreflightSnapshotGuard:
    async def test_unusable_broker_snapshot_is_not_reported_as_zero_available(
        self, services: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        user = await _seed_user(services)
        await _seed_account(services, 101, owner_id=user.id, environment="SIM", is_active=True)
        await _seed_account(services, 102, owner_id=user.id, environment="SIM", is_active=False)
        _install_broker_snapshots(
            monkeypatch,
            {
                101: json.dumps(
                    {
                        "account_id": 101,
                        "checked_at": datetime.now(UTC).isoformat(),
                        "ok": False,
                        "positions": [
                            {
                                "InstrumentID": "rb2701",
                                "PosiDirection": "2",
                                "Position": "2",
                            }
                        ],
                    },
                    ensure_ascii=False,
                )
            },
        )

        result = await AccountService().switch_preflight(
            102, owner_id=user.id, is_admin=False
        )

        assert result["positions_available"] is False
        assert result["current_positions_count"] == 0
