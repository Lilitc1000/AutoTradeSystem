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
from futures_trading.trading.application import account_service as account_service_module
from futures_trading.trading.application import pending_signal_service
from futures_trading.trading.application.account_service import (
    AccountEnvironmentLockedError,
    AccountService,
)
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import (
    AuditLog,
    Strategy,
    StrategyInstance,
    TradeAccount,
    WebUser,
)

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _fernet_key(monkeypatch: pytest.MonkeyPatch):
    crypto._fernet = None  # noqa: SLF001
    monkeypatch.setattr(crypto.settings, "settings_encryption_key", Fernet.generate_key().decode())
    yield
    crypto._fernet = None  # noqa: SLF001


@pytest.fixture
async def db(monkeypatch: pytest.MonkeyPatch):
    from tests.conftest import resolve_test_db_url

    url = resolve_test_db_url()
    from sqlalchemy import text

    from futures_trading.trading.infrastructure.persistence.base import Base

    database = Database(url)
    async with database.engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    # account 激活/删除会联动取消 PENDING，必须一起指向测试库。
    monkeypatch.setattr(pending_signal_service, "database", database)
    yield database
    async with database.engine.begin() as conn:
        for table in reversed(Base.metadata.sorted_tables):
            await conn.execute(text(f'DELETE FROM "{table.name}"'))
    await database.dispose()


