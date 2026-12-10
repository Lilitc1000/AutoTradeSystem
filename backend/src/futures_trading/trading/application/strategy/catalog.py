"""策略目录：创建、默认 seed、列表、详情与删除。

创建前完成契约/风控/dry-run 校验，写库时在 per-user advisory lock 内做配额与
重复提交检查；LEGACY 只读，新策略必须是 IR/CODE。
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ....common.errors import ValidationError
from ....common.settings import settings
from ....strategy_sdk import code_hash, validate_strategy_code
from ...infrastructure.persistence.database import database
from ...infrastructure.persistence.models import (
    AuditLog,
    BacktestRun,
    Strategy,
    StrategyInstance,
    StrategyVersion,
    WebUser,
)
from ..account import ensure_strategy_create, lock_user_quota
from ..risk_protection import parse_risk_config
from . import default_strategies as default_strategies
from .contract.dto import strategy_brief, strategy_dict
from .contract.prepare import (
    PreparedContract,
    normalize_strategy_mode,
    prepare_contract,
    prepare_template_contract,
    require_str,
)
from .contract.schema import StrategyContractError, reserve_risk_schema, validate_schema_labels
from .dry_run.gate import ensure_prepared_dry_run
from .instance.query import (
    _ensure_access,
    _find_recent_contract_strategy,
    _find_recent_duplicate_strategy,
    _get_strategy_row,
    _has_active_instances,
    _instance_summaries,
    _instance_summary,
    _owner_username,
    _owner_usernames,
    _strategy_updated_at,
)

# R-22：seed 副本的版本 changelog 标记；seed 副本不占用 F-102 新建重复窗口
# （否则「常用策略」默认名/默认代码会命中刚刚 seed 的副本并错误返回旧参数）。
SEED_COPY_CHANGELOG = "默认模板副本"


async def create_strategy(
    *,
    name: str,
    code: str | dict[str, Any] = "",
    template_key: str | None = None,
    params_schema: dict[str, Any] | None = None,
    universe: list[str] | None = None,
    params: dict[str, Any] | None = None,
    mode: str | None = None,
    plan: dict[str, Any] | None = None,
    ir: dict[str, Any] | None = None,
    source_code: str | None = None,
    entrypoints: list[str] | dict[str, Any] | None = None,
    owner_id: int | None = None,
    is_admin: bool = True,
    actor_name: str = "system",
) -> dict[str, Any]:
    """创建策略 + 首版（版本 1）。

    契约优先：
    - ``mode=IR``：必须 ``plan + ir``，写 ``kind=IR`` 与自动 hash；
    - ``mode=CODE``（兼容前端 ``custom_code``）：必须 ``plan + source_code +
      code.entrypoints``，写 ``kind=CODE``；
    - ``template_key`` / ``mode=TEMPLATE``：服务端从模板自动生成 PLAN 与
      entrypoints（``kind=CODE``），前端不提交 PLAN；
    - 未传 mode 且无 PLAN/IR/代码对象：仅接受纯代码入参，版本标记 LEGACY（只读）；
      新建策略必须 IR/CODE。
    LEGACY 显式请求一律 422；任何新契约失败都在写库前拒绝，不落无 PLAN 版本。
    """
    name = require_str(name, "策略名称")
    template_key = str(template_key or "").strip() or None
    mode_token = normalize_strategy_mode(mode)
    if mode_token == "LEGACY":
        raise StrategyContractError(
            422,
            "LEGACY_STRATEGY_RETIRED",
            "历史策略只读，不能创建 LEGACY 版本；请使用 IR 或 CODE",
        )

    code_text = code if isinstance(code, str) else ""
    code_entrypoints = code.get("entrypoints") if isinstance(code, dict) else None
    if entrypoints is None:
        entrypoints = code_entrypoints
    source = str(source_code or code_text or "")

    contract_mode = mode_token
    if contract_mode is None and (
        plan is not None
        or ir is not None
        or source_code is not None
        or isinstance(code, dict)
    ):
        # 兼容未显式传 mode 的新调用方：有 IR 走 IR，有代码/入口走 CODE，
        # 只有 plan 时按 IR 处理并报明确的缺 IR 错误。
        contract_mode = "CODE" if ir is None and (source or isinstance(code, dict)) else "IR"

    prepared: PreparedContract | None = None
    source_template_key: str | None = None
    if template_key is not None and contract_mode in ("IR", "CODE"):
        raise StrategyContractError(
            422,
            "TEMPLATE_CODE_CONFLICT",
            "模板创建不能同时指定 IR/CODE 契约模式",
            template_key=template_key,
        )
    if template_key is not None or contract_mode == "TEMPLATE":
        if source_code is not None or plan is not None or ir is not None or isinstance(code, dict):
            raise StrategyContractError(
                422,
                "TEMPLATE_CODE_CONFLICT",
                "使用模板创建时不能同时提交策略代码或 PLAN/IR",
                template_key=template_key,
            )
        if code_text.strip():
            raise StrategyContractError(
                422,
                "TEMPLATE_CODE_CONFLICT",
                "使用模板创建时不能同时提交策略代码",
                template_key=template_key,
            )
        if template_key is None:
            raise StrategyContractError(
                422, "TEMPLATE_NOT_FOUND", "策略模板不存在", template_key=None
            )
        template = default_strategies.get_template(template_key)
        if template is None:
            raise StrategyContractError(
                422,
                "TEMPLATE_NOT_FOUND",
                "策略模板不存在",
                template_key=template_key,
            )
        if not template.enabled:
            raise StrategyContractError(
                422,
                "TEMPLATE_DISABLED",
                "策略模板已禁用",
                template_key=template_key,
            )
        prepared = prepare_template_contract(
            template, universe=universe, params=params
        )
        source_template_key = template.key
    elif contract_mode in ("IR", "CODE"):
        if template_key is not None:
            raise StrategyContractError(
                422,
                "TEMPLATE_CODE_CONFLICT",
                "模板创建不能同时提交 PLAN/IR 契约",
                template_key=template_key,
            )
        prepared = prepare_contract(
            kind=contract_mode,
            plan=plan,
            ir=ir,
            source_code=source,
            entrypoints=entrypoints,
            params_schema=params_schema,
            params=params,
        )

    legacy_code = source
    if prepared is None:
        # 纯代码入参且无 PLAN：标记 LEGACY（只读）；新建策略必须 IR/CODE。
        if not legacy_code.strip():
            raise ValidationError("策略代码不能为空")
        params_dict = dict(params or {})
        validate_schema_labels(dict(params_schema or {}))
        validate_strategy_code(legacy_code)
        parse_risk_config(params_dict)
        schema, schema_overridden = reserve_risk_schema(params_schema)
        version_kind = "LEGACY"
        version_plan = None
        version_plan_schema_version = None
        version_plan_hash = None
        version_ir = None
        version_ir_schema_version = None
        version_compiled_hash = None
        version_preset_ref = None
        version_code: str | None = legacy_code
        version_code_hash: str | None = code_hash(legacy_code)
        version_code_entrypoints: dict[str, str] | None = None
        symbols = list(dict.fromkeys(universe or []))
    else:
        params_dict = prepared.params
        # INV-R10-13：首版 params.risk 非法即拒绝，策略/版本都不落库。
        parse_risk_config(params_dict)
        schema, schema_overridden = reserve_risk_schema(prepared.params_schema)
        version_kind = prepared.kind
        version_plan = prepared.plan
        version_plan_schema_version = prepared.plan_schema_version
        version_plan_hash = prepared.plan_hash
        version_ir = prepared.ir
        version_ir_schema_version = prepared.ir_schema_version
        version_compiled_hash = prepared.compiled_hash
        version_preset_ref = prepared.preset_ref
        version_code = prepared.code
        version_code_hash = prepared.code_hash
        version_code_entrypoints = prepared.code_entrypoints
        symbols = [
            str(symbol)
            for symbol in prepared.plan["universe"]["symbols"]
        ]

    # INV-B2-07：创建写库前执行真实 dry-run；失败不落库。放在事务外，
    # 避免 20s 沙箱预算期间持有任何 DB 锁。
    if prepared is not None:
        await ensure_prepared_dry_run(
            prepared, initial_capital=settings.initial_capital
        )

    strategy_id = f"stg-{uuid.uuid4().hex[:12]}"
    async with database.session() as session:
        # F-102：admin 虽跳过配额，也必须在同一锁内做重复提交检查，
        # 否则双击会生成两个同名同代码策略。
        if owner_id is not None:
            await lock_user_quota(session, owner_id)
        if owner_id is not None and not is_admin:
            await ensure_strategy_create(session, owner_id)
        duplicate: Strategy | None = None
        if prepared is not None:
            duplicate = await _find_recent_contract_strategy(
                session,
                owner_id=owner_id,
                name=name,
                contract=prepared,
                now=datetime.now(UTC),
            )
        else:
            duplicate = await _find_recent_duplicate_strategy(
                session,
                owner_id=owner_id,
                name=name,
                code=legacy_code,
                now=datetime.now(UTC),
            )
        if duplicate is not None:
            versions = (
                (
                    await session.execute(
                        select(StrategyVersion)
                        .where(StrategyVersion.strategy_pk == duplicate.id)
                        .order_by(StrategyVersion.version)
                    )
                )
                .scalars()
                .all()
            )
            seeded_copy = any(
                version.changelog == SEED_COPY_CHANGELOG for version in versions
            )
            if not seeded_copy:
                return strategy_dict(
                    duplicate,
                    list(versions),
                    risk_editable=not await _has_active_instances(session, duplicate.id),
                    owner_username=await _owner_username(session, duplicate.owner_id),
                )
        if source_template_key is not None and owner_id is not None:
            # R-22：同一用户同一模板最多一份副本；seed 副本也占用该约束。
            existing = (
                await session.execute(
                    select(Strategy.id)
                    .where(
                        Strategy.owner_id == owner_id,
                        Strategy.source_template_key == source_template_key,
                    )
                    .limit(1)
                )
            ).first()
            if existing is not None:
                raise StrategyContractError(
                    409,
                    "TEMPLATE_INSTANCE_EXISTS",
                    "你已有该模板策略，请直接编辑或另建自定义策略",
                    template_key=source_template_key,
                )
        strategy = Strategy(
            strategy_id=strategy_id,
            name=name,
            owner_id=owner_id,
            type="USER",
            universe=symbols,
            code=(version_code or ""),
            params_schema=schema,
            current_version=1,
            status="READY",
            source_template_key=source_template_key,
        )
        session.add(strategy)
        await session.flush()
        version = StrategyVersion(
            strategy_pk=strategy.id,
            version=1,
            params=params_dict,
            code=version_code,
            code_hash=version_code_hash,
            params_schema=schema,
            changelog="初始版本",
            kind=version_kind,
            plan=version_plan,
            plan_schema_version=version_plan_schema_version,
            plan_hash=version_plan_hash,
            ir=version_ir,
            ir_schema_version=version_ir_schema_version,
            compiled_hash=version_compiled_hash,
            preset_ref=version_preset_ref,
            code_entrypoints=version_code_entrypoints,
        )
        session.add(version)
        await session.flush()
        if schema_overridden:
            session.add(
                AuditLog(
                    action="strategy.risk_schema_reserved",
                    actor=actor_name,
                    detail={"strategy_id": strategy_id, "version": 1},
                )
            )
        return strategy_dict(
            strategy,
            [version],
            risk_editable=True,
            owner_username=await _owner_username(session, strategy.owner_id),
        )


async def seed_default_strategy(
    session: AsyncSession,
    user: WebUser,
    *,
    actor_name: str = "system",
) -> dict[str, Any] | None:
    """在用户创建事务内复制默认策略模板（R-22）。

    幂等双保险：
    1. ``(owner_id, source_template_key)`` 部分唯一索引；
    2. ``web_users.default_strategy_seeded_at`` 审计标记——已 seed 的用户
       即使副本被删除也不会重建（本函数返回 None）。
    调用方必须把本函数与用户插入放在同一事务；抛错即整体回滚。
    """
    template = default_strategies.get_template(default_strategies.DEFAULT_TEMPLATE_KEY)
    if template is None or not template.enabled:
        # 模板注册表缺失/禁用属于启动配置错误：用户创建返回 5xx 并整体回滚。
        raise RuntimeError(
            "默认策略模板不可用，用户创建已回滚"
            f"（template_key={default_strategies.DEFAULT_TEMPLATE_KEY}）"
        )
    owner_id = int(user.id)
    # 与配额/重复提交共用 per-user advisory lock；seed 不检查配额（R-22）。
    await lock_user_quota(session, owner_id)
    existing = (
        await session.execute(
            select(Strategy)
            .where(
                Strategy.owner_id == owner_id,
                Strategy.source_template_key == template.key,
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if existing is not None:
        if user.default_strategy_seeded_at is None:
            user.default_strategy_seeded_at = datetime.now(UTC)
        return strategy_brief(existing)
    if user.default_strategy_seeded_at is not None:
        # 已 seed 过但副本被用户删除：禁止 lazy seed / 重建（INV-B7-S05）。
        return None
    # 默认副本是普通 CODE 策略（不是只读 LEGACY）：新用户可直接回测/扫描。
    prepared = prepare_template_contract(template, universe=None, params=None)
    schema, _ = reserve_risk_schema(prepared.params_schema)
    strategy = Strategy(
        strategy_id=f"stg-{uuid.uuid4().hex[:12]}",
        name=template.name,
        owner_id=owner_id,
        type="USER",
        universe=list(prepared.plan["universe"]["symbols"]),
        code=prepared.code or template.code,
        params_schema=schema,
        current_version=1,
        status="READY",
        source_template_key=template.key,
    )
    session.add(strategy)
    await session.flush()
    session.add(
        StrategyVersion(
            strategy_pk=strategy.id,
            version=1,
            params=dict(prepared.params),
            code=prepared.code,
            code_hash=prepared.code_hash,
            params_schema=schema,
            changelog=SEED_COPY_CHANGELOG,
            kind=prepared.kind,
            plan=prepared.plan,
            plan_schema_version=prepared.plan_schema_version,
            plan_hash=prepared.plan_hash,
            code_entrypoints=prepared.code_entrypoints,
        )
    )
    session.add(
        AuditLog(
            action="strategy.seed_default",
            actor=actor_name,
            detail={
                "strategy_id": strategy.strategy_id,
                "owner_id": owner_id,
                "template_key": template.key,
            },
        )
    )
    await session.flush()
    user.default_strategy_seeded_at = datetime.now(UTC)
    return strategy_brief(strategy)


async def list_strategies(
    *, owner_id: int | None = None, all_owners: bool = False
) -> list[dict[str, Any]]:
    """C10：按 owner 过滤（``all_owners`` 仅 admin 使用），并附实例聚合状态。"""
    async with database.session() as session:
        stmt = select(Strategy).order_by(Strategy.created_at.desc())
        if not all_owners:
            stmt = stmt.where(Strategy.owner_id == owner_id)
        rows = list((await session.execute(stmt)).scalars().all())
        ids = [row.id for row in rows]
        summaries = await _instance_summaries(session, ids)
        updated = await _strategy_updated_at(session, ids)
        usernames = await _owner_usernames(
            session, [row.owner_id for row in rows]
        )
        out: list[dict[str, Any]] = []
        for row in rows:
            data = strategy_brief(row)
            data["owner_username"] = (
                usernames.get(int(row.owner_id))
                if row.owner_id is not None
                else None
            )
            data["current_version"] = row.current_version
            data["instance_summary"] = summaries.get(
                row.id, _instance_summary([])
            )
            # Strategy 无 updated_at 列：以最新版本创建时间派生（切换版本不改内容时间）。
            data["updated_at"] = (updated.get(row.id) or row.created_at).isoformat()
            out.append(data)
        return out


async def get_default_strategy(*, owner_id: int) -> dict[str, Any] | None:
    """用户默认策略（seed 的模板副本）；无副本返回 None。"""
    async with database.session() as session:
        row = (
            await session.execute(
                select(Strategy)
                .where(
                    Strategy.owner_id == owner_id,
                    Strategy.source_template_key
                    == default_strategies.DEFAULT_TEMPLATE_KEY,
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if row is None:
            return None
        strategy_id = row.strategy_id
    return await get_strategy(strategy_id, owner_id=owner_id, is_admin=False)


async def get_strategy(
    strategy_id: str, *, owner_id: int | None = None, is_admin: bool = True
) -> dict[str, Any]:
    async with database.session() as session:
        strategy = await _get_strategy_row(session, strategy_id)
        _ensure_access(strategy.owner_id, owner_id, is_admin)
        versions = (
            (
                await session.execute(
                    select(StrategyVersion)
                    .where(StrategyVersion.strategy_pk == strategy.id)
                    .order_by(StrategyVersion.version)
                )
            )
            .scalars()
            .all()
        )
        return strategy_dict(
            strategy,
            list(versions),
            risk_editable=not await _has_active_instances(session, strategy.id),
            owner_username=await _owner_username(session, strategy.owner_id),
        )


async def delete_strategy(
    strategy_id: str,
    *,
    owner_id: int | None = None,
    is_admin: bool = True,
    actor_name: str = "system",
) -> dict[str, Any]:
    """C14：显式检查实例/进行中回测后删除策略与版本（禁止依赖 ORM 级联删实例）。

    策略删除要求实例数为 0；R-22 起只有 PENDING/RUNNING 回测阻塞删除，
    COMPLETED/SUCCEEDED/FAILED/CANCELLED 等历史回测不阻塞——回测报告已保存
    策略名与参数快照，删除策略不影响历史报告可读性。
    ``strategy_logs`` 只按 ``instance_id`` 关联，因此新日志已在实例删除时清理，
    历史孤儿日志无策略归属、保留不动。
    """
    async with database.session() as session:
        strategy = await _get_strategy_row(session, strategy_id, for_update=True)
        _ensure_access(strategy.owner_id, owner_id, is_admin)
        has_instance = (
            await session.execute(
                select(StrategyInstance.instance_id)
                .where(StrategyInstance.strategy_pk == strategy.id)
                .limit(1)
            )
        ).first()
        if has_instance is not None:
            raise StrategyContractError(
                409,
                "STRATEGY_HAS_INSTANCES",
                "该策略仍有实例，请先删除全部实例",
                strategy_id=strategy_id,
            )
        has_active_backtest = (
            await session.execute(
                select(BacktestRun.id)
                .where(
                    BacktestRun.strategy_id == strategy.strategy_id,
                    BacktestRun.status.in_(("PENDING", "RUNNING")),
                )
                .limit(1)
            )
        ).first()
        if has_active_backtest is not None:
            raise StrategyContractError(
                409,
                "STRATEGY_IN_BACKTEST",
                "该策略仍有进行中的回测，请等待完成或取消后再删除",
                strategy_id=strategy_id,
            )
        session.add(
            AuditLog(
                action="strategy.delete",
                actor=actor_name,
                detail={"strategy_id": strategy_id},
            )
        )
        # 实例已确认为 0；版本随策略显式删除（不依赖实例级联）。
        await session.delete(strategy)
        return {"ok": True}
