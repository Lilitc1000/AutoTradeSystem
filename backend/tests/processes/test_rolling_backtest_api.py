"""Batch B 验收 W-RU-06/09 API：auto 回测创建校验、scan 422、run 派生字段、逐日名单 artifact。"""

from __future__ import annotations

import copy
from datetime import date, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from futures_trading.common.security import hash_password
from futures_trading.trading.application import strategy as strategy_service
from futures_trading.trading.application.strategy.backtest import backtest_service, rolling_store
from futures_trading.trading.domain.universe import auto_universe_policy
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.router import backtest
from tests.support.rolling import POLICY, ir_payload, ir_plan

pytestmark = [pytest.mark.asyncio, pytest.mark.db]

AUTO_CODE = """
from futures_trading.strategy_sdk import Strategy, Bar, CodeContext

class RollingApiDemo(Strategy):
    def on_bar(self, ctx: CodeContext, bar: Bar) -> None:
        pass
"""

AUTO_CODE_PLAN: dict[str, Any] = {
    "schema_version": 1,
    "source": "custom_code",
    "universe": copy.deepcopy(POLICY),
    "timeframes": {"execution": "15m", "evaluation": ["15m"]},
    "rules": [
        {
            "id": "demo",
            "name": "示例",
            "summary": "示例规则",
            "execution": {"timeframe": "15m", "mode": "next_open"},
        }
    ],
}


def _rolling_user(user_id: int, role: str = "user") -> SimpleNamespace:
    return SimpleNamespace(id=user_id, username=f"u{user_id}", role=role, live_enabled=False)


async def _seed_rolling_user(db: Database, uid: int, role: str = "user") -> SimpleNamespace:
    async with db.session() as session:
        user = models.WebUser(
            id=uid,
            username=f"roll-{uid}",
            password_hash=hash_password("password8"),
            role=role,
            live_enabled=role == "admin",
        )
        session.add(user)
        await session.flush()
    return _rolling_user(uid, role)


async def _seed_auto_code(_db: Database, uid: int, name: str = "auto-code") -> tuple[str, dict[str, Any]]:
    result = await strategy_service.create_strategy(
        name=name,
        mode="CODE",
        plan=copy.deepcopy(AUTO_CODE_PLAN),
        source_code=AUTO_CODE,
        code={"entrypoints": {"demo": "RollingApiDemo"}},
        owner_id=uid,
        is_admin=False,
    )
    return str(result["strategy_id"]), result


async def _seed_auto_ir(_db: Database, uid: int, name: str = "auto-ir") -> tuple[str, dict[str, Any]]:
    result = await strategy_service.create_strategy(
        name=name,
        mode="IR",
        plan=ir_plan(),
        ir=ir_payload(),
        owner_id=uid,
        is_admin=False,
    )
    return str(result["strategy_id"]), result


@pytest.fixture
def wired(db: Database, monkeypatch: pytest.MonkeyPatch) -> Database:
    monkeypatch.setattr(backtest, "database", db)
    monkeypatch.setattr(backtest, "read_progress", _no_progress)
    monkeypatch.setattr(backtest, "record_audit", _noop_backtest_audit)
    monkeypatch.setattr(backtest, "enqueue", _noop_enqueue)
    from tests.support.strategy_db import patch_strategy_service_db

    patch_strategy_service_db(monkeypatch, db)
    return db


async def _no_progress(*_args: Any, **_kwargs: Any) -> int:
    return 0


async def _noop_backtest_audit(*_args: Any, **_kwargs: Any) -> None:
    return None


async def _noop_enqueue(*_args: Any, **_kwargs: Any) -> None:
    return None


