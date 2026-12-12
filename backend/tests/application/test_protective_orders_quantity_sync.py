"""保护单：部分平仓后数量单调缩量。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, cast

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from futures_trading.trading.application.risk_protection import (
    create as protective_create,
)
from futures_trading.trading.application.risk_protection import order_service as service
from futures_trading.trading.application.risk_protection import (
    quantity_sync as protective_quantity_sync,
)
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import (
    ProtectiveOrder,
    RiskEvent,
    RollPlan,
)
from tests.application._protective_orders_support import (
    _quantity_audits,
    _quantity_row,
    _seed,
    _seed_fill,
    _seed_quantity_protective,
    _sync_quantities,
)
from tests.application._protective_orders_support import (
    holding as holding,
)
from tests.application._protective_orders_support import (
    protective_db as protective_db,
)

pytestmark = pytest.mark.asyncio

# 持仓均价：rb2701 多头 3100、空头 3150（tick_size=1）。
LONG_AVG = Decimal("3100")
SHORT_AVG = Decimal("3150")


class TestQuantitySync:
    """B-020：部分平仓后保护单数量单调缩量（helper 层）。"""

    @pytest.fixture(autouse=True)
    def _no_quantity_markers(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """默认无成交扩量标记，避免单测依赖真实 Redis；标记用例外层覆盖。"""

        async def _no_marker(_ids: Any) -> dict[str, bool]:
            return {}

        monkeypatch.setattr(protective_quantity_sync, "_read_quantity_expanded_markers", _no_marker)

    async def test_manual_quantity_sync_shrinks_and_keeps_price_status(self, holding: Database) -> None:
        aid, _bid, ca, _cb = await _seed(holding)
        pid = await _seed_quantity_protective(holding, aid, ca, protective_id="po-sync-manual", quantity="2")

        result = await _sync_quantities(holding, ca, {("rb2701", "LONG"): Decimal("1")})

        assert [item["protective_id"] for item in result["updated"]] == [pid]
        row = await _quantity_row(holding, pid)
        assert row.quantity == Decimal("1")
        assert row.trigger_price == Decimal("3000")
        assert row.status == "ARMED"

    async def test_quantity_sync_never_increases(self, holding: Database) -> None:
        aid, _bid, ca, _cb = await _seed(holding)
        pid = await _seed_quantity_protective(holding, aid, ca, protective_id="po-sync-no-increase", quantity="2")

        result = await _sync_quantities(holding, ca, {("rb2701", "LONG"): Decimal("5")})

        assert result["updated"] == []
        assert (await _quantity_row(holding, pid)).quantity == Decimal("2")
        assert await _quantity_audits(holding) == []

    async def test_quantity_sync_skips_rows_within_new_order_grace(self, holding: Database) -> None:
        """刚创建（created_at=now）的 ARMED 不得被旧快照缩量（B-020 P1）。"""
        aid, _bid, ca, _cb = await _seed(holding)
        pid = await _seed_quantity_protective(
            holding,
            aid,
            ca,
            protective_id="po-sync-grace",
            quantity="3",
            created_at=datetime.now(UTC),
        )

        result = await _sync_quantities(holding, ca, {("rb2701", "LONG"): Decimal("1")})

        assert result["updated"] == []
        assert [item["protective_id"] for item in result["skipped"]] == [pid]
        assert result["skipped"][0]["reason"] == service.QUANTITY_SYNC_SKIP_NEW_ORDER_GRACE
        assert (await _quantity_row(holding, pid)).quantity == Decimal("3")
        assert await _quantity_audits(holding) == []

    async def test_quantity_sync_shrinks_after_created_at_grace_expired(self, holding: Database) -> None:
        """标记不存在且 created_at 已超宽限 → 正常缩到剩余持仓。"""
        aid, _bid, ca, _cb = await _seed(holding)
        expired = datetime.now(UTC) - timedelta(seconds=service.PROTECTIVE_FLAT_SWEEP_MIN_AGE_SECONDS + 60)
        pid = await _seed_quantity_protective(
            holding,
            aid,
            ca,
            protective_id="po-sync-grace-expired",
            quantity="3",
            created_at=expired,
            updated_at=expired,
        )

        result = await _sync_quantities(holding, ca, {("rb2701", "LONG"): Decimal("1")})

        assert [item["protective_id"] for item in result["updated"]] == [pid]
        assert (await _quantity_row(holding, pid)).quantity == Decimal("1")

    async def test_quantity_sync_grace_covers_new_created_at(self, holding: Database) -> None:
        """刚创建（created_at=now）即使 updated_at 旧也不缩。"""
        aid, _bid, ca, _cb = await _seed(holding)
        old = datetime(2026, 11, 9, tzinfo=UTC)
        pid = await _seed_quantity_protective(
            holding,
            aid,
            ca,
            protective_id="po-sync-grace-created",
            quantity="3",
            created_at=datetime.now(UTC),
            updated_at=old,
        )

        result = await _sync_quantities(holding, ca, {("rb2701", "LONG"): Decimal("1")})

        assert result["updated"] == []
        assert [item["protective_id"] for item in result["skipped"]] == [pid]
        assert (await _quantity_row(holding, pid)).quantity == Decimal("3")

    async def test_quantity_sync_ignores_updated_at_refresh_without_marker(self, holding: Database) -> None:
        """trailing/策略高频改价刷新 updated_at 但无扩量标记 → 仍正常缩量。"""
        aid, _bid, ca, _cb = await _seed(holding)
        old = datetime(2026, 11, 9, tzinfo=UTC)
        pid = await _seed_quantity_protective(
            holding,
            aid,
            ca,
            protective_id="po-sync-updated-no-marker",
            quantity="3",
            created_at=old,
            updated_at=datetime.now(UTC),
        )

        result = await _sync_quantities(holding, ca, {("rb2701", "LONG"): Decimal("1")})

        assert [item["protective_id"] for item in result["updated"]] == [pid]
        assert (await _quantity_row(holding, pid)).quantity == Decimal("1")

    async def test_quantity_sync_skips_row_with_quantity_expanded_marker(
        self, holding: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """成交扩量写下的标记未过期 → 不缩（即使 created_at 已超宽限）。"""

        async def _marked(ids: Any) -> dict[str, bool]:
            return {pid: True for pid in ids}

        monkeypatch.setattr(protective_quantity_sync, "_read_quantity_expanded_markers", _marked)
        aid, _bid, ca, _cb = await _seed(holding)
        old = datetime(2026, 11, 9, tzinfo=UTC)
        pid = await _seed_quantity_protective(
            holding,
            aid,
            ca,
            protective_id="po-sync-marker-present",
            quantity="3",
            created_at=old,
        )

        result = await _sync_quantities(holding, ca, {("rb2701", "LONG"): Decimal("1")})

        assert result["updated"] == []
        assert [item["protective_id"] for item in result["skipped"]] == [pid]
        assert result["skipped"][0]["reason"] == service.QUANTITY_SYNC_SKIP_NEW_ORDER_GRACE
        assert (await _quantity_row(holding, pid)).quantity == Decimal("3")

    async def test_quantity_sync_shrinks_when_marker_expired(
        self, holding: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """标记已过期（读取为 False）+ created_at 超宽限 → 正常缩量。"""

        async def _expired(ids: Any) -> dict[str, bool]:
            return {pid: False for pid in ids}

        monkeypatch.setattr(protective_quantity_sync, "_read_quantity_expanded_markers", _expired)
        aid, _bid, ca, _cb = await _seed(holding)
        old = datetime(2026, 11, 9, tzinfo=UTC)
        pid = await _seed_quantity_protective(
            holding,
            aid,
            ca,
            protective_id="po-sync-marker-expired",
            quantity="3",
            created_at=old,
        )

        result = await _sync_quantities(holding, ca, {("rb2701", "LONG"): Decimal("1")})

        assert [item["protective_id"] for item in result["updated"]] == [pid]
        assert (await _quantity_row(holding, pid)).quantity == Decimal("1")

    async def test_quantity_sync_marker_read_failure_is_fail_closed(
        self, holding: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """标记 Redis 异常 → fail-closed 不缩，写限频风险事件。"""

        async def _broken(_ids: Any) -> None:
            return None

        monkeypatch.setattr(protective_quantity_sync, "_read_quantity_expanded_markers", _broken)
        aid, _bid, ca, _cb = await _seed(holding)
        old = datetime(2026, 11, 9, tzinfo=UTC)
        pid = await _seed_quantity_protective(
            holding,
            aid,
            ca,
            protective_id="po-sync-marker-broken",
            quantity="3",
            created_at=old,
        )

        result = await _sync_quantities(holding, ca, {("rb2701", "LONG"): Decimal("1")})

        assert result["updated"] == []
        assert result["deferred"][0]["reason"] == service.QUANTITY_SYNC_DEFERRED_MARKER_UNAVAILABLE
        assert (await _quantity_row(holding, pid)).quantity == Decimal("3")
        async with holding.session() as session:
            rules = (
                (
                    await session.execute(
                        select(RiskEvent.rule).where(RiskEvent.rule == service.PROTECTIVE_QUANTITY_SYNC_RULE)
                    )
                )
                .scalars()
                .all()
            )
        assert rules == [service.PROTECTIVE_QUANTITY_SYNC_RULE]

    async def test_upsert_bracket_marks_only_quantity_expansion(
        self, holding: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """成交扩量写标记；新建成/缩量/同量改价不写。"""
        aid, _bid, ca, _cb = await _seed(holding)
        marked: list[str] = []

        async def _record(protective_id: str) -> None:
            marked.append(protective_id)

        monkeypatch.setattr(protective_create, "_mark_quantity_expanded", _record)
        async with holding.session() as session:
            order_id = await _seed_fill(session, ca, "rb2701", "LONG", "3100", tag="marker")

        async def _upsert(quantity: str) -> None:
            await service.upsert_bracket_from_fill(
                parent_order_id=order_id,
                account_id=ca,
                instance_id=None,
                contract="rb2701",
                symbol="rb",
                direction="LONG",
                quantity=Decimal(quantity),
                stop_loss_price=Decimal("3000"),
                take_profit_price=None,
            )

        await _upsert("2")  # 新建 ARMED，不写标记
        async with holding.session() as session:
            row = (
                await session.execute(
                    select(ProtectiveOrder).where(
                        ProtectiveOrder.parent_order_id == order_id,
                        ProtectiveOrder.kind == "STOP_LOSS",
                    )
                )
            ).scalar_one()
            pid = row.protective_id
        await _upsert("3")  # 扩量 → 写标记
        await _upsert("1")  # 缩量 → 不写
        await _upsert("1")  # 同量改价 → 不写

        assert marked == [pid]

    async def test_quantity_sync_missing_timestamp_is_fail_closed(self, holding: Database) -> None:
        """时间戳缺失时 fail-closed 跳过，不写数量/审计。"""
        aid, _bid, ca, _cb = await _seed(holding)
        row = ProtectiveOrder(
            protective_id="po-sync-no-time",
            owner_id=aid,
            account_id=ca,
            contract="rb2701",
            symbol="rb",
            position_direction="LONG",
            kind="STOP_LOSS",
            trigger_price=Decimal("3000"),
            trigger_when="LTE",
            quantity=Decimal("3"),
            status="ARMED",
            created_by="manual",
            created_at=None,
            updated_at=None,
        )

        class _Result:
            def __init__(self, rows: list[Any]) -> None:
                self._rows = rows

            def scalars(self) -> _Result:
                return self

            def all(self) -> list[Any]:
                return self._rows

        class _FakeSession:
            def __init__(self) -> None:
                self.calls = 0
                self.added: list[Any] = []

            async def execute(self, _stmt: Any) -> _Result:
                self.calls += 1
                if self.calls == 1:
                    return _Result([row])
                return _Result([])

            def add(self, obj: Any) -> None:
                self.added.append(obj)

            async def flush(self) -> None:
                return None

        session = _FakeSession()
        now = datetime.now(UTC)
        result = await service.sync_armed_protective_quantities(
            cast(AsyncSession, session),
            account_id=ca,
            scope_totals={("rb2701", "LONG"): Decimal("1")},
            source=service.AUTO_CANCEL_SOURCE_FILL_SNAPSHOT,
            now=now,
            snapshot_at=now,
        )

        assert result["updated"] == []
        assert result["skipped"][0]["reason"] == service.QUANTITY_SYNC_SKIP_NEW_ORDER_GRACE
        assert session.added == []

    async def test_quantity_sync_oco_legs_share_min(self, holding: Database) -> None:
        aid, _bid, ca, _cb = await _seed(holding)
        stop = await _seed_quantity_protective(
            holding,
            aid,
            ca,
            protective_id="po-sync-oco-stop",
            quantity="3",
            kind="STOP_LOSS",
            oco_group="oco-sync",
            trigger_price="3000",
        )
        take = await _seed_quantity_protective(
            holding,
            aid,
            ca,
            protective_id="po-sync-oco-take",
            quantity="3",
            kind="TAKE_PROFIT",
            oco_group="oco-sync",
            trigger_price="3200",
        )

        result = await _sync_quantities(holding, ca, {("rb2701", "LONG"): Decimal("2")})

        assert {item["protective_id"] for item in result["updated"]} == {stop, take}
        assert (await _quantity_row(holding, stop)).quantity == Decimal("2")
        assert (await _quantity_row(holding, take)).quantity == Decimal("2")
        assert len(await _quantity_audits(holding)) == 2

    async def test_quantity_sync_skips_oco_group_with_non_armed_leg(self, holding: Database) -> None:
        aid, _bid, ca, _cb = await _seed(holding)
        armed = await _seed_quantity_protective(
            holding,
            aid,
            ca,
            protective_id="po-sync-oco-armed",
            quantity="2",
            oco_group="oco-half",
        )
        await _seed_quantity_protective(
            holding,
            aid,
            ca,
            protective_id="po-sync-oco-filled",
            quantity="2",
            oco_group="oco-half",
            status="FILLED",
        )

        result = await _sync_quantities(holding, ca, {("rb2701", "LONG"): Decimal("1")})

        assert result["updated"] == []
        assert (await _quantity_row(holding, armed)).quantity == Decimal("2")
        assert result["skipped"][0]["reason"] == service.QUANTITY_SYNC_SKIP_OCO_NOT_ARMED
        assert await _quantity_audits(holding) == []

    async def test_quantity_sync_skips_roll_in_progress(self, holding: Database) -> None:
        aid, _bid, ca, _cb = await _seed(holding)
        async with holding.session() as session:
            session.add(
                RollPlan(
                    plan_id="rp-sync-active",
                    owner_id=aid,
                    account_id=ca,
                    symbol="rb",
                    old_contract="rb2701",
                    new_contract="rb2705",
                    direction="LONG",
                    trigger_source="manual",
                    status="WAITING_EXEC_BAR",
                    ownership_kind="MANUAL",
                    planned_qty=Decimal("0"),
                )
            )
        pid = await _seed_quantity_protective(holding, aid, ca, protective_id="po-sync-roll", quantity="2")

        result = await _sync_quantities(holding, ca, {("rb2701", "LONG"): Decimal("1")})

        assert result["updated"] == []
        assert result["skipped"][0]["reason"] == service.AUTO_CANCEL_SKIP_ROLL_IN_PROGRESS
        assert (await _quantity_row(holding, pid)).quantity == Decimal("2")
        assert await _quantity_audits(holding) == []

    async def test_quantity_sync_skips_all_roll_rows_when_requested(self, holding: Database) -> None:
        aid, _bid, ca, _cb = await _seed(holding)
        pid = await _seed_quantity_protective(
            holding,
            aid,
            ca,
            protective_id="po-sync-roll-row",
            quantity="2",
            roll_plan_id="rp-terminal-row",
        )

        result = await _sync_quantities(
            holding,
            ca,
            {("rb2701", "LONG"): Decimal("1")},
            skip_all_roll_rows=True,
        )

        assert result["updated"] == []
        assert result["skipped"][0]["reason"] == service.AUTO_CANCEL_SKIP_ROLL_ROW
        assert (await _quantity_row(holding, pid)).quantity == Decimal("2")

    async def test_quantity_sync_is_idempotent(self, holding: Database) -> None:
        aid, _bid, ca, _cb = await _seed(holding)
        await _seed_quantity_protective(holding, aid, ca, protective_id="po-sync-idem", quantity="3")
        scope = {("rb2701", "LONG"): Decimal("2")}

        first = await _sync_quantities(holding, ca, scope)
        second = await _sync_quantities(holding, ca, scope)

        assert [item["after_quantity"] for item in first["updated"]] == ["2"]
        assert second["updated"] == []
        assert len(await _quantity_audits(holding)) == 1

    async def test_quantity_sync_zero_scope_does_not_write_zero(self, holding: Database) -> None:
        aid, _bid, ca, _cb = await _seed(holding)
        pid = await _seed_quantity_protective(holding, aid, ca, protective_id="po-sync-flat", quantity="2")

        result = await _sync_quantities(holding, ca, {("rb2701", "LONG"): Decimal("0")})

        assert result["updated"] == []
        assert result["skipped"][0]["reason"] == service.QUANTITY_SYNC_SKIP_FLAT
        assert (await _quantity_row(holding, pid)).quantity == Decimal("2")
        assert await _quantity_audits(holding) == []

    async def test_quantity_sync_audit_has_required_fields(self, holding: Database) -> None:
        aid, _bid, ca, _cb = await _seed(holding)
        await _seed_quantity_protective(holding, aid, ca, protective_id="po-sync-audit", quantity="2")

        await _sync_quantities(holding, ca, {("rb2701", "LONG"): Decimal("1")})

        audits = await _quantity_audits(holding)
        assert len(audits) == 1
        detail = audits[0]
        assert detail["account_id"] == ca
        assert detail["contract"] == "rb2701"
        assert detail["position_direction"] == "LONG"
        assert detail["kind"] == "STOP_LOSS"
        assert detail["protective_id"] == "po-sync-audit"
        assert detail["oco_group"] is None
        assert detail["before_quantity"] == "2"
        assert detail["after_quantity"] == "1"
        assert detail["scope_quantity"] == "1"
        assert detail["source"] == service.AUTO_CANCEL_SOURCE_FILL_SNAPSHOT
        assert detail["snapshot_at"]
        assert detail["deferred_reason"] is None

    async def test_quantity_sync_missing_scope_is_fail_closed(self, holding: Database) -> None:
        aid, _bid, ca, _cb = await _seed(holding)
        pid = await _seed_quantity_protective(holding, aid, ca, protective_id="po-sync-missing", quantity="2")

        result = await _sync_quantities(holding, ca, {})

        assert result["updated"] == []
        assert result["deferred"][0]["reason"] == (service.QUANTITY_SYNC_DEFERRED_SCOPE_UNAVAILABLE)
        assert (await _quantity_row(holding, pid)).quantity == Decimal("2")
        async with holding.session() as session:
            rules = (
                (
                    await session.execute(
                        select(RiskEvent.rule).where(RiskEvent.rule == service.PROTECTIVE_QUANTITY_SYNC_RULE)
                    )
                )
                .scalars()
                .all()
            )
        assert rules == [service.PROTECTIVE_QUANTITY_SYNC_RULE]

    async def test_quantity_sync_uses_instance_total_for_strategy_rows(self, holding: Database) -> None:
        aid, _bid, ca, _cb = await _seed(holding)
        pid = await _seed_quantity_protective(
            holding,
            aid,
            ca,
            protective_id="po-sync-instance",
            quantity="2",
            instance_id="inst-sync",
        )

        result = await _sync_quantities(
            holding,
            ca,
            {("rb2701", "LONG"): Decimal("5")},
            instance_totals={("inst-sync", "rb2701", "LONG"): Decimal("1")},
        )

        assert [item["protective_id"] for item in result["updated"]] == [pid]
        assert (await _quantity_row(holding, pid)).quantity == Decimal("1")

    async def test_quantity_sync_instance_zero_does_not_write_zero(self, holding: Database) -> None:
        """策略实例持仓为 0：缩量 helper 不写 0，交由 flat sweep 撤销。"""
        aid, _bid, ca, _cb = await _seed(holding)
        pid = await _seed_quantity_protective(
            holding,
            aid,
            ca,
            protective_id="po-sync-instance-flat",
            quantity="2",
            instance_id="inst-flat",
        )

        result = await _sync_quantities(
            holding,
            ca,
            {("rb2701", "LONG"): Decimal("5")},
            instance_totals={("inst-flat", "rb2701", "LONG"): Decimal("0")},
        )

        assert result["updated"] == []
        assert result["skipped"][0]["reason"] == service.QUANTITY_SYNC_SKIP_FLAT
        assert (await _quantity_row(holding, pid)).quantity == Decimal("2")
        assert await _quantity_audits(holding) == []

    async def test_quantity_sync_instance_resolver_failure_is_fail_closed(self, holding: Database) -> None:
        aid, _bid, ca, _cb = await _seed(holding)
        pid = await _seed_quantity_protective(
            holding,
            aid,
            ca,
            protective_id="po-sync-instance-error",
            quantity="2",
            instance_id="inst-error",
        )

        async def _explode(_instance_id: str, _contract: str, _direction: str) -> Decimal | None:
            raise RuntimeError("trades projection unavailable")

        result = await _sync_quantities(
            holding,
            ca,
            {("rb2701", "LONG"): Decimal("5")},
            resolve_instance_total=_explode,
        )

        assert result["updated"] == []
        assert result["deferred"][0]["reason"] == (service.QUANTITY_SYNC_DEFERRED_INSTANCE_UNAVAILABLE)
        assert (await _quantity_row(holding, pid)).quantity == Decimal("2")
        async with holding.session() as session:
            rules = (
                (
                    await session.execute(
                        select(RiskEvent.rule).where(RiskEvent.rule == service.PROTECTIVE_QUANTITY_SYNC_RULE)
                    )
                )
                .scalars()
                .all()
            )
        assert rules == [service.PROTECTIVE_QUANTITY_SYNC_RULE]

    async def test_quantity_sync_locks_target_rows(self, holding: Database) -> None:
        aid, _bid, ca, _cb = await _seed(holding)
        await _seed_quantity_protective(holding, aid, ca, protective_id="po-sync-lock", quantity="2")
        statements: list[str] = []

        class _RecordingSession:
            def __init__(self, real: Any) -> None:
                self._real = real

            async def execute(self, stmt: Any) -> Any:
                statements.append(str(stmt))
                return await self._real.execute(stmt)

            def add(self, obj: Any) -> None:
                self._real.add(obj)

            async def flush(self) -> None:
                await self._real.flush()

        now = datetime.now(UTC)
        async with holding.session() as session:
            await service.sync_armed_protective_quantities(
                cast(AsyncSession, _RecordingSession(session)),
                account_id=ca,
                scope_totals={("rb2701", "LONG"): Decimal("1")},
                source=service.AUTO_CANCEL_SOURCE_FILL_SNAPSHOT,
                now=now,
                snapshot_at=now,
            )

        assert any("FOR UPDATE" in stmt for stmt in statements)
