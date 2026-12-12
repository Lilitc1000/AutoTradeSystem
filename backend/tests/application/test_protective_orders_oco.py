"""OCO 组改价：事务原子性、归属、价格校验、审计。

契约 §8.1.6：
- 同一 DB 事务更新组内全部 ARMED 的 STOP_LOSS/TAKE_PROFIT 腿；
- 任一腿非 ARMED → 409 ``OCO_NOT_EDITABLE``（两腿都不变）；
- 组不存在/越权 → 404；价格校验同单腿；审计 ``protective.oco.update``。
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select

from futures_trading.common.security import hash_password
from futures_trading.trading.application.risk_protection import order_service as service
from futures_trading.trading.application.risk_protection import query as protective_query
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import (
    AuditLog,
    Order,
    ProtectiveOrder,
    Trade,
    TradeAccount,
    WebUser,
)
from tests.support.protective import patch_protective_database

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def oco_db(db: Database, monkeypatch: pytest.MonkeyPatch) -> Database:
    patch_protective_database(monkeypatch, db)

    async def _snapshot(_account_id: int) -> tuple[list[dict[str, Any]], str, str]:
        return [{"InstrumentID": "rb2701", "PosiDirection": "2", "Position": "2"}], service.SNAPSHOT_OK, ""

    monkeypatch.setattr(protective_query, "_broker_position_snapshot", _snapshot)
    return db


async def _seed(db: Database) -> tuple[int, int, int]:
    """两个用户；A 账户有 rb2701 多头持仓（均价 3100）+ 一组 OCO 两腿。"""
    async with db.session() as session:
        a = WebUser(username="oco-a", password_hash=hash_password("password8"), role="user")
        b = WebUser(username="oco-b", password_hash=hash_password("password8"), role="user")
        session.add_all([a, b])
        await session.flush()
        account = TradeAccount(
            owner_id=a.id,
            name="oco-A",
            broker_id="9999",
            user_id="oco-a",
            encrypted_password="x",
            app_id="",
            encrypted_auth_code="",
            md_front="tcp://a",
            trade_front="tcp://a",
        )
        session.add(account)
        await session.flush()
        order = Order(
            order_id="oco-open",
            idempotency_key="oco-open",
            account_id=account.id,
            instance_id="manual",
            contract="rb2701",
            symbol="rb",
            direction="LONG",
            offset="OPEN",
            quantity=Decimal("2"),
            price_type="LIMIT",
            limit_price=Decimal("3100"),
            status="FILLED",
            filled_quantity=Decimal("2"),
        )
        session.add(order)
        await session.flush()
        session.add(
            Trade(
                order_pk=order.id,
                account_id=account.id,
                quantity=Decimal("2"),
                price=Decimal("3100"),
                trade_id="OCO-T1",
                ts=datetime(2026, 11, 9, tzinfo=UTC),
            )
        )
        session.add_all(
            [
                ProtectiveOrder(
                    protective_id="po-oco-stop",
                    owner_id=a.id,
                    account_id=account.id,
                    contract="rb2701",
                    symbol="rb",
                    position_direction="LONG",
                    kind="STOP_LOSS",
                    trigger_price=Decimal("3000"),
                    trigger_when="LTE",
                    quantity=Decimal("2"),
                    trailing_mode="NONE",
                    oco_group="oco-g1",
                    status="ARMED",
                ),
                ProtectiveOrder(
                    protective_id="po-oco-take",
                    owner_id=a.id,
                    account_id=account.id,
                    contract="rb2701",
                    symbol="rb",
                    position_direction="LONG",
                    kind="TAKE_PROFIT",
                    trigger_price=Decimal("3200"),
                    trigger_when="GTE",
                    quantity=Decimal("2"),
                    trailing_mode="NONE",
                    oco_group="oco-g1",
                    status="ARMED",
                ),
            ]
        )
        await session.flush()
        return a.id, b.id, account.id


async def _prices(db: Database, group: str = "oco-g1") -> dict[str, Decimal]:
    async with db.session() as session:
        rows = (
            (await session.execute(select(ProtectiveOrder).where(ProtectiveOrder.oco_group == group))).scalars().all()
        )
        return {row.kind: row.trigger_price for row in rows}


class TestOcoUpdate:
    async def test_updates_all_armed_legs_and_audits(self, oco_db: Database) -> None:
        aid, _bid, _account_id = await _seed(oco_db)
        result = await service.update_oco_group(
            "oco-g1",
            owner_id=aid,
            stop_loss_price=Decimal("3010"),
            take_profit_price=Decimal("3190"),
            actor="oco-a",
        )
        assert result["oco_group"] == "oco-g1"
        assert len(result["updated"]) == 2
        assert len(result["legs"]) == 2
        assert await _prices(oco_db) == {
            "STOP_LOSS": Decimal("3010"),
            "TAKE_PROFIT": Decimal("3190"),
        }
        async with oco_db.session() as session:
            actions = (await session.execute(select(AuditLog.action))).scalars().all()
        assert "protective.oco.update" in actions

    async def test_non_armed_leg_rolls_back_both(self, oco_db: Database) -> None:
        aid, _bid, _account_id = await _seed(oco_db)
        async with oco_db.session() as session:
            take = (
                await session.execute(select(ProtectiveOrder).where(ProtectiveOrder.protective_id == "po-oco-take"))
            ).scalar_one()
            take.status = "CANCELLED"
        with pytest.raises(service.ProtectiveError) as exc:
            await service.update_oco_group(
                "oco-g1",
                owner_id=aid,
                stop_loss_price=Decimal("3010"),
                take_profit_price=Decimal("3190"),
            )
        assert exc.value.status_code == 409
        assert exc.value.code == "OCO_NOT_EDITABLE"
        assert await _prices(oco_db) == {
            "STOP_LOSS": Decimal("3000"),
            "TAKE_PROFIT": Decimal("3200"),
        }

    async def test_unaligned_price_rolls_back_both(self, oco_db: Database) -> None:
        aid, _bid, _account_id = await _seed(oco_db)
        with pytest.raises(service.ProtectiveError) as exc:
            await service.update_oco_group(
                "oco-g1",
                owner_id=aid,
                stop_loss_price=Decimal("3010"),
                take_profit_price=Decimal("3190.5"),
            )
        assert exc.value.code == "PRICE_NOT_ALIGNED_TICK"
        assert await _prices(oco_db) == {
            "STOP_LOSS": Decimal("3000"),
            "TAKE_PROFIT": Decimal("3200"),
        }

    async def test_out_of_range_rolls_back_both(self, oco_db: Database) -> None:
        aid, _bid, _account_id = await _seed(oco_db)
        with pytest.raises(service.ProtectiveError) as exc:
            await service.update_oco_group("oco-g1", owner_id=aid, stop_loss_price=Decimal("3110"))
        assert exc.value.code == "TRIGGER_PRICE_OUT_OF_RANGE"
        assert await _prices(oco_db) == {
            "STOP_LOSS": Decimal("3000"),
            "TAKE_PROFIT": Decimal("3200"),
        }

    async def test_no_change_is_422(self, oco_db: Database) -> None:
        aid, _bid, _account_id = await _seed(oco_db)
        with pytest.raises(service.ProtectiveError) as exc:
            await service.update_oco_group("oco-g1", owner_id=aid, stop_loss_price=Decimal("3000"))
        assert exc.value.code == "OCO_NO_CHANGE"

    async def test_empty_payload_is_422(self, oco_db: Database) -> None:
        aid, _bid, _account_id = await _seed(oco_db)
        with pytest.raises(service.ProtectiveError) as exc:
            await service.update_oco_group("oco-g1", owner_id=aid)
        assert exc.value.code == "OCO_NO_CHANGE"

    async def test_missing_leg_is_422(self, oco_db: Database) -> None:
        aid, _bid, _account_id = await _seed(oco_db)
        async with oco_db.session() as session:
            only_stop = ProtectiveOrder(
                protective_id="po-only-stop",
                owner_id=aid,
                account_id=_account_id,
                contract="rb2701",
                symbol="rb",
                position_direction="LONG",
                kind="STOP_LOSS",
                trigger_price=Decimal("3000"),
                trigger_when="LTE",
                quantity=Decimal("1"),
                trailing_mode="NONE",
                oco_group="oco-solo",
                status="ARMED",
            )
            session.add(only_stop)
        with pytest.raises(service.ProtectiveError) as exc:
            await service.update_oco_group("oco-solo", owner_id=aid, take_profit_price=Decimal("3200"))
        assert exc.value.code == "OCO_LEG_MISSING"

    async def test_missing_group_is_404(self, oco_db: Database) -> None:
        aid, _bid, _account_id = await _seed(oco_db)
        with pytest.raises(service.ProtectiveError) as exc:
            await service.update_oco_group("nope", owner_id=aid, stop_loss_price=Decimal("3010"))
        assert exc.value.status_code == 404
        assert exc.value.code == "OCO_NOT_FOUND"

    async def test_other_owner_is_404(self, oco_db: Database) -> None:
        _aid, bid, _account_id = await _seed(oco_db)
        with pytest.raises(service.ProtectiveError) as exc:
            await service.update_oco_group("oco-g1", owner_id=bid, stop_loss_price=Decimal("3010"))
        assert exc.value.status_code == 404
        assert exc.value.code == "OCO_NOT_FOUND"
        assert await _prices(oco_db) == {
            "STOP_LOSS": Decimal("3000"),
            "TAKE_PROFIT": Decimal("3200"),
        }

    async def test_strategy_managed_leg_rejects_whole_group(self, oco_db: Database) -> None:
        """C09：混合组（任一脚策略维护）整组 409，两腿都不变、无审计。"""
        aid, _bid, _account_id = await _seed(oco_db)
        async with oco_db.session() as session:
            take = (
                await session.execute(select(ProtectiveOrder).where(ProtectiveOrder.protective_id == "po-oco-take"))
            ).scalar_one()
            take.instance_id = "strat-oco"
        with pytest.raises(service.ProtectiveError) as exc:
            await service.update_oco_group(
                "oco-g1",
                owner_id=aid,
                stop_loss_price=Decimal("3010"),
                take_profit_price=Decimal("3190"),
                actor="oco-a",
            )
        assert exc.value.status_code == 409
        assert exc.value.code == "PROTECTIVE_STRATEGY_MANAGED"
        assert exc.value.context == {
            "instance_ids": ["strat-oco"],
            "oco_group": "oco-g1",
        }
        assert await _prices(oco_db) == {
            "STOP_LOSS": Decimal("3000"),
            "TAKE_PROFIT": Decimal("3200"),
        }
        async with oco_db.session() as session:
            actions = (await session.execute(select(AuditLog.action))).scalars().all()
        assert "protective.oco.update" not in actions

        # 不存在布尔放行旁路：即使内部调用也不能整组改策略腿。
        with pytest.raises(TypeError):
            await service.update_oco_group(
                "oco-g1",
                owner_id=aid,
                stop_loss_price=Decimal("3010"),
                take_profit_price=Decimal("3190"),
                allow_strategy_managed=True,
            )

    async def test_legacy_trailing_leg_is_readonly(self, oco_db: Database) -> None:
        aid, _bid, account_id = await _seed(oco_db)
        async with oco_db.session() as session:
            stop = (
                await session.execute(select(ProtectiveOrder).where(ProtectiveOrder.protective_id == "po-oco-stop"))
            ).scalar_one()
            stop.trailing_mode = "TICKS"
            stop.trail_distance = Decimal("10")
        with pytest.raises(service.ProtectiveError) as exc:
            await service.update_oco_group("oco-g1", owner_id=aid, stop_loss_price=Decimal("3010"))
        assert exc.value.code == "TRAILING_LEGACY_READONLY"
        assert account_id > 0
