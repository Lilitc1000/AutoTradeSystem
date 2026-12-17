"""回测路由：C16 列表归属/strategy_name、C17 成交分页、C19 默认版本。"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, get_args

import pytest
from fastapi import HTTPException
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy import select

from futures_trading.common.errors import ValidationError
from futures_trading.trading.application import strategy as strategy_service
from futures_trading.trading.application.roll import ROLL_ADJUST_MODES
from futures_trading.trading.application.strategy.backtest import backtest_service as backtest_service
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.router import backtest
from tests.support.cost import legacy_cost_model
from tests.support.strategy_db import code_contract_kwargs, patch_strategy_service_db

pytestmark = pytest.mark.asyncio

CODE = """
from futures_trading.strategy_sdk import Strategy, CodeContext, Bar

class Demo(Strategy):
    name = "demo"
    def on_bar(self, ctx: CodeContext, bar: Bar) -> None:
        pass
"""

# 扫描网格必须是策略版本 params_schema 中的整数参数。
SCAN_PARAMS_SCHEMA = {
    "fast_window": {
        "type": "int",
        "label": "快速均线窗口",
        "default": 12,
        "min": 2,
    },
}


def _user(user_id: int, role: str = "user") -> SimpleNamespace:
    return SimpleNamespace(id=user_id, username=f"u{user_id}", role=role, live_enabled=False)


def _wire(monkeypatch: pytest.MonkeyPatch, db: Database) -> None:
    monkeypatch.setattr(backtest, "database", db)
    monkeypatch.setattr(backtest_service, "database", db)
    patch_strategy_service_db(monkeypatch, db)

    async def _default(*, owner_id: int) -> dict[str, Any]:
        del owner_id
        return _code_strategy()

    monkeypatch.setattr(backtest, "get_default_strategy", _default)


async def _list(
    user: SimpleNamespace,
    *,
    limit: int = 20,
    scope: str = "mine",
    owner_id: int | None = None,
) -> dict[str, object]:
    """直接调用路由时补齐 FastAPI Query 默认值。"""
    return await backtest.list_runs(user, limit=limit, scope=scope, owner_id=owner_id)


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
                    strategy_id="stg-test",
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
                await session.execute(select(models.BacktestRun.id).where(models.BacktestRun.run_id == "bt-user-a"))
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
    async def test_normal_user_sees_only_own(self, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
        await _seed_runs(db)
        _wire(monkeypatch, db)
        result = await _list(_user(8101))
        assert [run["run_id"] for run in result["runs"]] == ["bt-user-a"]
        assert result["runs"][0]["strategy_name"] == "Alpha"
        # R-11.3：列表摘要暴露实际区间（此处创建时落 now）。
        assert result["runs"][0]["start_date"] == datetime(2026, 11, 10, tzinfo=UTC).isoformat()
        assert result["runs"][0]["end_date"] == datetime(2026, 11, 10, tzinfo=UTC).isoformat()

    async def test_normal_user_scope_all_is_403(self, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
        await _seed_runs(db)
        _wire(monkeypatch, db)
        with pytest.raises(HTTPException) as exc:
            await _list(_user(8101), scope="all")
        assert exc.value.status_code == 403

    async def test_normal_user_other_owner_is_403(self, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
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
        assert next(run for run in all_runs["runs"] if run["run_id"] == "bt-user-b")["strategy_name"] is None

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
    async def test_pagination_total_and_order(self, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
        await _seed_runs(db)
        _wire(monkeypatch, db)
        page = await _trades("bt-user-a", _user(8101), offset=1, limit=1)
        assert page["run_id"] == "bt-user-a"
        assert page["total"] == 3
        assert len(page["trades"]) == 1
        assert page["trades"][0]["offset"] == "CLOSE"
        assert Decimal(page["trades"][0]["pnl"]) == Decimal("10")

    async def test_trade_cost_fields_contract(self, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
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
    """回测时间线 API（鉴权/参数转发/空结果）。"""

    async def test_timeline_returns_parquet_payload(self, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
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

    async def test_timeline_other_user_is_404(self, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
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

    async def _set_report(self, db: Database, run_id: str, report: dict[str, Any] | None) -> None:
        async with db.session() as session:
            run = (
                await session.execute(select(models.BacktestRun).where(models.BacktestRun.run_id == run_id))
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
        monkeypatch.setattr(backtest, "load_equity_curve", lambda *_args, **_kwargs: [])
        result = await backtest.get_equity("bt-user-a", _user(8101), max_points=2000)
        assert result == {"run_id": "bt-user-a", "points": []}

    async def test_new_task_returns_parquet_points(self, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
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
            user = models.WebUser(username="bt-owner", password_hash="x", role="user")
            session.add(user)
            await session.flush()
            user_id = int(user.id)
        strategy = await strategy_service.create_strategy(
            name="c19", owner_id=user_id, is_admin=False, **code_contract_kwargs(CODE)
        )
        await strategy_service.add_version(
            strategy["strategy_id"], owner_id=user_id, is_admin=False, **code_contract_kwargs(CODE)
        )
        return _user(user_id), strategy["strategy_id"]

    async def test_missing_version_uses_current_version(self, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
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

    async def test_explicit_missing_version_is_422(self, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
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
    async def test_detail_exposes_actual_range(self, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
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

    async def test_start_after_end_is_422(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def _default(*, owner_id: int) -> dict[str, Any]:
            del owner_id
            return _code_strategy()

        monkeypatch.setattr(backtest, "get_default_strategy", _default)
        with pytest.raises(HTTPException) as exc:
            await backtest.create_job(
                backtest.JobRequest(
                    symbols=["rb"],
                    signal_intervals=["15m"],
                    start_date=date(2026, 1, 10),
                    end_date=date(2026, 1, 5),
                ),
                _user(8101),
            )
        assert exc.value.status_code == 422
        assert "起始日期不能晚于结束日期" in str(exc.value.detail)


class TestRiskLimitsRequest:
    """回测风控软阈值：默认与 RiskEngine 一致、可配置、越界拒绝。"""

    async def test_defaults_match_risk_engine(self) -> None:
        from futures_trading.trading.domain.service.risk_engine import RiskLimits

        defaults = RiskLimits()
        req = backtest.JobRequest(symbols=["rb"])
        assert req.risk_limits is None
        limits = backtest.RiskLimitsRequest()
        assert limits.daily_loss_limit_pct == defaults.daily_loss_limit_pct
        assert limits.slice_drawdown_limit_pct == defaults.slice_drawdown_limit_pct
        assert limits.portfolio_drawdown_limit_pct == defaults.portfolio_drawdown_limit_pct

    async def test_custom_limits_reach_spec(self) -> None:
        req = backtest.JobRequest(
            symbols=["rb"],
            risk_limits={
                "daily_loss_limit_pct": "1.0",
                "slice_drawdown_limit_pct": "0.99",
                "portfolio_drawdown_limit_pct": "0.98",
            },
        )
        spec = backtest_service.BacktestJobSpec.from_dict(req.model_dump(mode="json"))
        assert spec.risk_daily_loss_limit_pct == Decimal("1.0")
        assert spec.risk_slice_drawdown_limit_pct == Decimal("0.99")
        assert spec.risk_portfolio_drawdown_limit_pct == Decimal("0.98")
        assert spec.to_dict()["risk_limits"] == {
            "daily_loss_limit_pct": "1.0",
            "slice_drawdown_limit_pct": "0.99",
            "portfolio_drawdown_limit_pct": "0.98",
        }

    @pytest.mark.parametrize("value", ["0", "-0.1", "1.01"])
    async def test_pydantic_rejects_out_of_range(self, value: str) -> None:
        with pytest.raises(PydanticValidationError):
            backtest.JobRequest(symbols=["rb"], risk_limits={"daily_loss_limit_pct": value})

    async def test_spec_validate_rejects_out_of_range(self) -> None:
        spec = backtest_service.BacktestJobSpec.from_dict(
            {"symbols": ["rb"], "risk_limits": {"daily_loss_limit_pct": "0"}}
        )
        with pytest.raises(ValidationError, match="risk_limits.daily_loss_limit_pct"):
            spec.validate()

    async def test_create_job_passes_risk_limits_to_spec(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _wire(monkeypatch, db)
        captured: dict[str, object] = {}

        async def _fake_create(spec: Any, *, owner_id: int, enforce_quota: bool) -> str:
            del owner_id, enforce_quota
            captured["risk_limits"] = spec.to_dict()["risk_limits"]
            return "bt-risk-limits"

        async def _noop(*_args: object, **_kwargs: object) -> None:
            return None

        monkeypatch.setattr(backtest, "create_run", _fake_create)
        monkeypatch.setattr(backtest, "enqueue", _noop)
        monkeypatch.setattr(backtest, "record_audit", _noop)
        result = await backtest.create_job(
            backtest.JobRequest(
                symbols=["rb"],
                signal_intervals=["15m"],
                risk_limits={
                    "daily_loss_limit_pct": "1.0",
                    "slice_drawdown_limit_pct": "1.0",
                    "portfolio_drawdown_limit_pct": "1.0",
                },
            ),
            _user(8101),
        )
        assert result["run_id"] == "bt-risk-limits"
        assert captured["risk_limits"] == {
            "daily_loss_limit_pct": "1.0",
            "slice_drawdown_limit_pct": "1.0",
            "portfolio_drawdown_limit_pct": "1.0",
        }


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

    async def test_create_job_passes_roll_adjust_to_spec(self, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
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
            backtest.JobRequest(symbols=["rb"], signal_intervals=["15m"], roll_adjust="none"),
            _user(8101),
        )
        assert result["run_id"] == "bt-roll-adjust"
        assert captured["roll_adjust"] == "none"
        assert captured["request_roll_adjust"] == "none"


def _scan_request(**overrides: Any) -> backtest.ScanRequest:
    """扫描契约：多信号周期 + 单执行周期；策略可从请求或默认策略解析。"""
    payload: dict[str, Any] = {
        "symbols": ["rb"],
        "signal_intervals": ["day"],
        "execution_interval": "day",
        "grid": {"fast_window": [5, 10]},
    }
    payload.update(overrides)
    return backtest.ScanRequest(**payload)


def _code_strategy() -> dict[str, Any]:
    """默认/显式 CODE 策略的版本快照（供路由测试，不入库）。"""
    plan = {
        "schema_version": 1,
        "source": "form_generated",
        "universe": {"mode": "symbols", "symbols": ["rb"]},
        "timeframes": {"execution": "day", "evaluation": ["day"]},
        "rules": [
            {
                "id": "demo",
                "name": "示例",
                "summary": "示例规则",
                "execution": {"timeframe": "day", "mode": "next_open"},
            }
        ],
    }
    version = {
        "version": 1,
        "kind": "CODE",
        "params": {"fast_window": 12},
        "code": CODE,
        "code_hash": "h" * 64,
        "params_schema": SCAN_PARAMS_SCHEMA,
        "plan": plan,
        "plan_schema_version": 1,
        "plan_hash": "a" * 64,
        "code_entrypoints": {"demo": "Demo"},
        "runnable": True,
    }
    return {
        "strategy_id": "stg-default",
        "name": "默认策略",
        "current_version": 1,
        "versions": [version],
        "source_template_key": "DEFAULT_TREND_ATR",
    }


async def _seed_scan_strategy(
    db: Database, *, kind: str, plan: dict[str, Any] | None = None
) -> tuple[SimpleNamespace, str]:
    async with db.session() as session:
        user = models.WebUser(username=f"scan-{kind}", password_hash="x", role="admin")
        session.add(user)
        await session.flush()
        user_id = int(user.id)
    strategy = await strategy_service.create_strategy(
        name=f"scan-{kind}",
        **code_contract_kwargs(CODE),
        params_schema=SCAN_PARAMS_SCHEMA,
        owner_id=user_id,
        is_admin=True,
    )
    async with db.session() as session:
        version = (
            await session.execute(
                select(models.StrategyVersion).where(models.StrategyVersion.strategy_pk == strategy["id"])
            )
        ).scalar_one()
        version.kind = kind
        version.plan = plan
        version.plan_schema_version = 1 if plan is not None else None
        version.plan_hash = "a" * 64 if plan is not None else None
        if kind == "IR":
            version.ir = {"schema_version": 1}
            version.ir_schema_version = 1
            version.compiled_hash = "b" * 64
    return _user(user_id, "admin"), str(strategy["strategy_id"])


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


class TestScanStrategyDispatch:
    async def test_router_does_not_expose_sandbox_execution(self) -> None:
        """INV-SCAN-01：router 不再持有沙箱执行入口，只经 submit_scan 投递。"""
        assert not hasattr(backtest, "run_sandboxed_scan")
        assert hasattr(backtest, "submit_scan")

    async def _wire_scan(
        self, monkeypatch: pytest.MonkeyPatch, *, result: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        captured: dict[str, Any] = {}

        async def _fake_cost(_raw: dict[str, Any]):
            return legacy_cost_model()

        async def _fake_submit(raw: dict[str, Any], snapshot: dict[str, Any]) -> dict[str, Any]:
            captured["raw"] = raw
            captured["snapshot"] = snapshot
            return result or {
                "strategy_id": raw.get("strategy_id"),
                "strategy_version": raw.get("strategy_version"),
                "signal_intervals": raw.get("signal_intervals"),
                "execution_interval": raw.get("execution_interval"),
                "grid": {},
                "candidate_count": 1,
                "evaluated_count": 1,
                "partial": False,
                "results": [],
                "failures": [],
            }

        monkeypatch.setattr(backtest, "build_job_cost_model", _fake_cost)
        # S8b：router 只投递/等待，不再调用 run_sandboxed_scan。
        monkeypatch.setattr(backtest, "submit_scan", _fake_submit)
        return captured

    async def test_code_scan_runs_in_sandbox(self, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
        _wire(monkeypatch, db)
        captured = await self._wire_scan(monkeypatch)
        user, strategy_id = await _seed_scan_strategy(
            db,
            kind="CODE",
            plan=_code_strategy()["versions"][0]["plan"],
        )
        result = await backtest.create_scan(_scan_request(strategy_id=strategy_id), user)
        assert captured["raw"]["strategy_code"] == CODE
        assert captured["raw"]["strategy_id"] == strategy_id
        assert captured["raw"]["strategy_version"] == 1
        assert captured["raw"]["base_params"] is not None
        assert captured["snapshot"]["profiles"]
        assert result["strategy_id"] == strategy_id

    async def test_legacy_scan_is_422(self, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
        _wire(monkeypatch, db)
        await self._wire_scan(monkeypatch)
        user, strategy_id = await _seed_scan_strategy(db, kind="LEGACY")
        with pytest.raises(HTTPException) as exc:
            await backtest.create_scan(_scan_request(strategy_id=strategy_id), user)
        assert exc.value.status_code == 422
        assert exc.value.detail["code"] == "LEGACY_BACKTEST_READONLY"

    async def test_default_strategy_used_when_absent(self, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
        _wire(monkeypatch, db)
        captured = await self._wire_scan(monkeypatch)

        async def _default(*, owner_id: int) -> dict[str, Any]:
            del owner_id
            return _code_strategy()

        monkeypatch.setattr(backtest, "get_default_strategy", _default)
        result = await backtest.create_scan(_scan_request(), _user(8301, "admin"))
        assert captured["raw"]["strategy_id"] == "stg-default"
        assert result["strategy_id"] == "stg-default"

    async def test_no_default_strategy_is_422(self, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
        _wire(monkeypatch, db)

        async def _none(*, owner_id: int) -> None:
            del owner_id
            return None

        monkeypatch.setattr(backtest, "get_default_strategy", _none)
        with pytest.raises(HTTPException) as exc:
            await backtest.create_scan(_scan_request(), _user(8301, "admin"))
        assert exc.value.status_code == 422
        assert exc.value.detail["code"] == "STRATEGY_REQUIRED"

    async def test_structure_error_precedes_cost_model(self, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
        """设计 §5.1：结构/周期预检先于成本模型构建。"""
        _wire(monkeypatch, db)

        async def _default(*, owner_id: int) -> dict[str, Any]:
            del owner_id
            return _code_strategy()

        called = False

        async def _should_not_build(_raw: dict[str, Any]):
            nonlocal called
            called = True
            raise AssertionError("非法请求不应构建成本模型")

        monkeypatch.setattr(backtest, "get_default_strategy", _default)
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


class TestCreateJobRuntimeGate:
    """回测入口不得重跑 LEGACY，也不得静默回退 IR 内置回测。"""

    async def _seed(self, db: Database, kind: str) -> tuple[int, str]:
        async with db.session() as session:
            user = models.WebUser(username=f"bt-{kind}", password_hash="x", role="user")
            session.add(user)
            await session.flush()
            user_id = int(user.id)
        strategy = await strategy_service.create_strategy(
            name=f"gate-{kind}", owner_id=user_id, is_admin=False, **code_contract_kwargs(CODE)
        )
        if kind == "LEGACY":
            async with db.session() as session:
                version = (
                    await session.execute(
                        select(models.StrategyVersion).where(models.StrategyVersion.strategy_pk == strategy["id"])
                    )
                ).scalar_one()
                version.kind = "LEGACY"
                version.plan = None
                version.plan_schema_version = None
                version.plan_hash = None
        if kind == "IR":
            async with db.session() as session:
                version = (
                    await session.execute(
                        select(models.StrategyVersion).where(models.StrategyVersion.strategy_pk == strategy["id"])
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

    async def test_legacy_version_is_readonly(self, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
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

    async def test_ir_version_creates_ir_backtest_job(self, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
        """IR 版本走 IR 引擎；universe/timeframes/execution 取冻结 PLAN。"""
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
