"""Wave S3-C：结算单拉取观测 API（admin-only）与运维 CLI（W3-17）。

守住的边界（docs/agents/settlement-fetch-design.md §11/§13）：

- ``GET /api/trading/settlements/fetch/summary`` / ``.../jobs`` 仅管理员，
  普通用户 403；响应字段白名单，不含原文、凭证、客户号/PII；
- summary 的 ``success_rate`` 口径 = ``SUCCESS / (SUCCESS+EMPTY+EXHAUSTED
  - no_new_settlement)``，“无新结算单”的 EMPTY 不计入分母；
  含 ``oldest_pending_age`` / ``max_attempt`` / ``last_error_code`` /
  ``fetcher_heartbeat``；
- ``--retry`` 允许 ``EXHAUSTED`` 与 ``NO_NEW_SETTLEMENT`` 的 ``EMPTY``
  复活为 ``PENDING``（人工复活唯一入口），其它状态拒绝且不改行；
- CLI 参数错误/业务拒绝返回非 0，输出不含敏感信息。
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from fastapi import HTTPException

from futures_trading.trading.application import settlement_fetch as jobs
from futures_trading.trading.application import (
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
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.router import settlement_observability as observability_module
from futures_trading.trading.router import trading_shared

pytestmark = pytest.mark.asyncio

CST = ZoneInfo("Asia/Shanghai")
DAY = date(2026, 11, 3)
NOW = datetime(2026, 11, 3, 19, 0, tzinfo=CST)
_CLI_PATH = Path(__file__).resolve().parents[3] / "scripts" / "agent" / "settlement_fetch.py"


def _admin() -> SimpleNamespace:
    return SimpleNamespace(id=9401, username="fetch-admin", role="admin", live_enabled=True)


def _user() -> SimpleNamespace:
    return SimpleNamespace(id=9402, username="fetch-user", role="user", live_enabled=False)


def _wire(monkeypatch: pytest.MonkeyPatch, db: Database) -> None:
    monkeypatch.setattr(trading_shared, "database", db)
    monkeypatch.setattr(jobs, "database", db)
    monkeypatch.setattr(strategy_catalog, "database", db)
    monkeypatch.setattr(strategy_instance_batch, "database", db)
    monkeypatch.setattr(strategy_instance_query, "database", db)
    monkeypatch.setattr(strategy_instance_lifecycle, "database", db)
    monkeypatch.setattr(strategy_instance_service, "database", db)
    monkeypatch.setattr(strategy_runtime_observation, "database", db)
    monkeypatch.setattr(strategy_state_payload, "database", db)
    monkeypatch.setattr(strategy_state_service, "database", db)
    monkeypatch.setattr(strategy_version_service, "database", db)
def _load_cli() -> Any:
    spec = importlib.util.spec_from_file_location("settlement_fetch_cli", _CLI_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def _seed_accounts(
    db: Database,
    account_ids: list[int],
    *,
    profiles: dict[int, str] | None = None,
    is_active: bool = True,
) -> None:
    async with db.session() as session:
        for account_id in account_ids:
            session.add(
                models.TradeAccount(
                    id=account_id,
                    owner_id=None,
                    name=f"fetch-{account_id}",
                    broker_id="9999",
                    # 故意放入敏感特征串：响应绝不能回显客户号/凭证。
                    user_id=f"CLIENT-SECRET-{account_id}",
                    encrypted_password="SECRETPASS",
                    md_front="tcp://md",
                    trade_front=f"tcp://td-{account_id}",
                    is_active=is_active,
                    ctp_session_profile=(profiles or {}).get(account_id, "STANDARD"),
                )
            )
        await session.flush()


async def _add_job(
    db: Database,
    account_id: int,
    *,
    status: str,
    attempts: int = 0,
    last_error_code: str | None = None,
    last_error_msg: str | None = None,
    created_at: datetime = NOW,
    updated_at: datetime = NOW,
    window_deadline: datetime | None = None,
) -> int:
    async with db.session() as session:
        row = models.SettlementFetchJob(
            account_id=account_id,
            trading_day=DAY,
            source="ctp",
            status=status,
            priority=0,
            attempts=attempts,
            max_attempts=6,
            next_attempt_at=created_at,
            window_deadline=window_deadline or NOW + timedelta(hours=4),
            trigger="schedule",
            last_error_code=last_error_code,
            last_error_msg=last_error_msg,
            created_at=created_at,
            updated_at=updated_at,
        )
        session.add(row)
        await session.flush()
        return int(row.id)


async def _job_status(db: Database, job_id: int) -> models.SettlementFetchJob | None:
    async with db.session() as session:
        return await session.get(models.SettlementFetchJob, job_id)


# ------------------------------------------------------------------ 鉴权


async def test_summary_requires_admin(db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    _wire(monkeypatch, db)
    with pytest.raises(HTTPException) as exc:
        await observability_module.settlement_fetch_summary(_user())
    assert exc.value.status_code == 403


async def test_jobs_requires_admin(db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    _wire(monkeypatch, db)
    with pytest.raises(HTTPException) as exc:
        await observability_module.settlement_fetch_jobs_list(_user())
    assert exc.value.status_code == 403


# ------------------------------------------------------------------ summary


async def test_summary_counts_success_rate_and_heartbeat(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    _wire(monkeypatch, db)
    await _seed_accounts(db, [93001, 93002, 93003, 93004, 93005])
    await _add_job(db, 93001, status=jobs.STATUS_SUCCESS, attempts=1)
    await _add_job(db, 93002, status=jobs.STATUS_EMPTY, attempts=2, last_error_code="EMPTY")
    await _add_job(
        db,
        93003,
        status=jobs.STATUS_EXHAUSTED,
        attempts=6,
        last_error_code="NETWORK",
        updated_at=NOW + timedelta(minutes=5),
    )
    await _add_job(
        db,
        93004,
        status=jobs.STATUS_CANCELLED,
        attempts=1,
        last_error_code="CREDENTIAL_INVALID",
        updated_at=NOW + timedelta(minutes=10),
    )
    await _add_job(
        db,
        93005,
        status=jobs.STATUS_PENDING,
        attempts=1,
        created_at=NOW - timedelta(minutes=5),
    )

    summary = await jobs.summarize(now=NOW)
    assert summary["status_counts"] == {
        "PENDING": 1,
        "CLAIMED": 0,
        "SUCCESS": 1,
        "EMPTY": 1,
        "EXHAUSTED": 1,
        "CANCELLED": 1,
    }
    assert summary["total"] == 5
    # EMPTY 不计分子：1 / (1+1+1)。
    assert summary["success_rate"] == round(1 / 3, 4)
    assert summary["oldest_pending_age"] == 300
    assert summary["max_attempt"] == 6
    assert summary["last_error_code"] == "CREDENTIAL_INVALID"
    assert {item["code"] for item in summary["recent_error_codes"]} == {
        "NETWORK",
        "CREDENTIAL_INVALID",
    }

    heartbeat = {"alive": True, "last_seen_at": NOW.isoformat(), "age_seconds": 3}

    async def _fake_heartbeat() -> dict[str, Any]:
        return heartbeat

    monkeypatch.setattr(observability_module, "_settlement_fetcher_heartbeat", _fake_heartbeat)
    response = await observability_module.settlement_fetch_summary(_admin())
    assert response["fetcher_heartbeat"] == heartbeat
    assert response["success_rate"] == round(1 / 3, 4)

    serialized = json.dumps(response, ensure_ascii=False, default=str)
    assert "CLIENT-SECRET" not in serialized
    assert "SECRETPASS" not in serialized
    assert "raw_text" not in serialized


async def test_summary_heartbeat_degrades_when_redis_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Redis 不可用时心跳降级为 alive=false，不让观测接口 500。"""

    class _Broken:
        async def get(self, _key: str) -> None:
            raise ConnectionError("redis down")

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr(
        observability_module.redis,
        "from_url",
        lambda *_args, **_kwargs: _Broken(),
    )
    heartbeat = await observability_module._settlement_fetcher_heartbeat()
    assert heartbeat["alive"] is False
    assert heartbeat["error"] == "redis_unavailable"