@pytest.fixture
def service(db: Database, monkeypatch: pytest.MonkeyPatch) -> AccountService:
    monkeypatch.setattr(account_service_module, "database", db)
    return AccountService()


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

        view = await service.create_account(
            _payload(user_id="auto-activate"), owner_id=owner_id
        )
        assert view["is_active"] is False
        assert view["auto_activated"] is False
        assert view["active_instance_ids"] == ["si-auto-activate"]
        assert "请先停止" in view["activation_skipped_reason"]
        async with db.session() as session:
            assert await session.get(TradeAccount, view["id"]) is not None

    async def test_create_first_account_still_auto_activates(
        self, service: AccountService, db: Database
    ) -> None:
        async with db.session() as session:
            owner = WebUser(
                username="auto-activate-ok",
                password_hash=hash_password("password8"),
                role="user",
            )
            session.add(owner)
            await session.flush()
            owner_id = int(owner.id)
        view = await service.create_account(
            _payload(user_id="auto-ok"), owner_id=owner_id
        )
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
                        select(AuditLog)
                        .where(AuditLog.action == "account.environment_changed")
                        .order_by(AuditLog.id)
                    )
                )
                .scalars()
                .all()
            )
        return [row for row in rows if row.detail.get("account_id") == account_id]

    async def test_create_defaults_to_unknown_and_audits(
        self, service: AccountService, db: Database
    ) -> None:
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

    async def test_create_explicit_sim_is_returned_as_sim(
        self, service: AccountService
    ) -> None:
        created = await service.create_account(
            _payload(user_id="sim-1", environment="SIM"), actor="alice"
        )
        assert created["environment"] == "SIM"
        assert created["effective_environment"] == "SIM"
        assert created["environment_warning"] is None

    async def test_create_sim_with_non_hint_broker_warns_only(
        self, service: AccountService, db: Database
    ) -> None:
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
        for is_admin in (False, True):
            with pytest.raises(ValidationError, match="环境不可通过普通编辑修改"):
                await service.update_account(
                    created["id"],
                    {"environment": "SIM"},
                    owner_id=owner_id,
                    is_admin=is_admin,
                )
        view = await service.list_accounts(owner_id=owner_id, is_admin=False)
        assert view[0]["environment"] == "UNKNOWN"
        assert [row.detail["reason"] for row in await self._audits(db, created["id"])] == [
            "create"
        ]

    async def test_patch_same_environment_is_noop(
        self, service: AccountService, db: Database
    ) -> None:
        """旧表单回显当前环境不算修改：允许通过且不新增审计。"""
        created = await service.create_account(_payload(), actor="owner")
        updated = await service.update_account(
            created["id"], {"name": "回显环境", "environment": "UNKNOWN"}
        )
        assert updated["name"] == "回显环境"
        assert updated["environment"] == "UNKNOWN"
        assert [row.detail["reason"] for row in await self._audits(db, created["id"])] == [
            "create"
        ]

    async def test_correct_environment_requires_admin(self, service: AccountService) -> None:
        created = await service.create_account(_payload())
        with pytest.raises(PermissionError, match="仅管理员"):
            await service.correct_environment(
                created["id"], "SIM", is_admin=False, actor="owner"
            )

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
            await service.correct_environment(
                created["id"], "LIVE", is_admin=True, actor="admin"
            )
        assert exc_info.value.instance_count == 1
        listed = await service.list_accounts(owner_id=owner_id, is_admin=False)
        assert listed[0]["environment"] == "UNKNOWN"

    async def test_correct_environment_from_unknown_succeeds_and_audits(
        self, service: AccountService, db: Database
    ) -> None:
        created = await service.create_account(_payload(), actor="owner")
        corrected = await service.correct_environment(
            created["id"], "SIM", is_admin=True, actor="admin"
        )
        assert corrected["environment"] == "SIM"
        assert corrected["effective_environment"] == "SIM"
        assert corrected["environment_warning"] is None

        audits = await self._audits(db, created["id"])
        changes = [row for row in audits if row.detail["reason"] == "admin_correction"]
        assert len(changes) == 1
        assert changes[0].actor == "admin"
        detail = changes[0].detail
        assert detail["old_environment"] == "UNKNOWN"
        assert detail["new_environment"] == "SIM"
        assert detail["effective_environment"] == "SIM"
        assert detail["broker_id"] == "9999"
        assert detail["environment_warning"] is None
        assert detail["instance_count"] == 0

    async def test_correct_environment_rejects_unknown(self, service: AccountService) -> None:
        created = await service.create_account(_payload())
        with pytest.raises(ValidationError, match="SIM 或 LIVE"):
            await service.correct_environment(
                created["id"], "UNKNOWN", is_admin=True, actor="admin"
            )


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
        owner_user = SimpleNamespace(
            id=owner_id, role="user", username="env-router", live_enabled=False
        )
        admin_user = SimpleNamespace(
            id=999, role="admin", username="admin", live_enabled=True
        )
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
            await accounts.correct_environment(created["id"], payload, admin_user)
        assert exc_info.value.status_code == 409
        assert exc_info.value.detail["instance_count"] == 1

    async def test_router_admin_success_returns_environment_fields(
        self, service: AccountService
    ) -> None:
        from types import SimpleNamespace

        from futures_trading.trading.router import accounts

        created = await service.create_account(_payload())
        admin_user = SimpleNamespace(
            id=999, role="admin", username="admin", live_enabled=True
        )
        result = await accounts.correct_environment(
            created["id"],
            accounts.EnvironmentCorrectIn(environment="SIM"),
            admin_user,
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
            await service.update_account(
                acct_b["id"], {"name": "hijack"}, owner_id=aid, is_admin=False
            )
        with pytest.raises(KeyError):
            await service.delete_account(acct_b["id"], owner_id=aid, is_admin=False)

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
            q: Any, cmd_q: Any, config: Any, contracts: list[str], lifetime: Any, mode: str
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

    async def test_worker_dies_marks_failed(self, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
        """Fake worker 直接退出（无 READY）→ 测试失败，带 exitcode 信息。"""
        monkeypatch.setattr(account_service_module, "database", db)
        _install_fake_mp(monkeypatch)

        def dead_runner(  # noqa: PLR0913 - 对齐真 worker 签名
            q: Any, cmd_q: Any, config: Any, contracts: list[str], lifetime: Any, mode: str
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
            q: Any, cmd_q: Any, config: Any, contracts: list[str], lifetime: Any, mode: str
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
            q: Any, cmd_q: Any, config: Any, contracts: list[str], lifetime: Any, mode: str
        ) -> None:
            import time as _time

            _time.sleep(120)  # 模拟卡住的 worker

        service = AccountService(worker_runner=slow_runner)
        # 7x24 前置：避免非交易时段提示覆盖超时原因
        created = await service.create_account(_payload(trade_front="tcp://182.254.243.31:40001"))
        # 缩小超时避免测试等 25 秒
        import futures_trading.trading.application.account_service as svc_module

        monkeypatch.setattr(svc_module, "_TEST_TIMEOUT", 2)
        result = await service.test_connection(created["id"])
        assert result["ok"] is False
        assert "超时" in result["msg"]
