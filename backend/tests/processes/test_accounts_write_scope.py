"""B3-C：交易账号写接口的 owner scope 拒绝/允许矩阵。

覆盖：
- admin 无 scope 跨 owner 写 5 个账号写接口（update/delete/test/activate/
  environment）一律 403 ``CROSS_OWNER_SCOPE_REQUIRED``，业务行无副作用；
- ``owner_id`` 视图下（含 admin）写一律 403 ``READ_ONLY_OWNER_SCOPE``；
- admin ``owner_id=自己`` 写自己账号成功；``scope=global`` 跨 owner 成功；
- 普通用户只能写自己（越权 404），传 ``owner_id``/``scope=global`` 403；
- ``owner_id`` 与 ``scope=global`` 同传、非法 scope → 422 ``SCOPE_CONFLICT``；
- ``owner_id IS NULL`` 历史账号仅 admin ``scope=global`` 可写；
- test 归写操作（拒绝时 worker 不启动、``last_test_*`` 不变）；
- 读接口（列表 ``owner_id`` / switch-preflight）不受影响；
- service 层普通用户越权 404、admin 跨 owner 无 scope 拒绝；
- 锁内复核使用 ``populate_existing=True`` 的刷新读取（真发 FOR UPDATE、刷新归属）；
- test 的 scope 拒绝先于 ``_PROBE_COOLDOWN`` 等待（越权不等 worker 窗口）；
- B3.5：update/delete/test 成功写审计、activate/environment 补 scope 字段、
  拒绝请求写 ``account.write_denied``（失败不改变 403/404）。
"""

from __future__ import annotations

import asyncio
import json
import queue as queue_module
import time
from datetime import UTC, datetime
from typing import Any

import pytest
from cryptography.fernet import Fernet
from fastapi import HTTPException, Request
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession

from futures_trading.common import crypto
from futures_trading.trading.application import account_runtime, strategy_intent_service
from futures_trading.trading.application import account_service as account_service_module
from futures_trading.trading.application.account_runtime import AccountRuntimeSnapshot
from futures_trading.trading.application.account_service import AccountService
from futures_trading.trading.application.account_write_scope import (
    CROSS_OWNER_SCOPE_REQUIRED,
    GLOBAL_SCOPE_ADMIN_ONLY,
    READ_ONLY_OWNER_SCOPE,
    SCOPE_CONFLICT,
    AccountWriteScopeError,
    WriteScope,
)
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import (
    AuditLog,
    TradeAccount,
    WebUser,
)
from futures_trading.trading.router import accounts as accounts_module

pytestmark = pytest.mark.asyncio

# 账号写接口：全部必须走 owner scope 校验。
WRITE_KINDS = ("update", "delete", "test", "activate", "environment")

# 与真实路由一致的 method/path（拒绝审计 detail 断言用）。
_WRITE_REQUESTS: dict[str, tuple[str, str]] = {
    "update": ("PUT", "/api/accounts/{account_id}"),
    "delete": ("DELETE", "/api/accounts/{account_id}"),
    "test": ("POST", "/api/accounts/{account_id}/test"),
    "activate": ("POST", "/api/accounts/{account_id}/activate"),
    "environment": ("PATCH", "/api/accounts/{account_id}/environment"),
}

_PROBE_CALLS: dict[str, list[int]] = {"account_ids": []}


@pytest.fixture(autouse=True)
def _fernet_key(monkeypatch: pytest.MonkeyPatch):
    """真实 Fernet：test 成功路径会 decrypt 种子账号凭证。"""
    crypto._fernet = None  # noqa: SLF001
    monkeypatch.setattr(
        crypto.settings, "settings_encryption_key", Fernet.generate_key().decode()
    )
    yield
    crypto._fernet = None  # noqa: SLF001


class _FakeProcess:
    """线程模拟 multiprocessing.Process（spawn 无法 pickle 闭包 runner）。"""

    def __init__(
        self,
        target: Any = None,
        args: tuple[Any, ...] = (),
        name: str = "",
        daemon: bool = True,
    ) -> None:
        self.target = target
        self.args = args
        self.pid = 4343
        self.exitcode: int | None = 0
        self._thread: Any = None

    def start(self) -> None:
        import threading

        self._thread = threading.Thread(target=self.target, args=self.args, daemon=True)
        self._thread.start()

    def is_alive(self) -> bool:
        return bool(self._thread is not None and self._thread.is_alive())

    def terminate(self) -> None:
        self.exitcode = -15

    def join(self, timeout: float | None = None) -> None:
        return


class _FakeCtx:
    def Queue(self) -> Any:
        return queue_module.Queue()

    def Process(self, **kwargs: Any) -> _FakeProcess:
        return _FakeProcess(**kwargs)


def _fake_runner(
    q: Any, cmd_q: Any, config: Any, contracts: list[str], lifetime: Any, mode: str
) -> None:
    """Fake CTP worker：立即 READY 并保持存活直到被终止。"""
    _PROBE_CALLS["account_ids"].append(int(config.user_id.rsplit("-", 1)[-1]))
    q.put({"type": "ready", "front_id": 1, "session_id": 2})
    try:
        while True:
            cmd_q.get(timeout=0.1)
    except queue_module.Empty:
        return


