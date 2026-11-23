"""交易账号列表与手动下单的归属范围 API 测试（P2-01 / P2-02）。

覆盖：
- 管理员默认只看自己账号（无自有账号时为空），显式 ``owner_id`` 才看他人；
- 普通用户不能使用 ``owner_id``（403），越权账号统一 404；
- 手动下单 ``account_id`` 必填（缺失 Pydantic 422）、非自有 404、
  管理员指定不存在账号 404、自有账号可正常受理。
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest
from fastapi import HTTPException
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy import select

from futures_trading.trading.application import account_service as account_service_module
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.router import accounts as accounts_module
from futures_trading.trading.router import manual_order as manual_module

pytestmark = pytest.mark.asyncio


def _admin(owner_id: int = 1) -> models.WebUser:
    return models.WebUser(
        id=owner_id, username=f"admin-{owner_id}", password_hash="x", role="admin"
    )


def _user(owner_id: int) -> models.WebUser:
    return models.WebUser(
        id=owner_id, username=f"user-{owner_id}", password_hash="x", role="user"
    )


def _account(account_id: int, owner_id: int) -> models.TradeAccount:
    return models.TradeAccount(
        id=account_id,
        owner_id=owner_id,
        name=f"acct-{account_id}",
        broker_id="9999",
        user_id=f"ctp-{account_id}",
        encrypted_password="x",
        app_id="",
        encrypted_auth_code="",
        md_front="tcp://md",
        trade_front=f"tcp://td-{account_id}",
    )


async def _seed(db: Database, *, admin_accounts: tuple[int, ...] = (11,)) -> None:
    """管理员 1 + 普通用户 2；默认给管理员 11、给普通用户 12。"""
    async with db.session() as session:
        session.add_all(
            [
                models.WebUser(
                    id=1, username="admin-1", password_hash="x", role="admin"
                ),
                models.WebUser(id=2, username="user-2", password_hash="x", role="user"),
            ]
        )
        await session.flush()
        for account_id in admin_accounts:
            session.add(_account(account_id, 1))
        session.add(_account(12, 2))
        await session.flush()


@pytest.fixture
async def accounts_db(db: Database, monkeypatch: pytest.MonkeyPatch) -> Database:
    """真 PG + 账号服务绑定 + 运行态快照降级（不触 Redis）。"""
    monkeypatch.setattr(account_service_module, "database", db)
    monkeypatch.setattr(manual_module, "database", db)

    async def _no_snapshot() -> Any:
        return None

    monkeypatch.setattr(
        accounts_module.AccountService, "_runtime_snapshot", staticmethod(_no_snapshot)
    )
    return db


class TestAccountAuthRequiredContract:
    """账号认证开关的 API 契约：默认 true，false 时允许空且原样下发 service。"""

    @staticmethod
    def _create_body(**overrides: Any) -> dict[str, Any]:
        body: dict[str, Any] = {
            "name": "NSight",
            "user_id": "u1",
            "password": "p",
            "md_front": "tcp://md",
            "trade_front": "tcp://td",
        }
        body.update(overrides)
        return body

    async def test_create_defaults_to_auth_required_true(self) -> None:
        model = accounts_module.AccountIn(**self._create_body())
        assert model.auth_required is True
        assert model.app_id is None
        assert model.auth_code is None

    async def test_create_allows_blank_auth_fields_when_disabled(self) -> None:
        model = accounts_module.AccountIn(
            **self._create_body(auth_required=False, app_id="", auth_code="")
        )
        assert model.auth_required is False

    async def test_patch_omitted_auth_required_means_unchanged(self) -> None:
        assert accounts_module.AccountPatch().auth_required is None
        assert accounts_module.AccountPatch(auth_required=False).auth_required is False

    async def test_create_forwards_blank_auth_when_disabled(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        captured: dict[str, Any] = {}

        class _FakeService:
            async def create_account(
                self, payload: dict[str, Any], **_kwargs: Any
            ) -> dict[str, Any]:
                captured.update(payload)
                return {"ok": True}

        monkeypatch.setattr(accounts_module, "_service", _FakeService())
        result = await accounts_module.create_account(
            accounts_module.AccountIn(
                **self._create_body(auth_required=False, app_id="", auth_code="")
            ),
            _admin(),
        )
        assert result == {"ok": True}
        assert captured["auth_required"] is False
        assert captured["app_id"] == ""
        assert captured["auth_code"] == ""


class TestAccountsListScope:
    async def test_admin_defaults_to_own_accounts(
        self, accounts_db: Database
    ) -> None:
        await _seed(accounts_db)
        result = await accounts_module.list_accounts(_admin())
        assert [row["id"] for row in result["accounts"]] == [11]
        assert result["owner_id"] == 1
        assert result["owner_name"] == "admin-1"
        assert result["scope"] == "self"

    async def test_admin_without_own_accounts_gets_empty_list(
        self, accounts_db: Database
    ) -> None:
        """管理员没有自有账号时默认空集合，不放大成全部账号。"""
        await _seed(accounts_db, admin_accounts=())
        result = await accounts_module.list_accounts(_admin())
        assert result["accounts"] == []
        assert result["owner_id"] == 1
        assert result["owner_name"] == "admin-1"
        assert result["scope"] == "self"

    async def test_admin_explicit_owner_filter_sees_other_owner(
        self, accounts_db: Database
    ) -> None:
        await _seed(accounts_db)
        result = await accounts_module.list_accounts(_admin(), owner_id=2)
        assert [row["id"] for row in result["accounts"]] == [12]
        assert result["accounts"][0]["owner_name"] == "user-2"
        assert result["owner_id"] == 2
        assert result["owner_name"] == "user-2"
        assert result["scope"] == "owner"

    async def test_admin_unknown_owner_is_404(self, accounts_db: Database) -> None:
        await _seed(accounts_db)
        with pytest.raises(HTTPException) as exc:
            await accounts_module.list_accounts(_admin(), owner_id=999)
        assert exc.value.status_code == 404

    async def test_normal_user_defaults_to_own_accounts(
        self, accounts_db: Database
    ) -> None:
        await _seed(accounts_db)
        result = await accounts_module.list_accounts(_user(2))
        assert [row["id"] for row in result["accounts"]] == [12]
        assert result["owner_id"] == 2
        assert result["owner_name"] == "user-2"
        assert result["scope"] == "self"

    async def test_normal_user_owner_filter_is_403(
        self, accounts_db: Database
    ) -> None:
        await _seed(accounts_db)
        with pytest.raises(HTTPException) as exc:
            await accounts_module.list_accounts(_user(2), owner_id=1)
        assert exc.value.status_code == 403


class TestManualOrderAccountScope:
    async def test_missing_account_id_is_422(self) -> None:
        """P2-02：account_id 必填，缺失即 Pydantic 422（不再回落到激活账号）。"""
        with pytest.raises(PydanticValidationError):
            manual_module.ManualOrderIn(
                contract="rb2701",
                direction="LONG",
                offset="OPEN",
                quantity=1,
                limit_price=Decimal("3000"),
            )

    async def test_normal_user_other_account_is_404(
        self, accounts_db: Database
    ) -> None:
        await _seed(accounts_db)
        with pytest.raises(HTTPException) as exc:
            await manual_module.place_manual_order(
                manual_module.ManualOrderIn(
                    account_id=11,
                    contract="rb2701",
                    direction="LONG",
                    offset="OPEN",
                    quantity=1,
                    limit_price=Decimal("3000"),
                ),
                _user(2),
            )
        assert exc.value.status_code == 404

    async def test_admin_unknown_account_is_404(
        self, accounts_db: Database
    ) -> None:
        await _seed(accounts_db)
        with pytest.raises(HTTPException) as exc:
            await manual_module.place_manual_order(
                manual_module.ManualOrderIn(
                    account_id=999,
                    contract="rb2701",
                    direction="LONG",
                    offset="OPEN",
                    quantity=1,
                    limit_price=Decimal("3000"),
                ),
                _admin(),
            )
        assert exc.value.status_code == 404

    async def test_normal_user_own_account_accepted(
        self, accounts_db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await _seed(accounts_db)

        async def _allow(**_kwargs: Any) -> None:
            return None

        monkeypatch.setattr(manual_module, "ensure_no_locked_position", _allow)
        result = await manual_module.place_manual_order(
            manual_module.ManualOrderIn(
                account_id=12,
                contract="rb2701",
                direction="LONG",
                offset="OPEN",
                quantity=1,
                limit_price=Decimal("3000"),
            ),
            _user(2),
        )
        assert result["accepted"] is True
        assert result["queued"] is True
        async with accounts_db.session() as session:
            row = (
                await session.execute(
                    select(models.OrderOutbox).where(
                        models.OrderOutbox.account_id == 12
                    )
                )
            ).scalar_one()
        assert row.status == "PENDING"
        assert row.source == "MANUAL"
        assert row.quantity == Decimal("1")
        assert row.outbox_id == result["outbox_ids"][0]
