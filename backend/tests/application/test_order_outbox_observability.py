"""O1-D：order_outbox 只读观测服务（真实 PG）。

覆盖设计页 §11.2 / §12 的观测项：
- summary 状态计数与 SQL 一致、``dead_count``、``max_attempt``；
- ``oldest_pending_age_seconds`` 只统计非终态（PENDING/CLAIMED/PUBLISHED），
  终态更老也不计入；
- 按 source/account 汇总；空表全 0 且年龄 null；
- 列表 status/source/account_id 过滤 + limit 截断（最新在前）；
- 详情 payload 白名单脱敏（凭据/前置硬剔除），``last_error`` 默认不返回；
- 普通用户账号范围过滤：他人账号与 ``account_id IS NULL`` 的行不可见；
- ``account_ids_for_owner`` 只返回该 owner 名下账号。

只用真实 PG，不触发 Redis/CTP；本文件不调用任何写路径（服务本身只读）。
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import func, select

from futures_trading.trading.application.execution import order_outbox_observability as obs
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import (
    OrderOutbox,
    TradeAccount,
    WebUser,
)

pytestmark = pytest.mark.db

NOW = datetime(2026, 11, 22, 10, 0, tzinfo=UTC)

# 会被写入 payload 的敏感值：任何接口响应都不得出现。
SECRET_PASSWORD = "S3CRET-OUTBOX-PW"
SECRET_FRONT = "tcp://secret-front:41205"
SECRET_AUTH = "AUTHCODE-OUTBOX"


def _row(
    *,
    account_id: int | None,
    status: str,
    source: str = "MANUAL",
    created_at: datetime | None = None,
    attempt_count: int = 0,
    result_code: str | None = None,
    last_error: str | None = None,
    payload: dict[str, Any] | None = None,
    outbox_id: str | None = None,
) -> OrderOutbox:
    """直接构造 outbox 行（只读服务测试；避免走 producer 写路径）。"""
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
        payload=payload
        or {
            "price_type": "LIMIT",
            "limit_price": "3500",
            "password": SECRET_PASSWORD,
            "md_front": SECRET_FRONT,
            "auth_code": SECRET_AUTH,
        },
        payload_version=1,
        status=status,
        attempt_count=attempt_count,
        next_attempt_at=created,
        expires_at=NOW + timedelta(seconds=60),
        result_code=result_code,
        last_error=last_error,
        created_at=created,
        updated_at=created,
    )


@pytest.fixture
async def obs_db(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> tuple[Database, dict[str, int]]:
    """绑定测试库，建 2 个 owner + 3 个账号（含无主账号）。"""
    monkeypatch.setattr(obs, "database", db)
    async with db.session() as session:
        user_a = WebUser(
            username=f"obs-a-{uuid.uuid4().hex[:8]}", password_hash="x", role="user"
        )
        user_b = WebUser(
            username=f"obs-b-{uuid.uuid4().hex[:8]}", password_hash="x", role="user"
        )
        session.add_all([user_a, user_b])
        await session.flush()
        accounts = {
            "a": TradeAccount(
                owner_id=user_a.id,
                name="obs-a",
                broker_id="9999",
                user_id=f"obs-a-{uuid.uuid4().hex[:8]}",
                encrypted_password="x",
                app_id="",
                encrypted_auth_code="",
                md_front="tcp://a",
                trade_front="tcp://a",
                is_active=False,
            ),
            "b": TradeAccount(
                owner_id=user_b.id,
                name="obs-b",
                broker_id="9999",
                user_id=f"obs-b-{uuid.uuid4().hex[:8]}",
                encrypted_password="x",
                app_id="",
                encrypted_auth_code="",
                md_front="tcp://b",
                trade_front="tcp://b",
                is_active=False,
            ),
            "orphan": TradeAccount(
                owner_id=None,
                name="obs-orphan",
                broker_id="9999",
                user_id=f"obs-o-{uuid.uuid4().hex[:8]}",
                encrypted_password="x",
                app_id="",
                encrypted_auth_code="",
                md_front="tcp://o",
                trade_front="tcp://o",
                is_active=False,
            ),
        }
        session.add_all(list(accounts.values()))
        await session.flush()
        ids = {
            "user_a": int(user_a.id),
            "user_b": int(user_b.id),
            "a": int(accounts["a"].id),
            "b": int(accounts["b"].id),
            "orphan": int(accounts["orphan"].id),
        }
    return db, ids


async def _insert(db: Database, *rows: OrderOutbox) -> None:
    async with db.session() as session:
        session.add_all(list(rows))
        await session.flush()


async def _sql_status_counts(db: Database) -> dict[str, int]:
    """独立 SQL 对照（验证 summary 不是自证）。"""
    async with db.session() as session:
        rows = (
            await session.execute(
                select(OrderOutbox.status, func.count(OrderOutbox.id)).group_by(
                    OrderOutbox.status
                )
            )
        ).all()
    return {str(status): int(count) for status, count in rows}


class TestSummary:
    async def test_counts_match_sql_and_active_age_excludes_terminal(
        self, obs_db: tuple[Database, dict[str, int]]
    ) -> None:
        db, ids = obs_db
        await _insert(
            db,
            # 最老的 active 行：30s 前（PENDING）
            _row(
                account_id=ids["a"],
                status="PENDING",
                source="MANUAL",
                created_at=NOW - timedelta(seconds=30),
            ),
            # CLAIMED 10s、PUBLISHED 5s 也属非终态
            _row(
                account_id=ids["a"],
                status="CLAIMED",
                source="MANUAL",
                created_at=NOW - timedelta(seconds=10),
                attempt_count=1,
            ),
            _row(
                account_id=ids["b"],
                status="PUBLISHED",
                source="STRATEGY",
                created_at=NOW - timedelta(seconds=5),
                attempt_count=2,
            ),
            # 终态更老（100s）但不得进入 oldest_pending_age
            _row(
                account_id=ids["a"],
                status="ACKED",
                source="MANUAL",
                created_at=NOW - timedelta(seconds=100),
                attempt_count=7,
                result_code="EXECUTED",
            ),
            _row(
                account_id=ids["b"],
                status="DEAD",
                source="STRATEGY",
                created_at=NOW - timedelta(seconds=200),
                attempt_count=9,
                result_code="MAX_ATTEMPTS",
            ),
            _row(
                account_id=ids["orphan"],
                status="REJECTED",
                source="ROLL",
                created_at=NOW - timedelta(seconds=400),
                result_code="PERMISSION_DENIED",
            ),
        )

        data = await obs.summary(now=NOW)

        sql_counts = await _sql_status_counts(db)
        assert data["total"] == 6
        for status, count in sql_counts.items():
            assert data["by_status"][status] == count
        assert sum(data["by_status"].values()) == data["total"]
        assert data["by_status"]["PENDING"] == 1
        assert data["by_status"]["CLAIMED"] == 1
        assert data["by_status"]["PUBLISHED"] == 1
        assert data["dead_count"] == 1
        assert data["max_attempt"] == 9
        # 非终态最老 = PENDING 30s；ACKED/DEAD/REJECTED 的更老时间不计入。
        assert data["oldest_pending_age_seconds"] == 30.0

        by_source = {item["source"]: item for item in data["by_source"]}
        assert by_source["MANUAL"]["total"] == 3
        assert by_source["MANUAL"]["by_status"] == {
            "PENDING": 1,
            "CLAIMED": 1,
            "ACKED": 1,
        }
        assert by_source["STRATEGY"]["total"] == 2
        assert by_source["ROLL"]["total"] == 1
        # 固定输出全部来源（无行也有 0），便于前端稳定渲染。
        assert set(by_source) == {"MANUAL", "STRATEGY", "ROLL", "MANUAL_CLOSE"}

        by_account = {item["account_id"]: item for item in data["by_account"]}
        assert set(by_account) == {ids["a"], ids["b"], ids["orphan"]}
        assert by_account[ids["a"]]["total"] == 3
        assert by_account[ids["b"]]["total"] == 2
        assert by_account[ids["orphan"]]["total"] == 1

    async def test_empty_table_returns_zero_and_null_age(
        self, obs_db: tuple[Database, dict[str, int]]
    ) -> None:
        data = await obs.summary(now=NOW)
        assert data["total"] == 0
        assert data["dead_count"] == 0
        assert data["max_attempt"] == 0
        assert data["oldest_pending_age_seconds"] is None
        assert set(data["by_status"].values()) == {0}
        assert data["by_account"] == []
        assert all(item["total"] == 0 for item in data["by_source"])

    async def test_account_scope_narrows_counts(
        self, obs_db: tuple[Database, dict[str, int]]
    ) -> None:
        db, ids = obs_db
        await _insert(
            db,
            _row(account_id=ids["a"], status="PENDING"),
            _row(account_id=ids["b"], status="DEAD", attempt_count=4),
        )
        data = await obs.summary(account_ids=[ids["a"]], now=NOW)
        assert data["total"] == 1
        assert data["by_status"]["PENDING"] == 1
        assert data["by_status"]["DEAD"] == 0
        assert [item["account_id"] for item in data["by_account"]] == [ids["a"]]


class TestList:
    async def test_filters_and_limit_newest_first(
        self, obs_db: tuple[Database, dict[str, int]]
    ) -> None:
        db, ids = obs_db
        await _insert(
            db,
            _row(
                account_id=ids["a"],
                status="PENDING",
                source="MANUAL",
                created_at=NOW - timedelta(seconds=30),
                outbox_id="ob-oldest",
            ),
            _row(
                account_id=ids["a"],
                status="DEAD",
                source="STRATEGY",
                created_at=NOW - timedelta(seconds=20),
                outbox_id="ob-middle",
            ),
            _row(
                account_id=ids["b"],
                status="PENDING",
                source="MANUAL",
                created_at=NOW - timedelta(seconds=10),
                outbox_id="ob-newest",
            ),
        )

        everything = await obs.list_entries(limit=10)
        assert [item["outbox_id"] for item in everything["items"]] == [
            "ob-newest",
            "ob-middle",
            "ob-oldest",
        ]

        pending = await obs.list_entries(status="PENDING", limit=10)
        assert [item["outbox_id"] for item in pending["items"]] == [
            "ob-newest",
            "ob-oldest",
        ]

        strategy = await obs.list_entries(source="STRATEGY", limit=10)
        assert [item["outbox_id"] for item in strategy["items"]] == ["ob-middle"]

        account_a = await obs.list_entries(account_id=ids["a"], limit=10)
        assert [item["outbox_id"] for item in account_a["items"]] == [
            "ob-middle",
            "ob-oldest",
        ]

        limited = await obs.list_entries(limit=1)
        assert limited["count"] == 1
        assert [item["outbox_id"] for item in limited["items"]] == ["ob-newest"]

        scoped = await obs.list_entries(account_ids=[ids["a"]], limit=10)
        assert [item["outbox_id"] for item in scoped["items"]] == [
            "ob-middle",
            "ob-oldest",
        ]

    async def test_invalid_limit_rejected(
        self, obs_db: tuple[Database, dict[str, int]]
    ) -> None:
        with pytest.raises(ValueError, match="limit"):
            await obs.list_entries(limit=0)
        with pytest.raises(ValueError, match="limit"):
            await obs.list_entries(limit=obs.MAX_LIST_LIMIT + 1)

    async def test_list_never_returns_payload(
        self, obs_db: tuple[Database, dict[str, int]]
    ) -> None:
        db, ids = obs_db
        await _insert(db, _row(account_id=ids["a"], status="PENDING"))
        items = (await obs.list_entries(limit=10))["items"]
        assert len(items) == 1
        item = items[0]
        assert "payload" not in item
        assert "payload_summary" not in item
        # admin 列表可见 last_error（排障用），但不得出现 payload 敏感值。
        assert "last_error" in item
        assert SECRET_PASSWORD not in str(item)
        assert SECRET_FRONT not in str(item)
        assert SECRET_AUTH not in str(item)


class TestDetail:
    async def test_payload_summary_is_whitelisted_and_secrets_removed(
        self, obs_db: tuple[Database, dict[str, int]]
    ) -> None:
        db, ids = obs_db
        await _insert(
            db,
            _row(
                account_id=ids["a"],
                status="DEAD",
                outbox_id="ob-detail",
                result_code="MAX_ATTEMPTS",
                last_error="REDIS_UNAVAILABLE",
                payload={
                    "price_type": "LIMIT",
                    "limit_price": "3500",
                    "password": SECRET_PASSWORD,
                    "encrypted_password": SECRET_PASSWORD,
                    "md_front": SECRET_FRONT,
                    "trade_front": SECRET_FRONT,
                    "auth_code": SECRET_AUTH,
                    "nested": {"password": SECRET_PASSWORD},
                },
            ),
        )

        entry = await obs.get_entry("ob-detail")
        assert entry is not None
        assert entry["status"] == "DEAD"
        assert entry["result_code"] == "MAX_ATTEMPTS"
        assert entry["attempt_count"] == 0
        assert entry["payload_redacted"] is True
        assert entry["payload_summary"] == {
            "price_type": "LIMIT",
            "limit_price": "3500",
        }
        # 普通用户默认不返回 last_error。
        assert "last_error" not in entry
        rendered = str(entry)
        assert SECRET_PASSWORD not in rendered
        assert SECRET_FRONT not in rendered
        assert SECRET_AUTH not in rendered

    async def test_admin_can_see_last_error(
        self, obs_db: tuple[Database, dict[str, int]]
    ) -> None:
        db, ids = obs_db
        await _insert(
            db,
            _row(
                account_id=ids["a"],
                status="DEAD",
                outbox_id="ob-admin",
                last_error="REDIS_UNAVAILABLE",
            ),
        )
        entry = await obs.get_entry("ob-admin", include_last_error=True)
        assert entry is not None
        assert entry["last_error"] == "REDIS_UNAVAILABLE"

    async def test_account_scope_hides_other_and_orphan_rows(
        self, obs_db: tuple[Database, dict[str, int]]
    ) -> None:
        db, ids = obs_db
        await _insert(
            db,
            _row(account_id=ids["a"], status="PENDING", outbox_id="ob-a"),
            _row(account_id=ids["b"], status="PENDING", outbox_id="ob-b"),
            _row(account_id=None, status="DEAD", outbox_id="ob-orphan"),
        )

        assert await obs.get_entry("ob-a", account_ids=[ids["a"]]) is not None
        assert await obs.get_entry("ob-b", account_ids=[ids["a"]]) is None
        assert await obs.get_entry("ob-orphan", account_ids=[ids["a"]]) is None
        # admin（None）可看全部，包括账号已删除的 NULL 行。
        assert await obs.get_entry("ob-b") is not None
        assert await obs.get_entry("ob-orphan") is not None

    async def test_missing_row_returns_none(
        self, obs_db: tuple[Database, dict[str, int]]
    ) -> None:
        assert await obs.get_entry("ob-not-exist") is None


class TestHealthSummary:
    async def test_ok_shape(self, obs_db: tuple[Database, dict[str, int]]) -> None:
        db, ids = obs_db
        await _insert(
            db,
            _row(account_id=ids["a"], status="PENDING", created_at=NOW - timedelta(seconds=5)),
            _row(account_id=ids["a"], status="DEAD", attempt_count=6),
        )
        data = await obs.health_summary(now=NOW)
        assert data["status"] == "ok"
        assert data["total"] == 2
        assert data["dead_count"] == 1
        assert data["max_attempt"] == 6
        assert data["oldest_pending_age_seconds"] == 5.0
        # healthz 摘要不额外做 source/account 分组。
        assert "by_source" not in data
        assert "by_account" not in data

    async def test_query_failure_returns_unknown_not_raise(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class _BrokenDatabase:
            def session(self) -> Any:
                raise RuntimeError("db down: SELECT secret FROM order_outbox")

        monkeypatch.setattr(obs, "database", _BrokenDatabase())
        data = await obs.health_summary()
        assert data == {"status": "unknown"}

    async def test_timeout_returns_unknown(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from contextlib import asynccontextmanager

        class _SlowDatabase:
            @asynccontextmanager
            async def session(self) -> Any:
                await asyncio.sleep(10)
                yield None

        monkeypatch.setattr(obs, "database", _SlowDatabase())
        data = await obs.health_summary(timeout_seconds=0.01)
        assert data == {"status": "unknown"}


class TestAccountIdsForOwner:
    async def test_returns_only_owned_accounts(
        self, obs_db: tuple[Database, dict[str, int]]
    ) -> None:
        _, ids = obs_db
        assert await obs.account_ids_for_owner(ids["user_a"]) == [ids["a"]]
        assert await obs.account_ids_for_owner(ids["user_b"]) == [ids["b"]]


def test_fmt_decimal_reuses_order_outbox_normalization() -> None:
    """P2：观测展示的 Decimal 归一复用 order_outbox，全仓只保留一处实现。"""
    from futures_trading.trading.application.execution import order_outbox

    assert obs._fmt_decimal(Decimal("3500.00")) == "3500"
    assert obs._fmt_decimal(Decimal("3500.00")) == order_outbox.normalize_decimal(
        Decimal("3500.0")
    )
    assert obs._fmt_decimal(None) is None
