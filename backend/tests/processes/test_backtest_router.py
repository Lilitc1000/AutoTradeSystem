"""W12-C1 回测路由：C16 列表归属/strategy_name、C17 成交分页、C19 默认版本。"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, get_args

import pytest
from fastapi import HTTPException
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy import select

from futures_trading.common.types import ZERO, Price, Quantity
from futures_trading.trading.application import (
    backtest_service,
    scan_service,
    strategy_catalog,
    strategy_instance_batch,
    strategy_instance_lifecycle,
    strategy_instance_query,
    strategy_instance_service,
    strategy_runtime_observation,
    strategy_service,
    strategy_state_payload,
    strategy_state_service,
    strategy_version_service,
)
from futures_trading.trading.application.dtos import Bar
from futures_trading.trading.application.roll import ROLL_ADJUST_MODES, RollBook
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.router import backtest
from tests.support.cost import legacy_cost_model

pytestmark = pytest.mark.asyncio

CODE = """
from futures_trading.strategy_sdk import Strategy, Context, Bar

class Demo(Strategy):
    name = "demo"
    def on_bar(self, ctx: Context, bar: Bar) -> None:
        pass
"""


def _user(user_id: int, role: str = "user") -> SimpleNamespace:
    return SimpleNamespace(id=user_id, username=f"u{user_id}", role=role, live_enabled=False)


def _wire(monkeypatch: pytest.MonkeyPatch, db: Database) -> None:
    monkeypatch.setattr(backtest, "database", db)
    monkeypatch.setattr(backtest_service, "database", db)
    monkeypatch.setattr(strategy_catalog, "database", db)
    monkeypatch.setattr(strategy_instance_batch, "database", db)
    monkeypatch.setattr(strategy_instance_query, "database", db)
    monkeypatch.setattr(strategy_instance_lifecycle, "database", db)
    monkeypatch.setattr(strategy_instance_service, "database", db)
    monkeypatch.setattr(strategy_runtime_observation, "database", db)
    monkeypatch.setattr(strategy_state_payload, "database", db)
    monkeypatch.setattr(strategy_state_service, "database", db)
    monkeypatch.setattr(strategy_version_service, "database", db)
async def _list(
    user: SimpleNamespace,
    *,
    limit: int = 20,
    scope: str = "mine",
    owner_id: int | None = None,
) -> dict[str, object]:
    """直接调用路由时补齐 FastAPI Query 默认值。"""
    return await backtest.list_runs(
        user, limit=limit, scope=scope, owner_id=owner_id
    )


async def _trades(
    run_id: str,
    user: SimpleNamespace,
    *,
    offset: int = 0,
    limit: int = 200,
) -> dict[str, object]:
    return await backtest.list_run_trades(run_id, user, offset=offset, limit=limit)


async def _seed_runs(db: Database) -> None:
    async with db.session() as session:
        for user_id in (8101, 8102, 8103):
            session.add(
                models.WebUser(
                    id=user_id,
                    username=f"bt-{user_id}",
                    password_hash="x",
                    role="admin" if user_id == 8103 else "user",
                )
            )
        await session.flush()
        now = datetime(2026, 11, 10, tzinfo=UTC)
        session.add_all(
            [
                models.BacktestRun(
                    run_id="bt-user-a",
                    owner_id=8101,
                    strategy_id="stg-a",
                    param_version=2,
                    universe=["rb"],
                    interval_minutes=1440,
                    start_date=now,
                    end_date=now,
                    status="SUCCEEDED",
                    request={"strategy_name": "Alpha"},
                ),
                models.BacktestRun(
                    run_id="bt-user-b",
                    owner_id=8102,
                    strategy_id="TREND_ATR",
                    param_version=1,
                    universe=["hc"],
                    interval_minutes=1440,
                    start_date=now,
                    end_date=now,
                    status="SUCCEEDED",
                    request=None,
                ),
            ]
        )
        run_pk = int(
            (
                await session.execute(
                    select(models.BacktestRun.id).where(
                        models.BacktestRun.run_id == "bt-user-a"
                    )
                )
            ).scalar_one()
        )
        # 三笔成交：验证分页 total 与 ts 顺序。
        session.add_all(
            [
                models.BacktestTrade(
                    run_pk=run_pk,
                    symbol="rb",
                    contract="rb2701",
                    direction="LONG",
                    offset="OPEN",
                    quantity=Decimal("1"),
                    price=Decimal("3000"),
                    commission=Decimal("1"),
                    slippage_cost=Decimal("10"),
                    fee_detail={
                        "commission_mode": "PER_LOT",
                        "exchange_fee": "1",
                        "broker_per_lot_fee": "0.01",
                        "close_bucket": None,
                        "min_applied": False,
                    },
                    ts=now.replace(hour=10),
                ),
                models.BacktestTrade(
                    run_pk=run_pk,
                    symbol="rb",
                    contract="rb2701",
                    direction="LONG",
                    offset="CLOSE",
                    quantity=Decimal("1"),
                    price=Decimal("3010"),
                    pnl=Decimal("10"),
                    ts=now.replace(hour=11),
                ),
                models.BacktestTrade(
                    run_pk=run_pk,
                    symbol="rb",
                    contract="rb2701",
                    direction="LONG",
                    offset="OPEN",
                    quantity=Decimal("1"),
                    price=Decimal("3020"),
                    ts=now.replace(hour=12),
                ),
            ]
        )


class TestListRuns:
    async def test_normal_user_sees_only_own(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await _seed_runs(db)
        _wire(monkeypatch, db)
        result = await _list(_user(8101))
        assert [run["run_id"] for run in result["runs"]] == ["bt-user-a"]
        assert result["runs"][0]["strategy_name"] == "Alpha"
        # R-11.3：列表摘要暴露实际区间（此处创建时落 now）。
        assert result["runs"][0]["start_date"] == datetime(2026, 11, 10, tzinfo=UTC).isoformat()
        assert result["runs"][0]["end_date"] == datetime(2026, 11, 10, tzinfo=UTC).isoformat()

    async def test_normal_user_scope_all_is_403(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await _seed_runs(db)
        _wire(monkeypatch, db)
        with pytest.raises(HTTPException) as exc:
            await _list(_user(8101), scope="all")
        assert exc.value.status_code == 403

    async def test_normal_user_other_owner_is_403(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await _seed_runs(db)
        _wire(monkeypatch, db)
        with pytest.raises(HTTPException) as exc:
            await _list(_user(8101), owner_id=8102)
        assert exc.value.status_code == 403

    async def test_admin_defaults_to_mine_and_scope_all_expands(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await _seed_runs(db)
        _wire(monkeypatch, db)
        admin = _user(8103, "admin")
        mine = await _list(admin)
        assert mine["runs"] == []
        all_runs = await _list(admin, scope="all")
        assert {run["run_id"] for run in all_runs["runs"]} == {"bt-user-a", "bt-user-b"}
        assert next(run for run in all_runs["runs"] if run["run_id"] == "bt-user-b")[
            "strategy_name"
        ] is None

    async def test_admin_owner_filter_and_missing_owner_404(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await _seed_runs(db)
        _wire(monkeypatch, db)
        admin = _user(8103, "admin")
        result = await _list(admin, owner_id=8102)
        assert [run["run_id"] for run in result["runs"]] == ["bt-user-b"]
        with pytest.raises(HTTPException) as exc:
            await _list(admin, owner_id=999999)
        assert exc.value.status_code == 404


class TestRunTrades:
    async def test_pagination_total_and_order(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await _seed_runs(db)
        _wire(monkeypatch, db)
        page = await _trades("bt-user-a", _user(8101), offset=1, limit=1)
        assert page["run_id"] == "bt-user-a"
        assert page["total"] == 3
        assert len(page["trades"]) == 1
        assert page["trades"][0]["offset"] == "CLOSE"
        assert Decimal(page["trades"][0]["pnl"]) == Decimal("10")

    async def test_trade_cost_fields_contract(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """RC-C2：API 透出 slippage_cost/fee_detail；缺失保持 null。"""
        await _seed_runs(db)
        _wire(monkeypatch, db)
        page = await _trades("bt-user-a", _user(8101))
        by_hour = {trade["ts"][11:13]: trade for trade in page["trades"]}
        open_trade = by_hour["10"]
        assert Decimal(open_trade["slippage_cost"]) == Decimal("10")
        assert open_trade["fee_detail"]["commission_mode"] == "PER_LOT"
        assert open_trade["fee_detail"]["exchange_fee"] == "1"
        # 未记录的旧成交不得补 0 / 空对象。
        close_trade = by_hour["11"]
        assert close_trade["slippage_cost"] is None
        assert close_trade["fee_detail"] is None

    async def test_other_user_is_404(self, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
        await _seed_runs(db)
        _wire(monkeypatch, db)
        with pytest.raises(HTTPException) as exc:
            await _trades("bt-user-a", _user(8102))
        assert exc.value.status_code == 404
        assert exc.value.detail["code"] == "BACKTEST_RUN_NOT_FOUND"

    async def test_missing_run_is_404(self, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
        await _seed_runs(db)
        _wire(monkeypatch, db)
        with pytest.raises(HTTPException) as exc:
            await _trades("bt-none", _user(8101))
        assert exc.value.status_code == 404


class TestRunTimeline:
    """B8-B：回测时间线 API（鉴权/参数转发/空结果）。"""

    async def test_timeline_returns_parquet_payload(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await _seed_runs(db)
        _wire(monkeypatch, db)
        calls: dict[str, Any] = {}

        def _fake_load(run_id: str, **kwargs: Any) -> dict[str, Any]:
            calls["run_id"] = run_id
            calls.update(kwargs)
            return {"items": [{"seq": 1, "event_type": "CONDITION_TRUE"}], "total": 1, "has_more": False}

        monkeypatch.setattr(backtest, "load_timeline", _fake_load)
        result = await backtest.get_timeline(
            "bt-user-a",
            _user(8101),
            offset=10,
            limit=50,
            symbol="rb",
            rule_id="s1",
            event_type="CONDITION_TRUE",
        )
        assert result["source"] == "parquet"
        assert result["total"] == 1
        assert calls == {
            "run_id": "bt-user-a",
            "offset": 10,
            "limit": 50,
            "symbol": "rb",
            "rule_id": "s1",
            "event_type": "CONDITION_TRUE",
        }

    async def test_timeline_other_user_is_404(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await _seed_runs(db)
        _wire(monkeypatch, db)
        with pytest.raises(HTTPException) as exc:
            await backtest.get_timeline(
                "bt-user-a",
                _user(8102),
                offset=0,
                limit=500,
                symbol=None,
                rule_id=None,
                event_type=None,
            )
        assert exc.value.status_code == 404
        assert exc.value.detail["code"] == "BACKTEST_RUN_NOT_FOUND"


class TestRunEquity:
    """权益曲线只读 Parquet：旧任务 report.equity_curve 残留不再回退。"""

    async def _set_report(
        self, db: Database, run_id: str, report: dict[str, Any] | None
    ) -> None:
        async with db.session() as session:
            run = (
                await session.execute(
                    select(models.BacktestRun).where(models.BacktestRun.run_id == run_id)
                )
            ).scalar_one()
            run.report = report

    async def test_missing_parquet_returns_empty_not_report_fallback(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await _seed_runs(db)
        await self._set_report(
            db,
            "bt-user-a",
            {"equity_curve": [{"ts": "2026-11-10T00:00:00+00:00", "equity": "1000000"}]},
        )
        _wire(monkeypatch, db)
        monkeypatch.setattr(
            backtest, "load_equity_curve", lambda *_args, **_kwargs: []
        )
        result = await backtest.get_equity("bt-user-a", _user(8101), max_points=2000)
        assert result == {"run_id": "bt-user-a", "points": []}

    async def test_new_task_returns_parquet_points(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await _seed_runs(db)
        _wire(monkeypatch, db)
        points = [{"ts": "2026-11-10T00:00:00+00:00", "equity": "1000000"}]
        calls: dict[str, Any] = {}

        def _fake_load(run_id: str, max_points: int = 2000) -> list[dict[str, str]]:
            calls["run_id"] = run_id
            calls["max_points"] = max_points
            return points

        monkeypatch.setattr(backtest, "load_equity_curve", _fake_load)
        result = await backtest.get_equity("bt-user-a", _user(8101), max_points=500)
        assert result == {"run_id": "bt-user-a", "points": points}
        assert calls == {"run_id": "bt-user-a", "max_points": 500}


class TestCreateJobDefaultVersion:
    async def _seed_strategy(self, db: Database) -> tuple[SimpleNamespace, str]:
        async with db.session() as session:
            user = models.WebUser(
                username="bt-owner", password_hash="x", role="user"
            )
            session.add(user)
            await session.flush()
            user_id = int(user.id)
        strategy = await strategy_service.create_strategy(
            name="c19", code=CODE, owner_id=user_id, is_admin=False
        )
        await strategy_service.add_version(
            strategy["strategy_id"], code=CODE, owner_id=user_id, is_admin=False
        )
        # B8-A：旧创建路径默认 LEGACY；回测入口要求可运行 CODE 版本。
        async with db.session() as session:
            versions = (
                await session.execute(
                    select(models.StrategyVersion).where(
                        models.StrategyVersion.strategy_pk == strategy["id"]
                    )
                )
            ).scalars().all()
            for version in versions:
                version.kind = "CODE"
                version.plan = {
                    "schema_version": 1,
                    "source": "custom_code",
                    "universe": {"mode": "symbols", "symbols": ["rb"]},
                    "timeframes": {"execution": "1m", "evaluation": ["15m"]},
                    "rules": [
                        {
                            "id": "demo",
                            "name": "示例",
                            "summary": "示例规则",
                            "execution": {"timeframe": "1m", "mode": "next_open"},
                        }
                    ],
                }
                version.plan_schema_version = 1
                version.plan_hash = "a" * 64
        return _user(user_id), strategy["strategy_id"]

    async def test_missing_version_uses_current_version(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _wire(monkeypatch, db)
        user, strategy_id = await self._seed_strategy(db)
        captured: dict[str, object] = {}

        async def _fake_create(spec: Any, *, owner_id: int, enforce_quota: bool) -> str:
            del owner_id, enforce_quota
            captured["version"] = spec.strategy_version
            return "bt-fake"

        async def _noop(_run_id: str) -> None:
            return None

        async def _noop_audit(*_args: object, **_kwargs: object) -> None:
            return None

        monkeypatch.setattr(backtest, "create_run", _fake_create)
        monkeypatch.setattr(backtest, "enqueue", _noop)
        monkeypatch.setattr(backtest, "record_audit", _noop_audit)

        result = await backtest.create_job(
            backtest.JobRequest(
                symbols=["rb"],
                strategy_id=strategy_id,
                signal_intervals=["15m"],
            ),
            user,
        )
        assert result["run_id"] == "bt-fake"
        assert captured["version"] == 2

    async def test_explicit_missing_version_is_422(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _wire(monkeypatch, db)
        user, strategy_id = await self._seed_strategy(db)
        with pytest.raises(HTTPException) as exc:
            await backtest.create_job(
                backtest.JobRequest(
                    symbols=["rb"],
                    strategy_id=strategy_id,
                    strategy_version=99,
                    signal_intervals=["15m"],
                ),
                user,
            )
        assert exc.value.status_code == 422


class TestRunDetailSummary:
    async def test_detail_exposes_actual_range(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await _seed_runs(db)
        _wire(monkeypatch, db)
        detail = await backtest.get_run("bt-user-a", _user(8101))
        assert detail["start_date"] == datetime(2026, 11, 10, tzinfo=UTC).isoformat()
        assert detail["end_date"] == datetime(2026, 11, 10, tzinfo=UTC).isoformat()


class TestCreateJobDateRange:
    """R-11.3：日期格式非法/顺序颠倒必须在创建前拒绝。"""

    async def test_invalid_iso_date_is_pydantic_422(self) -> None:
        with pytest.raises(PydanticValidationError):
            backtest.JobRequest(symbols=["rb"], start_date="2026-13-01")

    async def test_start_after_end_is_422(self) -> None:
        with pytest.raises(HTTPException) as exc:
            await backtest.create_job(
                backtest.JobRequest(
                    symbols=["rb"],
                    start_date=date(2026, 1, 10),
                    end_date=date(2026, 1, 5),
                ),
                _user(8101),
            )
        assert exc.value.status_code == 422
        assert "起始日期不能晚于结束日期" in str(exc.value.detail)


class TestRollAdjustSingleSource:
    """B-5：Pydantic Literal 与 roll.ROLL_ADJUST_MODES 单一来源保持一致。

    Pydantic 需要静态 Literal；mypy 不支持 `Literal[*tuple]`，因此 router
    保留字面量，由本用例守护，新增模式时两边必须同步。
    """

    @pytest.mark.parametrize("model", [backtest.JobRequest, backtest.ScanRequest])
    async def test_literal_matches_roll_modes(self, model: type[Any]) -> None:
        annotation = model.model_fields["roll_adjust"].annotation
        assert tuple(get_args(annotation)) == ROLL_ADJUST_MODES


class TestCreateJobRollAdjust:
    """B-5：roll_adjust 三种合法值通过请求入口，非法值 422（Pydantic）。"""
    @pytest.mark.parametrize("value", ["difference", "ratio", "none"])
    async def test_request_accepts_three_modes(self, value: str) -> None:
        req = backtest.JobRequest(symbols=["rb"], roll_adjust=value)
        assert req.roll_adjust == value

    async def test_default_is_ratio(self) -> None:
        assert backtest.JobRequest(symbols=["rb"]).roll_adjust == "ratio"

    async def test_invalid_roll_adjust_is_pydantic_422(self) -> None:
        with pytest.raises(PydanticValidationError):
            backtest.JobRequest(symbols=["rb"], roll_adjust="backward")

    async def test_create_job_passes_roll_adjust_to_spec(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _wire(monkeypatch, db)
        captured: dict[str, object] = {}

        async def _fake_create(spec: Any, *, owner_id: int, enforce_quota: bool) -> str:
            del owner_id, enforce_quota
            captured["roll_adjust"] = spec.roll_adjust
            captured["request_roll_adjust"] = spec.to_dict()["roll_adjust"]
            return "bt-roll-adjust"

        async def _noop(*_args: object, **_kwargs: object) -> None:
            return None

        monkeypatch.setattr(backtest, "create_run", _fake_create)
        monkeypatch.setattr(backtest, "enqueue", _noop)
        monkeypatch.setattr(backtest, "record_audit", _noop)

        result = await backtest.create_job(
            backtest.JobRequest(symbols=["rb"], roll_adjust="none"),
            _user(8101),
        )
        assert result["run_id"] == "bt-roll-adjust"
        assert captured["roll_adjust"] == "none"
        assert captured["request_roll_adjust"] == "none"


def _extend_calendar_to_2024(cache) -> None:
    """conftest 测试日历默认只覆盖 2025-2027；create_scan 走 load_inputs 会按
    区间裁剪真实换月事件（2024 起），区间用例需补 2024 覆盖（与全历史 1m
    用例同口径）。"""
    import json

    from futures_trading.common import trading_calendar

    payload = json.loads(cache.read_text(encoding="utf-8"))
    payload["holidays"] = sorted(
        {*payload.get("holidays", []), "2024-01-01", "2024-05-01"}
        | {f"2024-02-{day:02d}" for day in range(12, 17)}
        | {f"2024-10-{day:02d}" for day in range(1, 8)}
    )
    cache.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    trading_calendar.reset_cache()


def _scan_request(**overrides: Any) -> backtest.ScanRequest:
    """新扫描契约：多信号周期 + 单执行周期（不再带旧 interval）。"""
    payload: dict[str, Any] = {
        "symbols": ["rb"],
        "signal_intervals": ["day"],
        "execution_interval": "day",
        "grid": {"fast_window": [5, 10]},
    }
    payload.update(overrides)
    return backtest.ScanRequest(**payload)


class TestScanPermissions:
    async def test_normal_user_scan_is_403(self) -> None:
        """F-60：权限拒绝必须是 403，不能把权限错误伪装成 422 参数错误。"""
        with pytest.raises(HTTPException) as exc:
            await backtest.create_scan(
                _scan_request(),
                _user(8301),
            )
        assert exc.value.status_code == 403
        assert "仅管理员" in str(exc.value.detail)


SCAN_START = datetime(2026, 1, 5, tzinfo=UTC)


def _scan_bar(ts: datetime) -> Bar:
    return Bar(
        symbol="rb",
        interval_minutes=1440,
        ts=ts,
        open=Price(Decimal("100")),
        high=Price(Decimal("101")),
        low=Price(Decimal("99")),
        close=Price(Decimal("100")),
        volume=Quantity(Decimal("10")),
        open_interest=Quantity(ZERO),
    )


class TestScanDateRange:
    """B6.5/A3：扫描与回测任务共用日期范围；同步执行，越界/逆序直接 422。"""

    def _wire_scan(
        self, monkeypatch: pytest.MonkeyPatch, *, bars: list[Bar]
    ) -> dict[str, Any]:
        """替换行情与单候选执行，捕获实际传入扫描的数据/执行周期。"""
        monkeypatch.setattr(scan_service, "load_bars", lambda _symbol, _interval: bars)
        monkeypatch.setattr(scan_service, "get_instrument", lambda _symbol: object())
        monkeypatch.setattr(
            scan_service, "_load_scan_roll_book", lambda _start, _end: RollBook({})
        )
        captured: dict[str, Any] = {}

        def _fake_execute(
            plan: Any, data: Any, cost_model: Any, candidate: Any
        ) -> dict[str, Any]:
            del cost_model
            captured["bars"] = data.execution_bars["rb"]
            captured["execution_interval"] = plan.execution_interval
            captured["roll_adjust"] = plan.roll_adjust
            captured["candidate"] = candidate
            return {
                "candidate_index": candidate.candidate_index,
                "signal_interval": candidate.signal_interval,
                "execution_interval": plan.execution_interval,
                "params": {key: str(value) for key, value in candidate.params.items()},
                "total_return_pct": "1.0",
                "max_drawdown_pct": "-1.0",
                "sharpe": "0.5",
                "round_trips": 1,
            }

        monkeypatch.setattr(scan_service, "_execute_candidate", _fake_execute)

        async def _fake_cost_model(_raw: dict[str, Any]):
            return legacy_cost_model()

        # 扫描是同步执行：成本模型必须由 DB profile 构建，单测注入测试口径。
        monkeypatch.setattr(backtest, "build_job_cost_model", _fake_cost_model)
        return captured

    async def test_scan_filters_bars_by_date_range(
        self, monkeypatch: pytest.MonkeyPatch, _trading_calendar_cache
    ) -> None:
        _extend_calendar_to_2024(_trading_calendar_cache)
        bars = [_scan_bar(SCAN_START + timedelta(days=offset)) for offset in range(5)]
        captured = self._wire_scan(monkeypatch, bars=bars)
        result = await backtest.create_scan(
            _scan_request(start_date=date(2026, 1, 6), end_date=date(2026, 1, 8)),
            _user(8301, "admin"),
        )
        assert [bar.ts.date() for bar in captured["bars"]] == [
            date(2026, 1, 6),
            date(2026, 1, 7),
            date(2026, 1, 8),
        ]
        assert result["grid"] == {"fast_window": ["5", "10"]}
        assert result["execution_interval"] == "day"
        assert result["signal_intervals"] == ["day"]
        assert len(result["results"]) == 2

    async def test_scan_without_dates_keeps_all_bars(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        bars = [_scan_bar(SCAN_START + timedelta(days=offset)) for offset in range(5)]
        captured = self._wire_scan(monkeypatch, bars=bars)
        await backtest.create_scan(
            _scan_request(),
            _user(8301, "admin"),
        )
        assert [(bar.ts, bar.close) for bar in captured["bars"]] == [
            (bar.ts, bar.close) for bar in bars
        ]

    async def test_scan_start_after_end_is_422(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._wire_scan(monkeypatch, bars=[_scan_bar(SCAN_START)])
        with pytest.raises(HTTPException) as exc:
            await backtest.create_scan(
                _scan_request(start_date=date(2026, 1, 10), end_date=date(2026, 1, 5)),
                _user(8301, "admin"),
            )
        assert exc.value.status_code == 422
        assert "起始日期不能晚于结束日期" in str(exc.value.detail)

    async def test_scan_range_without_data_is_422(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        bars = [_scan_bar(SCAN_START)]
        self._wire_scan(monkeypatch, bars=bars)
        with pytest.raises(HTTPException) as exc:
            await backtest.create_scan(
                _scan_request(start_date=date(2026, 2, 1), end_date=date(2026, 2, 10)),
                _user(8301, "admin"),
            )
        assert exc.value.status_code == 422
        assert "内无 day 历史数据" in str(exc.value.detail)

    async def test_scan_invalid_date_format_is_pydantic_422(self) -> None:
        with pytest.raises(PydanticValidationError):
            _scan_request(start_date="2026-13-01")

    async def test_scan_legacy_interval_request_is_422(self) -> None:
        """旧单值 interval 契约删除：extra=forbid 直接 Pydantic 422。"""
        with pytest.raises(PydanticValidationError):
            backtest.ScanRequest(
                symbols=["rb"],
                interval="day",
                grid={"fast_window": [5, 10]},
            )

    async def test_scan_signal_slower_than_execution_is_allowed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A2c/A3：慢执行合法，不再在契约层 422。"""
        captured = self._wire_scan(monkeypatch, bars=[_scan_bar(SCAN_START)])
        slow_signal = Bar(
            symbol="rb",
            interval_minutes=15,
            ts=SCAN_START - timedelta(minutes=15),
            open=Price(Decimal("100")),
            high=Price(Decimal("101")),
            low=Price(Decimal("99")),
            close=Price(Decimal("100")),
            volume=Quantity(Decimal("10")),
            open_interest=Quantity(ZERO),
        )
        monkeypatch.setattr(
            scan_service,
            "load_bars",
            lambda _symbol, interval: [slow_signal] if interval == "15m" else [_scan_bar(SCAN_START)],
        )
        result = await backtest.create_scan(
            _scan_request(signal_intervals=["15m"], execution_interval="day"),
            _user(8301, "admin"),
        )
        assert captured["execution_interval"] == "day"
        assert result["signal_intervals"] == ["15m"]
        assert result["execution_interval"] == "day"
        assert result["pending_stats"]["created"] == 0

    async def test_scan_structure_error_precedes_cost_model(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """设计 §5.1：结构/周期预检先于成本模型构建。"""
        called = False

        async def _should_not_build(_raw: dict[str, Any]):
            nonlocal called
            called = True
            raise AssertionError("非法请求不应构建成本模型")

        monkeypatch.setattr(backtest, "build_job_cost_model", _should_not_build)
        with pytest.raises(HTTPException) as exc:
            await backtest.create_scan(
                _scan_request(signal_intervals=["15m"], execution_interval="2h"),
                _user(8301, "admin"),
            )
        assert exc.value.detail["code"] == "SCAN_EXECUTION_INTERVAL_INVALID"
        assert called is False


class TestScanRollAdjust:
    """B-5：扫描入口与回测任务同口径（默认 ratio、三值透传、非法 422）。"""

    async def test_default_is_ratio(self) -> None:
        assert backtest.ScanRequest(symbols=["rb"]).roll_adjust == "ratio"

    @pytest.mark.parametrize("value", ["difference", "ratio", "none"])
    async def test_request_accepts_three_modes(self, value: str) -> None:
        req = backtest.ScanRequest(symbols=["rb"], roll_adjust=value)
        assert req.roll_adjust == value

    async def test_invalid_roll_adjust_is_pydantic_422(self) -> None:
        with pytest.raises(PydanticValidationError):
            backtest.ScanRequest(symbols=["rb"], roll_adjust="backward")

    async def _scan_plan(
        self, monkeypatch: pytest.MonkeyPatch, **overrides: Any
    ) -> dict[str, Any]:
        bars = [_scan_bar(SCAN_START)]
        monkeypatch.setattr(scan_service, "load_bars", lambda _symbol, _interval: bars)
        monkeypatch.setattr(scan_service, "get_instrument", lambda _symbol: object())
        monkeypatch.setattr(
            scan_service, "_load_scan_roll_book", lambda _start, _end: RollBook({})
        )
        captured: dict[str, Any] = {}

        def _fake_execute(
            plan: Any, data: Any, cost_model: Any, candidate: Any
        ) -> dict[str, Any]:
            del data, cost_model
            captured["roll_adjust"] = plan.roll_adjust
            return {
                "candidate_index": candidate.candidate_index,
                "signal_interval": candidate.signal_interval,
                "execution_interval": plan.execution_interval,
                "params": {key: str(value) for key, value in candidate.params.items()},
                "total_return_pct": "1.0",
                "max_drawdown_pct": "-1.0",
                "sharpe": "0.5",
                "round_trips": 1,
            }

        monkeypatch.setattr(scan_service, "_execute_candidate", _fake_execute)

        async def _fake_cost_model(_raw: dict[str, Any]):
            return legacy_cost_model()

        monkeypatch.setattr(backtest, "build_job_cost_model", _fake_cost_model)
        await backtest.create_scan(_scan_request(**overrides), _user(8301, "admin"))
        return captured

    async def test_scan_legacy_request_defaults_to_ratio(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """旧请求不带 roll_adjust：默认 ratio，行为不变。"""
        captured = await self._scan_plan(monkeypatch)
        assert captured["roll_adjust"] == "ratio"

    @pytest.mark.parametrize("value", ["difference", "ratio", "none"])
    async def test_scan_passes_roll_adjust_to_plan(
        self, monkeypatch: pytest.MonkeyPatch, value: str
    ) -> None:
        captured = await self._scan_plan(monkeypatch, roll_adjust=value)
        assert captured["roll_adjust"] == value


class TestCreateJobRuntimeGate:
    """B8-A：回测入口不得重跑 LEGACY，也不得静默回退 IR 内置回测。"""

    async def _seed(self, db: Database, kind: str) -> tuple[int, str]:
        async with db.session() as session:
            user = models.WebUser(username=f"bt-{kind}", password_hash="x", role="user")
            session.add(user)
            await session.flush()
            user_id = int(user.id)
        strategy = await strategy_service.create_strategy(
            name=f"gate-{kind}", code=CODE, owner_id=user_id, is_admin=False
        )
        if kind == "IR":
            async with db.session() as session:
                version = (
                    await session.execute(
                        select(models.StrategyVersion).where(
                            models.StrategyVersion.strategy_pk == strategy["id"]
                        )
                    )
                ).scalar_one()
                version.kind = "IR"
                version.plan = {
                    "schema_version": 1,
                    "source": "form_generated",
                    "universe": {"mode": "symbols", "symbols": ["rb"]},
                    "timeframes": {"execution": "1m", "evaluation": ["15m"]},
                    "rules": [
                        {
                            "id": "demo",
                            "name": "示例",
                            "summary": "示例规则",
                            "execution": {"timeframe": "1m", "mode": "next_open"},
                        }
                    ],
                }
                version.plan_schema_version = 1
                version.plan_hash = "a" * 64
                version.ir = {"schema_version": 1}
                version.ir_schema_version = 1
                version.compiled_hash = "b" * 64
        return user_id, str(strategy["strategy_id"])

    async def test_legacy_version_is_readonly(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _wire(monkeypatch, db)
        user_id, strategy_id = await self._seed(db, "LEGACY")
        with pytest.raises(HTTPException) as exc:
            await backtest.create_job(
                backtest.JobRequest(
                    symbols=["rb"],
                    strategy_id=strategy_id,
                    signal_intervals=["15m"],
                ),
                _user(user_id),
            )
        assert exc.value.status_code == 422
        assert exc.value.detail["code"] == "LEGACY_BACKTEST_READONLY"

    async def test_ir_version_creates_ir_backtest_job(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """B8-B：IR 版本走 IR 引擎；universe/timeframes/execution 取冻结 PLAN。"""
        _wire(monkeypatch, db)
        user_id, strategy_id = await self._seed(db, "IR")
        captured: dict[str, Any] = {}

        async def _fake_create(spec: Any, *, owner_id: int, enforce_quota: bool) -> str:
            del owner_id, enforce_quota
            captured["spec"] = spec
            return "bt-ir-fake"

        async def _noop(_run_id: str) -> None:
            return None

        async def _noop_audit(*_args: object, **_kwargs: object) -> None:
            return None

        monkeypatch.setattr(backtest, "create_run", _fake_create)
        monkeypatch.setattr(backtest, "enqueue", _noop)
        monkeypatch.setattr(backtest, "record_audit", _noop_audit)
        result = await backtest.create_job(
            backtest.JobRequest(
                symbols=["hc"],  # 请求品种被 PLAN universe 覆盖
                strategy_id=strategy_id,
                signal_intervals=["30m"],  # 请求周期被 PLAN 覆盖
                execution_interval="5m",
            ),
            _user(user_id),
        )
        assert result["run_id"] == "bt-ir-fake"
        spec = captured["spec"]
        assert spec.strategy_kind == "IR"
        assert spec.plan is not None and spec.ir is not None
        assert spec.symbols == ("rb",)
        assert spec.signal_intervals == ("15m",)
        assert spec.execution_interval == "1m"
        assert spec.plan_hash == "a" * 64
