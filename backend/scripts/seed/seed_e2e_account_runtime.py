"""W-MA-E 账号运行态/切换预检 E2E 夹具（真实后端，无 mock）。

给 `frontend/tests/e2e/accounts_retained.spec.ts` 与
`accounts_switch_retained.spec.ts` 提供可离线复现的**真实数据库证据**：

- 三态：独立 WMAE owner 下的 ACTIVE 账号、带 4 类本地敞口证据
  （POSITION/PROTECTIVE/PENDING/OPEN_ORDERS）的 RETAINED 账号、无证据的 IDLE；
- owner 只读：第二个 e2e_ 用户（`<wmae>_other`）+ 其 ACTIVE 账号；
- 旧账号敞口：ACTIVE 账号上 2 个本地成交持仓 / 1 未完成委托 / 1 保护单 /
  1 个 CLOSE 待执行减仓意图；
- DRAINING：RUNNING 实例绑定 ACTIVE 账号，真实 activate 时转 DRAINING；
- 容量不足（仅 `E2E_WMAE_CAPACITY=1`，定向跑 W-MA-E spec 时开启）：4 个带
  ARMED 保护单的 CAP 账号，使 projected_md_sessions 超过 `md_max_accounts`
  （e2e compose = 7）。默认不播种，避免全量门禁中所有切换都被容量阻断。

口径：`runtime_state` 由后端按 DB 本地证据派生（account_runtime.py）；隔离栈
不启动 trade_gateway/md_gateway，柜台快照缺失时 `positions_available=False`，
不伪造柜台数据。

用法（api_e2e 容器内）：
    E2E_WMAE_USERNAME=e2e_... E2E_WMAE_PASSWORD='<强口令>'
    [E2E_WMAE_CAPACITY=1] PYTHONPATH=src python3 scripts/seed/seed_e2e_account_runtime.py
    E2E_WMAE_USERNAME=e2e_... E2E_DELETE=1 ...（删除 WMAE/other 用户及其账号）
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

from sqlalchemy import delete, select, update

from futures_trading.common.security import hash_password
from futures_trading.common.settings import settings
from futures_trading.trading.application.account import AccountService
from futures_trading.trading.application.strategy import seed_default_strategy
from futures_trading.trading.infrastructure.persistence.database import database
from futures_trading.trading.infrastructure.persistence.models import (
    Order,
    Position,
    ProtectiveOrder,
    Strategy,
    StrategyInstance,
    StrategyOrderIntent,
    Trade,
    TradeAccount,
    WebUser,
)

_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from scripts.seed.seed_e2e_user import (  # noqa: E402
    SeedGuardError,
    read_e2e_username,
    validate_database_allowed,
    validate_e2e_password,
    validate_e2e_username,
)

PREFIX = "E2E-WMAE"
OTHER_SUFFIX = "_other"
NAMES = {
    "active": f"{PREFIX}-ACTIVE",
    "retained": f"{PREFIX}-RETAINED",
    "idle": f"{PREFIX}-IDLE",
    "target": f"{PREFIX}-TARGET",
    "other": f"{PREFIX}-OTHER",
    "capacity": [f"{PREFIX}-CAP-{index}" for index in range(1, 5)],
}
BASE_NAMES = [
    NAMES["active"],
    NAMES["retained"],
    NAMES["idle"],
    NAMES["target"],
    NAMES["other"],
]
ALL_NAMES = [*BASE_NAMES, *NAMES["capacity"]]
SI_RUN = "e2e-wmae-si-run"
SI_RETAINED = "e2e-wmae-si-retained"
FAKE_FRONT = "tcp://127.0.0.1:1"
CONTRACT_MAIN = "rb2701"
CONTRACT_ALT = "hc2701"


def _wmae_username() -> str:
    return read_e2e_username({"E2E_USERNAME": os.environ.get("E2E_WMAE_USERNAME", "")})


async def _user(session, username: str) -> WebUser:
    user = (
        await session.execute(select(WebUser).where(WebUser.username == username))
    ).scalars().one_or_none()
    if user is None:
        raise SystemExit(f"E2E user not found: {username}")
    return user


async def _ensure_user(session, username: str, *, role: str, password: str | None) -> WebUser:
    validate_e2e_username(username)
    user = (
        await session.execute(select(WebUser).where(WebUser.username == username))
    ).scalars().one_or_none()
    if user is None:
        # other 用户不用于登录时给随机口令（不可知、不可登录）。
        raw_password = password or f"e2e-other-{uuid4().hex}"
        user = WebUser(
            username=username,
            password_hash=hash_password(raw_password),
            role=role,
            live_enabled=role == "admin",
        )
        session.add(user)
        await session.flush()
        await seed_default_strategy(session, user, actor_name=username)
    elif password is not None:
        user.password_hash = hash_password(password)
        user.role = role
    return user


async def _account(session, owner: WebUser, name: str) -> TradeAccount:
    row = (
        await session.execute(
            select(TradeAccount).where(
                TradeAccount.owner_id == owner.id, TradeAccount.name == name
            )
        )
    ).scalars().first()
    if row is not None:
        return row
    created = await AccountService().create_account(
        {
            "name": name,
            "broker_id": "9999",
            "user_id": f"wmae-{name.replace('E2E-WMAE-', '').lower()[:7]}",
            "password": "e2e-not-a-real-ctp-password",
            "auth_code": "0000000000000000",
            "app_id": "simnow_client_test",
            "md_front": FAKE_FRONT,
            "trade_front": FAKE_FRONT,
        },
        owner_id=owner.id,
        actor="seed_e2e_account_runtime",
    )
    row = await session.get(TradeAccount, int(created["id"]))
    if row is None:  # pragma: no cover - create_account 刚返回
        raise SystemExit(f"E2E account create failed: {name}")
    return row


async def _strategy_pk(session, owner_id: int) -> int:
    pk = (
        await session.execute(
            select(Strategy.id).where(Strategy.owner_id == owner_id).order_by(Strategy.id)
        )
    ).scalars().first()
    if pk is None:
        raise SystemExit("缺少默认策略副本（seed_e2e_user/seed 用户应已创建）")
    return int(pk)


def _instance(instance_id: str, *, owner_id: int, strategy_pk: int, account_id: int) -> StrategyInstance:
    return StrategyInstance(
        instance_id=instance_id,
        owner_id=owner_id,
        strategy_pk=strategy_pk,
        param_version=1,
        mode="SIM",
        account_id=account_id,
        execution_environment="SIM",
        bound_at=datetime.now(),
        status="RUNNING",
        subscriptions=[],
        state={},
        capital_slice=Decimal("100000"),
        slice_peak=Decimal("100000"),
        last_event_seq=0,
        runtime_kind="LEGACY",
    )


def _order(
    *,
    account_id: int,
    instance_id: str,
    contract: str,
    status: str,
    quantity: str = "1",
    suffix: str,
) -> Order:
    return Order(
        order_id=f"e2e-wmae-ord-{suffix}",
        idempotency_key=f"e2e-wmae-idem-{suffix}",
        account_id=account_id,
        instance_id=instance_id,
        contract=contract,
        symbol="".join(ch for ch in contract if not ch.isdigit()),
        direction="LONG",
        offset="OPEN",
        quantity=Decimal(quantity),
        price_type="LIMIT",
        limit_price=Decimal("3000"),
        status=status,
    )


def _protective(*, owner_id: int, account_id: int, contract: str, suffix: str) -> ProtectiveOrder:
    return ProtectiveOrder(
        protective_id=f"e2e-wmae-po-{suffix}",
        owner_id=owner_id,
        account_id=account_id,
        contract=contract,
        symbol="".join(ch for ch in contract if not ch.isdigit()),
        position_direction="LONG",
        kind="STOP_LOSS",
        trigger_price=Decimal("1"),
        trigger_when="LTE",
        quantity=Decimal("1"),
        trailing_mode="NONE",
        status="ARMED",
        created_by="seed_e2e_account_runtime",
    )


def _close_intent(*, instance_id: str, account_id: int, contract: str, suffix: str) -> StrategyOrderIntent:
    now = datetime.now()
    return StrategyOrderIntent(
        intent_id=f"e2e-wmae-intent-{suffix}",
        intent_key=f"e2e-wmae-intent-key-{suffix}",
        instance_id=instance_id,
        account_id=account_id,
        rule_id="e2e-wmae-rule",
        symbol="".join(ch for ch in contract if not ch.isdigit()),
        contract=contract,
        action="CLOSE",
        direction="LONG",
        quantity_mode="FIXED",
        requested_lots=1,
        signal_bar_close_ts=now - timedelta(minutes=5),
        signal_bar_close=Decimal("3000"),
        signal_timeframe="1m",
        execution_timeframe="1m",
        execution_open_ts=now + timedelta(minutes=5),
        status="PENDING",
    )


async def _purge(session, *, account_ids: list[int]) -> None:
    """删除本夹具产生的交易证据（先子表后账号），不触碰其他数据。"""
    if not account_ids:
        return
    instance_ids = [SI_RUN, SI_RETAINED]
    await session.execute(
        delete(StrategyOrderIntent).where(StrategyOrderIntent.account_id.in_(account_ids))
    )
    order_pks = (
        await session.execute(select(Order.id).where(Order.account_id.in_(account_ids)))
    ).scalars().all()
    if order_pks:
        await session.execute(delete(Trade).where(Trade.order_pk.in_(order_pks)))
    await session.execute(delete(Order).where(Order.account_id.in_(account_ids)))
    await session.execute(delete(Position).where(Position.instance_id.in_(instance_ids)))
    await session.execute(delete(ProtectiveOrder).where(ProtectiveOrder.account_id.in_(account_ids)))
    await session.execute(
        delete(StrategyInstance).where(StrategyInstance.instance_id.in_(instance_ids))
    )
    await session.execute(delete(TradeAccount).where(TradeAccount.id.in_(account_ids)))


async def _delete_all(session, wmae: WebUser) -> int:
    other_name = f"{wmae.username}{OTHER_SUFFIX}"
    other = (
        await session.execute(select(WebUser).where(WebUser.username == other_name))
    ).scalars().one_or_none()
    owners = [int(wmae.id)] + ([int(other.id)] if other is not None else [])
    account_ids = (
        await session.execute(
            select(TradeAccount.id).where(TradeAccount.owner_id.in_(owners))
        )
    ).scalars().all()
    await _purge(session, account_ids=[int(v) for v in account_ids])
    await session.execute(delete(WebUser).where(WebUser.id.in_(owners)))
    return len(account_ids)


async def main() -> None:
    username = _wmae_username()
    validate_database_allowed(settings.database_url, os.environ.get("E2E_ALLOW_DB"))
    delete_mode = os.environ.get("E2E_DELETE") == "1"
    with_capacity = os.environ.get("E2E_WMAE_CAPACITY") == "1"
    async with database.session() as session:
        wmae = (
            await session.execute(select(WebUser).where(WebUser.username == username))
        ).scalars().one_or_none()
        if delete_mode:
            if wmae is None:
                print(f"E2E W-MA-E user not found: {username}")
                return
            removed = await _delete_all(session, wmae)
            await session.commit()
            print(f"E2E W-MA-E 数据已清理: accounts={removed}")
            return

        password = os.environ.get("E2E_WMAE_PASSWORD") or ""
        validate_e2e_password(username, password)
        wmae = await _ensure_user(session, username, role="admin", password=password)
        other = await _ensure_user(
            session, f"{username}{OTHER_SUFFIX}", role="user", password=None
        )
        await session.commit()
        wmae = await _user(session, username)
        other = await _user(session, f"{username}{OTHER_SUFFIX}")
        strategy_pk = await _strategy_pk(session, int(wmae.id))

        stale_ids = (
            await session.execute(
                select(TradeAccount.id).where(TradeAccount.name.in_(ALL_NAMES))
            )
        ).scalars().all()
        await _purge(session, account_ids=[int(value) for value in stale_ids])
        await session.commit()
        wmae = await _user(session, username)
        other = await _user(session, f"{username}{OTHER_SUFFIX}")

        accounts: dict[str, TradeAccount] = {}
        for key in ("active", "retained", "idle", "target"):
            accounts[key] = await _account(session, wmae, NAMES[key])
        other_account = await _account(session, other, NAMES["other"])
        if with_capacity:
            for index, name in enumerate(NAMES["capacity"]):
                accounts[f"cap{index}"] = await _account(session, wmae, name)

        await session.execute(
            update(TradeAccount).where(TradeAccount.owner_id == wmae.id).values(is_active=False)
        )
        await session.execute(
            update(TradeAccount).where(TradeAccount.owner_id == other.id).values(is_active=False)
        )
        accounts["active"].is_active = True
        other_account.is_active = True

        active_id = int(accounts["active"].id)
        retained_id = int(accounts["retained"].id)

        # si-run 属于 WMAE owner（切换预检唯一“运行中”实例）；
        # si-retained 属于 other owner，仅为 RETAINED 账号提供 positions/PENDING 证据。
        session.add(_instance(SI_RUN, owner_id=int(wmae.id), strategy_pk=strategy_pk, account_id=active_id))
        session.add(
            _instance(
                SI_RETAINED,
                owner_id=int(other.id),
                strategy_pk=strategy_pk,
                account_id=retained_id,
            )
        )
        await session.flush()

        # 三态 RETAINED：四类证据齐全。
        session.add(
            _protective(
                owner_id=int(wmae.id),
                account_id=retained_id,
                contract=CONTRACT_MAIN,
                suffix="retained",
            )
        )
        session.add(
            _order(
                account_id=retained_id,
                instance_id=SI_RETAINED,
                contract=CONTRACT_MAIN,
                status="PENDING",
                suffix="retained-open",
            )
        )
        session.add(
            _close_intent(
                instance_id=SI_RETAINED,
                account_id=retained_id,
                contract=CONTRACT_MAIN,
                suffix="retained",
            )
        )
        session.add(
            Position(
                instance_id=SI_RETAINED,
                contract=CONTRACT_MAIN,
                direction="LONG",
                quantity=Decimal("2"),
                avg_price=Decimal("3000"),
            )
        )

        # 旧 ACTIVE 账号敞口：2 个本地成交持仓（不同合约）、1 挂单、1 保护单、1 CLOSE 意图。
        filled_main = _order(
            account_id=active_id,
            instance_id=SI_RUN,
            contract=CONTRACT_MAIN,
            status="FILLED",
            suffix="active-filled-main",
        )
        filled_alt = _order(
            account_id=active_id,
            instance_id=SI_RUN,
            contract=CONTRACT_ALT,
            status="FILLED",
            suffix="active-filled-alt",
        )
        session.add_all([filled_main, filled_alt])
        await session.flush()
        now = datetime.now()
        session.add_all(
            [
                Trade(
                    order_pk=filled_main.id,
                    account_id=active_id,
                    quantity=Decimal("1"),
                    price=Decimal("3000"),
                    commission=Decimal("0"),
                    trade_id="e2e-wmae-t1",
                    ts=now,
                ),
                Trade(
                    order_pk=filled_alt.id,
                    account_id=active_id,
                    quantity=Decimal("1"),
                    price=Decimal("2500"),
                    commission=Decimal("0"),
                    trade_id="e2e-wmae-t2",
                    ts=now,
                ),
            ]
        )
        session.add(
            _order(
                account_id=active_id,
                instance_id=SI_RUN,
                contract=CONTRACT_MAIN,
                status="PENDING",
                suffix="active-open",
            )
        )
        session.add(_protective(owner_id=int(wmae.id), account_id=active_id, contract=CONTRACT_MAIN, suffix="active"))
        session.add(_close_intent(instance_id=SI_RUN, account_id=active_id, contract=CONTRACT_MAIN, suffix="active"))

        if with_capacity:
            for index in range(4):
                session.add(
                    _protective(
                        owner_id=int(wmae.id),
                        account_id=int(accounts[f"cap{index}"].id),
                        contract=CONTRACT_MAIN,
                        suffix=f"cap-{index + 1}",
                    )
                )

        await session.commit()
        payload = {
            "user": username,
            "other": f"{username}{OTHER_SUFFIX}",
            "capacity": with_capacity,
            "active": {"name": NAMES["active"], "id": active_id},
            "retained": {"name": NAMES["retained"], "id": retained_id},
            "idle": {"name": NAMES["idle"], "id": int(accounts["idle"].id)},
            "target": {"name": NAMES["target"], "id": int(accounts["target"].id)},
            "other_account": {"name": NAMES["other"], "id": int(other_account.id)},
        }
        if with_capacity:
            payload["cap_ids"] = [int(accounts[f"cap{i}"].id) for i in range(4)]
        print(json.dumps(payload, ensure_ascii=False))


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except SeedGuardError as exc:
        print(f"seed_e2e_account_runtime 拒绝执行：{exc}", file=sys.stderr)
        raise SystemExit(2) from exc
