"""O1-D：outbox 只读观测 API + healthz 摘要（真实 PG）。

覆盖设计页 §11.2 / §12：
- summary/list 仅 admin（普通用户 403），detail owner/admin；
- list 过滤 status/source/account_id 与 limit 边界（未知值/越界 422）；
- detail 对普通用户与 admin 都只回白名单 payload 摘要，普通用户无 last_error；
- 普通用户看不到他人账号与 ``account_id IS NULL``（账号已删除）的行，统一 404；
- 查询异常固定 503，不回显 SQL/内部异常；
- ``/healthz`` outbox 摘要正常为 ok，查询异常/DB 异常时整体仍 HTTP 200 且
  ``outbox`` 为 unknown，不影响原有 db/redis/进程判定。

路由即 async 函数，直接调用验证（不绕 HTTP 栈）；healthz 的 HTTP 200 用最小
ASGI 调用验证（测试环境无 httpx，不使用 TestClient）。
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi import HTTPException

from futures_trading.processes import api_dashboard
from futures_trading.trading.application.execution import order_outbox_observability as obs
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import (
    OrderOutbox,
    TradeAccount,
    WebUser,
)
from futures_trading.trading.router import outbox as outbox_module

pytestmark = pytest.mark.db

NOW = datetime(2026, 11, 22, 10, 0, tzinfo=UTC)
SECRET_PASSWORD = "S3CRET-API-PW"
SECRET_FRONT = "tcp://api-secret-front:41205"


def _outbox_row(
    *,
    account_id: int | None,
    status: str,
    source: str = "MANUAL",
    outbox_id: str | None = None,
    created_at: datetime | None = None,
    attempt_count: int = 0,
    last_error: str | None = None,
) -> OrderOutbox:
    key = f"idem-{uuid.uuid4().hex}"
    created = created_at or NOW
    return OrderOutbox(
        outbox_id=outbox_id or f"ob-{uuid.uuid4().hex}",
        batch_id=None,
        leg_no=0,
        leg_count=1,
        source=source,
        account_id=account_id,
        instance_id="manual",
        signal_id="manual-test",
        idempotency_key=key,
        order_id=f"manual-{key}",
        contract="rb2701",
        symbol="rb",
        direction="LONG",
        offset="OPEN",
        quantity=Decimal("1"),
        payload={
            "price_type": "LIMIT",
            "limit_price": "3500",
            "password": SECRET_PASSWORD,
            "md_front": SECRET_FRONT,
        },
        payload_version=1,
        status=status,
        attempt_count=attempt_count,
        next_attempt_at=created,
        expires_at=NOW + timedelta(seconds=60),
        result_code="MAX_ATTEMPTS" if status == "DEAD" else None,
        last_error=last_error,
        created_at=created,
        updated_at=created,
    )


@pytest.fixture
async def api_db(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> tuple[Database, dict[str, Any]]:
    """绑定测试库：admin + 两个普通 owner + 三账号 + 三条 outbox 行。"""
    monkeypatch.setattr(obs, "database", db)
    rows = {
        "ob-a": _outbox_row(
            account_id=None,
            outbox_id="ob-a",
            status="PENDING",
            created_at=NOW - timedelta(seconds=30),
        ),
        "ob-b": _outbox_row(
            account_id=None,
            outbox_id="ob-b",
            status="DEAD",
            source="STRATEGY",
            created_at=NOW - timedelta(seconds=20),
            attempt_count=4,
            last_error="REDIS_UNAVAILABLE",
        ),
        "ob-orphan": _outbox_row(
            account_id=None,
            outbox_id="ob-orphan",
            status="REJECTED",
            created_at=NOW - timedelta(seconds=10),
        ),
    }
    async with db.session() as session:
        admin = WebUser(
            username=f"outbox-admin-{uuid.uuid4().hex[:8]}",
            password_hash="x",
            role="admin",
        )
        user_a = WebUser(
            username=f"outbox-a-{uuid.uuid4().hex[:8]}",
            password_hash="x",
            role="user",
        )
        user_b = WebUser(
            username=f"outbox-b-{uuid.uuid4().hex[:8]}",
            password_hash="x",
            role="user",
        )
        session.add_all([admin, user_a, user_b])
        await session.flush()
        account_a = TradeAccount(
            owner_id=user_a.id,
            name="outbox-a",
            broker_id="9999",
            user_id=f"outbox-a-{uuid.uuid4().hex[:8]}",
            encrypted_password="x",
            app_id="",
            encrypted_auth_code="",
            md_front="tcp://a",
            trade_front="tcp://a",
            is_active=False,
        )
        account_b = TradeAccount(
            owner_id=user_b.id,
            name="outbox-b",
            broker_id="9999",
            user_id=f"outbox-b-{uuid.uuid4().hex[:8]}",
            encrypted_password="x",
            app_id="",
            encrypted_auth_code="",
            md_front="tcp://b",
            trade_front="tcp://b",
            is_active=False,
        )
        session.add_all([account_a, account_b])
        await session.flush()
        rows["ob-a"].account_id = int(account_a.id)
        rows["ob-b"].account_id = int(account_b.id)
        # 账号已删除的行：仅 admin 可见。
        rows["ob-orphan"].account_id = None
        session.add_all(list(rows.values()))
        await session.flush()
        seed = {
            "admin": admin,
            "user_a": user_a,
            "user_b": user_b,
            "account_a": int(account_a.id),
            "account_b": int(account_b.id),
        }
    return db, seed


class _FakeRedis:
    """healthz 用 Redis 替身（只读 ping/exists/aclose）。"""

    async def ping(self) -> bool:
        return True

    async def exists(self, _key: str) -> int:
        return 1

    async def aclose(self) -> None:
        return None


async def _asgi_get(app: Any, path: str) -> int:
    """最小 ASGI GET 调用（测试环境无 httpx，不使用 TestClient）。"""
    messages: list[dict[str, Any]] = []
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "GET",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [],
        "scheme": "http",
        "server": ("testserver", 80),
        "client": ("testclient", 1),
        "root_path": "",
    }

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        messages.append(message)

    await app(scope, receive, send)
    return int(next(m["status"] for m in messages if m["type"] == "http.response.start"))


def _raise_http(exc: Any) -> int:
    return int(exc.value.status_code)


class TestAdminOnly:
    async def test_summary_requires_admin(
        self, api_db: tuple[Database, dict[str, Any]]
    ) -> None:
        _, seed = api_db
        with pytest.raises(HTTPException) as exc:
            await outbox_module.outbox_summary(seed["user_a"])
        assert _raise_http(exc) == 403

    async def test_list_requires_admin(
        self, api_db: tuple[Database, dict[str, Any]]
    ) -> None:
        _, seed = api_db
        with pytest.raises(HTTPException) as exc:
            await outbox_module.list_outbox(
                seed["user_a"], status=None, source=None, account_id=None, limit=100
            )
        assert _raise_http(exc) == 403


class TestSummaryApi:
    async def test_admin_summary_matches_rows(
        self, api_db: tuple[Database, dict[str, Any]]
    ) -> None:
        _, seed = api_db
        data = await outbox_module.outbox_summary(seed["admin"])
        assert data["total"] == 3
        assert data["by_status"]["PENDING"] == 1
        assert data["by_status"]["DEAD"] == 1
        assert data["by_status"]["REJECTED"] == 1
        assert data["dead_count"] == 1
        assert data["max_attempt"] == 4
        assert data["oldest_pending_age_seconds"] is not None
        assert {item["source"] for item in data["by_source"]} == {
            "MANUAL",
            "STRATEGY",
            "ROLL",
            "MANUAL_CLOSE",
        }
        assert "generated_at" in data
        # 概览不含 payload/凭据。
        assert SECRET_PASSWORD not in str(data)
        assert SECRET_FRONT not in str(data)


class TestListApi:
    async def test_filters_and_limit(
        self, api_db: tuple[Database, dict[str, Any]]
    ) -> None:
        _, seed = api_db
        result = await outbox_module.list_outbox(
            seed["admin"], status=None, source=None, account_id=None, limit=100
        )
        assert result["count"] == 3
        assert result["limit"] == 100
        assert result["filters"] == {
            "status": None,
            "source": None,
            "account_id": None,
        }
        # 最新在前：orphan(10s) → b(20s) → a(30s)。
        assert [item["outbox_id"] for item in result["outbox"]] == [
            "ob-orphan",
            "ob-b",
            "ob-a",
        ]

        dead = await outbox_module.list_outbox(
            seed["admin"], status="dead", source=None, account_id=None, limit=100
        )
        assert dead["filters"]["status"] == "DEAD"
        assert [item["outbox_id"] for item in dead["outbox"]] == ["ob-b"]

        strategy = await outbox_module.list_outbox(
            seed["admin"], status=None, source="strategy", account_id=None, limit=100
        )
        assert [item["outbox_id"] for item in strategy["outbox"]] == ["ob-b"]

        account_a = await outbox_module.list_outbox(
            seed["admin"],
            status=None,
            source=None,
            account_id=seed["account_a"],
            limit=100,
        )
        assert [item["outbox_id"] for item in account_a["outbox"]] == ["ob-a"]

        limited = await outbox_module.list_outbox(
            seed["admin"], status=None, source=None, account_id=None, limit=1
        )
        assert limited["count"] == 1
        assert [item["outbox_id"] for item in limited["outbox"]] == ["ob-orphan"]

    async def test_list_never_returns_payload(
        self, api_db: tuple[Database, dict[str, Any]]
    ) -> None:
        _, seed = api_db
        result = await outbox_module.list_outbox(
            seed["admin"], status=None, source=None, account_id=None, limit=100
        )
        rendered = str(result)
        assert "payload" not in rendered
        assert SECRET_PASSWORD not in rendered
        assert SECRET_FRONT not in rendered

    async def test_invalid_filters_are_422(
        self, api_db: tuple[Database, dict[str, Any]]
    ) -> None:
        _, seed = api_db
        admin = seed["admin"]
        with pytest.raises(HTTPException) as unknown_status:
            await outbox_module.list_outbox(
                admin, status="NOT_A_STATUS", source=None, account_id=None, limit=100
            )
        assert _raise_http(unknown_status) == 422
        assert unknown_status.value.detail["code"] == outbox_module.FILTER_INVALID

        with pytest.raises(HTTPException) as unknown_source:
            await outbox_module.list_outbox(
                admin, status=None, source="NOT_A_SOURCE", account_id=None, limit=100
            )
        assert _raise_http(unknown_source) == 422

        for bad_limit in (0, obs.MAX_LIST_LIMIT + 1):
            with pytest.raises(HTTPException) as bad:
                await outbox_module.list_outbox(
                    admin, status=None, source=None, account_id=None, limit=bad_limit
                )
            assert _raise_http(bad) == 422
            assert bad.value.detail["code"] == outbox_module.FILTER_INVALID

        with pytest.raises(HTTPException) as bad_account:
            await outbox_module.list_outbox(
                admin, status=None, source=None, account_id=0, limit=100
            )
        assert _raise_http(bad_account) == 422


class TestDetailApi:
    async def test_owner_sees_own_redacted_detail(
        self, api_db: tuple[Database, dict[str, Any]]
    ) -> None:
        _, seed = api_db
        entry = await outbox_module.get_outbox("ob-a", user=seed["user_a"])
        assert entry["outbox_id"] == "ob-a"
        assert entry["status"] == "PENDING"
        assert entry["payload_redacted"] is True
        assert entry["payload_summary"] == {
            "price_type": "LIMIT",
            "limit_price": "3500",
        }
        assert "last_error" not in entry
        rendered = str(entry)
        assert SECRET_PASSWORD not in rendered
        assert SECRET_FRONT not in rendered

    async def test_owner_cannot_see_other_account_or_orphan(
        self, api_db: tuple[Database, dict[str, Any]]
    ) -> None:
        _, seed = api_db
        for outbox_id in ("ob-b", "ob-orphan", "ob-missing"):
            with pytest.raises(HTTPException) as exc:
                await outbox_module.get_outbox(outbox_id, user=seed["user_a"])
            assert _raise_http(exc) == 404

    async def test_admin_sees_all_accounts_and_last_error(
        self, api_db: tuple[Database, dict[str, Any]]
    ) -> None:
        _, seed = api_db
        entry = await outbox_module.get_outbox("ob-b", user=seed["admin"])
        assert entry["account_id"] == seed["account_b"]
        assert entry["status"] == "DEAD"
        assert entry["result_code"] == "MAX_ATTEMPTS"
        assert entry["last_error"] == "REDIS_UNAVAILABLE"
        # admin 也只有 payload 白名单摘要。
        assert "password" not in entry["payload_summary"]
        assert "md_front" not in entry["payload_summary"]

        orphan = await outbox_module.get_outbox("ob-orphan", user=seed["admin"])
        assert orphan["account_id"] is None

    async def test_query_failure_is_503_without_sql_leak(
        self,
        api_db: tuple[Database, dict[str, Any]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _, seed = api_db

        class _BrokenDatabase:
            def session(self) -> Any:
                raise RuntimeError("SELECT * FROM order_outbox /* secret */")

        monkeypatch.setattr(obs, "database", _BrokenDatabase())
        with pytest.raises(HTTPException) as exc:
            await outbox_module.outbox_summary(seed["admin"])
        assert _raise_http(exc) == 503
        assert exc.value.detail["code"] == outbox_module.OBSERVABILITY_UNAVAILABLE
        assert "SELECT" not in str(exc.value.detail)
        assert "order_outbox" not in str(exc.value.detail)


class TestHealthz:
    async def test_healthz_includes_ok_outbox_summary(
        self,
        api_db: tuple[Database, dict[str, Any]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        db, _ = api_db
        monkeypatch.setattr(api_dashboard, "database", db)
        monkeypatch.setattr(api_dashboard.redis, "from_url", lambda *_a, **_k: _FakeRedis())

        result = await api_dashboard.healthz()

        assert result["db"] is True
        assert result["redis"] is True
        outbox = result["outbox"]
        assert outbox["status"] == "ok"
        assert outbox["total"] == 3
        assert outbox["dead_count"] == 1
        assert outbox["max_attempt"] == 4
        assert "by_source" not in outbox
        assert await _asgi_get(api_dashboard.app, "/healthz") == 200

    async def test_healthz_outbox_failure_stays_ok_with_unknown(
        self,
        api_db: tuple[Database, dict[str, Any]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        db, _ = api_db
        monkeypatch.setattr(api_dashboard, "database", db)
        monkeypatch.setattr(api_dashboard.redis, "from_url", lambda *_a, **_k: _FakeRedis())

        async def _broken_summary() -> dict[str, Any]:
            raise RuntimeError("outbox table unavailable")

        monkeypatch.setattr(
            api_dashboard.order_outbox_observability, "health_summary", _broken_summary
        )

        result = await api_dashboard.healthz()

        assert result["outbox"] == {"status": "unknown"}
        # outbox 观测失败不改变 db/redis/进程判定，也不改变 HTTP 200。
        assert result["db"] is True
        assert result["redis"] is True
        assert result["status"] == "ok"
        assert await _asgi_get(api_dashboard.app, "/healthz") == 200

    async def test_healthz_db_failure_marks_outbox_unknown_but_200(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class _BrokenDatabase:
            def session(self) -> Any:
                raise RuntimeError("db down")

        monkeypatch.setattr(api_dashboard, "database", _BrokenDatabase())
        monkeypatch.setattr(api_dashboard.redis, "from_url", lambda *_a, **_k: _FakeRedis())

        result = await api_dashboard.healthz()

        assert result["db"] is False
        assert result["outbox"] == {"status": "unknown"}
        assert result["status"] == "degraded"
        assert await _asgi_get(api_dashboard.app, "/healthz") == 200
