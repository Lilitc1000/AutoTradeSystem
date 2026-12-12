"""E2E IR 规则页/实例监控夹具（幂等）：固定 IR 策略 + RUNNING SIM 实例 + 专用账号。

给 ``frontend/tests/e2e/strategy_ir_detail.spec.ts`` 提供不依赖外部
``ATS_ADMIN_USER/ATS_ADMIN_PASSWORD/B8F_STRATEGY_ID`` 的固定数据：

- 策略 ``e2e-ir-detail``：IR 版本 v1，规则 ``s1``（15m 评估 / 3m 下一根开盘，
  条件 = 收盘上穿 EMA20 **且** 收盘价 > 可扫描参数 ``lookback``，
  CROSS_OVER 触发 OPEN LONG ``lots=risk``，状态机 FLAT→IN_POSITION→FLAT + 冷却）；
- 实例 ``e2e-ir-detail-1``：``RUNNING`` / ``SIM``，绑定专用账号
  ``E2E-IR-ACCOUNT``（假前置，不连柜台）；
- 独立 owner：默认 ``e2e_ir_owner``（可用 ``E2E_IR_OWNER_USERNAME`` 覆盖，必须
  e2e_ 前缀），role=user、随机不可登录口令。**不得复用 E2E_USERNAME**——否则
  固定 RUNNING 实例会阻断主 E2E owner 的账号 activate（409 活动实例）；
- 幂等：重复执行刷新同一批固定 ID；历史遗留（夹具仍挂在旧 e2e_ owner）自动接管；
- ``E2E_DELETE=1`` 删除实例/版本/策略/账号/owner。

用法（api_e2e 容器内）：
    PYTHONPATH=src python3 scripts/seed/seed_e2e_strategy_ir.py
    PYTHONPATH=src E2E_DELETE=1 python3 scripts/seed/seed_e2e_strategy_ir.py

执行守卫复用 seed_e2e_user.py：owner 必须 e2e_ 前缀；非测试库必须显式
设置 ``E2E_ALLOW_DB=<当前库名>``，否则拒绝执行。只操作固定 ID 的夹具，不碰生产。
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import uuid4

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from futures_trading.common.security import hash_password
from futures_trading.common.settings import settings
from futures_trading.trading.application.account import AccountService
from futures_trading.trading.application.strategy import plan_subscriptions
from futures_trading.trading.application.strategy.live.strategy_ir_validate import validate_ir_payload
from futures_trading.trading.infrastructure.persistence.database import database
from futures_trading.trading.infrastructure.persistence.models import (
    Strategy,
    StrategyInstance,
    StrategyLog,
    StrategyOrderIntent,
    StrategyPositionOwnership,
    StrategyStateEvent,
    StrategySymbolState,
    StrategyVersion,
    TradeAccount,
    WebUser,
)

# 直接执行脚本时 sys.path[0] 是 scripts/seed；把 backend 根加入以便复用共享守卫。
_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from scripts.seed.seed_e2e_user import (  # noqa: E402 - 注入 sys.path 后导入 E2E 播种守卫，脚本入口先改路径再导入
    SeedGuardError,
    validate_database_allowed,
    validate_e2e_username,
)

DEFAULT_IR_OWNER_USERNAME = "e2e_ir_owner"
STRATEGY_ID = "e2e-ir-detail"
INSTANCE_ID = "e2e-ir-detail-1"
ACCOUNT_NAME = "E2E-IR-ACCOUNT"
ACCOUNT_USER_ID = "e2e-ir-acct"  # CTP 资金账号上限 12 字节
RULE_ID = "s1"
SYMBOL = "rb"
EVALUATION = "15m"
EXECUTION = "3m"
FAKE_FRONT = "tcp://127.0.0.1:1"
CAPITAL_SLICE = Decimal("100000")
CHANGELOG = "E2E IR 详情夹具 v1"

# 可扫描 int 参数：供真实 IR 扫描 E2E 按 params_schema 生成网格。
PARAM_NAME = "lookback"
PARAM_DEFAULT = 3500
PARAM_MIN = 1
PARAM_LABEL = "回看阈值"
PARAMS_SCHEMA: dict[str, dict[str, Any]] = {
    PARAM_NAME: {
        "label": PARAM_LABEL,
        "type": "int",
        "default": PARAM_DEFAULT,
        "min": PARAM_MIN,
    },
}


def _cross_over() -> dict[str, Any]:
    """15m 收盘上穿 EMA20（规则页展示为「上穿」）。"""
    return {
        "op": "CMP",
        "left": {"kind": "BAR_FIELD", "field": "close", "tf": EVALUATION},
        "cmp": "CROSS_OVER",
        "right": {
            "kind": "INDICATOR",
            "name": "ema",
            "params": {"period": 20},
            "tf": EVALUATION,
        },
    }


def _param_floor() -> dict[str, Any]:
    """15m 收盘价高于可扫描参数 ``lookback``（确保 validator 判定参数被引用）。"""
    return {
        "op": "CMP",
        "left": {"kind": "BAR_FIELD", "field": "close", "tf": EVALUATION},
        "cmp": "GT",
        "right": {"kind": "PARAM", "name": PARAM_NAME},
    }


def _entry_conditions() -> dict[str, Any]:
    """规则触发条件：上穿 EMA20 且收盘价高于参数阈值（AND，保持状态机入口不变）。"""
    return {"op": "AND", "args": [_cross_over(), _param_floor()]}


def _position_flat() -> dict[str, Any]:
    """持仓数量 ≤ 0 时回到 FLAT（状态机必须有退出到 FLAT 的转移）。"""
    return {
        "op": "CMP",
        "left": {"kind": "POSITION", "field": "quantity", "symbol": "self"},
        "cmp": "LTE",
        "right": {"kind": "CONST", "value": "0"},
    }


def _contract() -> dict[str, Any]:
    """用生产 validator 生成规范化 PLAN/IR 与哈希；不写库。"""
    plan: dict[str, Any] = {
        "schema_version": 1,
        "source": "form_generated",
        "universe": {"mode": "symbols", "symbols": [SYMBOL]},
        "timeframes": {"execution": EXECUTION, "evaluation": [EVALUATION]},
        "rules": [
            {
                "id": RULE_ID,
                "name": "E2E IR 上穿开多",
                "summary": "15m 收盘上穿 EMA20 且高于回看阈值 → 3m 下一根开盘开多",
                "execution": {"timeframe": EXECUTION, "mode": "next_open"},
            }
        ],
    }
    ir: dict[str, Any] = {
        "schema_version": 1,
        "universe": {"mode": "symbols", "symbols": [SYMBOL]},
        "timeframes": {"execution": EXECUTION, "evaluation": [EVALUATION]},
        "params_schema": dict(PARAMS_SCHEMA),
        "params": {PARAM_NAME: PARAM_DEFAULT},
        "rules": [
            {
                "id": RULE_ID,
                "enabled": True,
                "symbols": None,
                "timeframes": [EVALUATION],
                "evaluate_on": [EVALUATION],
                "conditions": _entry_conditions(),
                "state_machine": {
                    "initial": "FLAT",
                    "states": {
                        "FLAT": {
                            "on": [
                                {
                                    "to": "IN_POSITION",
                                    "when": _cross_over(),
                                    "actions": [
                                        {
                                            "type": "OPEN",
                                            "direction": "LONG",
                                            "lots": "risk",
                                            "stop": {
                                                "kind": "ATR",
                                                "mult": 2,
                                                "tf": EVALUATION,
                                                "period": 14,
                                            },
                                            "take_profit": {"kind": "RR", "mult": 2},
                                        }
                                    ],
                                }
                            ]
                        },
                        "IN_POSITION": {
                            "on": [
                                {
                                    "to": "FLAT",
                                    "when": _position_flat(),
                                    "actions": [{"type": "SET_PHASE", "value": "FLAT"}],
                                }
                            ]
                        },
                    },
                },
                "actions": [],
                "execution": {"mode": "next_open"},
                "cooldown": {"after_open_bars": 1, "after_close_bars": 0, "scope": "entry"},
                "params": {},
            }
        ],
        "position_policy": {
            "ownership": "open_rule",
            "reverse": False,
            "stack": False,
            "adopt_external": False,
            "max_open_per_symbol": 1,
        },
    }
    return validate_ir_payload(plan, ir)


def _runtime_config(plan: dict[str, Any]) -> dict[str, Any]:
    """实例执行调度快照（与 create_instance 同构；运行时只读此列）。"""
    timeframes = plan["timeframes"]
    return {
        "universe": {"mode": "symbols", "symbols": list(plan["universe"]["symbols"])},
        "evaluation_timeframes": list(timeframes["evaluation"]),
        "execution_timeframe": timeframes["execution"],
        "mode": "next_open",
    }


def read_ir_owner_username(environ: Mapping[str, str]) -> str:
    """读取 IR 夹具独立 owner；默认固定 ``e2e_ir_owner``，不接受非 e2e_ 前缀。"""
    username = (environ.get("E2E_IR_OWNER_USERNAME") or "").strip() or DEFAULT_IR_OWNER_USERNAME
    validate_e2e_username(username)
    return username


async def _owner(session: AsyncSession, username: str) -> WebUser | None:
    return (await session.execute(select(WebUser).where(WebUser.username == username))).scalars().one_or_none()


async def _ensure_owner(session: AsyncSession, username: str) -> WebUser:
    """创建/复用 IR 夹具独立 owner；口令随机且不落日志（该账号不用于前端登录）。"""
    validate_e2e_username(username)
    user = await _owner(session, username)
    if user is None:
        user = WebUser(
            username=username,
            password_hash=hash_password(f"e2e-ir-owner-{uuid4().hex}"),
            role="user",
        )
        session.add(user)
        await session.flush()
    else:
        user.role = "user"
    return user


async def _legacy_owner_allows_takeover(session: AsyncSession, owner_id: int) -> bool:
    """历史夹具可能仍挂在旧 e2e_ owner 下；只允许从 e2e_ 账号接管，绝不碰真实用户。"""
    owner = await session.get(WebUser, owner_id)
    return owner is not None and owner.username.startswith("e2e_")


async def _account(session: AsyncSession, user: WebUser) -> TradeAccount:
    row = (
        (
            await session.execute(
                select(TradeAccount).where(
                    TradeAccount.owner_id == user.id,
                    TradeAccount.name == ACCOUNT_NAME,
                )
            )
        )
        .scalars()
        .first()
    )
    if row is None:
        # 固定 user_id/trade_front 有全局唯一约束；历史遗留账号需接管而非重建。
        legacy = (
            (await session.execute(select(TradeAccount).where(TradeAccount.name == ACCOUNT_NAME))).scalars().first()
        )
        if legacy is not None:
            if legacy.owner_id is None or not await _legacy_owner_allows_takeover(session, int(legacy.owner_id)):
                raise SeedGuardError(f"账号 {ACCOUNT_NAME} 已存在且不属于 e2e_ 用户，拒绝接管")
            legacy.owner_id = int(user.id)
            return legacy
    if row is not None:
        return row
    created = await AccountService().create_account(
        {
            "name": ACCOUNT_NAME,
            "broker_id": "9999",
            "user_id": ACCOUNT_USER_ID,
            "password": "e2e-not-a-real-ctp-password",
            "auth_code": "0000000000000000",
            "app_id": "simnow_client_test",
            # 实例展示为「仿真」；account 仅作绑定对象，不参与真实交易。
            "environment": "SIM",
            "md_front": FAKE_FRONT,
            "trade_front": FAKE_FRONT,
        },
        owner_id=user.id,
        actor="seed_e2e_strategy_ir",
    )
    row = await session.get(TradeAccount, int(created["id"]))
    if row is None:  # pragma: no cover - create_account 刚返回
        raise SystemExit(f"E2E IR account create failed: {ACCOUNT_NAME}")
    return row


async def _restore_active_state(
    session: AsyncSession,
    account: TradeAccount,
    original_active_id: int | None,
) -> None:
    """AccountService 会给 owner 首个账号自动激活；只恢复本夹具账号的原状态。"""
    if original_active_id is None:
        account.is_active = False
        return
    if int(account.id) != original_active_id:
        account.is_active = False
        original = await session.get(TradeAccount, original_active_id)
        if original is not None and not original.is_active:
            original.is_active = True


async def _strategy(
    session: AsyncSession,
    user: WebUser,
    plan: dict[str, Any],
    params_schema: dict[str, Any],
) -> Strategy:
    row = (await session.execute(select(Strategy).where(Strategy.strategy_id == STRATEGY_ID))).scalars().one_or_none()
    if row is None:
        row = Strategy(
            strategy_id=STRATEGY_ID,
            name="E2E IR 详情",
            owner_id=int(user.id),
            type="USER",
            universe=list(plan["universe"]["symbols"]),
            code="",
            params_schema=dict(params_schema),
            current_version=1,
            status="READY",
        )
        session.add(row)
        await session.flush()
        return row
    if row.owner_id != user.id:
        if row.owner_id is None or not await _legacy_owner_allows_takeover(session, int(row.owner_id)):
            raise SeedGuardError(f"策略 {STRATEGY_ID} 已存在但 owner_id={row.owner_id}，拒绝覆盖非本 E2E 用户数据")
        # 历史遗留：固定夹具策略仍挂在旧 e2e_ owner 下，收敛到独立 IR owner。
        row.owner_id = int(user.id)
    row.name = "E2E IR 详情"
    row.universe = list(plan["universe"]["symbols"])
    row.params_schema = dict(params_schema)
    row.current_version = 1
    row.status = "READY"
    return row


async def _version(
    session: AsyncSession,
    strategy: Strategy,
    contract: dict[str, Any],
) -> StrategyVersion:
    plan = contract["normalized_plan"]
    ir = contract["normalized_ir"]
    params = dict(ir.get("params") or {})
    row = (
        (
            await session.execute(
                select(StrategyVersion).where(
                    StrategyVersion.strategy_pk == strategy.id,
                    StrategyVersion.version == 1,
                )
            )
        )
        .scalars()
        .one_or_none()
    )
    if row is None:
        row = StrategyVersion(strategy_pk=strategy.id, version=1)
        session.add(row)
    row.params = params
    row.code = None
    row.code_hash = None
    row.params_schema = dict(ir.get("params_schema") or {})
    row.changelog = CHANGELOG
    row.kind = "IR"
    row.plan = plan
    row.plan_schema_version = int(plan["schema_version"])
    row.plan_hash = contract["plan_hash"]
    row.ir = ir
    row.ir_schema_version = int(ir["schema_version"])
    row.compiled_hash = contract["compiled_hash"]
    row.preset_ref = contract.get("preset_ref")
    row.code_entrypoints = None
    await session.flush()
    return row


async def _instance(
    session: AsyncSession,
    user: WebUser,
    strategy: Strategy,
    version: StrategyVersion,
    account: TradeAccount,
    contract: dict[str, Any],
) -> StrategyInstance:
    plan = contract["normalized_plan"]
    ir = contract["normalized_ir"]
    subscriptions = plan_subscriptions(plan)
    runtime_config = _runtime_config(plan)
    row = (
        (await session.execute(select(StrategyInstance).where(StrategyInstance.instance_id == INSTANCE_ID)))
        .scalars()
        .one_or_none()
    )
    if row is None:
        row = StrategyInstance(instance_id=INSTANCE_ID, owner_id=int(user.id))
        session.add(row)
    elif row.owner_id != user.id:
        if row.owner_id is None or not await _legacy_owner_allows_takeover(session, int(row.owner_id)):
            raise SeedGuardError(f"实例 {INSTANCE_ID} 已存在但 owner_id={row.owner_id}，拒绝覆盖非本夹具数据")
        # 历史遗留：固定夹具实例仍挂在旧 e2e_ owner 下，收敛到独立 IR owner。
        row.owner_id = int(user.id)
        row.strategy_pk = strategy.id
    elif row.strategy_pk != strategy.id:
        raise SeedGuardError(f"实例 {INSTANCE_ID} 已存在但 strategy 不匹配，拒绝覆盖非本夹具数据")
    row.strategy_pk = strategy.id
    row.strategy_version_pk = version.id
    row.param_version = 1
    row.mode = "SIM"  # legacy 占位：执行环境由 execution_environment 展示。
    row.account_id = account.id
    row.execution_environment = "SIM"
    row.bound_at = datetime.now()
    row.status = "RUNNING"
    row.subscriptions = subscriptions
    row.state = {}
    row.risk_limits = None
    row.capital_slice = CAPITAL_SLICE
    row.slice_peak = CAPITAL_SLICE
    row.daily_pnl = Decimal("0")
    row.plan_snapshot = plan
    row.plan_hash = contract["plan_hash"]
    row.plan_schema_version = int(plan["schema_version"])
    row.ir_snapshot = ir
    row.ir_schema_version = int(ir["schema_version"])
    row.compiled_hash = contract["compiled_hash"]
    row.runtime_kind = "IR"
    row.runtime_config = runtime_config
    row.last_event_seq = 0
    await session.flush()
    return row


async def _delete(session: AsyncSession, owner_username: str) -> dict[str, Any]:
    owner = await _owner(session, owner_username)
    strategy = (
        (await session.execute(select(Strategy).where(Strategy.strategy_id == STRATEGY_ID))).scalars().one_or_none()
    )
    account = (await session.execute(select(TradeAccount).where(TradeAccount.name == ACCOUNT_NAME))).scalars().first()
    if strategy is not None:
        if strategy.owner_id is None:
            raise SeedGuardError(f"策略 {STRATEGY_ID} 无 owner，拒绝删除")
        if (owner is None or strategy.owner_id != owner.id) and not await _legacy_owner_allows_takeover(
            session, int(strategy.owner_id)
        ):
            raise SeedGuardError(f"策略 {STRATEGY_ID} 的 owner 不是本 IR owner，且非 e2e_ 用户，拒绝删除")
    if account is not None:
        if account.owner_id is None:
            raise SeedGuardError(f"账号 {ACCOUNT_NAME} 无 owner，拒绝删除")
        if (owner is None or account.owner_id != owner.id) and not await _legacy_owner_allows_takeover(
            session, int(account.owner_id)
        ):
            raise SeedGuardError(f"账号 {ACCOUNT_NAME} 的 owner 不是本 IR owner，且非 e2e_ 用户，拒绝删除")
    removed = {"strategy": False, "instance": False, "account": False, "owner": False}
    if strategy is not None:
        await session.execute(delete(StrategyLog).where(StrategyLog.instance_id == INSTANCE_ID))
        await session.execute(delete(StrategySymbolState).where(StrategySymbolState.instance_id == INSTANCE_ID))
        await session.execute(
            delete(StrategyPositionOwnership).where(StrategyPositionOwnership.instance_id == INSTANCE_ID)
        )
        await session.execute(delete(StrategyStateEvent).where(StrategyStateEvent.instance_id == INSTANCE_ID))
        await session.execute(delete(StrategyOrderIntent).where(StrategyOrderIntent.instance_id == INSTANCE_ID))
        await session.execute(delete(StrategyInstance).where(StrategyInstance.instance_id == INSTANCE_ID))
        await session.execute(delete(StrategyVersion).where(StrategyVersion.strategy_pk == strategy.id))
        await session.execute(delete(Strategy).where(Strategy.id == strategy.id))
        removed["strategy"] = True
        removed["instance"] = True
    if account is not None:
        await session.execute(delete(TradeAccount).where(TradeAccount.id == account.id))
        removed["account"] = True
    if owner is not None:
        await session.delete(owner)
        removed["owner"] = True
    return removed


async def main() -> None:
    owner_username = read_ir_owner_username(os.environ)
    validate_database_allowed(settings.database_url, os.environ.get("E2E_ALLOW_DB"))
    delete_mode = os.environ.get("E2E_DELETE") == "1"
    async with database.session() as session:
        if delete_mode:
            removed = await _delete(session, owner_username)
            print(
                json.dumps(
                    {
                        "deleted": removed,
                        "owner": owner_username,
                        "strategy_id": STRATEGY_ID,
                        "instance_id": INSTANCE_ID,
                    },
                    ensure_ascii=False,
                )
            )
            return

        user = await _ensure_owner(session, owner_username)
        # AccountService 使用独立事务会话；owner 必须先提交，否则账号插入会撞 FK。
        await session.commit()
        contract = _contract()
        plan = contract["normalized_plan"]
        params_schema = dict(contract["normalized_ir"].get("params_schema") or {})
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
        account = await _account(session, user)
        await _restore_active_state(session, account, int(original_active_id) if original_active_id else None)
        strategy = await _strategy(session, user, plan, params_schema)
        version = await _version(session, strategy, contract)
        instance = await _instance(session, user, strategy, version, account, contract)
        await session.flush()
        print(
            json.dumps(
                {
                    "strategy_id": strategy.strategy_id,
                    "instance_id": instance.instance_id,
                    "version": version.version,
                    "account_id": account.id,
                    "account_name": account.name,
                    "symbol": SYMBOL,
                    "rule_id": RULE_ID,
                    "evaluation": EVALUATION,
                    "execution": EXECUTION,
                    "status": instance.status,
                    "execution_environment": instance.execution_environment,
                    "runtime_kind": instance.runtime_kind,
                    "params_schema": params_schema,
                },
                ensure_ascii=False,
            )
        )


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except SeedGuardError as exc:
        print(f"seed_e2e_strategy_ir 拒绝执行：{exc}", file=sys.stderr)
        raise SystemExit(2) from exc
