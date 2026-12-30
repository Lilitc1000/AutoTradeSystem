"""交易账号服务测试（M3-e1）：CRUD + 脱敏 + 激活唯一 + 连接测试（Fake worker）。"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select

from futures_trading.common import crypto
from futures_trading.common.errors import ValidationError
from futures_trading.common.security import hash_password
from futures_trading.trading.application.account import runtime as account_runtime
from futures_trading.trading.application.account import service as account_service_module
from futures_trading.trading.application.account.service import (
    AccountEnvironmentLockedError,
    AccountService,
)
from futures_trading.trading.application.account.write_scope import WriteScope
from futures_trading.trading.composition.account_adapters import (
    ExecutionAccountSummary,
    StrategyAccountLifecycle,
)
from futures_trading.trading.infrastructure.account_probes import DefaultRetainedProbe
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import (
    AuditLog,
    Order,
    Strategy,
    StrategyInstance,
    Trade,
    TradeAccount,
    WebUser,
)

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _fernet_key(monkeypatch: pytest.MonkeyPatch):
    crypto._fernet = None
    monkeypatch.setattr(crypto.settings, "settings_encryption_key", Fernet.generate_key().decode())
    yield
    crypto._fernet = None


@pytest.fixture
async def db(monkeypatch: pytest.MonkeyPatch):
    from tests.conftest import resolve_test_db_url

    url = resolve_test_db_url()
    from sqlalchemy import text

    from futures_trading.trading.infrastructure.persistence.base import Base

    database = Database(url)
    async with database.engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    monkeypatch.setattr(account_runtime, "database", database)

    async def no_broker_positions(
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
        account_runtime,
        "DefaultRetainedProbe",
        lambda: DefaultRetainedProbe(database=database, broker_reader=no_broker_positions),
    )
    yield database
    async with database.engine.begin() as conn:
        for table in reversed(Base.metadata.sorted_tables):
            await conn.execute(text(f'DELETE FROM "{table.name}"'))
    await database.dispose()


@pytest.fixture
def service(db: Database, monkeypatch: pytest.MonkeyPatch) -> AccountService:
    monkeypatch.setattr(account_service_module, "database", db)
    return AccountService(
        summary=ExecutionAccountSummary(),
        lifecycle=StrategyAccountLifecycle(),
    )


class _FakeProcess:
    """线程模拟 multiprocessing.Process（spawn 无法 pickle 闭包 runner）。"""

    def __init__(self, target: Any = None, args: tuple[Any, ...] = (), name: str = "", daemon: bool = True) -> None:
        self.target = target
        self.args = args
        self.pid = 4242
        self.exitcode: int | None = 0
        self._thread: Any = None

    def start(self) -> None:
        import threading as _threading

        self._thread = _threading.Thread(target=self.target, args=self.args, daemon=True)
        self._thread.start()

    def is_alive(self) -> bool:
        return bool(self._thread is not None and self._thread.is_alive())

    def terminate(self) -> None:
        self.exitcode = -15

    def join(self, timeout: float | None = None) -> None:
        return


class _FakeCtx:
    def Queue(self) -> Any:
        import queue as _queue

        return _queue.Queue()

    def Process(self, **kwargs: Any) -> _FakeProcess:
        return _FakeProcess(**kwargs)


def _install_fake_mp(monkeypatch: pytest.MonkeyPatch) -> None:
    """spawn 上下文 → Fake（线程跑 target，绕开 pickle 限制）。"""
    import multiprocessing

    monkeypatch.setattr(multiprocessing, "get_context", lambda _name: _FakeCtx())


def _self_scope(actor_id: int | None, role: str = "user") -> WriteScope:
    """普通用户/管理员本人的 self 写作用域。"""
    return WriteScope(mode="self", actor_id=actor_id, actor_role=role)


def _global_scope(actor_id: int = 999) -> WriteScope:
    """管理员显式全局写作用域。"""
    return WriteScope(mode="global", actor_id=actor_id, actor_role="admin")


def _payload(**overrides: Any) -> dict[str, Any]:
    base = {
        "name": "SimNow 主账号",
        "broker_id": "9999",
        "user_id": "123456",
        "password": "s3cr3t",
        "auth_code": "0000000000000000",
        "app_id": "simnow_client_test",
        "md_front": "tcp://182.254.243.31:30011",
        "trade_front": "tcp://182.254.243.31:30001",
    }
    base.update(overrides)
    return base


class TestAccountCrud:
    async def test_create_list_never_leaks_secrets(self, service: AccountService) -> None:
        """脱敏断言不依赖空库——联调库里已有账号时也应成立。"""
        view = await service.create_account(_payload())
        assert view["name"] == "SimNow 主账号"
        listed = await service.list_accounts()
        mine = [row for row in listed if row["id"] == view["id"]]
        assert len(mine) == 1, "新建账号应出现在列表里"
        blob = repr(listed)  # 全表都不该出现明文/密文
        assert "s3cr3t" not in blob
        assert "encrypted" not in blob  # 无密文字段

    async def test_activate_is_exclusive(self, service: AccountService) -> None:
        a = await service.create_account(_payload(user_id="111"))
        b = await service.create_account(_payload(user_id="222"))
        assert (await service.get_active_id()) == a["id"]
        await service.activate(b["id"])
        assert (await service.get_active_id()) == b["id"]
        listed = {row["id"]: row["is_active"] for row in await service.list_accounts()}
        assert listed == {a["id"]: False, b["id"]: True}

    async def test_update_password_reencrypts(self, service: AccountService) -> None:
        created = await service.create_account(_payload())
        await service.update_account(created["id"], {"password": "new-pass"})
        config = await service.active_config_dict()
        assert config is not None
        assert config["password"] == "new-pass"

    async def test_update_invalidates_last_test(self, service: AccountService, db: Database) -> None:
        """编辑账号后旧测试结果失效，避免过期的失败/通过长期挂在卡片上。"""
        created = await service.create_account(_payload())
        async with db.session() as session:
            row = await session.get(TradeAccount, created["id"])
            assert row is not None
            row.last_test_ok = True
            row.last_test_at = datetime.now(UTC)
            row.last_test_msg = "ok"
        view = await service.update_account(created["id"], {"name": "改名"})
        assert view["last_test_ok"] is None
        assert view["last_test_at"] is None
        assert view["last_test_msg"] is None

    async def test_active_config_falls_back_none(self, service: AccountService) -> None:
        assert await service.active_config_dict() is None

    async def test_delete(self, service: AccountService) -> None:
        created = await service.create_account(_payload())
        await service.delete_account(created["id"])
        assert await service.list_accounts() == []


class TestAutoActivation:
    async def test_create_account_skips_auto_activation_when_instance_running(
        self, service: AccountService, db: Database
    ) -> None:
        """有活动实例时创建账号不 500：账号已创建，自动激活跳过并返回原因。"""
        async with db.session() as session:
            owner = WebUser(
                username="auto-activate-owner",
                password_hash=hash_password("password8"),
                role="user",
            )
            session.add(owner)
            await session.flush()
            strategy = Strategy(
                strategy_id="stg-auto-activate",
                name="auto",
                owner_id=owner.id,
                type="USER",
                universe=["rb"],
                status="READY",
            )
            session.add(strategy)
            await session.flush()
            session.add(
                StrategyInstance(
                    instance_id="si-auto-activate",
                    owner_id=owner.id,
                    strategy_pk=strategy.id,
                    param_version=1,
                    mode="SIM",
                    status="RUNNING",
                    subscriptions=[{"symbol": "rb", "interval": "15m"}],
                    state={},
                    capital_slice=Decimal("1000000"),
                    slice_peak=Decimal("1000000"),
                    daily_pnl=Decimal("0"),
                )
            )
            owner_id = int(owner.id)

        view = await service.create_account(_payload(user_id="auto-actv"), owner_id=owner_id)
        assert view["is_active"] is False
        assert view["auto_activated"] is False
        assert view["active_instance_ids"] == ["si-auto-activate"]
        assert "请先停止" in view["activation_skipped_reason"]
        async with db.session() as session:
            assert await session.get(TradeAccount, view["id"]) is not None

    async def test_create_first_account_still_auto_activates(self, service: AccountService, db: Database) -> None:
        async with db.session() as session:
            owner = WebUser(
                username="auto-activate-ok",
                password_hash=hash_password("password8"),
                role="user",
            )
            session.add(owner)
            await session.flush()
            owner_id = int(owner.id)
        view = await service.create_account(_payload(user_id="auto-ok"), owner_id=owner_id)
        assert view["is_active"] is True
        assert view["auto_activated"] is True
        assert "activation_skipped_reason" not in view


class TestAccountEnvironment:
    """B-014：显式账号环境、broker 警告与变更审计。"""

    async def _audits(self, db: Database, account_id: int) -> list[AuditLog]:
        async with db.session() as session:
            rows = (
                (
                    await session.execute(
                        select(AuditLog).where(AuditLog.action == "account.environment_changed").order_by(AuditLog.id)
                    )
                )
                .scalars()
                .all()
            )
        return [row for row in rows if row.detail.get("account_id") == account_id]

    async def test_create_defaults_to_unknown_and_audits(self, service: AccountService, db: Database) -> None:
        created = await service.create_account(_payload(), actor="alice")
        assert created["environment"] == "UNKNOWN"
        assert created["effective_environment"] == "LIVE"
        assert created["environment_warning"] is None

        audits = await self._audits(db, created["id"])
        assert len(audits) == 1
        assert audits[0].actor == "alice"
        assert audits[0].detail["account_id"] == created["id"]
        assert audits[0].detail["old_environment"] is None
        assert audits[0].detail["new_environment"] == "UNKNOWN"
        assert audits[0].detail["effective_environment"] == "LIVE"
        assert audits[0].detail["reason"] == "create"

    async def test_create_explicit_sim_is_returned_as_sim(self, service: AccountService) -> None:
        created = await service.create_account(_payload(user_id="sim-1", environment="SIM"), actor="alice")
        assert created["environment"] == "SIM"
        assert created["effective_environment"] == "SIM"
        assert created["environment_warning"] is None

    async def test_create_sim_with_non_hint_broker_warns_only(self, service: AccountService, db: Database) -> None:
        created = await service.create_account(
            _payload(user_id="sim-2", broker_id="8888", environment="SIM"), actor="alice"
        )
        assert created["environment"] == "SIM"
        assert created["effective_environment"] == "SIM"
        assert created["environment_warning"] == "BROKER_NOT_IN_SIM_HINTS"
        audits = await self._audits(db, created["id"])
        assert audits[0].detail["environment_warning"] == "BROKER_NOT_IN_SIM_HINTS"

    async def test_patch_environment_is_rejected_for_owner_and_admin(
        self, service: AccountService, db: Database
    ) -> None:
        """用户确认：environment 不可通过普通 PATCH 修改（owner/admin 都不行）。"""
        async with db.session() as session:
            owner = WebUser(
                username="env-immutable",
                password_hash=hash_password("password8"),
                role="user",
            )
            session.add(owner)
            await session.flush()
            owner_id = owner.id
        created = await service.create_account(_payload(), owner_id=owner_id)
        for scope in (_self_scope(owner_id), _global_scope()):
            with pytest.raises(ValidationError, match="环境不可通过普通编辑修改"):
                await service.update_account(
                    created["id"],
                    {"environment": "SIM"},
                    scope=scope,
                )
        view = await service.list_accounts(owner_id=owner_id, is_admin=False)
        assert view[0]["environment"] == "UNKNOWN"
        assert [row.detail["reason"] for row in await self._audits(db, created["id"])] == ["create"]

    async def test_patch_same_environment_is_noop(self, service: AccountService, db: Database) -> None:
        """旧表单回显当前环境不算修改：允许通过且不新增审计。"""
        created = await service.create_account(_payload(), actor="owner")
        updated = await service.update_account(created["id"], {"name": "回显环境", "environment": "UNKNOWN"})
        assert updated["name"] == "回显环境"
        assert updated["environment"] == "UNKNOWN"
        assert [row.detail["reason"] for row in await self._audits(db, created["id"])] == ["create"]

    async def test_correct_environment_requires_admin(self, service: AccountService) -> None:
        created = await service.create_account(_payload())
        with pytest.raises(PermissionError, match="仅管理员"):
            await service.correct_environment(created["id"], "SIM", scope=_self_scope(actor_id=1), actor="owner")

    async def test_correct_environment_rejected_when_any_instance_bound(
        self, service: AccountService, db: Database
    ) -> None:
        async with db.session() as session:
            owner = WebUser(
                username="env-bound",
                password_hash=hash_password("password8"),
                role="user",
            )
            session.add(owner)
            await session.flush()
            owner_id = owner.id
        created = await service.create_account(_payload(), owner_id=owner_id)
        async with db.session() as session:
            strategy = Strategy(
                strategy_id="stg-env-bound",
                name="env-bound",
                owner_id=owner_id,
                type="USER",
                universe=["rb"],
                status="READY",
            )
            session.add(strategy)
            await session.flush()
            session.add(
                StrategyInstance(
                    instance_id="si-env-bound",
                    owner_id=owner_id,
                    strategy_pk=strategy.id,
                    param_version=1,
                    mode="SIM",
                    account_id=created["id"],
                    execution_environment="SIM",
                    status="STOPPED",  # 任何状态都算绑定
                    subscriptions=[],
                    state={},
                    capital_slice=Decimal("1000000"),
                    slice_peak=Decimal("1000000"),
                    daily_pnl=Decimal("0"),
                )
            )
        with pytest.raises(AccountEnvironmentLockedError) as exc_info:
            await service.correct_environment(created["id"], "LIVE", scope=_global_scope(), actor="admin")
        assert exc_info.value.instance_count == 1
        listed = await service.list_accounts(owner_id=owner_id, is_admin=False)
        assert listed[0]["environment"] == "UNKNOWN"

    async def test_correct_environment_from_unknown_succeeds_and_audits(
        self, service: AccountService, db: Database
    ) -> None:
        created = await service.create_account(_payload(), actor="owner")
        corrected = await service.correct_environment(created["id"], "SIM", scope=_global_scope(), actor="admin")
        assert corrected["environment"] == "SIM"
        assert corrected["effective_environment"] == "SIM"
        assert corrected["environment_warning"] is None

        audits = await self._audits(db, created["id"])
        changes = [row for row in audits if row.detail["reason"] == "admin_correction"]
        assert len(changes) == 1
        # 写审计 actor 用 WriteScope 的 role:id（用户名可变，id 稳定）。
        assert changes[0].actor == "admin:999"
        detail = changes[0].detail
        assert detail["old_environment"] == "UNKNOWN"
        assert detail["new_environment"] == "SIM"
        assert detail["effective_environment"] == "SIM"
        assert detail["broker_id"] == "9999"
        assert detail["environment_warning"] is None
        assert detail["instance_count"] == 0
        assert detail["scope_mode"] == "global"
        assert detail["view_owner_id"] is None
        assert detail["actor_id"] == 999
        assert detail["actor_role"] == "admin"
        assert detail["cross_owner"] is True

    async def test_correct_environment_rejects_unknown(self, service: AccountService) -> None:
        created = await service.create_account(_payload())
        with pytest.raises(ValidationError, match="SIM 或 LIVE"):
            await service.correct_environment(created["id"], "UNKNOWN", scope=_global_scope(), actor="admin")


class TestEnvironmentRouter:
    async def test_router_rejects_non_admin_and_reports_bound_conflict(
        self, service: AccountService, db: Database
    ) -> None:
        from types import SimpleNamespace

        from fastapi import HTTPException

        from futures_trading.trading.router import accounts

        async with db.session() as session:
            owner = WebUser(
                username="env-router",
                password_hash=hash_password("password8"),
                role="user",
            )
            session.add(owner)
            await session.flush()
            owner_id = owner.id
        created = await service.create_account(_payload(), owner_id=owner_id)
        owner_user = SimpleNamespace(id=owner_id, role="user", username="env-router", live_enabled=False)
        admin_user = SimpleNamespace(id=999, role="admin", username="admin", live_enabled=True)
        payload = accounts.EnvironmentCorrectIn(environment="SIM")

        with pytest.raises(HTTPException) as exc_info:
            await accounts.correct_environment(created["id"], payload, owner_user)
        assert exc_info.value.status_code == 403

        async with db.session() as session:
            strategy = Strategy(
                strategy_id="stg-env-router",
                name="env-router",
                owner_id=owner_id,
                type="USER",
                universe=["rb"],
                status="READY",
            )
            session.add(strategy)
            await session.flush()
            session.add(
                StrategyInstance(
                    instance_id="si-env-router",
                    owner_id=owner_id,
                    strategy_pk=strategy.id,
                    param_version=1,
                    mode="SIM",
                    account_id=created["id"],
                    execution_environment="SIM",
                    status="STOPPED",
                    subscriptions=[],
                    state={},
                    capital_slice=Decimal("1000000"),
                    slice_peak=Decimal("1000000"),
                    daily_pnl=Decimal("0"),
                )
            )
        with pytest.raises(HTTPException) as exc_info:
            await accounts.correct_environment(created["id"], payload, admin_user, scope="global")
        assert exc_info.value.status_code == 409
        assert exc_info.value.detail["instance_count"] == 1

    async def test_router_admin_success_returns_environment_fields(self, service: AccountService) -> None:
        from types import SimpleNamespace

        from futures_trading.trading.router import accounts

        created = await service.create_account(_payload())
        admin_user = SimpleNamespace(id=999, role="admin", username="admin", live_enabled=True)
        result = await accounts.correct_environment(
            created["id"],
            accounts.EnvironmentCorrectIn(environment="SIM"),
            admin_user,
            scope="global",
        )
        assert result["environment"] == "SIM"
        assert result["effective_environment"] == "SIM"
        assert result["environment_warning"] is None


class TestOwnership:
    async def test_accounts_are_isolated_by_owner(self, service: AccountService, db: Database) -> None:
        async with db.session() as session:
            a = WebUser(username="owner-a", password_hash=hash_password("password8"), role="user")
            b = WebUser(username="owner-b", password_hash=hash_password("password8"), role="user")
            session.add_all([a, b])
            await session.flush()
            aid, bid = a.id, b.id
        acct_a = await service.create_account(_payload(user_id="111"), owner_id=aid)
        acct_b = await service.create_account(_payload(user_id="222"), owner_id=bid)
        listed_a = await service.list_accounts(owner_id=aid, is_admin=False)
        listed_b = await service.list_accounts(owner_id=bid, is_admin=False)
        assert [row["id"] for row in listed_a] == [acct_a["id"]]
        assert [row["id"] for row in listed_b] == [acct_b["id"]]
        # 每个 owner 各自独立激活，互不影响
        assert (await service.get_active_id(owner_id=aid)) == acct_a["id"]
        assert (await service.get_active_id(owner_id=bid)) == acct_b["id"]
        with pytest.raises(KeyError):
            await service.update_account(acct_b["id"], {"name": "hijack"}, scope=_self_scope(aid))
        with pytest.raises(KeyError):
            await service.delete_account(acct_b["id"], scope=_self_scope(aid))

    async def test_admin_can_see_all_accounts(self, service: AccountService, db: Database) -> None:
        async with db.session() as session:
            a = WebUser(username="owner-a", password_hash=hash_password("password8"), role="user")
            session.add(a)
            await session.flush()
            aid = a.id
        await service.create_account(_payload(user_id="111"), owner_id=aid)
        admin_view = await service.list_accounts(owner_id=999, is_admin=True)
        assert len(admin_view) == 1


class TestConnectionProbe:
    @pytest.fixture(autouse=True)
    def _no_probe_cooldown(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """进程内探测冷却跨用例累计 60s；Fake worker 不碰真实 CTP 会话，无需冷却。"""
        monkeypatch.setattr(account_service_module, "_PROBE_COOLDOWN", 0)

    async def test_ready_marks_ok(self, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
        """Fake worker：READY 到达 → 连接测试通过，结果落库。"""
        monkeypatch.setattr(account_service_module, "database", db)
        _install_fake_mp(monkeypatch)

        def fake_runner(  # noqa: PLR0913 - 对齐真 worker 签名
            q: Any,
            cmd_q: Any,
            config: Any,
            contracts: list[str],
            lifetime: Any,
            mode: str,
            query_q: Any = None,
        ) -> None:
            import queue as _queue

            # 模拟认证链成功（真 worker 的 READY 语义）
            q.put({"type": "ready", "front_id": 1, "session_id": 2})
            try:
                while True:
                    cmd_q.get(timeout=0.1)
            except _queue.Empty:
                return

        service = AccountService(worker_runner=fake_runner)
        created = await service.create_account(_payload())
        result = await service.test_connection(created["id"])
        assert result["ok"] is True
        listed = await service.list_accounts()
        assert listed[0]["last_test_ok"] is True
        assert listed[0]["last_test_msg"]

    async def test_probe_passes_independent_query_q_and_only_ready_succeeds(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """td 探针必须传独立 query_q（第 7 参）；非 READY 事件不判成功。"""
        monkeypatch.setattr(account_service_module, "database", db)
        _install_fake_mp(monkeypatch)
        seen: list[dict[str, Any]] = []

        def _runner(events: list[dict[str, Any]]) -> Any:
            def runner(
                q: Any,
                cmd_q: Any,
                config: Any,
                contracts: list[str],
                lifetime: Any,
                mode: str,
                query_q: Any = None,
            ) -> None:
                import queue as _queue

                seen.append({"q": q, "cmd_q": cmd_q, "query_q": query_q, "mode": mode})
                for event in events:
                    q.put(event)
                try:
                    while True:
                        cmd_q.get(timeout=0.1)
                except _queue.Empty:
                    return

            return runner

        # 第一探针：只收到非 READY 事件 → 必须失败；但仍必须传 query_q。
        service = AccountService(worker_runner=_runner([{"type": "order", "status": "SUBMITTED"}]))
        created = await service.create_account(_payload(trade_front="tcp://182.254.243.31:40001"))
        failed = await service.test_connection(created["id"])
        assert failed["ok"] is False
        first = seen[-1]
        assert first["mode"] == "td"
        assert first["query_q"] is not None
        assert first["query_q"] is not first["q"]
        assert first["query_q"] is not first["cmd_q"]

        # 第二探针：READY → 成功（仍走独立 query_q）。
        service2 = AccountService(worker_runner=_runner([{"type": "ready", "front_id": 1, "session_id": 2}]))
        ok = await service2.test_connection(created["id"])
        assert ok["ok"] is True
        second = seen[-1]
        assert second["query_q"] is not None
        assert second["query_q"] is not second["q"]
        assert second["query_q"] is not second["cmd_q"]
        assert second["query_q"] is not first["query_q"]

    async def test_probe_still_runs_with_empty_auth_when_disabled(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """auth_required=false 也真实起 td worker，空 AppID/AuthCode 原样下发（不短路）。"""
        monkeypatch.setattr(account_service_module, "database", db)
        _install_fake_mp(monkeypatch)
        captured: dict[str, Any] = {}

        def fake_runner(  # noqa: PLR0913 - 对齐真 worker 签名
            q: Any,
            cmd_q: Any,
            config: Any,
            contracts: list[str],
            lifetime: Any,
            mode: str,
            query_q: Any = None,
        ) -> None:
            import queue as _queue

            captured.update(app_id=config.app_id, auth_code=config.auth_code, mode=mode)
            q.put({"type": "ready", "front_id": 1, "session_id": 2})
            try:
                while True:
                    cmd_q.get(timeout=0.1)
            except _queue.Empty:
                return

        service = AccountService(worker_runner=fake_runner)
        created = await service.create_account(_payload(auth_required=False, app_id="", auth_code=""))
        result = await service.test_connection(created["id"])
        assert result["ok"] is True
        # td 模式 = 走认证链；空值仍传给 CtpConfig，不因开关跳过 ReqAuthenticate。
        assert captured == {"app_id": "", "auth_code": "", "mode": "td"}

    async def test_worker_dies_marks_failed(self, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
        """Fake worker 直接退出（无 READY）→ 测试失败，带 exitcode 信息。"""
        monkeypatch.setattr(account_service_module, "database", db)
        _install_fake_mp(monkeypatch)

        def dead_runner(  # noqa: PLR0913 - 对齐真 worker 签名
            q: Any,
            cmd_q: Any,
            config: Any,
            contracts: list[str],
            lifetime: Any,
            mode: str,
            query_q: Any = None,
        ) -> None:
            return  # 模拟崩溃/凭证错误

        service = AccountService(worker_runner=dead_runner)
        # 7x24 前置：避免非交易时段提示覆盖 worker 退出原因
        created = await service.create_account(_payload(trade_front="tcp://182.254.243.31:40001"))
        result = await service.test_connection(created["id"])
        assert result["ok"] is False
        assert "exitcode" in result["msg"]

    async def test_simulation_front_outside_session_message(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """30001 仿真前置 + 非交易时段 → 提示换 7x24，而不是误报凭证错误。"""
        monkeypatch.setattr(account_service_module, "database", db)
        monkeypatch.setattr(account_service_module, "in_trading_window", lambda *_a, **_k: False)
        _install_fake_mp(monkeypatch)

        def dead_runner(  # noqa: PLR0913 - 对齐真 worker 签名
            q: Any,
            cmd_q: Any,
            config: Any,
            contracts: list[str],
            lifetime: Any,
            mode: str,
            query_q: Any = None,
        ) -> None:
            return

        service = AccountService(worker_runner=dead_runner)
        created = await service.create_account(_payload())
        result = await service.test_connection(created["id"])
        assert result["ok"] is False
        assert "非交易时段" in result["msg"]
        assert "7x24" in result["msg"]

    async def test_probe_worker_is_terminated(self, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
        """常驻 Fake worker（不发 READY）→ 超时后必须被 terminate（不泄漏进程）。"""
        monkeypatch.setattr(account_service_module, "database", db)
        _install_fake_mp(monkeypatch)

        def slow_runner(  # noqa: PLR0913 - 对齐真 worker 签名
            q: Any,
            cmd_q: Any,
            config: Any,
            contracts: list[str],
            lifetime: Any,
            mode: str,
            query_q: Any = None,
        ) -> None:
            import time as _time

            _time.sleep(120)  # 模拟卡住的 worker

        service = AccountService(worker_runner=slow_runner)
        # 7x24 前置：避免非交易时段提示覆盖超时原因
        created = await service.create_account(_payload(trade_front="tcp://182.254.243.31:40001"))
        # 缩小超时避免测试等 25 秒
        import futures_trading.trading.application.account.service as svc_module

        monkeypatch.setattr(svc_module, "_TEST_TIMEOUT", 2)
        result = await service.test_connection(created["id"])
        assert result["ok"] is False
        assert "超时" in result["msg"]


class TestCtpFieldLimits:
    """F-115：CTP 字段按 UTF-8 字节限长；绕过 API 的 service 调用也必须拒绝。"""

    @pytest.mark.parametrize(
        ("field", "value", "limit"),
        [
            ("user_id", "1" * 13, 12),
            ("broker_id", "1" * 11, 10),
            ("app_id", "a" * 33, 32),
            ("auth_code", "a" * 17, 16),
            ("password", "p" * 41, 40),
        ],
    )
    async def test_create_rejects_overlong_ctp_field_without_writing(
        self, service: AccountService, field: str, value: str, limit: int
    ) -> None:
        with pytest.raises(ValidationError, match=rf"{field}.*{limit}"):
            await service.create_account(_payload(**{field: value}))
        # 非法账号不得写库（包括自动激活等后续副作用）
        assert await service.list_accounts() == []

    async def test_create_counts_utf8_bytes_not_characters(self, service: AccountService) -> None:
        """5 个汉字 = 15 字节 > 12；按字符数（5）会漏判。"""
        with pytest.raises(ValidationError, match=r"user_id.*15 字节 > 12"):
            await service.create_account(_payload(user_id="资金账号超"))
        assert await service.list_accounts() == []

    async def test_create_accepts_exact_byte_limits(self, service: AccountService) -> None:
        view = await service.create_account(
            _payload(
                user_id="1" * 12,
                broker_id="1" * 10,
                app_id="a" * 32,
                auth_code="a" * 16,
                password="p" * 40,
            )
        )
        assert view["user_id"] == "1" * 12
        assert view["broker_id"] == "1" * 10
        assert view["app_id"] == "a" * 32

    async def test_update_rejects_overlong_field_and_keeps_original(
        self, service: AccountService, db: Database
    ) -> None:
        created = await service.create_account(_payload())
        with pytest.raises(ValidationError, match=r"user_id.*13 字节 > 12"):
            await service.update_account(created["id"], {"user_id": "1" * 13})
        with pytest.raises(ValidationError, match=r"password.*41 字节 > 40"):
            await service.update_account(created["id"], {"password": "p" * 41})
        with pytest.raises(ValidationError, match=r"auth_code.*17 字节 > 16"):
            await service.update_account(created["id"], {"auth_code": "A" * 17})
        config = await service.active_config_dict()
        assert config is not None
        assert config["auth_code"] == "0000000000000000"
        async with db.session() as session:
            row = await session.get(TradeAccount, created["id"])
            assert row is not None
            assert row.user_id == "123456"

        updated = await service.update_account(created["id"], {"user_id": "1" * 12})
        assert updated["user_id"] == "1" * 12

    async def test_update_skips_unset_password_and_none_fields(self, service: AccountService) -> None:
        """PATCH 的密码空串/未传字段表示不修改（表单占位）；auth_code=None 同理。"""
        created = await service.create_account(_payload())
        updated = await service.update_account(created["id"], {"password": "", "auth_code": None})
        assert updated["user_id"] == "123456"

    @pytest.mark.parametrize(
        ("field", "label"),
        [
            ("name", "账号名称"),
            ("broker_id", "broker_id"),
            ("user_id", "user_id"),
            ("app_id", "app_id"),
            ("md_front", "md_front"),
            ("trade_front", "trade_front"),
        ],
    )
    async def test_create_rejects_blank_required_field(self, service: AccountService, field: str, label: str) -> None:
        """strip 后为空的必填字段在创建时拒绝，不能把空串写库。"""
        with pytest.raises(ValidationError, match=rf"{label}.*不能为空"):
            await service.create_account(_payload(**{field: "   "}))
        assert await service.list_accounts() == []

    async def test_create_rejects_empty_password(self, service: AccountService) -> None:
        with pytest.raises(ValidationError, match=r"password.*不能为空"):
            await service.create_account(_payload(password=""))
        assert await service.list_accounts() == []

    @pytest.mark.parametrize(
        ("field", "label", "value"),
        [
            ("name", "账号名称", "  "),
            ("broker_id", "broker_id", ""),
            ("user_id", "user_id", " "),
            ("app_id", "app_id", ""),
            ("md_front", "md_front", "  "),
            ("trade_front", "trade_front", " "),
        ],
    )
    async def test_update_rejects_blank_required_field(
        self, service: AccountService, field: str, label: str, value: str
    ) -> None:
        """PATCH 显式传空值一律拒绝：user_id 与 broker_id 不再语义分裂。"""
        created = await service.create_account(_payload())
        with pytest.raises(ValidationError, match=rf"{label}.*不能为空"):
            await service.update_account(created["id"], {field: value})
        view = (await service.list_accounts())[0]
        assert view["user_id"] == "123456"
        assert view["broker_id"] == "9999"

    async def test_create_accepts_value_padded_with_spaces(self, service: AccountService) -> None:
        """按 strip 后字节数校验：12 位账号 + 尾空格仍合法且不写入空格。"""
        view = await service.create_account(_payload(user_id="1" * 12 + " "))
        assert view["user_id"] == "1" * 12

    async def test_update_accepts_value_padded_with_spaces(self, service: AccountService) -> None:
        created = await service.create_account(_payload())
        updated = await service.update_account(created["id"], {"user_id": "  " + "1" * 12 + "  "})
        assert updated["user_id"] == "1" * 12

    async def test_validation_error_never_echoes_secret_values(self, service: AccountService) -> None:
        """超长错误只含字段/上限/字节数，绝不回显密码或认证码内容。"""
        secret_password = "p" * 41
        with pytest.raises(ValidationError) as exc_info:
            await service.create_account(_payload(password=secret_password))
        message = str(exc_info.value)
        assert secret_password not in message
        assert "password" in message and "41 字节 > 40" in message

        secret_auth_code = "A" * 17
        with pytest.raises(ValidationError) as exc_info:
            await service.create_account(_payload(auth_code=secret_auth_code))
        message = str(exc_info.value)
        assert secret_auth_code not in message
        assert "auth_code" in message and "17 字节 > 16" in message

    @pytest.mark.parametrize(
        ("field", "limit"),
        [("name", 64), ("md_front", 128), ("trade_front", 128)],
    )
    async def test_create_db_text_boundary(self, service: AccountService, field: str, limit: int) -> None:
        """DB 列长按字符数：恰好上限通过，上限 +1 拒绝（不能等到 DB DataError）。"""
        exact = "x" * limit
        view = await service.create_account(_payload(**{field: exact}))
        assert view[field] == exact

        with pytest.raises(ValidationError, match=rf"{field}.*{limit} 字符"):
            await service.create_account(_payload(**{field: "x" * (limit + 1)}))
        assert len(await service.list_accounts()) == 1

    @pytest.mark.parametrize(
        ("field", "limit"),
        [("name", 64), ("md_front", 128), ("trade_front", 128)],
    )
    async def test_update_db_text_boundary(self, service: AccountService, field: str, limit: int) -> None:
        """PATCH 同样受限：超长返回可读 ValidationError，原值保持不变。"""
        created = await service.create_account(_payload())
        exact = "x" * limit
        updated = await service.update_account(created["id"], {field: exact})
        assert updated[field] == exact

        with pytest.raises(ValidationError, match=rf"{field}.*{limit} 字符"):
            await service.update_account(created["id"], {field: "x" * (limit + 1)})
        view = (await service.list_accounts())[0]
        assert view[field] == exact

    @pytest.mark.parametrize("value", [None, "", "   "])
    async def test_create_rejects_missing_or_blank_auth_code(self, service: AccountService, value: str | None) -> None:
        """用户决策：认证码必填——缺失/空串/空白都不得落库，错误只含字段名。"""
        payload = _payload()
        if value is None:
            payload.pop("auth_code")
        else:
            payload["auth_code"] = value
        with pytest.raises(ValidationError, match=r"auth_code.*不能为空"):
            await service.create_account(payload)
        assert await service.list_accounts() == []

    async def test_create_non_empty_auth_code_is_encrypted(self, service: AccountService, db: Database) -> None:
        view = await service.create_account(_payload(auth_code="AUTH-CODE"))
        assert view["has_auth_code"] is True
        config = await service.active_config_dict()
        assert config is not None
        assert config["auth_code"] == "AUTH-CODE"
        async with db.session() as session:
            row = await session.get(TradeAccount, view["id"])
            assert row is not None
            assert row.encrypted_auth_code
            assert row.encrypted_auth_code != "AUTH-CODE"

    async def test_update_empty_auth_code_is_rejected_and_keeps_secret(self, service: AccountService) -> None:
        """用户决策：PATCH 不再支持清空 auth_code；原值保持不变。"""
        created = await service.create_account(_payload(auth_code="AUTH-CODE"))
        assert created["has_auth_code"] is True

        with pytest.raises(ValidationError, match=r"auth_code.*不能为空"):
            await service.update_account(created["id"], {"auth_code": ""})
        with pytest.raises(ValidationError, match=r"auth_code.*不能为空"):
            await service.update_account(created["id"], {"auth_code": "   "})
        view = (await service.list_accounts())[0]
        assert view["has_auth_code"] is True
        config = await service.active_config_dict()
        assert config is not None
        assert config["auth_code"] == "AUTH-CODE"

    async def test_update_omitted_auth_code_keeps_secret(self, service: AccountService) -> None:
        """PATCH 省略 auth_code 表示不修改，已保存的认证码保持可用。"""
        created = await service.create_account(_payload(auth_code="AUTH-CODE"))
        updated = await service.update_account(created["id"], {"name": "改名"})
        assert updated["name"] == "改名"
        assert updated["has_auth_code"] is True
        config = await service.active_config_dict()
        assert config is not None
        assert config["auth_code"] == "AUTH-CODE"

    async def test_update_non_empty_auth_code_reencrypts(self, service: AccountService, db: Database) -> None:
        created = await service.create_account(_payload(auth_code="AUTH-OLD"))
        await service.update_account(created["id"], {"auth_code": "AUTH-NEW"})
        config = await service.active_config_dict()
        assert config is not None
        assert config["auth_code"] == "AUTH-NEW"
        async with db.session() as session:
            row = await session.get(TradeAccount, created["id"])
            assert row is not None
            assert row.encrypted_auth_code
            assert row.encrypted_auth_code != "AUTH-NEW"

    async def test_update_empty_password_keeps_password(self, service: AccountService) -> None:
        """password="" 仍表示不修改，与 auth_code="" 清空语义区分。"""
        created = await service.create_account(_payload(password="old-pass"))
        updated = await service.update_account(created["id"], {"password": ""})
        assert updated["has_auth_code"] is True
        config = await service.active_config_dict()
        assert config is not None
        assert config["password"] == "old-pass"


class TestAuthRequired:
    """账号级认证开关：默认 true（SimNow），false（NSight）允许空且不按 BrokerID 猜测。"""

    async def test_create_defaults_to_auth_required_true(self, service: AccountService) -> None:
        payload = _payload()
        payload.pop("app_id")
        view = await service.create_account(payload)
        assert view["auth_required"] is True
        assert view["app_id"] == "simnow_client_test"

    @pytest.mark.parametrize(("field", "label"), [("app_id", "app_id"), ("auth_code", "auth_code")])
    @pytest.mark.parametrize("blank", ["", "   "])
    async def test_create_true_rejects_blank_auth_fields(
        self, service: AccountService, field: str, label: str, blank: str
    ) -> None:
        """auth_required=true（默认）时空/空白 AppID/AuthCode 一律 422 语义且不落库。"""
        with pytest.raises(ValidationError, match=rf"{label}.*不能为空"):
            await service.create_account(_payload(**{field: blank}))
        assert await service.list_accounts() == []

    @pytest.mark.parametrize("blank", ["", "   "])
    async def test_create_false_allows_blank_auth_fields(
        self, service: AccountService, db: Database, blank: str
    ) -> None:
        """auth_required=false 时允许空值：库内为空串（不加密），配置下发为空。"""
        view = await service.create_account(_payload(auth_required=False, app_id=blank, auth_code=blank))
        assert view["auth_required"] is False
        assert view["app_id"] == ""
        assert view["has_auth_code"] is False
        config = await service.active_config_dict()
        assert config is not None
        assert config["app_id"] == ""
        assert config["auth_code"] == ""
        async with db.session() as session:
            row = await session.get(TradeAccount, view["id"])
            assert row is not None
            assert row.app_id == ""
            assert row.encrypted_auth_code == ""

    async def test_create_false_allows_missing_auth_fields(self, service: AccountService) -> None:
        payload = _payload(auth_required=False)
        payload.pop("app_id")
        payload.pop("auth_code")
        view = await service.create_account(payload)
        assert view["auth_required"] is False
        assert view["app_id"] == ""
        assert view["has_auth_code"] is False

    async def test_create_false_non_empty_auth_code_is_encrypted_and_masked(
        self, service: AccountService, db: Database
    ) -> None:
        view = await service.create_account(_payload(auth_required=False, app_id="", auth_code="AUTH-CODE"))
        assert view["auth_required"] is False
        assert view["has_auth_code"] is True
        blob = repr(await service.list_accounts())
        assert "AUTH-CODE" not in blob
        assert "encrypted" not in blob
        config = await service.active_config_dict()
        assert config is not None
        assert config["auth_code"] == "AUTH-CODE"
        async with db.session() as session:
            row = await session.get(TradeAccount, view["id"])
            assert row is not None
            assert row.encrypted_auth_code
            assert row.encrypted_auth_code != "AUTH-CODE"

    @pytest.mark.parametrize("blank", ["", "   "])
    async def test_update_false_can_clear_auth_fields(self, service: AccountService, db: Database, blank: str) -> None:
        created = await service.create_account(_payload(auth_code="AUTH-CODE"))
        updated = await service.update_account(
            created["id"],
            {"auth_required": False, "app_id": blank, "auth_code": blank},
        )
        assert updated["auth_required"] is False
        assert updated["app_id"] == ""
        assert updated["has_auth_code"] is False
        config = await service.active_config_dict()
        assert config is not None
        assert config["app_id"] == ""
        assert config["auth_code"] == ""
        async with db.session() as session:
            row = await session.get(TradeAccount, created["id"])
            assert row is not None
            assert row.encrypted_auth_code == ""

    @pytest.mark.parametrize(
        ("payload", "match"),
        [
            ({"auth_required": True, "app_id": "app-id"}, r"auth_code.*不能为空"),
            ({"auth_required": True, "auth_code": "AUTH"}, r"app_id.*不能为空"),
        ],
    )
    async def test_update_enabling_auth_requires_existing_values(
        self, service: AccountService, payload: dict[str, Any], match: str
    ) -> None:
        """false → true 必须补齐空字段，否则 422 且不改变开关。"""
        created = await service.create_account(_payload(auth_required=False, app_id="", auth_code=""))
        with pytest.raises(ValidationError, match=match):
            await service.update_account(created["id"], payload)
        view = (await service.list_accounts())[0]
        assert view["auth_required"] is False
        assert view["has_auth_code"] is False

    async def test_update_enabling_auth_with_values_succeeds(self, service: AccountService) -> None:
        created = await service.create_account(_payload(auth_required=False, app_id="", auth_code=""))
        updated = await service.update_account(
            created["id"],
            {"auth_required": True, "app_id": "app-id", "auth_code": "AUTH"},
        )
        assert updated["auth_required"] is True
        assert updated["app_id"] == "app-id"
        assert updated["has_auth_code"] is True
        config = await service.active_config_dict()
        assert config is not None
        assert config["app_id"] == "app-id"
        assert config["auth_code"] == "AUTH"

    async def test_update_omitted_auth_required_keeps_current(self, service: AccountService) -> None:
        created = await service.create_account(_payload(auth_required=False, app_id="", auth_code=""))
        updated = await service.update_account(created["id"], {"name": "改名"})
        assert updated["auth_required"] is False
        assert updated["app_id"] == ""
        assert updated["has_auth_code"] is False


class TestAccountRouterCtpFieldLimits:
    """路由层 422：校验下沉到 service，响应体只含 loc/msg/type，不回显提交值。"""

    @staticmethod
    async def _call(app: Any, method: str, path: str, body: dict[str, Any]) -> tuple[int, str]:
        """最小 ASGI 调用（测试环境无 httpx，不能使用 TestClient）。"""
        import json

        raw = json.dumps(body).encode()
        scope = {
            "type": "http",
            "http_version": "1.1",
            "method": method,
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "headers": [(b"content-type", b"application/json")],
            "scheme": "http",
            "server": ("testserver", 80),
            "client": ("testclient", 1),
            "root_path": "",
        }
        received = False
        messages: list[dict[str, Any]] = []

        async def receive() -> dict[str, Any]:
            nonlocal received
            if not received:
                received = True
                return {"type": "http.request", "body": raw, "more_body": False}
            return {"type": "http.disconnect"}

        async def send(message: dict[str, Any]) -> None:
            messages.append(message)

        await app(scope, receive, send)
        status = next(m["status"] for m in messages if m["type"] == "http.response.start")
        payload = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body")
        return int(status), payload.decode()

    @staticmethod
    def _app() -> Any:
        from types import SimpleNamespace

        from fastapi import FastAPI
        from fastapi.exceptions import RequestValidationError

        from futures_trading.trading.router import accounts
        from futures_trading.trading.router.auth import get_current_user
        from futures_trading.trading.router.error_handlers import (
            validation_exception_handler,
        )

        app = FastAPI()
        app.add_exception_handler(RequestValidationError, validation_exception_handler)
        app.include_router(accounts.router)
        # 校验发生在鉴权之后：注入测试用户，避免 401 抢在 422 之前。
        app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=1, username="tester", role="admin")
        return app

    async def test_create_missing_auth_code_is_422_without_echo(self) -> None:
        """auth_code 缺失由 Pydantic 422；脱敏 handler 不得回显整个 body。"""
        body = _payload()
        body.pop("auth_code")
        status, text = await self._call(self._app(), "POST", "/api/accounts", body)
        assert status == 422
        assert "auth_code" in text
        assert "input" not in text
        assert body["password"] not in text

    @pytest.mark.parametrize("auth_code", ["", "   "])
    async def test_create_blank_auth_code_is_422_without_echo(self, auth_code: str) -> None:
        """真实 POST /api/accounts：空/空白 auth_code 由 service 判空，路由映射 422。

        走真实 ``_service``（不 monkeypatch），确保 create 路由的
        ``ValidationError → 422`` 映射被覆盖；service 在任何 DB 访问前抛错。
        """
        import json

        secret_password = "PASSWORD-SECRET-123"
        body = _payload(auth_code=auth_code, password=secret_password)
        status, text = await self._call(self._app(), "POST", "/api/accounts", body)
        assert status == 422
        # detail 是字符串（service ValidationError），不是 Pydantic 的 list——
        # 即 create 路由的 422 映射确实被覆盖。
        assert json.loads(text)["detail"] == "认证码（auth_code）不能为空"
        assert secret_password not in text
        if auth_code:
            assert auth_code not in text

    async def test_create_missing_password_does_not_echo_full_body(self) -> None:
        """password 缺失时默认 422 的 input 是整个 body——不得回显 auth_code。"""
        secret_auth = "AUTH-CODE-SECRET"
        body = _payload(auth_code=secret_auth)
        body.pop("password")
        status, text = await self._call(self._app(), "POST", "/api/accounts", body)
        assert status == 422
        assert secret_auth not in text
        assert "input" not in text
        assert "password" in text

    async def test_create_overlong_name_does_not_echo_secrets(self) -> None:
        secret_password = "PASSWORD-SECRET-123"
        secret_auth = "AUTH-CODE-SECRET"
        status, text = await self._call(
            self._app(),
            "POST",
            "/api/accounts",
            _payload(name="名" * 65, password=secret_password, auth_code=secret_auth),
        )
        assert status == 422
        assert secret_password not in text
        assert secret_auth not in text

    async def test_patch_validation_error_does_not_echo_secrets(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """PATCH 敏感字段不再走 Pydantic；service 的错误映射也不含提交值。"""
        from futures_trading.trading.router import accounts

        secret_password = "P" * 41
        secret_auth = "AUTH-CODE-SECRET"

        class _FakeService:
            async def update_account(self, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
                raise ValidationError("交易密码（password）超过 CTP 上限：41 字节 > 40 字节")

        monkeypatch.setattr(accounts, "_service", _FakeService())
        status, text = await self._call(
            self._app(),
            "PUT",
            "/api/accounts/1",
            {"password": secret_password, "auth_code": secret_auth},
        )
        assert status == 422
        assert secret_password not in text
        assert secret_auth not in text
        assert "41 字节 > 40" in text

    async def test_validation_detail_keeps_only_safe_keys(self) -> None:
        import json

        status, text = await self._call(self._app(), "POST", "/api/accounts", {"name": 123})
        assert status == 422
        detail = json.loads(text)["detail"]
        assert detail
        assert set(detail[0]) == {"loc", "msg", "type"}

    async def test_dashboard_app_registers_sanitized_handler(self) -> None:
        """应用装配注册的必须是自定义脱敏 handler（FastAPI 默认 handler 也非 None）。"""
        from fastapi.exceptions import RequestValidationError

        from futures_trading.processes.api_dashboard import app
        from futures_trading.trading.router.error_handlers import (
            validation_exception_handler,
        )

        assert app.exception_handlers.get(RequestValidationError) is validation_exception_handler


class TestCtpSessionProfile:
    """行情窗口 profile 的持久化、更新与 active account 下发。"""

    async def test_create_defaults_to_standard(self, service: AccountService) -> None:
        created = await service.create_account(_payload())
        assert created["ctp_session_profile"] == "STANDARD"

    async def test_create_and_update_explicit_profile(self, service: AccountService) -> None:
        created = await service.create_account(_payload(user_id="md-7x24", ctp_session_profile="SIMNOW_7X24"))
        assert created["ctp_session_profile"] == "SIMNOW_7X24"

        updated = await service.update_account(created["id"], {"ctp_session_profile": " standard "})
        assert updated["ctp_session_profile"] == "STANDARD"

        configs = await service.active_configs()
        mine = [row for row in configs if row["account_id"] == created["id"]]
        assert mine[0]["ctp_session_profile"] == "STANDARD"

    async def test_invalid_profile_is_rejected_on_create_and_update(self, service: AccountService) -> None:
        with pytest.raises(ValidationError, match="STANDARD / SIMNOW_7X24"):
            await service.create_account(_payload(user_id="md-bad", ctp_session_profile="GUESSED"))
        created = await service.create_account(_payload(user_id="md-ok"))
        with pytest.raises(ValidationError, match="STANDARD / SIMNOW_7X24"):
            await service.update_account(created["id"], {"ctp_session_profile": "GUESSED"})
        listed = await service.list_accounts()
        assert [row for row in listed if row["id"] == created["id"]][0]["ctp_session_profile"] == "STANDARD"

    async def test_non_owner_cannot_update_profile(self, service: AccountService, db: Database) -> None:
        async with db.session() as session:
            owner = WebUser(
                username="md-owner",
                password_hash=hash_password("password8"),
                role="user",
            )
            other = WebUser(
                username="md-other",
                password_hash=hash_password("password8"),
                role="user",
            )
            session.add_all([owner, other])
            await session.flush()
            owner_id, other_id = int(owner.id), int(other.id)
        created = await service.create_account(_payload(user_id="md-own"), owner_id=owner_id)
        with pytest.raises(KeyError, match="账号不存在"):
            await service.update_account(
                created["id"],
                {"ctp_session_profile": "SIMNOW_7X24"},
                scope=_self_scope(other_id),
            )
        # admin 跨 owner 写必须显式 global scope。
        updated = await service.update_account(
            created["id"],
            {"ctp_session_profile": "SIMNOW_7X24"},
            scope=_global_scope(),
        )
        assert updated["ctp_session_profile"] == "SIMNOW_7X24"


class TestCtpSessionProfileRouter:
    """非法 profile 在 Pydantic 入口直接 422；不触碰 DB。"""

    @staticmethod
    async def _call(app: Any, method: str, path: str, body: Any) -> tuple[int, str]:
        return await TestAccountRouterCtpFieldLimits._call(app, method, path, body)

    async def test_create_invalid_profile_is_422(self) -> None:
        app = TestAccountRouterCtpFieldLimits._app()
        body = _payload(ctp_session_profile="GUESSED")
        status, text = await self._call(app, "POST", "/api/accounts", body)
        assert status == 422
        assert "ctp_session_profile" in text
        assert body["password"] not in text

    async def test_update_invalid_profile_is_422(self) -> None:
        app = TestAccountRouterCtpFieldLimits._app()
        status, text = await self._call(app, "PUT", "/api/accounts/1", {"ctp_session_profile": "GUESSED"})
        assert status == 422
        assert "ctp_session_profile" in text


async def test_count_local_positions_is_account_level(db: Database, service: AccountService) -> None:
    """切换预检的本地持仓计数按账号级投影：跨实例平仓后不得虚报 N 个持仓。"""
    view = await service.create_account(_payload(name="count-acct", user_id="count-user"))
    account_id = int(view["id"])
    async with db.session() as session:
        for tag, instance_id in (
            ("a", "strategy-a"),
            ("b", "strategy-b"),
            ("c", "strategy-c"),
        ):
            order = Order(
                order_id=f"count-{tag}",
                idempotency_key=f"count-{tag}",
                account_id=account_id,
                instance_id=instance_id,
                contract="rb2701",
                symbol="rb",
                direction="LONG",
                offset="OPEN",
                quantity=Decimal("1"),
                price_type="LIMIT",
                limit_price=Decimal("3000"),
                status="FILLED",
                filled_quantity=Decimal("1"),
                avg_fill_price=Decimal("3000"),
            )
            session.add(order)
            await session.flush()
            session.add(
                Trade(
                    order_pk=order.id,
                    account_id=account_id,
                    quantity=Decimal("1"),
                    price=Decimal("3000"),
                    ts=datetime(2026, 11, 2, 10, 0, tzinfo=UTC),
                )
            )
        close_order = Order(
            order_id="count-close",
            idempotency_key="count-close",
            account_id=account_id,
            instance_id="manual",
            contract="rb2701",
            symbol="rb",
            direction="SHORT",
            offset="CLOSE",
            quantity=Decimal("3"),
            price_type="LIMIT",
            limit_price=Decimal("3010"),
            status="FILLED",
            filled_quantity=Decimal("3"),
            avg_fill_price=Decimal("3010"),
        )
        session.add(close_order)
        await session.flush()
        session.add(
            Trade(
                order_pk=close_order.id,
                account_id=account_id,
                quantity=Decimal("3"),
                price=Decimal("3010"),
                ts=datetime(2026, 11, 2, 10, 5, tzinfo=UTC),
            )
        )
        await session.flush()
        ok, count = await ExecutionAccountSummary().local_position_count(session, account_id)
    assert ok is True
    assert count == 0
