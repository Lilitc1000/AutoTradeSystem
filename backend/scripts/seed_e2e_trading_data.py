"""E2E 交易数据播种（幂等）：两个假 CTP 账号 + 各一条保护单/结算记录。

只服务 Wave 3 E2E（W3-06/W3-07），不得使用 SimNow 真实凭证：
账号前置指向不可连接的本地地址，seed 后不激活，由 spec 通过 activate API 切换。

用法（app 容器内）：
    PYTHONPATH=src E2E_USERNAME=e2e_admin python3 scripts/seed_e2e_trading_data.py
    PYTHONPATH=src E2E_USERNAME=e2e_admin E2E_DELETE=1 python3 scripts/seed_e2e_trading_data.py
"""

from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime
from decimal import Decimal

from sqlalchemy import delete, select, update

from futures_trading.trading.application.account_service import AccountService
from futures_trading.trading.application.protective_order_service import create_protective_order
from futures_trading.trading.application.settlement import SettlementPosition, import_settlement
from futures_trading.trading.infrastructure.persistence.database import database
from futures_trading.trading.infrastructure.persistence.models import (
    ProtectiveOrder,
    Settlement,
    TradeAccount,
    WebUser,
)

PREFIX = "E2E-W3"
ACCOUNT_SPECS = [
    {"name": f"{PREFIX}-A", "user_id": "e2e-w3-a", "contract": "rb2701"},
    {"name": f"{PREFIX}-B", "user_id": "e2e-w3-b", "contract": "hc2701"},
]
SETTLEMENT_DATE = datetime(2026, 1, 15)


async def _user(session, username: str) -> WebUser:
    user = (
        await session.execute(select(WebUser).where(WebUser.username == username))
    ).scalars().one_or_none()
    if user is None:
        raise SystemExit(f"E2E user not found: {username}（先运行 seed_e2e_user.py）")
    return user


async def _seed_account(session, user: WebUser, spec: dict[str, str]) -> TradeAccount:
    row = (
        await session.execute(
            select(TradeAccount).where(
                TradeAccount.owner_id == user.id,
                TradeAccount.name == spec["name"],
            )
        )
    ).scalars().first()
    if row is not None:
        return row
    created = await AccountService().create_account(
        {
            "name": spec["name"],
            "broker_id": "9999",
            "user_id": spec["user_id"],
            "password": "e2e-not-a-real-ctp-password",
            "auth_code": "0000000000000000",
            "app_id": "simnow_client_test",
            "md_front": "tcp://127.0.0.1:1",
            "trade_front": "tcp://127.0.0.1:1",
        },
        owner_id=user.id,
    )
    row = await session.get(TradeAccount, int(created["id"]))
    if row is None:  # pragma: no cover - create_account 刚返回
        raise SystemExit(f"E2E account create failed: {spec['name']}")
    return row


async def _seed_protective(session, user: WebUser, account: TradeAccount, contract: str) -> None:
    existing = (
        await session.execute(
            select(ProtectiveOrder).where(
                ProtectiveOrder.owner_id == user.id,
                ProtectiveOrder.account_id == account.id,
                ProtectiveOrder.contract == contract,
                ProtectiveOrder.kind == "STOP_LOSS",
                ProtectiveOrder.status == "ARMED",
            )
        )
    ).scalars().first()
    if existing is not None:
        return
    await create_protective_order(
        account_id=account.id,
        contract=contract,
        symbol="".join(ch for ch in contract if not ch.isdigit()),
        position_direction="LONG",
        kind="STOP_LOSS",
        # 远离现价的止损，避免 trade_gateway 在 E2E 期间触发。
        trigger_price=Decimal("1"),
        quantity=Decimal("1"),
        owner_id=user.id,
        is_admin=True,
        created_by=user.username,
    )


async def _seed_settlement(account: TradeAccount) -> None:
    # 同 (account_id, date, source) 幂等覆盖；source 保持后端自动快照格式 ctp:<id>。
    await import_settlement(
        date=SETTLEMENT_DATE,
        source=f"ctp:{account.id}",
        account_id=account.id,
        positions=[],
        equity=Decimal("1000000"),
        cash={"Balance": Decimal("1000000")},
    )


async def _delete_e2e_data(session, user: WebUser) -> None:
    accounts = (
        await session.execute(
            select(TradeAccount).where(
                TradeAccount.owner_id == user.id,
                TradeAccount.name.like(f"{PREFIX}-%"),
            )
        )
    ).scalars().all()
    ids = [row.id for row in accounts]
    if ids:
        await session.execute(delete(Settlement).where(Settlement.account_id.in_(ids)))
        await session.execute(delete(ProtectiveOrder).where(ProtectiveOrder.account_id.in_(ids)))
        await session.execute(delete(TradeAccount).where(TradeAccount.id.in_(ids)))
    print(f"E2E trading data deleted: {len(ids)} accounts")


async def main() -> None:
    username = os.environ.get("E2E_USERNAME", "e2e_admin")
    delete_mode = os.environ.get("E2E_DELETE") == "1"
    async with database.session() as session:
        user = await _user(session, username)
        if delete_mode:
            await _delete_e2e_data(session, user)
            return

        original_active_id = (
            await session.execute(
                select(TradeAccount.id).where(
                    TradeAccount.owner_id == user.id,
                    TradeAccount.is_active.is_(True),
                )
            )
        ).scalars().first()

        seeded: dict[str, dict[str, object]] = {}
        for spec in ACCOUNT_SPECS:
            account = await _seed_account(session, user, spec)
            seeded[spec["name"]] = {
                "id": account.id,
                "user_id": account.user_id,
                "contract": spec["contract"],
            }
            await _seed_protective(session, user, account, spec["contract"])
            await _seed_settlement(account)

        # AccountService 会给 owner 首个账号自动激活；恢复 seed 前的激活状态。
        if original_active_id is None:
            await session.execute(
                update(TradeAccount)
                .where(
                    TradeAccount.owner_id == user.id,
                    TradeAccount.name.like(f"{PREFIX}-%"),
                )
                .values(is_active=False)
            )
        else:
            await session.execute(
                update(TradeAccount)
                .where(TradeAccount.id == original_active_id)
                .values(is_active=True)
            )
        await session.commit()

    print(json.dumps({"accounts": seeded}, ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(main())
