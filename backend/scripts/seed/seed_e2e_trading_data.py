"""E2E 交易数据播种（幂等）：两个假 CTP 账号 + 各一条保护单/结算记录。

只服务 Wave 3 E2E（W3-06/W3-07），不得使用 SimNow 真实凭证：
账号前置指向不可连接的本地地址，seed 后不激活，由 spec 通过 activate API 切换。

用法（app 容器内）：
    # 播种/刷新：账号必须 e2e_ 前缀；默认只允许测试库
    PYTHONPATH=src E2E_USERNAME=e2e_... python3 scripts/seed/seed_e2e_trading_data.py
    # 清理 E2E-W3 假账号/保护单/结算（不删用户）：E2E_DELETE=1
    PYTHONPATH=src E2E_USERNAME=e2e_... E2E_DELETE=1 \
        python3 scripts/seed/seed_e2e_trading_data.py

执行守卫复用 seed_e2e_user.py：E2E_USERNAME 必须 e2e_ 前缀；非测试库必须显式
设置 `E2E_ALLOW_DB=<当前库名>`，否则拒绝执行。
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from sqlalchemy import delete, select, update

from futures_trading.common.settings import settings
from futures_trading.trading.application.account import AccountService
from futures_trading.trading.application.settlement import (
    build_document,
    import_settlement,
)
from futures_trading.trading.infrastructure.persistence.database import database
from futures_trading.trading.infrastructure.persistence.models import (
    ProtectiveOrder,
    Settlement,
    TradeAccount,
    WebUser,
)

# 直接执行脚本时 sys.path[0] 是 scripts/seed；把 backend 根加入以便复用共享守卫。
_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from scripts.seed.seed_e2e_user import (  # noqa: E402 - 注入 sys.path 后导入 E2E 播种守卫，脚本入口先改路径再导入
    SeedGuardError,
    read_e2e_username,
    validate_database_allowed,
)

PREFIX = "E2E-W3"
ACCOUNT_SPECS = [
    {"name": f"{PREFIX}-A", "user_id": "e2e-w3-a", "contract": "rb2701"},
    {"name": f"{PREFIX}-B", "user_id": "e2e-w3-b", "contract": "hc2701"},
]
SETTLEMENT_DATE = datetime(2026, 1, 15)


async def _user(session, username: str) -> WebUser:
    user = (await session.execute(select(WebUser).where(WebUser.username == username))).scalars().one_or_none()
    if user is None:
        raise SystemExit(f"E2E user not found: {username}（先运行 seed_e2e_user.py）")
    return user


async def _seed_account(session, user: WebUser, spec: dict[str, str]) -> TradeAccount:
    row = (
        (
            await session.execute(
                select(TradeAccount).where(
                    TradeAccount.owner_id == user.id,
                    TradeAccount.name == spec["name"],
                )
            )
        )
        .scalars()
        .first()
    )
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
        (
            await session.execute(
                select(ProtectiveOrder).where(
                    ProtectiveOrder.owner_id == user.id,
                    ProtectiveOrder.account_id == account.id,
                    ProtectiveOrder.contract == contract,
                    ProtectiveOrder.kind == "STOP_LOSS",
                    ProtectiveOrder.status == "ARMED",
                )
            )
        )
        .scalars()
        .first()
    )
    if existing is not None:
        return
    # W12-B1-C07 起 API 会校验柜台持仓/持仓均价；E2E 假账号没有真实持仓，
    # 这里作为测试夹具直接写库（与清理逻辑一样，不绕过生产业务校验）。
    from uuid import uuid4

    session.add(
        ProtectiveOrder(
            protective_id=f"po-{uuid4().hex[:12]}",
            owner_id=user.id,
            account_id=account.id,
            contract=contract,
            symbol="".join(ch for ch in contract if not ch.isdigit()),
            position_direction="LONG",
            kind="STOP_LOSS",
            # 远离现价的止损，避免 trade_gateway 在 E2E 期间触发。
            trigger_price=Decimal("1"),
            trigger_when="LTE",
            quantity=Decimal("1"),
            trailing_mode="NONE",
            status="ARMED",
            created_by=user.username,
        )
    )
    await session.flush()


async def _seed_settlement(account: TradeAccount) -> None:
    # 同 (account_id, date, source) 幂等覆盖；source 保持后端自动快照格式 ctp:<id>。
    await import_settlement(
        date=SETTLEMENT_DATE,
        source=f"ctp:{account.id}",
        account_id=account.id,
        positions=[],
        equity=Decimal("1000000"),
        cash={"Balance": Decimal("1000000")},
        document=build_document(
            positions=[],
            equity=Decimal("1000000"),
            cash={"balance": Decimal("1000000")},
            parse_status="snapshot_only",
        ),
    )


async def _delete_e2e_data(session, user: WebUser) -> None:
    accounts = (
        (
            await session.execute(
                select(TradeAccount).where(
                    TradeAccount.owner_id == user.id,
                    TradeAccount.name.like(f"{PREFIX}-%"),
                )
            )
        )
        .scalars()
        .all()
    )
    ids = [row.id for row in accounts]
    if ids:
        await session.execute(delete(Settlement).where(Settlement.account_id.in_(ids)))
        await session.execute(delete(ProtectiveOrder).where(ProtectiveOrder.account_id.in_(ids)))
        await session.execute(delete(TradeAccount).where(TradeAccount.id.in_(ids)))
    print(f"E2E trading data deleted: {len(ids)} accounts")


async def main() -> None:
    username = read_e2e_username(os.environ)
    validate_database_allowed(settings.database_url, os.environ.get("E2E_ALLOW_DB"))
    delete_mode = os.environ.get("E2E_DELETE") == "1"
    async with database.session() as session:
        user = await _user(session, username)
        if delete_mode:
            await _delete_e2e_data(session, user)
            return

        original_active_id = (
            (
                await session.execute(
                    select(TradeAccount.id).where(
                        TradeAccount.owner_id == user.id,
                        TradeAccount.is_active.is_(True),
                    )
                )
            )
            .scalars()
            .first()
        )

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
                update(TradeAccount).where(TradeAccount.id == original_active_id).values(is_active=True)
            )
        await session.commit()

    print(json.dumps({"accounts": seeded}, ensure_ascii=False))


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except SeedGuardError as exc:
        print(f"seed_e2e_trading_data 拒绝执行：{exc}", file=sys.stderr)
        raise SystemExit(2) from exc