# ------------------------------------------------------------------ jobs


async def test_jobs_pagination_status_filter_and_whitelist(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    _wire(monkeypatch, db)
    await _seed_accounts(db, [93101, 93102, 93103, 93104])
    await _add_job(db, 93101, status=jobs.STATUS_PENDING)
    await _add_job(db, 93102, status=jobs.STATUS_PENDING)
    await _add_job(db, 93103, status=jobs.STATUS_PENDING)
    await _add_job(
        db,
        93104,
        status=jobs.STATUS_EXHAUSTED,
        attempts=6,
        last_error_code="PARSE_FAILED",
        last_error_msg="0123456789ABCDEF",
    )
    monkeypatch.setattr(observability_module, "_SETTLEMENT_FETCH_ERROR_MSG_LIMIT", 10)

    first = await observability_module.settlement_fetch_jobs_list(
        _admin(), status=None, page=1, limit=2
    )
    assert first["total"] == 4
    assert first["page"] == 1
    assert first["limit"] == 2
    assert len(first["jobs"]) == 2

    second = await observability_module.settlement_fetch_jobs_list(
        _admin(), status=None, page=2, limit=2
    )
    assert len(second["jobs"]) == 2
    assert await observability_module.settlement_fetch_jobs_list(
        _admin(), status=None, page=3, limit=2
    ) == {"jobs": [], "total": 4, "page": 3, "limit": 2, "status": None}

    # 小写 status 规范化为大写后过滤。
    pending = await observability_module.settlement_fetch_jobs_list(
        _admin(), status="pending", page=1, limit=10
    )
    assert pending["total"] == 3
    assert {item["status"] for item in pending["jobs"]} == {"PENDING"}
    assert pending["status"] == "PENDING"

    with pytest.raises(HTTPException) as exc:
        await observability_module.settlement_fetch_jobs_list(
            _admin(), status="bogus", page=1, limit=10
        )
    assert exc.value.status_code == 422

    item = pending["jobs"][0]
    assert set(item) == set(observability_module._SETTLEMENT_FETCH_JOB_FIELDS)
    for forbidden in (
        "raw_text",
        "raw_sha256",
        "lease_owner",
        "lease_expires_at",
        "priority",
        "window_deadline",
        "trigger",
        "encrypted_password",
        "user_id",
    ):
        assert forbidden not in item

    exhausted = await observability_module.settlement_fetch_jobs_list(
        _admin(), status="exhausted", page=1, limit=10
    )
    error_item = exhausted["jobs"][0]
    # last_error_msg 在响应层再次截断（常量被本测试临时设为 10）。
    assert error_item["last_error_msg"] == "0123456789"
    assert error_item["last_error_code"] == "PARSE_FAILED"
    assert error_item["attempts"] == 6

    serialized = json.dumps(first, ensure_ascii=False, default=str)
    assert "CLIENT-SECRET" not in serialized
    assert "SECRETPASS" not in serialized


# ------------------------------------------------------------------ retry


async def test_retry_only_exhausted_jobs_can_be_revived(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    _wire(monkeypatch, db)
    await _seed_accounts(db, [93201, 93202, 93203])
    job_id = await _add_job(
        db,
        93201,
        status=jobs.STATUS_EXHAUSTED,
        attempts=6,
        last_error_code="NETWORK",
        window_deadline=NOW - timedelta(hours=1),
    )

    result = await jobs.retry_exhausted(job_id, now=NOW)
    assert result.ok is True
    assert result.previous_status == jobs.STATUS_EXHAUSTED
    assert result.account_id == 93201
    assert result.trading_day == DAY

    row = await _job_status(db, job_id)
    assert row is not None
    assert row.status == jobs.STATUS_PENDING
    assert row.attempts == 0
    assert row.trigger == jobs.TRIGGER_MANUAL
    assert row.window_deadline > NOW

    # 非 EXHAUSTED 终态拒绝且不改行。
    pending_id = await _add_job(db, 93202, status=jobs.STATUS_PENDING)
    rejected = await jobs.retry_exhausted(pending_id, now=NOW)
    assert rejected.ok is False
    assert rejected.reason == jobs.RETRY_NOT_EXHAUSTED
    unchanged = await _job_status(db, pending_id)
    assert unchanged is not None
    assert unchanged.status == jobs.STATUS_PENDING
    assert unchanged.attempts == 0

    # 不存在的作业不创建新行。
    missing = await jobs.retry_exhausted(999_999_999, now=NOW)
    assert missing.ok is False
    assert missing.reason == jobs.RETRY_NOT_FOUND


async def test_retry_no_new_empty_revives_but_plain_empty_rejected(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """NO_NEW_SETTLEMENT 的 EMPTY 可人工复活；普通 EMPTY 仍拒绝。"""
    _wire(monkeypatch, db)
    await _seed_accounts(db, [93211, 93212])
    no_new_id = await _add_job(
        db,
        93211,
        status=jobs.STATUS_EMPTY,
        attempts=6,
        last_error_code=jobs.ERROR_NO_NEW_SETTLEMENT,
        window_deadline=NOW - timedelta(hours=1),
    )
    result = await jobs.retry_exhausted(no_new_id, now=NOW)
    assert result.ok is True
    assert result.previous_status == jobs.STATUS_EMPTY
    row = await _job_status(db, no_new_id)
    assert row is not None
    assert row.status == jobs.STATUS_PENDING
    assert row.attempts == 0
    assert row.trigger == jobs.TRIGGER_MANUAL
    assert row.window_deadline > NOW

    plain_empty_id = await _add_job(
        db,
        93212,
        status=jobs.STATUS_EMPTY,
        attempts=6,
        last_error_code=jobs.ERROR_EMPTY,
        window_deadline=NOW - timedelta(hours=1),
    )
    rejected = await jobs.retry_exhausted(plain_empty_id, now=NOW)
    assert rejected.ok is False
    assert rejected.reason == jobs.RETRY_NOT_EXHAUSTED
    assert rejected.message == jobs.RETRY_REASON_MESSAGES[
        jobs.RETRY_NOT_EXHAUSTED
    ]
    assert "NO_NEW_SETTLEMENT" in (rejected.message or "")
    unchanged = await _job_status(db, plain_empty_id)
    assert unchanged is not None
    assert unchanged.status == jobs.STATUS_EMPTY
    assert unchanged.attempts == 6


async def test_retry_after_all_windows_moves_deadline_to_next_primary(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    _wire(monkeypatch, db)
    await _seed_accounts(db, [93301])
    job_id = await _add_job(
        db,
        93301,
        status=jobs.STATUS_EXHAUSTED,
        attempts=6,
        window_deadline=NOW - timedelta(hours=1),
    )
    next_day_morning = datetime(2026, 11, 4, 10, 0, tzinfo=CST)
    result = await jobs.retry_exhausted(job_id, now=next_day_morning)
    assert result.ok is True
    row = await _job_status(db, job_id)
    assert row is not None
    assert row.status == jobs.STATUS_PENDING
    assert row.next_attempt_at == next_day_morning
    # 当日主窗口已过 → 顺延到 11-04 23:00，避免创建无法 claim 的死 job。
    assert row.window_deadline == datetime(2026, 11, 4, 23, 0, tzinfo=CST)


async def test_retry_allows_inactive_account(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """inactive 账号允许人工复活：其结算在窗口内由 D 通道直连拉取。"""
    _wire(monkeypatch, db)
    await _seed_accounts(db, [93301], is_active=False)
    job_id = await _add_job(
        db,
        93301,
        status=jobs.STATUS_EXHAUSTED,
        attempts=6,
        window_deadline=NOW - timedelta(hours=1),
    )
    result = await jobs.retry_exhausted(job_id, now=NOW)
    assert result.ok is True
    assert result.reason is None
    row = await _job_status(db, job_id)
    assert row is not None
    assert row.status == jobs.STATUS_PENDING
    assert row.attempts == 0
    assert row.next_attempt_at >= NOW
    assert row.window_deadline > NOW


async def test_retry_rejects_simnow_7x24_without_reviving(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    _wire(monkeypatch, db)
    await _seed_accounts(db, [93311], profiles={93311: "SIMNOW_7X24"})
    job_id = await _add_job(
        db,
        93311,
        status=jobs.STATUS_EXHAUSTED,
        attempts=6,
        window_deadline=NOW - timedelta(hours=1),
    )
    result = await jobs.retry_exhausted(job_id, now=NOW)
    assert result.ok is False
    assert result.reason == jobs.RETRY_UNSUPPORTED_PROFILE
    assert result.message == jobs.RETRY_REASON_MESSAGES[jobs.RETRY_UNSUPPORTED_PROFILE]
    row = await _job_status(db, job_id)
    assert row is not None
    assert row.status == jobs.STATUS_EXHAUSTED
    assert row.attempts == 6


async def test_retry_day_only_after_window_uses_next_day_window(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DAY_ONLY 窗口全过后必须顺延到下一个工作日 09:00–09:30，不得回落 18:30。"""
    _wire(monkeypatch, db)
    await _seed_accounts(db, [93321], profiles={93321: "DAY_ONLY"})
    job_id = await _add_job(
        db,
        93321,
        status=jobs.STATUS_EXHAUSTED,
        attempts=6,
        window_deadline=NOW - timedelta(hours=1),
    )
    next_day_morning = datetime(2026, 11, 4, 10, 0, tzinfo=CST)
    result = await jobs.retry_exhausted(job_id, now=next_day_morning)
    assert result.ok is True
    row = await _job_status(db, job_id)
    assert row is not None
    assert row.status == jobs.STATUS_PENDING
    assert row.next_attempt_at == datetime(2026, 11, 5, 9, 0, tzinfo=CST)
    assert row.window_deadline == datetime(2026, 11, 5, 9, 30, tzinfo=CST)
    # 人工复活按账号当前 profile 重算窗口，归属列必须同步为 DAY_ONLY。
    assert row.ctp_session_profile == "DAY_ONLY"


async def test_retry_day_only_inside_next_window_keeps_day_window(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DAY_ONLY 在次日窗口前人工 retry：直接用次日 09:00–09:30。"""
    _wire(monkeypatch, db)
    await _seed_accounts(db, [93331], profiles={93331: "DAY_ONLY"})
    job_id = await _add_job(
        db,
        93331,
        status=jobs.STATUS_EXHAUSTED,
        attempts=6,
        window_deadline=NOW - timedelta(hours=1),
    )
    result = await jobs.retry_exhausted(job_id, now=NOW)
    assert result.ok is True
    row = await _job_status(db, job_id)
    assert row is not None
    assert row.window_deadline == datetime(2026, 11, 4, 9, 30, tzinfo=CST)
    assert row.next_attempt_at >= datetime(2026, 11, 4, 9, 0, tzinfo=CST)


# ------------------------------------------------------------------ CLI


async def test_cli_rejects_missing_mode_and_bad_arguments() -> None:
    cli = _load_cli()
    for argv in (
        [],
        ["--summary", "--day", "2026-11-03"],
        ["--retry", "0"],
        ["--enqueue", "-1", "--day", "2026-11-03"],
        ["--retry", "abc"],
    ):
        with pytest.raises(SystemExit) as exc:
            cli.main(argv)
        assert exc.value.code == 2


async def test_cli_enqueue_requires_valid_day(monkeypatch: pytest.MonkeyPatch) -> None:
    cli = _load_cli()

    async def _fail_enqueue(*_args: Any, **_kwargs: Any) -> bool:
        raise AssertionError("非法参数不得触达 application")

    monkeypatch.setattr(jobs, "enqueue", _fail_enqueue)
    assert await asyncio.to_thread(cli.main, ["--enqueue", "93001"]) == 2
    assert (
        await asyncio.to_thread(
            cli.main, ["--enqueue", "93001", "--day", "2026-13-99"]
        )
        == 2
    )


async def test_cli_enqueue_reports_window_closed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cli = _load_cli()

    async def _not_written(*_args: Any, **_kwargs: Any) -> bool:
        return False

    monkeypatch.setattr(jobs, "enqueue", _not_written)
    assert (
        await asyncio.to_thread(
            cli.main, ["--enqueue", "93001", "--day", "2026-11-03"]
        )
        == 1
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["enqueued"] is False
    assert payload["account_id"] == 93001


async def test_cli_retry_rejects_non_exhausted(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cli = _load_cli()

    async def _rejected(job_id: int, *_args: Any, **_kwargs: Any) -> jobs.RetryResult:
        return jobs.RetryResult(
            ok=False,
            reason=jobs.RETRY_NOT_EXHAUSTED,
            job_id=job_id,
            previous_status=jobs.STATUS_SUCCESS,
        )

    monkeypatch.setattr(jobs, "retry_exhausted", _rejected)
    assert await asyncio.to_thread(cli.main, ["--retry", "7"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["retried"] is False
    assert payload["reason"] == jobs.RETRY_NOT_EXHAUSTED


async def test_cli_retry_success_writes_audit_without_sensitive_data(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cli = _load_cli()
    audits: list[tuple[str, str, dict[str, Any]]] = []

    async def _revived(job_id: int, *_args: Any, **_kwargs: Any) -> jobs.RetryResult:
        return jobs.RetryResult(
            ok=True,
            job_id=job_id,
            account_id=93401,
            trading_day=DAY,
            previous_status=jobs.STATUS_EXHAUSTED,
        )

    async def _audit(action: str, actor: str, detail: dict[str, Any]) -> None:
        audits.append((action, actor, detail))

    monkeypatch.setattr(jobs, "retry_exhausted", _revived)
    monkeypatch.setattr(strategy_service, "record_audit", _audit)

    assert (
        await asyncio.to_thread(
            cli.main, ["--retry", "7", "--actor", "ops-test"]
        )
        == 0
    )
    assert len(audits) == 1
    action, actor, detail = audits[0]
    assert action == "settlement.fetch.retry"
    assert actor == "ops-test"
    assert detail == {
        "job_id": 7,
        "account_id": 93401,
        "trading_day": "2026-11-03",
        "previous_status": jobs.STATUS_EXHAUSTED,
    }
    payload = json.loads(capsys.readouterr().out)
    assert payload["retried"] is True
    assert payload["audit_recorded"] is True
    serialized = json.dumps(payload, ensure_ascii=False)
    assert "CLIENT-SECRET" not in serialized
    assert "SECRETPASS" not in serialized