class _FakeRegistry:
    """运行态快照可控：切 active 时只关心 retained/可用性。"""

    async def snapshot(self, **kwargs: Any) -> AccountRuntimeSnapshot:
        return AccountRuntimeSnapshot(
            active_ids=(11, 12),
            retained_ids=(),
            accounts_available=True,
            known_ids=(11, 12, 13, 14),
        )


class _FakeBus:
    def __init__(self) -> None:
        self.published: list[dict[str, Any]] = []

    async def publish_account_change(self, payload: dict[str, Any]) -> None:
        self.published.append(payload)

    async def close(self) -> None:
        return None


def _admin(actor_id: int = 1) -> WebUser:
    return WebUser(
        id=actor_id, username=f"admin-{actor_id}", password_hash="x", role="admin"
    )


def _user(actor_id: int = 2) -> WebUser:
    return WebUser(
        id=actor_id, username=f"user-{actor_id}", password_hash="x", role="user"
    )


def _account(
    account_id: int, owner_id: int | None, *, is_active: bool, environment: str = "SIM"
) -> TradeAccount:
    return TradeAccount(
        id=account_id,
        owner_id=owner_id,
        name=f"acct-{account_id}",
        broker_id="9999",
        environment=environment,
        ctp_session_profile="STANDARD",
        user_id=f"ctp-{account_id}",
        encrypted_password=crypto.encrypt("s3cr3t"),
        app_id="simnow_client_test",
        encrypted_auth_code=crypto.encrypt("0000000000000000"),
        md_front="tcp://182.254.243.31:30011",
        trade_front=f"tcp://182.254.243.31:3000{account_id % 10}",
        is_active=is_active,
    )


async def _seed(db: Database) -> None:
    """admin 1（账号 11 active）、用户 2（12 active / 14 非 active）、NULL 账号 13。"""
    async with db.session() as session:
        session.add_all(
            [
                WebUser(id=1, username="admin-1", password_hash="x", role="admin"),
                WebUser(id=2, username="user-2", password_hash="x", role="user"),
            ]
        )
        await session.flush()
        session.add_all(
            [
                _account(11, 1, is_active=True),
                _account(12, 2, is_active=True),
                _account(14, 2, is_active=False),
                _account(13, None, is_active=False),
            ]
        )
        await session.flush()


async def _row(db: Database, account_id: int) -> dict[str, Any] | None:
    """账号关键字段快照（无副作用断言用；session 关闭后仍可安全读取）。"""
    async with db.session() as session:
        row = await session.get(TradeAccount, account_id)
        if row is None:
            return None
        return {
            "owner_id": row.owner_id,
            "name": row.name,
            "environment": row.environment,
            "is_active": row.is_active,
            "last_test_ok": row.last_test_ok,
            "last_test_at": row.last_test_at,
            "last_test_msg": row.last_test_msg,
        }


async def _active_ids(db: Database) -> set[int]:
    rows = await _row(db, 11), await _row(db, 12), await _row(db, 14)
    return {
        account_id
        for account_id, row in zip((11, 12, 14), rows, strict=True)
        if row and row["is_active"]
    }


async def _audit_rows(db: Database, action: str) -> list[dict[str, Any]]:
    """读取指定 action 的审计（脱离 session 的普通 dict，避免懒加载）。"""
    async with db.session() as session:
        rows = (
            (
                await session.execute(
                    select(AuditLog)
                    .where(AuditLog.action == action)
                    .order_by(AuditLog.id)
                )
            )
            .scalars()
            .all()
        )
        return [
            {"actor": row.actor, "detail": dict(row.detail)} for row in rows
        ]


def _assert_scope_detail(
    detail: dict[str, Any],
    *,
    owner_id: int | None,
    mode: str,
    actor_id: int,
    actor_role: str,
    cross_owner: bool,
    view_owner_id: int | None = None,
) -> None:
    """B3.5 审计 detail 的公共 scope 字段断言。"""
    assert detail["owner_id"] == owner_id
    assert detail["scope_mode"] == mode
    assert detail["view_owner_id"] == view_owner_id
    assert detail["actor_id"] == actor_id
    assert detail["actor_role"] == actor_role
    assert detail["cross_owner"] is cross_owner


