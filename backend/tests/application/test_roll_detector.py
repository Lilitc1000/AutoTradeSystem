"""换月检测：事件源、去重/去抖、账号评估与归属勾稽。

只读检测不落库；计划/审计/风险由 ``test_roll_service.py`` 覆盖。
真实 PG（db fixture）+ Redis/行情读取全部注入 fake，不触网、不发单。
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from futures_trading.common.order_contract import Direction
from futures_trading.common.security import hash_password
from futures_trading.common.types import Quantity
from futures_trading.trading.application.account.runtime import AccountRuntimeSnapshot
from futures_trading.trading.application.execution import lock_guard
from futures_trading.trading.application.execution.broker_position_snapshot import (
    SNAPSHOT_STALE,
    BrokerPositionSnapshot,
    _position_avg_price,
)
from futures_trading.trading.application.execution.lock_guard import SNAPSHOT_OK
from futures_trading.trading.application.execution.projections import DerivedPosition
from futures_trading.trading.application.roll import (
    BLOCK_LOCAL_TOTAL_EXCEEDS_BROKER,
    BLOCK_OWNERSHIP_INCONSISTENT,
    BLOCK_PROTECTIVE_OWNERSHIP_UNMATCHED,
    OBS_DISABLED,
    OBS_EVENT_CONFLICT,
    OBS_EVENT_UNVERIFIED,
    OBS_MAIN_CONTRACT_MISMATCH,
    OBS_MAIN_CONTRACT_UNAVAILABLE,
    OBS_MULTI_DIRECTION,
    OBS_NO_POSITION,
    OBS_RETAINED,
    OBS_SNAPSHOT_UNAVAILABLE,
    RollCandidate,
    contract_is_valid,
    detect,
    detector,
    load_validated_events,
)
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import (
    Order,
    ProtectiveOrder,
    StrategyPositionOwnership,
    Trade,
    TradeAccount,
    WebUser,
)

pytestmark = pytest.mark.asyncio

DAY = date(2026, 11, 20)
EVENT_TS = "2026-11-20T09:00:00"


async def _quote_not_ready(*_args: Any) -> bool:
    return False


async def _cap_not_configured(
    _instance_id: str | None, _symbol: str, _price: Decimal | None
) -> tuple[Quantity | None, str]:
    return None, "NOT_CONFIGURED"


def _main_contract_rb2705(_symbol: str) -> str:
    return "rb2705"


@pytest.fixture
async def roll_db(db: Database, monkeypatch: pytest.MonkeyPatch) -> Database:
    monkeypatch.setattr(detector, "database", db)
    monkeypatch.setattr(detector, "_quote_ready_provider", _quote_not_ready)
    monkeypatch.setattr(detector, "_position_cap", _cap_not_configured)
    monkeypatch.setattr(detector, "_main_contract_provider", _main_contract_rb2705)
    return db


async def _seed_account(
    db: Database,
    *,
    username: str,
    active: bool = True,
    owner_status: str = "active",
) -> tuple[int, int]:
    async with db.session() as session:
        user = WebUser(
            username=username,
            password_hash=hash_password("password8"),
            role="user",
            status=owner_status,
        )
        session.add(user)
        await session.flush()
        account = TradeAccount(
            owner_id=user.id,
            name=username,
            broker_id="9999",
            user_id=username,
            encrypted_password="x",
            app_id="",
            encrypted_auth_code="",
            md_front="tcp://x",
            trade_front="tcp://x",
            is_active=active,
            environment="SIM",
        )
        session.add(account)
        await session.flush()
        return int(user.id), int(account.id)


def _fake_runtime(
    monkeypatch: pytest.MonkeyPatch,
    *,
    active: tuple[int, ...],
    retained: tuple[int, ...] = (),
    disabled: tuple[int, ...] = (),
) -> None:
    known = tuple(sorted({*active, *retained, *disabled}))
    snapshot = AccountRuntimeSnapshot(
        active_ids=tuple(active),
        retained_ids=tuple(sorted({*active, *retained})),
        reasons={account_id: ("POSITION",) for account_id in retained},
        known_ids=known,
        disabled_ids=tuple(disabled),
    )

    class FakeRegistry:
        async def snapshot(self, *, force: bool = False) -> AccountRuntimeSnapshot:  # noqa: ARG002 - FakeRegistry.snapshot 对齐真实签名，force 参数未被使用
            return snapshot

    monkeypatch.setattr(detector, "AccountRuntimeRegistry", FakeRegistry)


def _position(
    contract: str,
    direction: str,
    quantity: str,
    *,
    today: str = "0",
    yesterday: str | None = None,
    avg: str | None = None,
) -> DerivedPosition:
    return DerivedPosition(
        instance_id="broker",
        contract=contract,
        symbol="".join(ch for ch in contract if not ch.isdigit()),
        direction=direction,
        quantity=Decimal(quantity),
        today_quantity=Decimal(today),
        yesterday_quantity=Decimal(yesterday if yesterday is not None else quantity),
        avg_price=Decimal(avg) if avg is not None else None,
    )


def _fake_broker(
    monkeypatch: pytest.MonkeyPatch,
    by_account: dict[int, BrokerPositionSnapshot],
) -> None:
    async def _read(account_id: int | None) -> BrokerPositionSnapshot:
        if account_id is None:
            return BrokerPositionSnapshot([], SNAPSHOT_STALE, detail="no account")
        return by_account.get(int(account_id), BrokerPositionSnapshot([], SNAPSHOT_OK, detail=""))

    monkeypatch.setattr(detector, "read_broker_positions", _read)


def _fake_local(monkeypatch: pytest.MonkeyPatch, positions: list[DerivedPosition] | None = None) -> None:
    async def _local(_account_id: int) -> list[DerivedPosition]:
        return list(positions or [])

    monkeypatch.setattr(detector, "local_positions", _local)


def _local_pos(instance_id: str, quantity: str, *, avg: str = "3000") -> DerivedPosition:
    """构造逐实例本地投影仓位（rb2701 LONG），供 detector 本地口径测试。"""
    return DerivedPosition(
        instance_id=instance_id,
        contract="rb2701",
        symbol="rb",
        direction="LONG",
        quantity=Decimal(quantity),
        today_quantity=Decimal(quantity),
        yesterday_quantity=Decimal("0"),
        avg_price=Decimal(avg),
    )


async def _seed_fill(
    db: Database,
    account_id: int,
    *,
    instance_id: str,
    quantity: str,
    price: str,
    tag: str,
) -> None:
    """落一笔已成交订单 + 对应成交，供真实本地投影/归属测试。"""
    async with db.session() as session:
        order = Order(
            order_id=f"f1-{tag}",
            idempotency_key=f"f1-{tag}",
            account_id=account_id,
            instance_id=instance_id,
            contract="rb2701",
            symbol="rb",
            direction="LONG",
            offset="OPEN",
            quantity=Decimal(quantity),
            price_type="LIMIT",
            limit_price=Decimal(price),
            status="FILLED",
            filled_quantity=Decimal(quantity),
            avg_fill_price=Decimal(price),
        )
        session.add(order)
        await session.flush()
        session.add(
            Trade(
                order_pk=order.id,
                quantity=Decimal(quantity),
                price=Decimal(price),
                ts=datetime(2026, 11, 20, 9, tzinfo=ZoneInfo("Asia/Shanghai")),
            )
        )


def _write_events(tmp_path: Path, payload: dict[str, list[dict[str, Any]]]) -> Path:
    import json

    path = tmp_path / "roll_events_validated.json"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def _event_row(
    old: str = "rb2701",
    new: str = "rb2705",
    *,
    verified: bool = True,
    validation: str = "ok",
    ts: str = EVENT_TS,
) -> dict[str, Any]:
    return {
        "ts": ts,
        "old_contract": old,
        "new_contract": new,
        "old_price": "3000",
        "new_price": "3100",
        "source": "l7_l8",
        "verified": verified,
        "validation": validation,
    }


async def _add_ownership(
    db: Database,
    *,
    account_id: int,
    contract: str,
    direction: str = "LONG",
    remaining: str = "3",
    instance_id: str = "strat-rb-1",
) -> None:
    async with db.session() as session:
        session.add(
            StrategyPositionOwnership(
                instance_id=instance_id,
                account_id=account_id,
                symbol="rb",
                contract=contract,
                direction=direction,
                rule_id="rule-1",
                opened_qty=Decimal(remaining),
                remaining_qty=Decimal(remaining),
                acquired_at=datetime(2026, 11, 19, 9, 0, tzinfo=ZoneInfo("Asia/Shanghai")),
            )
        )
        await session.flush()


async def _add_protective(
    db: Database,
    *,
    owner_id: int,
    account_id: int,
    contract: str = "rb2701",
    instance_id: str | None = "strat-rb-1",
    quantity: str = "3",
    status: str = "ARMED",
    protective_id: str | None = None,
) -> None:
    async with db.session() as session:
        session.add(
            ProtectiveOrder(
                protective_id=protective_id or f"po-{account_id}-{quantity}-{status}",
                owner_id=owner_id,
                account_id=account_id,
                instance_id=instance_id,
                contract=contract,
                symbol="rb",
                position_direction="LONG",
                kind="STOP_LOSS",
                trigger_price=Decimal("2900"),
                trigger_when="LTE",
                quantity=Decimal(quantity),
                trailing_mode="NONE",
                status=status,
            )
        )
        await session.flush()


class TestEventSource:
    async def test_missing_file_is_explicit_error_without_fallback(self, tmp_path: Path) -> None:
        events, errors = load_validated_events(tmp_path / "missing.json")

        assert events == []
        assert errors and errors[0].startswith("validated_missing:")

    async def test_ok_tqsdk_is_verified_and_bad_rows_are_skipped(self, tmp_path: Path) -> None:
        payload = {
            "rb": [
                _event_row(validation="ok_tqsdk"),
                {"ts": "broken", "old_contract": "rb2701"},
            ]
        }
        path = _write_events(tmp_path, payload)

        events, errors = load_validated_events(path)

        assert len(events) == 1
        assert events[0].is_verified is True
        assert errors == ("validated_row_invalid:rb",)

    async def test_position_avg_prefers_open_price_then_position_price(self) -> None:
        # Q-R9：柜台均价不用结算价；OpenPrice 优先，缺失才用 PositionPrice。
        assert _position_avg_price({"OpenPrice": "3000", "PositionPrice": "2900"}) == Decimal("3000")
        assert _position_avg_price({"PositionPrice": "2900"}) == Decimal("2900")
        assert _position_avg_price({"OpenPrice": "0", "PositionPrice": "2900"}) == Decimal("2900")
        assert _position_avg_price({}) is None

    async def test_position_avg_weights_quantity_across_rows(self) -> None:
        positions = [
            _position("rb2701", "LONG", "2", today="2", yesterday="0", avg="3000"),
            _position("rb2701", "LONG", "3", today="0", yesterday="3", avg="3100"),
        ]

        assert detector._position_avg(positions) == Decimal("3060")

    async def test_position_avg_is_none_when_any_row_lacks_price(self) -> None:
        positions = [
            _position("rb2701", "LONG", "2", today="2", yesterday="0", avg="3000"),
            _position("rb2701", "LONG", "3", today="0", yesterday="3"),
        ]

        assert detector._position_avg(positions) is None

    async def test_contract_validation_rejects_placeholder_and_wrong_width(self) -> None:
        assert contract_is_valid("rb", "rb2705") is True
        assert contract_is_valid("CF", "CF701") is True
        assert contract_is_valid("rb", "rb9999") is False
        assert contract_is_valid("rb", "rb2701") is True
        assert contract_is_valid("CF", "CF2701") is False  # CZCE 必须 3 位
        assert contract_is_valid("rb", "hc2705") is False


class TestDetection:
    async def test_duplicate_events_produce_single_candidate(
        self, roll_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        owner_id, account_id = await _seed_account(roll_db, username="dup")
        _fake_runtime(monkeypatch, active=(account_id,))
        _fake_broker(
            monkeypatch,
            {
                account_id: BrokerPositionSnapshot(
                    [_position("rb2701", "LONG", "5", today="2", avg="3000")],
                    SNAPSHOT_OK,
                )
            },
        )
        _fake_local(monkeypatch)
        path = _write_events(tmp_path, {"rb": [_event_row(), _event_row(), _event_row()]})

        report = await detect(DAY, event_path=path)

        assert report.events_considered == 1
        assert len(report.candidates) == 1
        candidate = report.candidates[0]
        assert candidate.account_id == account_id
        assert candidate.owner_id == owner_id
        assert candidate.strategy_qty == Quantity(Decimal("0"))
        assert candidate.manual_qty == Quantity(Decimal("5"))
        assert candidate.external_qty == Quantity(Decimal("5"))

    async def test_old_contract_without_position_is_observed_only(
        self, roll_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _owner_id, account_id = await _seed_account(roll_db, username="flat")
        _fake_runtime(monkeypatch, active=(account_id,))
        _fake_broker(monkeypatch, {account_id: BrokerPositionSnapshot([], SNAPSHOT_OK)})
        _fake_local(monkeypatch)
        path = _write_events(tmp_path, {"rb": [_event_row()]})

        report = await detect(DAY, event_path=path)

        assert report.candidates == ()
        assert [obs.reason for obs in report.observations] == [OBS_NO_POSITION]

    async def test_retained_account_with_position_is_skipped_but_still_has_candidate_none(
        self, roll_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _owner_id, account_id = await _seed_account(roll_db, username="ret", active=False)
        _fake_runtime(monkeypatch, active=(), retained=(account_id,))
        _fake_broker(
            monkeypatch,
            {
                account_id: BrokerPositionSnapshot(
                    [_position("rb2701", "LONG", "5", today="2", avg="3000")],
                    SNAPSHOT_OK,
                )
            },
        )
        _fake_local(monkeypatch)
        path = _write_events(tmp_path, {"rb": [_event_row()]})

        report = await detect(DAY, event_path=path)

        assert report.candidates == ()
        assert [obs.reason for obs in report.observations] == [OBS_RETAINED]

    async def test_disabled_account_is_not_planned(
        self, roll_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _owner_id, account_id = await _seed_account(roll_db, username="disabled", owner_status="disabled")
        _fake_runtime(monkeypatch, active=(), disabled=(account_id,))
        _fake_broker(monkeypatch, {})
        _fake_local(monkeypatch)
        path = _write_events(tmp_path, {"rb": [_event_row()]})

        report = await detect(DAY, event_path=path)

        assert report.candidates == ()
        assert [obs.reason for obs in report.observations] == [OBS_DISABLED]

    async def test_external_position_with_avg_is_included(
        self, roll_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _owner_id, account_id = await _seed_account(roll_db, username="ext-avg")
        _fake_runtime(monkeypatch, active=(account_id,))
        _fake_broker(
            monkeypatch,
            {
                account_id: BrokerPositionSnapshot(
                    [_position("rb2701", "LONG", "5", today="2", avg="3000")],
                    SNAPSHOT_OK,
                )
            },
        )
        _fake_local(monkeypatch)
        path = _write_events(tmp_path, {"rb": [_event_row()]})

        report = await detect(DAY, event_path=path)

        candidate = report.candidates[0]
        assert candidate.external_qty == Quantity(Decimal("5"))
        assert candidate.broker_avg_price == Decimal("3000")

    async def test_external_position_without_avg_is_still_detected_with_none_cost(
        self, roll_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _owner_id, account_id = await _seed_account(roll_db, username="ext-noavg")
        _fake_runtime(monkeypatch, active=(account_id,))
        _fake_broker(
            monkeypatch,
            {
                account_id: BrokerPositionSnapshot(
                    [_position("rb2701", "LONG", "5", today="2")],
                    SNAPSHOT_OK,
                )
            },
        )
        _fake_local(monkeypatch)
        path = _write_events(tmp_path, {"rb": [_event_row()]})

        report = await detect(DAY, event_path=path)

        candidate = report.candidates[0]
        assert candidate.external_qty == Quantity(Decimal("5"))
        assert candidate.broker_avg_price is None

    async def test_strategy_and_local_manual_positions_are_reconciled(
        self, roll_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _owner_id, account_id = await _seed_account(roll_db, username="mixed")
        _fake_runtime(monkeypatch, active=(account_id,))
        await _add_ownership(roll_db, account_id=account_id, contract="rb2701")
        _fake_broker(
            monkeypatch,
            {
                account_id: BrokerPositionSnapshot(
                    [_position("rb2701", "LONG", "5", today="2", avg="3000")],
                    SNAPSHOT_OK,
                )
            },
        )
        _fake_local(
            monkeypatch,
            [
                _local_pos("manual", "2"),
                _local_pos("strat-rb-1", "3", avg="3200"),
                # 已删除/历史策略实例遗留的本地跟踪仓：不是手工仓，不得计入 manual。
                _local_pos("strat-retired", "4", avg="2000"),
                _local_pos("account", "7", avg="8888"),
                _local_pos("broker", "9", avg="9999"),
            ],
        )
        path = _write_events(tmp_path, {"rb": [_event_row()]})

        report = await detect(DAY, event_path=path)

        candidate = report.candidates[0]
        assert candidate.strategy_qty == Quantity(Decimal("3"))
        assert candidate.manual_qty == Quantity(Decimal("2"))
        assert candidate.external_qty == Quantity(Decimal("0"))
        assert candidate.precheck_blockers == ()

    async def test_local_manual_above_broker_marks_blocker(
        self, roll_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _owner_id, account_id = await _seed_account(roll_db, username="local-over")
        _fake_runtime(monkeypatch, active=(account_id,))
        await _add_ownership(roll_db, account_id=account_id, contract="rb2701", remaining="3")
        _fake_broker(
            monkeypatch,
            {
                account_id: BrokerPositionSnapshot(
                    [_position("rb2701", "LONG", "5", today="2", avg="3000")],
                    SNAPSHOT_OK,
                )
            },
        )
        _fake_local(
            monkeypatch,
            [
                DerivedPosition(
                    instance_id="manual",
                    contract="rb2701",
                    symbol="rb",
                    direction="LONG",
                    quantity=Decimal("9"),
                    today_quantity=Decimal("9"),
                    yesterday_quantity=Decimal("0"),
                    avg_price=Decimal("3000"),
                )
            ],
        )
        path = _write_events(tmp_path, {"rb": [_event_row()]})

        report = await detect(DAY, event_path=path)

        assert BLOCK_LOCAL_TOTAL_EXCEEDS_BROKER in report.candidates[0].precheck_blockers

    async def test_ownership_contract_mismatch_blocks_plan(
        self, roll_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _owner_id, account_id = await _seed_account(roll_db, username="own-mismatch")
        _fake_runtime(monkeypatch, active=(account_id,))
        await _add_ownership(roll_db, account_id=account_id, contract="rb2510")
        _fake_broker(
            monkeypatch,
            {
                account_id: BrokerPositionSnapshot(
                    [_position("rb2701", "LONG", "5", today="2", avg="3000")],
                    SNAPSHOT_OK,
                )
            },
        )
        _fake_local(monkeypatch)
        path = _write_events(tmp_path, {"rb": [_event_row()]})

        report = await detect(DAY, event_path=path)

        candidate = report.candidates[0]
        assert BLOCK_OWNERSHIP_INCONSISTENT in candidate.precheck_blockers
        assert candidate.strategy_qty == Quantity(Decimal("0"))

    async def test_snapshot_unavailable_is_observation_not_candidate(
        self, roll_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _owner_id, account_id = await _seed_account(roll_db, username="stale")
        _fake_runtime(monkeypatch, active=(account_id,))
        _fake_broker(
            monkeypatch,
            {account_id: BrokerPositionSnapshot([], SNAPSHOT_STALE, detail="过旧")},
        )
        _fake_local(monkeypatch)
        path = _write_events(tmp_path, {"rb": [_event_row()]})

        report = await detect(DAY, event_path=path)

        assert report.candidates == ()
        assert report.observations[0].reason == OBS_SNAPSHOT_UNAVAILABLE

    async def test_multi_direction_position_requires_manual(
        self, roll_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _owner_id, account_id = await _seed_account(roll_db, username="both")
        _fake_runtime(monkeypatch, active=(account_id,))
        _fake_broker(
            monkeypatch,
            {
                account_id: BrokerPositionSnapshot(
                    [
                        _position("rb2701", "LONG", "2", today="2", avg="3000"),
                        _position("rb2701", "SHORT", "1", today="1", avg="3100"),
                    ],
                    SNAPSHOT_OK,
                )
            },
        )
        _fake_local(monkeypatch)
        path = _write_events(tmp_path, {"rb": [_event_row()]})

        report = await detect(DAY, event_path=path)

        assert report.candidates == ()
        assert [obs.reason for obs in report.observations] == [OBS_MULTI_DIRECTION]

    async def test_conflicting_events_for_same_day_are_not_guessed(
        self, roll_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _owner_id, account_id = await _seed_account(roll_db, username="conflict")
        _fake_runtime(monkeypatch, active=(account_id,))
        _fake_broker(
            monkeypatch,
            {
                account_id: BrokerPositionSnapshot(
                    [_position("rb2701", "LONG", "5", today="2", avg="3000")],
                    SNAPSHOT_OK,
                )
            },
        )
        _fake_local(monkeypatch)
        path = _write_events(
            tmp_path,
            {"rb": [_event_row(), _event_row(new="rb2710")]},
        )

        report = await detect(DAY, event_path=path)

        assert report.candidates == ()
        assert OBS_EVENT_CONFLICT in {obs.reason for obs in report.observations}

    async def test_unverified_event_is_observation(
        self, roll_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _owner_id, account_id = await _seed_account(roll_db, username="unverified")
        _fake_runtime(monkeypatch, active=(account_id,))
        _fake_broker(monkeypatch, {})
        _fake_local(monkeypatch)
        path = _write_events(
            tmp_path,
            {"rb": [_event_row(verified=True, validation="price_mismatch")]},
        )

        report = await detect(DAY, event_path=path)

        assert report.candidates == ()
        assert [obs.reason for obs in report.observations] == [OBS_EVENT_UNVERIFIED]

    async def test_candidates_are_isolated_by_account(
        self, roll_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _owner_a, account_a = await _seed_account(roll_db, username="iso-a")
        _owner_b, account_b = await _seed_account(roll_db, username="iso-b")
        _fake_runtime(monkeypatch, active=(account_a, account_b))
        _fake_broker(
            monkeypatch,
            {
                account_a: BrokerPositionSnapshot(
                    [_position("rb2701", "LONG", "5", today="2", avg="3000")],
                    SNAPSHOT_OK,
                ),
                account_b: BrokerPositionSnapshot(
                    [_position("hc2701", "LONG", "1", today="1", avg="3300")],
                    SNAPSHOT_OK,
                ),
            },
        )
        _fake_local(monkeypatch)
        path = _write_events(tmp_path, {"rb": [_event_row()]})

        report = await detect(DAY, event_path=path)

        assert {candidate.account_id for candidate in report.candidates} == {account_a}

    async def test_candidate_keeps_protective_snapshots_for_plan(
        self, roll_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        owner_id, account_id = await _seed_account(roll_db, username="pro")
        _fake_runtime(monkeypatch, active=(account_id,))
        await _add_ownership(roll_db, account_id=account_id, contract="rb2701")
        await _add_protective(roll_db, owner_id=owner_id, account_id=account_id, instance_id="strat-rb-1")
        _fake_broker(
            monkeypatch,
            {
                account_id: BrokerPositionSnapshot(
                    [_position("rb2701", "LONG", "5", today="2", avg="3000")],
                    SNAPSHOT_OK,
                )
            },
        )
        _fake_local(monkeypatch)
        path = _write_events(tmp_path, {"rb": [_event_row()]})

        report = await detect(DAY, event_path=path)

        candidate: RollCandidate = report.candidates[0]
        assert len(candidate.protectives) == 1
        assert candidate.protectives[0].instance_id == "strat-rb-1"
        assert candidate.direction is Direction.LONG

    async def test_ownership_rows_are_not_written_by_detector(
        self, roll_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _owner_id, account_id = await _seed_account(roll_db, username="readonly")
        _fake_runtime(monkeypatch, active=(account_id,))
        await _add_ownership(roll_db, account_id=account_id, contract="rb2701")
        _fake_broker(
            monkeypatch,
            {
                account_id: BrokerPositionSnapshot(
                    [_position("rb2701", "LONG", "5", today="2", avg="3000")],
                    SNAPSHOT_OK,
                )
            },
        )
        _fake_local(monkeypatch)
        path = _write_events(tmp_path, {"rb": [_event_row()]})

        await detect(DAY, event_path=path)

        async with roll_db.session() as session:
            rows = (await session.execute(select(StrategyPositionOwnership))).scalars().all()
        assert len(rows) == 1
        assert rows[0].rolling_plan_id is None


class TestMainContractConsistency:
    """P0：validated 事件 old/new 必须与当前主力一致，否则不判定。"""

    async def test_current_main_equal_new_contract_creates_candidate(
        self, roll_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _owner_id, account_id = await _seed_account(roll_db, username="main-ok")
        _fake_runtime(monkeypatch, active=(account_id,))
        _fake_broker(
            monkeypatch,
            {
                account_id: BrokerPositionSnapshot(
                    [_position("rb2701", "LONG", "5", today="2", avg="3000")],
                    SNAPSHOT_OK,
                )
            },
        )
        _fake_local(monkeypatch)
        path = _write_events(tmp_path, {"rb": [_event_row()]})

        report = await detect(DAY, event_path=path)

        assert [candidate.new_contract for candidate in report.candidates] == ["rb2705"]

    async def test_main_contract_mismatch_skips_plan_and_observes(
        self, roll_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _owner_id, account_id = await _seed_account(roll_db, username="main-bad")
        _fake_runtime(monkeypatch, active=(account_id,))
        _fake_broker(
            monkeypatch,
            {
                account_id: BrokerPositionSnapshot(
                    [_position("rb2701", "LONG", "5", today="2", avg="3000")],
                    SNAPSHOT_OK,
                )
            },
        )
        _fake_local(monkeypatch)
        monkeypatch.setattr(detector, "_main_contract_provider", lambda _symbol: "rb2701")
        path = _write_events(tmp_path, {"rb": [_event_row()]})

        report = await detect(DAY, event_path=path)

        assert report.candidates == ()
        assert [obs.reason for obs in report.observations] == [OBS_MAIN_CONTRACT_MISMATCH]

    async def test_main_contract_unavailable_skips_plan_and_observes(
        self, roll_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _owner_id, account_id = await _seed_account(roll_db, username="main-none")
        _fake_runtime(monkeypatch, active=(account_id,))
        _fake_broker(
            monkeypatch,
            {
                account_id: BrokerPositionSnapshot(
                    [_position("rb2701", "LONG", "5", today="2", avg="3000")],
                    SNAPSHOT_OK,
                )
            },
        )
        _fake_local(monkeypatch)
        monkeypatch.setattr(detector, "_main_contract_provider", lambda _symbol: "")
        path = _write_events(tmp_path, {"rb": [_event_row()]})

        report = await detect(DAY, event_path=path)

        assert report.candidates == ()
        assert [obs.reason for obs in report.observations] == [OBS_MAIN_CONTRACT_UNAVAILABLE]


class TestEventWindowAndObservation:
    """P1：只取最近已收盘交易日；retained 无仓也要留 observed。"""

    async def test_previous_day_event_is_not_re_evaluated(
        self, roll_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _owner_id, account_id = await _seed_account(roll_db, username="old-event")
        _fake_runtime(monkeypatch, active=(account_id,))
        _fake_broker(
            monkeypatch,
            {
                account_id: BrokerPositionSnapshot(
                    [_position("rb2701", "LONG", "5", today="2", avg="3000")],
                    SNAPSHOT_OK,
                )
            },
        )
        _fake_local(monkeypatch)
        path = _write_events(tmp_path, {"rb": [_event_row(ts="2026-11-19T09:00:00")]})

        report = await detect(DAY, event_path=path)

        assert report.events_considered == 0
        assert report.candidates == ()
        assert report.observations == ()

    async def test_retained_account_without_position_records_observation(
        self, roll_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _owner_id, account_id = await _seed_account(roll_db, username="ret-flat", active=False)
        _fake_runtime(monkeypatch, active=(), retained=(account_id,))
        _fake_broker(monkeypatch, {account_id: BrokerPositionSnapshot([], SNAPSHOT_OK)})
        _fake_local(monkeypatch)
        path = _write_events(tmp_path, {"rb": [_event_row()]})

        report = await detect(DAY, event_path=path)

        assert report.candidates == ()
        assert [obs.reason for obs in report.observations] == [OBS_NO_POSITION]


class TestProtectiveOwnershipFiltering:
    """P1：策略组保护单只取活动 ownership 实例，手工组只取 instance_id IS NULL。"""

    async def test_other_instance_protective_is_not_grouped_and_requires_manual(
        self, roll_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        owner_id, account_id = await _seed_account(roll_db, username="pro-other")
        _fake_runtime(monkeypatch, active=(account_id,))
        await _add_ownership(roll_db, account_id=account_id, contract="rb2701")
        await _add_protective(
            roll_db,
            owner_id=owner_id,
            account_id=account_id,
            quantity="2",
            protective_id="po-strat-1",
        )
        await _add_protective(
            roll_db,
            owner_id=owner_id,
            account_id=account_id,
            quantity="1",
            instance_id="strat-rb-retired",
            protective_id="po-retired",
        )
        _fake_broker(
            monkeypatch,
            {
                account_id: BrokerPositionSnapshot(
                    [_position("rb2701", "LONG", "5", today="2", avg="3000")],
                    SNAPSHOT_OK,
                )
            },
        )
        _fake_local(monkeypatch)
        path = _write_events(tmp_path, {"rb": [_event_row()]})

        report = await detect(DAY, event_path=path)

        candidate = report.candidates[0]
        assert [spec.protective_id for spec in candidate.protectives] == ["po-strat-1"]
        assert BLOCK_PROTECTIVE_OWNERSHIP_UNMATCHED in candidate.precheck_blockers

    async def test_manual_protective_is_kept_for_manual_group(
        self, roll_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        owner_id, account_id = await _seed_account(roll_db, username="pro-manual")
        _fake_runtime(monkeypatch, active=(account_id,))
        await _add_protective(
            roll_db,
            owner_id=owner_id,
            account_id=account_id,
            instance_id=None,
            quantity="5",
            protective_id="po-manual",
        )
        _fake_broker(
            monkeypatch,
            {
                account_id: BrokerPositionSnapshot(
                    [_position("rb2701", "LONG", "5", today="2", avg="3000")],
                    SNAPSHOT_OK,
                )
            },
        )
        _fake_local(monkeypatch)
        path = _write_events(tmp_path, {"rb": [_event_row()]})

        report = await detect(DAY, event_path=path)

        candidate = report.candidates[0]
        assert [spec.protective_id for spec in candidate.protectives] == ["po-manual"]
        assert candidate.protectives[0].leg_group == "MANUAL"
        assert BLOCK_PROTECTIVE_OWNERSHIP_UNMATCHED not in candidate.precheck_blockers


class TestTradesAvgPrice:
    """P1：柜台均价缺失时用本地成交加权均价作为旧仓基准价。"""

    async def test_local_trades_avg_is_used_when_broker_avg_missing(
        self, roll_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _owner_id, account_id = await _seed_account(roll_db, username="trades-avg")
        _fake_runtime(monkeypatch, active=(account_id,))
        _fake_broker(
            monkeypatch,
            {
                account_id: BrokerPositionSnapshot(
                    [_position("rb2701", "LONG", "5", today="2")],
                    SNAPSHOT_OK,
                )
            },
        )
        _fake_local(
            monkeypatch,
            [
                _local_pos("manual", "2"),
                _local_pos("strat-rb-1", "3", avg="3200"),
                _local_pos("account", "7", avg="8888"),
                _local_pos("broker", "9", avg="9999"),
            ],
        )
        path = _write_events(tmp_path, {"rb": [_event_row()]})

        report = await detect(DAY, event_path=path)

        candidate = report.candidates[0]
        assert candidate.broker_avg_price is None
        assert candidate.trades_avg_price == Decimal("3120")

    async def test_no_broker_and_no_local_avg_stays_unknown(
        self, roll_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _owner_id, account_id = await _seed_account(roll_db, username="no-avg")
        _fake_runtime(monkeypatch, active=(account_id,))
        _fake_broker(
            monkeypatch,
            {
                account_id: BrokerPositionSnapshot(
                    [_position("rb2701", "LONG", "5", today="2")],
                    SNAPSHOT_OK,
                )
            },
        )
        _fake_local(monkeypatch)
        path = _write_events(tmp_path, {"rb": [_event_row()]})

        report = await detect(DAY, event_path=path)

        candidate = report.candidates[0]
        assert candidate.broker_avg_price is None
        assert candidate.trades_avg_price is None


async def test_local_instance_projection_reconciles_pure_strategy_and_mixed_manual(
    roll_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """逐实例投影保留 instance_id；纯策略 local_manual=0，混合手工+策略只计手工。

    真实 PG 成交/订单 + 真实 lock_guard projection；锁仓账号级投影语义保持不变。
    """
    _owner_pure, pure_account = await _seed_account(roll_db, username="f1-pure")
    _owner_mixed, mixed_account = await _seed_account(roll_db, username="f1-mixed")
    _fake_runtime(monkeypatch, active=(pure_account, mixed_account))
    await _add_ownership(roll_db, account_id=pure_account, contract="rb2701", remaining="1", instance_id="strat-rb-1")
    await _add_ownership(roll_db, account_id=mixed_account, contract="rb2701", remaining="3", instance_id="strat-rb-1")
    monkeypatch.setattr(lock_guard, "database", roll_db)
    await _seed_fill(roll_db, pure_account, instance_id="strat-rb-1", quantity="1", price="3000", tag="pure")
    await _seed_fill(roll_db, mixed_account, instance_id="strat-rb-1", quantity="3", price="3100", tag="mix-s")
    await _seed_fill(roll_db, mixed_account, instance_id="manual", quantity="2", price="3000", tag="mix-m")
    _fake_broker(
        monkeypatch,
        {
            pure_account: BrokerPositionSnapshot(
                [_position("rb2701", "LONG", "1", today="1", avg="3000")], SNAPSHOT_OK
            ),
            # 混合账号柜台均价缺失：trades_avg_price 用本地逐实例加权均价兜底。
            mixed_account: BrokerPositionSnapshot([_position("rb2701", "LONG", "5", today="5")], SNAPSHOT_OK),
        },
    )
    path = _write_events(tmp_path, {"rb": [_event_row()]})

    report = await detect(DAY, event_path=path)
    by_account = {candidate.account_id: candidate for candidate in report.candidates}

    pure = by_account[pure_account]
    assert (pure.strategy_qty, pure.manual_qty, pure.external_qty) == (
        Quantity(Decimal("1")),
        Quantity(Decimal("0")),
        Quantity(Decimal("0")),
    )
    assert pure.precheck_blockers == ()

    mixed = by_account[mixed_account]
    assert (mixed.strategy_qty, mixed.manual_qty, mixed.external_qty) == (
        Quantity(Decimal("3")),
        Quantity(Decimal("2")),
        Quantity(Decimal("0")),
    )
    assert mixed.precheck_blockers == ()
    assert mixed.trades_avg_price == Decimal("3060")  # (3*3100 + 2*3000) / 5

    per_instance = await detector.local_positions(mixed_account)
    assert {(p.instance_id, p.quantity) for p in per_instance} == {
        ("manual", Decimal("2")),
        ("strat-rb-1", Decimal("3")),
    }
    account_level = await lock_guard.local_positions(mixed_account)
    assert [(p.instance_id, p.quantity) for p in account_level] == [("account", Decimal("5"))]