class TestCreateAutoJob:
    async def test_code_job_validation_and_frozen_policy(
        self, wired: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        user = await _seed_rolling_user(wired, 9101)
        strategy_id, _strategy = await _seed_auto_code(wired, 9101)
        captured: dict[str, Any] = {}

        async def _fake_create(spec: Any, *, owner_id: int | None = None, enforce_quota: bool = False) -> str:
            del enforce_quota
            spec.validate()
            captured["spec"] = spec
            captured["owner_id"] = owner_id
            return "bt-auto-code"

        monkeypatch.setattr(backtest, "create_run", _fake_create)
        # 客户端传 symbols（即使带日期）→ 422 UNIVERSE_SYMBOLS_FORBIDDEN，不落库
        with pytest.raises(HTTPException) as exc:
            await backtest.create_job(
                backtest.JobRequest(
                    symbols=["rb"],
                    strategy_id=strategy_id,
                    start_date=date(2025, 12, 8),
                    end_date=date(2025, 12, 12),
                    signal_intervals=["15m"],
                    execution_interval="15m",
                ),
                user,
            )
        assert exc.value.status_code == 422
        assert exc.value.detail["code"] == "UNIVERSE_SYMBOLS_FORBIDDEN"
        assert "spec" not in captured
        # 缺起止日期 → 422 ROLLING_BACKTEST_RANGE_REQUIRED
        for start, end in ((None, date(2025, 12, 12)), (date(2025, 12, 8), None), (None, None)):
            with pytest.raises(HTTPException) as exc2:
                await backtest.create_job(
                    backtest.JobRequest(
                        strategy_id=strategy_id,
                        start_date=start,
                        end_date=end,
                        signal_intervals=["15m"],
                        execution_interval="15m",
                    ),
                    user,
                )
            assert exc2.value.status_code == 422
            assert exc2.value.detail["code"] == "ROLLING_BACKTEST_RANGE_REQUIRED"
        # 省略 symbols + 必填日期：成功；请求快照写冻结 auto policy、symbols=[]、不落库符号
        result = await backtest.create_job(
            backtest.JobRequest(
                strategy_id=strategy_id,
                start_date=date(2025, 12, 8),
                end_date=date(2025, 12, 12),
                signal_intervals=["15m"],
                execution_interval="15m",
                warmup_bars=20,
            ),
            user,
        )
        assert result["run_id"] == "bt-auto-code"
        spec = captured["spec"]
        assert captured["owner_id"] == 9101
        assert spec.universe_policy == POLICY
        assert spec.symbols == ()
        assert spec.strategy_kind == "CODE"
        assert spec.start_date == date(2025, 12, 8) and spec.end_date == date(2025, 12, 12)
        assert spec.warmup_bars == 20
        payload = spec.to_dict()
        assert payload["symbols"] == []
        assert payload["universe_policy"] == POLICY
        assert payload["plan"] is None and payload["strategy_code"] == AUTO_CODE

    async def test_ir_job_validation_and_frozen_plan(self, wired: Database, monkeypatch: pytest.MonkeyPatch) -> None:
        user = await _seed_rolling_user(wired, 9102)
        strategy_id, _strategy = await _seed_auto_ir(wired, 9102)
        captured: dict[str, Any] = {}

        async def _fake_create(spec: Any, *, owner_id: int | None = None, enforce_quota: bool = False) -> str:
            del owner_id, enforce_quota
            spec.validate()
            captured["spec"] = spec
            return "bt-auto-ir"

        monkeypatch.setattr(backtest, "create_run", _fake_create)
        with pytest.raises(HTTPException) as exc:
            await backtest.create_job(
                backtest.JobRequest(
                    symbols=["rb"],
                    strategy_id=strategy_id,
                    start_date=date(2025, 12, 8),
                    end_date=date(2025, 12, 12),
                ),
                user,
            )
        assert exc.value.status_code == 422 and exc.value.detail["code"] == "UNIVERSE_SYMBOLS_FORBIDDEN"
        with pytest.raises(HTTPException) as exc2:
            await backtest.create_job(
                backtest.JobRequest(strategy_id=strategy_id, start_date=date(2025, 12, 8)),
                user,
            )
        assert exc2.value.status_code == 422 and exc2.value.detail["code"] == "ROLLING_BACKTEST_RANGE_REQUIRED"
        # auto IR 允许 warmup；IR 快照 universe 为 auto policy（无 symbols）；IR 计划/IR 哈希随版本冻结
        result = await backtest.create_job(
            backtest.JobRequest(
                strategy_id=strategy_id,
                start_date=date(2025, 12, 8),
                end_date=date(2025, 12, 19),
                warmup_bars=3,
            ),
            user,
        )
        assert result["run_id"] == "bt-auto-ir"
        spec = captured["spec"]
        assert spec.strategy_kind == "IR"
        assert spec.symbols == ()
        assert spec.universe_policy == POLICY
        assert spec.plan is not None and auto_universe_policy(spec.plan) == POLICY
        assert spec.ir is not None and spec.ir["universe"] == POLICY
        assert spec.plan_hash and len(spec.plan_hash) == 64
        assert spec.compiled_hash and len(spec.compiled_hash) == 64
        assert spec.warmup_bars == 3
        assert spec.signal_intervals == ("15m",) and spec.execution_interval == "15m"
        payload = spec.to_dict()
        assert payload["universe_policy"] == POLICY and payload["symbols"] == []

    async def test_auto_spec_rejects_client_symbols_and_missing_range_directly(self) -> None:
        from futures_trading.common.errors import ValidationError
        from futures_trading.trading.domain.universe import UniverseError

        base = {
            "symbols": [],
            "interval": "15m",
            "strategy_kind": "CODE",
            "strategy_code": AUTO_CODE,
            "universe_policy": copy.deepcopy(POLICY),
            "signal_intervals": ["15m"],
            "execution_interval": "15m",
            "start_date": "2025-12-08",
            "end_date": "2025-12-12",
        }
        with pytest.raises(UniverseError) as exc:
            backtest_service.BacktestJobSpec.from_dict({**base, "symbols": ["rb"]})
        assert exc.value.code == "UNIVERSE_SYMBOLS_FORBIDDEN"
        assert exc.value.status_code == 422
        spec_no_range = backtest_service.BacktestJobSpec.from_dict({**base, "start_date": None, "end_date": None})
        with pytest.raises(UniverseError) as exc2:
            spec_no_range.validate()
        assert exc2.value.code == "ROLLING_BACKTEST_RANGE_REQUIRED"
        # static IR warmup 仍被拒绝（旧契约保持）；auto IR 允许
        static_ir_raw = {
            "symbols": ["rb"],
            "interval": "15m",
            "strategy_kind": "IR",
            "plan": {
                "schema_version": 1,
                "source": "form_generated",
                "universe": {"mode": "symbols", "symbols": ["rb"]},
                "timeframes": {"execution": "1m", "evaluation": ["15m"]},
                "rules": [
                    {"id": "s1", "name": "s", "summary": "s", "execution": {"timeframe": "1m", "mode": "next_open"}}
                ],
            },
            "start_date": "2025-12-08",
            "warmup_bars": 5,
        }
        with pytest.raises(ValidationError, match="仅支持 CODE"):
            backtest_service.BacktestJobSpec.from_dict(static_ir_raw).validate()


class TestAutoScan422:
    async def test_auto_code_and_ir_scan_are_422_even_with_symbols(
        self, wired: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        admin = await _seed_rolling_user(wired, 9103, role="admin")
        code_sid, _ = await _seed_auto_code(wired, 9103, name="auto-scan-code")
        ir_sid, _ = await _seed_auto_ir(wired, 9103, name="auto-scan-ir")

        async def _forbidden_submit(*_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError("auto 策略 scan 不得投递/启动候选")

        monkeypatch.setattr(backtest, "submit_scan", _forbidden_submit)
        request = backtest.ScanRequest(
            symbols=["rb"],
            signal_intervals=["15m"],
            execution_interval="15m",
            strategy_id=code_sid,
            params={},
            grid={},
        )
        for sid in (code_sid, ir_sid):
            req = request.model_copy(update={"strategy_id": sid})
            with pytest.raises(HTTPException) as exc:
                await backtest.create_scan(req, admin)
            assert exc.value.status_code == 422
            assert exc.value.detail["code"] == "UNIVERSE_SCAN_UNSUPPORTED"
            assert exc.value.detail["context"]["strategy_id"] == sid
        # 省略 symbols 的 scan 请求也先命中 auto 422（不被 Pydantic 抢先错误码）
        empty = backtest.ScanRequest(strategy_id=code_sid, signal_intervals=["15m"], execution_interval="15m")
        with pytest.raises(HTTPException) as exc3:
            await backtest.create_scan(empty, admin)
        assert exc3.value.status_code == 422 and exc3.value.detail["code"] == "UNIVERSE_SCAN_UNSUPPORTED"


class TestRunDerivedFieldsAndUniverseEndpoint:
    async def _seed_runs(
        self, db: Database, uid: int, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
    ) -> dict[str, Any]:
        summary = {
            "mode": "auto_turnover",
            "policy_hash": "b" * 64,
            "catalog_digest": "c" * 64,
            "catalog_digests": ["c" * 64],
            "timeline_hash": "d" * 64,
            "start_date": "2025-12-08",
            "end_date": "2025-12-19",
            "member_union": ["hc", "rb"],
            "member_union_count": 2,
            "candidate_union_count": 59,
            "adjustment_count": 3,
            "blocked_windows": [
                {
                    "start_date": "2025-12-17",
                    "end_date": "2025-12-17",
                    "trading_day_count": 1,
                    "degraded_days": ["2025-12-17"],
                    "reason": "UNIVERSE_DATA_UNAVAILABLE",
                }
            ],
            "degraded_days": ["2025-12-17"],
            "zero_member_days": ["2025-12-18"],
            "evaluated_days": 9,
            "trading_day_count": 10,
            "warmup": {
                "requested_bars": 20,
                "entries": [],
                "expected_total": 0,
                "actual_total": 0,
                "insufficient": False,
            },
            "gate": {"rejected_opens": 2},
            "exit_only_held_at_end": [],
            "exit_only_released": [],
            "memory": {"estimated_peak_mb": 40.0, "budget_mb": 1536.0},
            "non_pit": True,
            "non_pit_note": "non-pit",
            "artifact": "universe_timeline.json.gz",
        }
        artifact = {
            "schema_version": 1,
            "run_id": "bt-auto-done",
            "universe_policy": POLICY,
            "policy_hash": "b" * 64,
            "range": {"start_date": "2025-12-08", "end_date": "2025-12-19"},
            "timeline_hash": "d" * 64,
            "summary": summary,
            "days": [
                {
                    "effective_trading_day": "2025-12-08",
                    "as_of_trading_day": "2025-12-05",
                    "status": "APPLIED",
                    "active": ["hc", "rb"],
                    "exit_only": [],
                    "entered": ["hc", "rb"],
                    "removed": [],
                    "entry_blocked": False,
                    "degraded": False,
                    "members": [],
                    "scores": [],
                    "exclusions": [],
                    "counts": {},
                    "snapshot_hash": "e" * 64,
                    "catalog_digest": "c" * 64,
                    "input_digest": "f" * 64,
                    "reason": None,
                    "reason_message": None,
                    "exit_only_reasons": {},
                    "retained_from_as_of": None,
                }
            ],
        }
        monkeypatch.setattr(rolling_store, "BACKTEST_ROOT", tmp_path / "backtest")
        rolling_store.save_universe_timeline("bt-auto-done", artifact)
        async with db.session() as session:
            session.add_all(
                [
                    models.BacktestRun(
                        run_id="bt-static-old",
                        owner_id=uid,
                        strategy_id="static-sid",
                        param_version=1,
                        universe=["rb"],
                        interval_minutes=1440,
                        start_date=datetime(2025, 1, 1),
                        end_date=datetime(2025, 6, 1),
                        status="FINISHED",
                        progress=100,
                        cancel_requested=False,
                        request={"symbols": ["rb"], "interval": "day", "strategy_kind": "CODE"},
                        report={"config": {"universe": ["rb"], "strategy_name": "old"}, "metrics": {}},
                    ),
                    models.BacktestRun(
                        run_id="bt-auto-pending",
                        owner_id=uid,
                        strategy_id="auto-sid",
                        param_version=1,
                        universe=[],
                        interval_minutes=15,
                        start_date=datetime(2025, 12, 8),
                        end_date=datetime(2025, 12, 19),
                        status="PENDING",
                        progress=0,
                        cancel_requested=False,
                        request={
                            "symbols": [],
                            "universe_policy": copy.deepcopy(POLICY),
                            "strategy_kind": "CODE",
                            "start_date": "2025-12-08",
                            "end_date": "2025-12-19",
                        },
                        report=None,
                    ),
                    models.BacktestRun(
                        run_id="bt-auto-done",
                        owner_id=uid,
                        strategy_id="auto-sid",
                        param_version=1,
                        universe=["rb", "hc"],
                        interval_minutes=15,
                        start_date=datetime(2025, 12, 8),
                        end_date=datetime(2025, 12, 19),
                        status="FINISHED",
                        progress=100,
                        cancel_requested=False,
                        request={
                            "symbols": [],
                            "universe_policy": copy.deepcopy(POLICY),
                            "strategy_kind": "CODE",
                            "start_date": "2025-12-08",
                            "end_date": "2025-12-19",
                        },
                        report={"config": {"universe": summary, "universe_policy": copy.deepcopy(POLICY)}},
                    ),
                    models.BacktestRun(
                        run_id="bt-auto-failed",
                        owner_id=uid,
                        strategy_id="auto-sid",
                        param_version=1,
                        universe=[],
                        interval_minutes=15,
                        start_date=datetime(2025, 12, 8),
                        end_date=datetime(2025, 12, 19),
                        status="FAILED",
                        progress=0,
                        cancel_requested=False,
                        request={
                            "symbols": [],
                            "universe_policy": copy.deepcopy(POLICY),
                            "strategy_kind": "CODE",
                        },
                        report=None,
                        error="UNIVERSE_NO_EVALUABLE_DAY: all degraded",
                    ),
                ]
            )
            await session.flush()
        return {"artifact": artifact, "summary": summary}

    async def test_list_and_detail_derived_universe_fields(
        self, wired: Database, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
    ) -> None:
        uid = 9110
        user = await _seed_rolling_user(wired, uid)
        await self._seed_runs(wired, uid, monkeypatch, tmp_path)
        listing = await backtest.list_runs(user, limit=20, scope="mine", owner_id=None)
        rows = {row["run_id"]: row for row in listing["runs"]}
        # static/旧行：不补 auto 字段
        static = rows["bt-static-old"]
        assert static["universe_mode"] == "symbols"
        assert static["universe_policy"] is None and static["universe_summary"] is None
        # auto 待跑：名单生成中（不能用 0 成员冒充）
        pending = rows["bt-auto-pending"]
        assert pending["universe_mode"] == "auto_turnover"
        assert pending["universe_policy"] == POLICY
        assert pending["universe_summary"]["state"] == "GENERATING"
        assert pending["universe_summary"]["ready"] is False
        assert pending["universe_summary"]["label"] == "名单生成中"
        assert pending["universe_summary"]["member_union_count"] is None
        # auto 完成：摘要来自报告 config.universe（不含逐日全量）
        done = rows["bt-auto-done"]
        assert done["universe_mode"] == "auto_turnover"
        assert done["universe_policy"] == POLICY
        summary = done["universe_summary"]
        assert summary["state"] == "READY" and summary["ready"] is True
        assert summary["timeline_hash"] == "d" * 64
        assert summary["member_union_count"] == 2
        assert summary["adjustment_count"] == 3
        assert summary["blocked_day_count"] == 1 and summary["degraded_day_count"] == 1
        assert summary["zero_member_days"] == ["2025-12-18"]
        assert "days" not in summary
        assert summary["warmup"]["requested_bars"] == 20
        # auto 失败：UNAVAILABLE，不伪装 0 成员/READY
        failed = rows["bt-auto-failed"]
        assert failed["universe_summary"]["state"] == "UNAVAILABLE"
        assert failed["universe_summary"]["ready"] is False
        assert failed["universe_summary"]["member_union_count"] is None
        assert "UNIVERSE_NO_EVALUABLE_DAY" in failed["universe_summary"]["error"]
        # 详情同样带派生字段
        detail = await backtest.get_run("bt-auto-done", user)
        assert detail["universe_mode"] == "auto_turnover"
        assert detail["universe_policy"] == POLICY
        assert detail["universe_summary"]["timeline_hash"] == "d" * 64
        static_detail = await backtest.get_run("bt-static-old", user)
        assert static_detail["universe_mode"] == "symbols" and static_detail["universe_summary"] is None

    async def test_universe_endpoint_artifact_404_422_and_visibility(
        self, wired: Database, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
    ) -> None:
        uid = 9111
        user = await _seed_rolling_user(wired, uid)
        other = await _seed_rolling_user(wired, 9112)
        seeded = await self._seed_runs(wired, uid, monkeypatch, tmp_path)
        # auto 完成：读取 artifact（gzip 逐日名单）
        payload = await backtest.get_run_universe("bt-auto-done", user)
        assert payload == seeded["artifact"]
        assert payload["universe_policy"] == POLICY
        assert payload["days"][0]["effective_trading_day"] == "2025-12-08"
        assert payload["days"][0]["active"] == ["hc", "rb"]
        # static/旧报告：422 UNIVERSE_NOT_APPLICABLE
        with pytest.raises(HTTPException) as exc:
            await backtest.get_run_universe("bt-static-old", user)
        assert exc.value.status_code == 422 and exc.value.detail["code"] == "UNIVERSE_NOT_APPLICABLE"
        # auto 但 artifact 缺失（pending/failed）：404 UNIVERSE_TIMELINE_NOT_FOUND，不伪造
        for run_id in ("bt-auto-pending", "bt-auto-failed"):
            with pytest.raises(HTTPException) as exc2:
                await backtest.get_run_universe(run_id, user)
            assert exc2.value.status_code == 404
            assert exc2.value.detail["code"] == "UNIVERSE_TIMELINE_NOT_FOUND"
        # 不存在/不可见：404（不泄露存在性）
        with pytest.raises(HTTPException) as exc3:
            await backtest.get_run_universe("bt-auto-done", other)
        assert exc3.value.status_code == 404 and exc3.value.detail["code"] == "BACKTEST_RUN_NOT_FOUND"
        # 损坏 artifact 同样 404，不返回旧/部分内容
        path = rolling_store.universe_timeline_path("bt-auto-done")
        path.write_bytes(b"not-gzip")
        with pytest.raises(HTTPException) as exc4:
            await backtest.get_run_universe("bt-auto-done", user)
        assert exc4.value.status_code == 404 and exc4.value.detail["code"] == "UNIVERSE_TIMELINE_NOT_FOUND"


async def test_rolling_cost_symbols_cover_selected_groups_only() -> None:
    symbols = backtest_service._rolling_cost_symbols(POLICY)
    assert {"rb", "hc", "zn", "cu", "al"} <= set(symbols)
    assert "ni" not in symbols  # GATE_100K
    assert "i" not in symbols  # GATE_100K
    gate_500 = {**POLICY, "eligibility_groups": ["GATE_500K"]}
    gate_500_symbols = backtest_service._rolling_cost_symbols(gate_500)
    assert gate_500_symbols and "rb" not in gate_500_symbols and "cu" not in gate_500_symbols