@pytest.fixture
async def accounts_db(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> Database:
    """真 PG + 账号服务绑定 + Fake worker/运行态/广播（不触 Redis/CTP）。"""
    monkeypatch.setattr(account_service_module, "database", db)
    monkeypatch.setattr(account_runtime, "database", db)
    monkeypatch.setattr(strategy_intent_service, "database", db)
    monkeypatch.setattr(
        account_service_module, "AccountRuntimeRegistry", lambda: _FakeRegistry()
    )
    monkeypatch.setattr(accounts_module, "MessageBus", _FakeBus)
    monkeypatch.setattr(accounts_module, "_service", AccountService(_fake_runner))
    monkeypatch.setattr(account_service_module, "_PROBE_COOLDOWN", 0)
    monkeypatch.setattr(account_service_module, "_LAST_PROBE_END", 0.0)
    _PROBE_CALLS["account_ids"].clear()

    async def _broker_snapshot(
        account_ids: list[int],
    ) -> tuple[dict[int, list[dict[str, object]]], str, bool, bool, None]:
        return (
            {int(account_id): [] for account_id in account_ids},
            datetime.now(UTC).isoformat(),
            True,
            True,
            None,
        )

    monkeypatch.setattr(
        account_service_module, "read_broker_position_snapshot", _broker_snapshot
    )
    import multiprocessing

    monkeypatch.setattr(multiprocessing, "get_context", lambda _name: _FakeCtx())
    await _seed(db)
    return db


async def _invoke(
    kind: str,
    account_id: int,
    user: WebUser,
    *,
    owner_id: int | None = None,
    scope: str | None = None,
    environment: str = "LIVE",
) -> dict[str, Any]:
    """按接口类型调用账号写接口（与 FastAPI 路由同签名）。"""
    method, path_template = _WRITE_REQUESTS[kind]
    request = _http_request(method, path_template.format(account_id=account_id))
    if kind == "update":
        return await accounts_module.update_account(
            account_id,
            accounts_module.AccountPatch(name="改名"),
            user,
            owner_id=owner_id,
            scope=scope,
            request=request,
        )
    if kind == "delete":
        return await accounts_module.delete_account(
            account_id, user, owner_id=owner_id, scope=scope, request=request
        )
    if kind == "test":
        return await accounts_module.test_account(
            account_id, user, owner_id=owner_id, scope=scope, request=request
        )
    if kind == "activate":
        return await accounts_module.activate_account(
            account_id, user, None, owner_id=owner_id, scope=scope, request=request
        )
    if kind == "environment":
        return await accounts_module.correct_environment(
            account_id,
            accounts_module.EnvironmentCorrectIn(environment=environment),
            user,
            owner_id=owner_id,
            scope=scope,
            request=request,
        )
    raise AssertionError(f"未知写接口: {kind}")


def _http_request(method: str, path: str) -> Request:
    """直接调用路由函数时注入的最小 Request（只供审计取 method/path）。"""
    return Request({"type": "http", "method": method, "path": path, "headers": []})


def _code(exc: pytest.ExceptionInfo[HTTPException]) -> str | None:
    detail = exc.value.detail
    return detail.get("code") if isinstance(detail, dict) else None


class TestCrossOwnerWithoutScope:
    """W-B3C-01~05：admin 无 scope 写他人账号一律 403，业务无副作用。"""

    @pytest.mark.parametrize("kind", WRITE_KINDS)
    async def test_admin_other_owner_is_403_and_side_effect_free(
        self, accounts_db: Database, kind: str
    ) -> None:
        before = await _row(accounts_db, 12)
        with pytest.raises(HTTPException) as exc:
            await _invoke(kind, 12, _admin())
        assert exc.value.status_code == 403
        assert _code(exc) == CROSS_OWNER_SCOPE_REQUIRED
        assert await _row(accounts_db, 12) == before
        assert await _active_ids(accounts_db) == {11, 12}
        if kind == "test":
            assert _PROBE_CALLS["account_ids"] == []

    @pytest.mark.parametrize("kind", WRITE_KINDS)
    async def test_admin_null_owner_without_scope_is_403(
        self, accounts_db: Database, kind: str
    ) -> None:
        before = await _row(accounts_db, 13)
        with pytest.raises(HTTPException) as exc:
            await _invoke(kind, 13, _admin())
        assert exc.value.status_code == 403
        assert _code(exc) == CROSS_OWNER_SCOPE_REQUIRED
        assert await _row(accounts_db, 13) == before


class TestOwnerViewIsReadOnly:
    """W-B3C-06：owner_id 视图（含他人）下 5 个写接口全部只读。"""

    @pytest.mark.parametrize("kind", WRITE_KINDS)
    async def test_admin_other_owner_view_is_403(
        self, accounts_db: Database, kind: str
    ) -> None:
        before = await _row(accounts_db, 12)
        with pytest.raises(HTTPException) as exc:
            await _invoke(kind, 12, _admin(), owner_id=2)
        assert exc.value.status_code == 403
        assert _code(exc) == READ_ONLY_OWNER_SCOPE
        assert await _row(accounts_db, 12) == before
        assert await _active_ids(accounts_db) == {11, 12}
        if kind == "test":
            assert _PROBE_CALLS["account_ids"] == []

    async def test_admin_own_owner_view_cannot_write_other_account(
        self, accounts_db: Database
    ) -> None:
        """owner_id=自己 但目标属于他人 → 视图与目标不一致，仍只读。"""
        with pytest.raises(HTTPException) as exc:
            await _invoke("update", 12, _admin(), owner_id=1)
        assert exc.value.status_code == 403
        assert _code(exc) == READ_ONLY_OWNER_SCOPE
        assert (await _row(accounts_db, 12))["name"] == "acct-12"


class TestOwnerViewSelfWrite:
    """W-B3C-07：admin owner_id=自己 写自己账号正常。"""

    async def test_update_self_with_own_owner_view(
        self, accounts_db: Database
    ) -> None:
        result = await _invoke("update", 11, _admin(), owner_id=1)
        assert result["name"] == "改名"
        assert (await _row(accounts_db, 11))["name"] == "改名"

    async def test_environment_self_with_own_owner_view_succeeds(
        self, accounts_db: Database
    ) -> None:
        result = await _invoke("environment", 11, _admin(), owner_id=1)
        assert result["environment"] == "LIVE"
        assert (await _row(accounts_db, 11))["environment"] == "LIVE"

    async def test_test_self_with_own_owner_view_starts_worker(
        self, accounts_db: Database
    ) -> None:
        result = await _invoke("test", 11, _admin(), owner_id=1)
        assert result["ok"] is True
        assert _PROBE_CALLS["account_ids"] == [11]

    async def test_activate_self_with_own_owner_view_is_idempotent(
        self, accounts_db: Database
    ) -> None:
        result = await _invoke("activate", 11, _admin(), owner_id=1)
        assert result["changed"] is False
        assert (await _row(accounts_db, 11))["is_active"] is True

    async def test_delete_self_with_own_owner_view(
        self, accounts_db: Database
    ) -> None:
        await _invoke("delete", 11, _admin(), owner_id=1)
        assert await _row(accounts_db, 11) is None


class TestGlobalScope:
    """W-B3C-08：admin scope=global 可跨 owner 写全部 5 个接口。"""

    @pytest.mark.parametrize("kind", WRITE_KINDS)
    async def test_global_admin_can_write_other_owner(
        self, accounts_db: Database, kind: str
    ) -> None:
        await _invoke(kind, 12, _admin(), scope="global")
        row = await _row(accounts_db, 12)
        if kind == "delete":
            assert row is None
            return
        assert row is not None
        if kind == "update":
            assert row["name"] == "改名"
        if kind == "environment":
            assert row["environment"] == "LIVE"
        if kind == "test":
            assert row["last_test_ok"] is True

    async def test_global_admin_activate_other_owner_switches_target_owner(
        self, accounts_db: Database
    ) -> None:
        """W-B3C-10：切换按目标账号 owner 执行，不切到 actor 自己的 owner。"""
        result = await _invoke("activate", 14, _admin(), scope="global")
        assert result["changed"] is True
        assert await _active_ids(accounts_db) == {11, 14}

    async def test_global_admin_can_write_null_owner_account(
        self, accounts_db: Database
    ) -> None:
        """W-B3C-12：owner_id IS NULL 仅 global admin 可写。"""
        await _invoke("update", 13, _admin(), scope="global")
        assert (await _row(accounts_db, 13))["name"] == "改名"


class TestNormalUser:
    """W-B3C-09/10：普通用户只能写自己；越权 404；传 scope 参数 403。"""

    async def test_normal_user_updates_own_account(self, accounts_db: Database) -> None:
        result = await _invoke("update", 12, _user())
        assert result["name"] == "改名"
        assert (await _row(accounts_db, 12))["name"] == "改名"

    async def test_normal_user_deletes_own_account(self, accounts_db: Database) -> None:
        await _invoke("delete", 12, _user())
        assert await _row(accounts_db, 12) is None

    async def test_normal_user_tests_own_account(self, accounts_db: Database) -> None:
        result = await _invoke("test", 12, _user())
        assert result["ok"] is True
        assert _PROBE_CALLS["account_ids"] == [12]

    async def test_normal_user_activates_own_account(self, accounts_db: Database) -> None:
        result = await _invoke("activate", 12, _user())
        assert result["changed"] is False

    @pytest.mark.parametrize("kind", ("update", "delete", "test", "activate"))
    async def test_normal_user_other_account_is_404(
        self, accounts_db: Database, kind: str
    ) -> None:
        before = await _row(accounts_db, 11)
        with pytest.raises(HTTPException) as exc:
            await _invoke(kind, 11, _user())
        assert exc.value.status_code == 404
        assert await _row(accounts_db, 11) == before

    async def test_normal_user_environment_is_admin_only(
        self, accounts_db: Database
    ) -> None:
        with pytest.raises(HTTPException) as exc:
            await _invoke("environment", 12, _user())
        assert exc.value.status_code == 403
        assert _code(exc) == GLOBAL_SCOPE_ADMIN_ONLY

    @pytest.mark.parametrize("kind", WRITE_KINDS)
    async def test_normal_user_owner_id_is_403(
        self, accounts_db: Database, kind: str
    ) -> None:
        with pytest.raises(HTTPException) as exc:
            await _invoke(kind, 12, _user(), owner_id=2)
        assert exc.value.status_code == 403
        assert _code(exc) == GLOBAL_SCOPE_ADMIN_ONLY

    @pytest.mark.parametrize("kind", WRITE_KINDS)
    async def test_normal_user_global_scope_is_403(
        self, accounts_db: Database, kind: str
    ) -> None:
        with pytest.raises(HTTPException) as exc:
            await _invoke(kind, 12, _user(), scope="global")
        assert exc.value.status_code == 403
        assert _code(exc) == GLOBAL_SCOPE_ADMIN_ONLY

    async def test_normal_user_null_owner_account_is_404(
        self, accounts_db: Database
    ) -> None:
        with pytest.raises(HTTPException) as exc:
            await _invoke("update", 13, _user())
        assert exc.value.status_code == 404


class TestScopeConflict:
    """W-B3C-11：owner_id 与 scope 冲突 / 非法 scope → 422。"""

    @pytest.mark.parametrize("scope", ("global", "self", "OWNER"))
    async def test_owner_id_with_scope_is_422(
        self, accounts_db: Database, scope: str
    ) -> None:
        with pytest.raises(HTTPException) as exc:
            await _invoke("update", 12, _admin(), owner_id=2, scope=scope)
        assert exc.value.status_code == 422
        assert _code(exc) == SCOPE_CONFLICT
        assert (await _row(accounts_db, 12))["name"] == "acct-12"

    @pytest.mark.parametrize("scope", ("self", "owner", "GLOBAL", " "))
    async def test_invalid_scope_is_422(
        self, accounts_db: Database, scope: str
    ) -> None:
        with pytest.raises(HTTPException) as exc:
            await _invoke("delete", 12, _admin(), scope=scope)
        assert exc.value.status_code == 422
        assert _code(exc) == SCOPE_CONFLICT
        assert await _row(accounts_db, 12) is not None


class TestReadPathsUnchanged:
    """INV-B3C-12：读接口仍允许 admin 用 owner_id 查看他人。"""

    async def test_admin_list_other_owner_still_reads(
        self, accounts_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def _no_snapshot() -> Any:
            return None

        monkeypatch.setattr(
            accounts_module.AccountService,
            "_runtime_snapshot",
            staticmethod(_no_snapshot),
        )
        result = await accounts_module.list_accounts(_admin(), owner_id=2)
        assert {row["id"] for row in result["accounts"]} == {12, 14}
        assert result["scope"] == "owner"

    async def test_admin_switch_preflight_still_reads(
        self, accounts_db: Database
    ) -> None:
        result = await accounts_module.switch_preflight(14, _admin())
        assert result["target_account_id"] == 14


class TestServiceScope:
    """service 层直接调用同样 fail-closed（不依赖路由层）。"""

    async def test_service_normal_user_other_owner_is_404(
        self, accounts_db: Database
    ) -> None:
        service = AccountService()
        with pytest.raises(KeyError):
            await service.update_account(
                11,
                {"name": "hijack"},
                scope=WriteScope(mode="self", actor_id=2, actor_role="user"),
            )
        assert (await _row(accounts_db, 11))["name"] == "acct-11"

    async def test_service_admin_cross_owner_needs_global(
        self, accounts_db: Database
    ) -> None:
        service = AccountService()
        with pytest.raises(AccountWriteScopeError) as exc:
            await service.delete_account(
                12,
                scope=WriteScope(mode="self", actor_id=1, actor_role="admin"),
            )
        assert exc.value.code == CROSS_OWNER_SCOPE_REQUIRED
        assert await _row(accounts_db, 12) is not None

    async def test_service_global_scope_requires_admin_role(self) -> None:
        with pytest.raises(ValueError, match="仅管理员"):
            WriteScope(mode="global", actor_id=2, actor_role="user")


class TestSuccessAudit:
    """B3.5：update/delete/test 成功写审计；detail 不含凭证。"""

    async def test_update_writes_audit_without_secret_values(
        self, accounts_db: Database
    ) -> None:
        await accounts_module.update_account(
            12,
            accounts_module.AccountPatch(
                name="改名",
                password="n3w-s3cret",
                auth_code="1234567890123456",
            ),
            _user(),
            request=_http_request("PUT", "/api/accounts/12"),
        )
        rows = await _audit_rows(accounts_db, "account.updated")
        assert len(rows) == 1
        assert rows[0]["actor"] == "user:2"
        detail = rows[0]["detail"]
        assert detail["account_id"] == 12
        _assert_scope_detail(
            detail,
            owner_id=2,
            mode="self",
            actor_id=2,
            actor_role="user",
            cross_owner=False,
        )
        assert detail["changed_fields"] == ["name", "password", "auth_code"]
        assert detail["password_changed"] is True
        assert detail["auth_code_changed"] is True
        dumped = json.dumps(detail, ensure_ascii=False)
        assert "n3w-s3cret" not in dumped
        assert "1234567890123456" not in dumped
        # 成功写不得产生拒绝审计。
        assert await _audit_rows(accounts_db, "account.write_denied") == []

    async def test_delete_writes_audit_with_owner_and_instances(
        self, accounts_db: Database
    ) -> None:
        await accounts_module.delete_account(
            12, _user(), request=_http_request("DELETE", "/api/accounts/12")
        )
        rows = await _audit_rows(accounts_db, "account.deleted")
        assert len(rows) == 1
        assert rows[0]["actor"] == "user:2"
        detail = rows[0]["detail"]
        assert detail["account_id"] == 12
        _assert_scope_detail(
            detail,
            owner_id=2,
            mode="self",
            actor_id=2,
            actor_role="user",
            cross_owner=False,
        )
        assert detail["deleted_name"] == "acct-12"
        assert detail["instances_cleared"] == []
        assert detail["active_instances_stopped"] == []

    async def test_test_writes_audit_with_result_summary(
        self, accounts_db: Database
    ) -> None:
        await accounts_module.test_account(
            12, _user(), request=_http_request("POST", "/api/accounts/12/test")
        )
        rows = await _audit_rows(accounts_db, "account.tested")
        assert len(rows) == 1
        assert rows[0]["actor"] == "user:2"
        detail = rows[0]["detail"]
        assert detail["account_id"] == 12
        _assert_scope_detail(
            detail,
            owner_id=2,
            mode="self",
            actor_id=2,
            actor_role="user",
            cross_owner=False,
        )
        assert detail["ok"] is True
        assert "认证" in detail["msg"]
        assert len(detail["msg"]) <= 200

    async def test_global_update_audits_cross_owner(self, accounts_db: Database) -> None:
        await _invoke("update", 12, _admin(), scope="global")
        detail = (await _audit_rows(accounts_db, "account.updated"))[0]["detail"]
        assert detail["account_id"] == 12
        _assert_scope_detail(
            detail,
            owner_id=2,
            mode="global",
            actor_id=1,
            actor_role="admin",
            cross_owner=True,
        )

    async def test_activate_existing_audit_has_scope_fields(
        self, accounts_db: Database
    ) -> None:
        await _invoke("activate", 14, _admin(), scope="global")
        rows = await _audit_rows(accounts_db, "account.switch")
        assert len(rows) == 1
        assert rows[0]["actor"] == "admin:1"
        detail = rows[0]["detail"]
        assert detail["new_account_id"] == 14
        _assert_scope_detail(
            detail,
            owner_id=2,
            mode="global",
            actor_id=1,
            actor_role="admin",
            cross_owner=True,
        )

    async def test_environment_existing_audit_has_scope_fields(
        self, accounts_db: Database
    ) -> None:
        await _invoke("environment", 12, _admin(), scope="global")
        rows = await _audit_rows(accounts_db, "account.environment_changed")
        corrections = [
            row for row in rows if row["detail"].get("reason") == "admin_correction"
        ]
        assert len(corrections) == 1
        assert corrections[0]["actor"] == "admin:1"
        detail = corrections[0]["detail"]
        assert detail["new_environment"] == "LIVE"
        _assert_scope_detail(
            detail,
            owner_id=2,
            mode="global",
            actor_id=1,
            actor_role="admin",
            cross_owner=True,
        )


class TestWriteDeniedAudit:
    """B3.5：被 scope 拒绝的写请求写 ``account.write_denied``（不含凭证）。"""

    @pytest.mark.parametrize("kind", WRITE_KINDS)
    async def test_all_write_endpoints_audit_denied(
        self, accounts_db: Database, kind: str
    ) -> None:
        with pytest.raises(HTTPException) as exc:
            await _invoke(kind, 12, _admin())
        assert exc.value.status_code == 403
        rows = await _audit_rows(accounts_db, "account.write_denied")
        assert len(rows) == 1
        detail = rows[0]["detail"]
        assert detail["operation"] == kind
        assert detail["reason"] == CROSS_OWNER_SCOPE_REQUIRED
        assert detail["account_id"] == 12
        method, path_template = _WRITE_REQUESTS[kind]
        assert detail["method"] == method
        assert detail["path"] == path_template.format(account_id=12)

    async def test_admin_cross_owner_denied_is_audited(
        self, accounts_db: Database
    ) -> None:
        with pytest.raises(HTTPException) as exc:
            await _invoke("update", 12, _admin())
        assert exc.value.status_code == 403
        rows = await _audit_rows(accounts_db, "account.write_denied")
        assert len(rows) == 1
        assert rows[0]["actor"] == "admin:1"
        detail = rows[0]["detail"]
        assert detail["account_id"] == 12
        assert detail["target_owner_id"] == 2
        assert detail["operation"] == "update"
        assert detail["reason"] == CROSS_OWNER_SCOPE_REQUIRED
        assert detail["method"] == "PUT"
        assert detail["path"] == "/api/accounts/12"
        _assert_scope_detail(
            detail,
            owner_id=2,
            mode="self",
            actor_id=1,
            actor_role="admin",
            cross_owner=True,
        )

    async def test_owner_view_denied_is_audited(self, accounts_db: Database) -> None:
        with pytest.raises(HTTPException) as exc:
            await _invoke("delete", 12, _admin(), owner_id=2)
        assert exc.value.status_code == 403
        detail = (await _audit_rows(accounts_db, "account.write_denied"))[0]["detail"]
        assert detail["operation"] == "delete"
        assert detail["reason"] == READ_ONLY_OWNER_SCOPE
        _assert_scope_detail(
            detail,
            owner_id=2,
            mode="self",
            actor_id=1,
            actor_role="admin",
            cross_owner=True,
            view_owner_id=2,
        )

    async def test_normal_user_other_account_404_is_audited(
        self, accounts_db: Database
    ) -> None:
        with pytest.raises(HTTPException) as exc:
            await _invoke("test", 11, _user())
        assert exc.value.status_code == 404
        assert _PROBE_CALLS["account_ids"] == []
        detail = (await _audit_rows(accounts_db, "account.write_denied"))[0]["detail"]
        assert detail["operation"] == "test"
        assert detail["reason"] == accounts_module.ACCOUNT_DENIED_NOT_FOUND
        assert detail["method"] == "POST"
        assert detail["path"] == "/api/accounts/11/test"
        _assert_scope_detail(
            detail,
            owner_id=1,
            mode="self",
            actor_id=2,
            actor_role="user",
            cross_owner=True,
        )

    async def test_normal_user_owner_id_403_is_audited(
        self, accounts_db: Database
    ) -> None:
        """reviewer 一般项：resolve_write_scope 的 403 也写拒绝审计。"""
        with pytest.raises(HTTPException) as exc:
            await _invoke("update", 12, _user(), owner_id=2)
        assert exc.value.status_code == 403
        assert _code(exc) == GLOBAL_SCOPE_ADMIN_ONLY

        rows = await _audit_rows(accounts_db, "account.write_denied")
        assert len(rows) == 1
        assert rows[0]["actor"] == "user:2"
        detail = rows[0]["detail"]
        assert detail["account_id"] == 12
        assert detail["operation"] == "update"
        assert detail["reason"] == GLOBAL_SCOPE_ADMIN_ONLY
        assert detail["method"] == "PUT"
        assert detail["path"] == "/api/accounts/12"
        _assert_scope_detail(
            detail,
            owner_id=2,
            mode="self",
            actor_id=2,
            actor_role="user",
            cross_owner=False,
            view_owner_id=2,
        )

    async def test_normal_user_global_scope_403_is_audited(
        self, accounts_db: Database
    ) -> None:
        with pytest.raises(HTTPException) as exc:
            await _invoke("delete", 12, _user(), scope="global")
        assert exc.value.status_code == 403
        assert _code(exc) == GLOBAL_SCOPE_ADMIN_ONLY

        rows = await _audit_rows(accounts_db, "account.write_denied")
        assert len(rows) == 1
        assert rows[0]["actor"] == "user:2"
        detail = rows[0]["detail"]
        assert detail["operation"] == "delete"
        assert detail["reason"] == GLOBAL_SCOPE_ADMIN_ONLY
        assert detail["method"] == "DELETE"
        assert detail["path"] == "/api/accounts/12"

    async def test_owner_id_with_scope_422_is_audited(
        self, accounts_db: Database
    ) -> None:
        """reviewer 一般项：owner_id 与 scope 冲突的 422 也写拒绝审计。"""
        with pytest.raises(HTTPException) as exc:
            await _invoke("update", 12, _admin(), owner_id=2, scope="global")
        assert exc.value.status_code == 422
        assert _code(exc) == SCOPE_CONFLICT

        rows = await _audit_rows(accounts_db, "account.write_denied")
        assert len(rows) == 1
        assert rows[0]["actor"] == "admin:1"
        detail = rows[0]["detail"]
        assert detail["account_id"] == 12
        assert detail["operation"] == "update"
        assert detail["reason"] == SCOPE_CONFLICT
        assert detail["method"] == "PUT"
        assert detail["path"] == "/api/accounts/12"
        _assert_scope_detail(
            detail,
            owner_id=2,
            mode="self",
            actor_id=1,
            actor_role="admin",
            cross_owner=True,
            view_owner_id=2,
        )

    async def test_environment_router_admin_only_403_is_audited(
        self, accounts_db: Database
    ) -> None:
        """reviewer 一般项：environment 路由层 403 也写拒绝审计。"""
        with pytest.raises(HTTPException) as exc:
            await _invoke("environment", 12, _user())
        assert exc.value.status_code == 403
        assert _code(exc) == GLOBAL_SCOPE_ADMIN_ONLY

        rows = await _audit_rows(accounts_db, "account.write_denied")
        assert len(rows) == 1
        assert rows[0]["actor"] == "user:2"
        detail = rows[0]["detail"]
        assert detail["operation"] == "environment"
        assert detail["reason"] == GLOBAL_SCOPE_ADMIN_ONLY
        assert detail["method"] == "PATCH"
        assert detail["path"] == "/api/accounts/12/environment"
        _assert_scope_detail(
            detail,
            owner_id=2,
            mode="self",
            actor_id=2,
            actor_role="user",
            cross_owner=False,
        )

    async def test_denied_audit_does_not_contain_secret_values(
        self, accounts_db: Database
    ) -> None:
        with pytest.raises(HTTPException):
            await accounts_module.update_account(
                12,
                accounts_module.AccountPatch(
                    name="越权改名",
                    password="denied-secret",
                    auth_code="9999888877776666",
                ),
                _admin(),
                request=_http_request("PUT", "/api/accounts/12"),
            )
        detail = (await _audit_rows(accounts_db, "account.write_denied"))[0]["detail"]
        dumped = json.dumps(detail, ensure_ascii=False)
        assert "denied-secret" not in dumped
        assert "9999888877776666" not in dumped

    async def test_denied_audit_failure_does_not_change_status(
        self, accounts_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def _broken_audit(**kwargs: Any) -> None:
            raise RuntimeError("audit store down")

        monkeypatch.setattr(
            accounts_module, "record_account_write_denied", _broken_audit
        )
        with pytest.raises(HTTPException) as forbidden:
            await _invoke("update", 12, _admin())
        assert forbidden.value.status_code == 403
        assert _code(forbidden) == CROSS_OWNER_SCOPE_REQUIRED

        with pytest.raises(HTTPException) as not_found:
            await _invoke("delete", 11, _user())
        assert not_found.value.status_code == 404

        # scope 解析阶段（403/422）的审计失败同样不得改变状态码。
        with pytest.raises(HTTPException) as owner_forbidden:
            await _invoke("update", 12, _user(), owner_id=2)
        assert owner_forbidden.value.status_code == 403

        with pytest.raises(HTTPException) as conflict:
            await _invoke("update", 12, _admin(), owner_id=2, scope="global")
        assert conflict.value.status_code == 422


class TestLockedRecheckRefreshingGet:
    """reviewer 一般项 1：锁内复核必须重新 SELECT，不能命中 identity map。

    ``Session.get`` 在对象已加载时默认直接返回缓存（连 FOR UPDATE 都不发），
    4 个账号写路径的“锁前/锁内两次 scope 校验”会退化成同一份旧归属。
    """

    @pytest.mark.parametrize(
        "kind", ("update", "delete", "environment", "activate")
    )
    async def test_locked_get_uses_populate_existing(
        self,
        accounts_db: Database,
        monkeypatch: pytest.MonkeyPatch,
        kind: str,
    ) -> None:
        real_get = AsyncSession.get
        locked_calls: list[dict[str, Any]] = []

        async def _recording_get(
            self: AsyncSession, entity: Any, ident: Any, **kwargs: Any
        ) -> Any:
            result = await real_get(self, entity, ident, **kwargs)
            if entity is TradeAccount and kwargs.get("with_for_update"):
                locked_calls.append(dict(kwargs))
            return result

        monkeypatch.setattr(AsyncSession, "get", _recording_get)
        await _invoke(kind, 11, _admin())
        assert locked_calls, f"{kind} 未对账号行加锁"
        assert all(call.get("populate_existing") is True for call in locked_calls)

    async def test_populate_existing_get_emits_for_update_and_refreshes(
        self, db: Database
    ) -> None:
        """SQL 证据：身份缓存命中时仍发 FOR UPDATE 并读到并发转移后的归属。"""
        async with db.session() as session:
            session.add_all([_admin(), _user()])
            await session.flush()
            session.add(_account(21, 1, is_active=True))
            await session.flush()

        statements: list[str] = []

        def _capture(
            conn: Any,
            cursor: Any,
            statement: str,
            parameters: Any,
            context: Any,
            executemany: bool,
        ) -> None:
            statements.append(statement)

        event.listen(db.engine.sync_engine, "before_cursor_execute", _capture)
        try:
            async with db.session() as locked_session:
                cached = await locked_session.get(TradeAccount, 21)
                assert cached is not None
                assert cached.owner_id == 1
                statements.clear()

                # 模拟“检查后并发转移”：另一个已提交事务改归属。
                async with db.session() as other:
                    transferred = await other.get(TradeAccount, 21)
                    assert transferred is not None
                    transferred.owner_id = 2
                    await other.flush()

                refreshed = await locked_session.get(
                    TradeAccount,
                    21,
                    with_for_update=True,
                    populate_existing=True,
                )
                assert refreshed is not None
                assert refreshed.owner_id == 2
                assert any("FOR UPDATE" in sql.upper() for sql in statements)
        finally:
            event.remove(
                db.engine.sync_engine, "before_cursor_execute", _capture
            )


class TestTestConnectionScopeBeforeCooldown:
    """reviewer 一般项 2：test 的 scope 拒绝必须先于探测冷却等待。"""

    @pytest.mark.parametrize(
        ("actor", "account_id", "status", "code"),
        [
            ("admin", 12, 403, CROSS_OWNER_SCOPE_REQUIRED),
            ("user", 11, 404, None),
        ],
    )
    async def test_scope_denied_without_waiting_cooldown(
        self,
        accounts_db: Database,
        monkeypatch: pytest.MonkeyPatch,
        actor: str,
        account_id: int,
        status: int,
        code: str | None,
    ) -> None:
        # 冷却窗口故意设成 30s；修复前会先睡满冷却，2s 超时即失败。
        monkeypatch.setattr(account_service_module, "_PROBE_COOLDOWN", 30)
        monkeypatch.setattr(
            account_service_module, "_LAST_PROBE_END", time.monotonic()
        )
        user = _admin() if actor == "admin" else _user()
        with pytest.raises(HTTPException) as exc:
            await asyncio.wait_for(_invoke("test", account_id, user), timeout=2)
        assert exc.value.status_code == status
        if code is not None:
            assert _code(exc) is not None and _code(exc) == code
        assert _PROBE_CALLS["account_ids"] == []
