"""策略版本：新增不可变版本、切换当前版本与删除版本。

版本只增不改；新增前做契约/风控校验与 dry-run，写库时对策略行加锁串行化，
并在重复提交窗口内复用最近版本。
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import func, select

from ...common.settings import settings
from ...strategy_sdk import code_hash, validate_strategy_code
from ..infrastructure.persistence.database import database
from ..infrastructure.persistence.models import (
    AuditLog,
    BacktestRun,
    Strategy,
    StrategyInstance,
    StrategyVersion,
)
from .margin_risk import parse_risk_config
from .quota_service import ensure_version_create
from .strategy_contract_prepare import (
    PreparedContract,
    normalize_strategy_mode,
    prepare_contract,
)
from .strategy_contract_schema import StrategyContractError, reserve_risk_schema
from .strategy_dry_run_gate import ensure_prepared_dry_run
from .strategy_dto import strategy_dict
from .strategy_instance_query import (
    _ensure_access,
    _get_strategy_row,
    _has_active_instances,
    _is_duplicate_contract_version,
    _is_duplicate_version,
    _owner_username,
)


async def _latest_code_entrypoints(strategy_id: str) -> dict[str, str] | None:
    """读取策略最近一个 CODE 版本的入口映射（新版复用，缺失返回 None）。

    只读、无鉴权：调用方随后在写事务内做 ``_ensure_access``；本函数只用于
    “未显式提交 entrypoints 时复用上一版”，不返回策略内容。
    """
    async with database.session() as session:
        row = (
            await session.execute(
                select(StrategyVersion.code_entrypoints)
                .join(Strategy, Strategy.id == StrategyVersion.strategy_pk)
                .where(
                    Strategy.strategy_id == strategy_id,
                    StrategyVersion.kind == "CODE",
                    StrategyVersion.code_entrypoints.is_not(None),
                )
                .order_by(StrategyVersion.version.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
    if not isinstance(row, dict) or not row:
        return None
    return {str(key): str(value) for key, value in row.items()}


async def add_version(
    strategy_id: str,
    *,
    code: str | dict[str, Any] = "",
    params_schema: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
    changelog: str = "",
    mode: str | None = None,
    plan: dict[str, Any] | None = None,
    ir: dict[str, Any] | None = None,
    source_code: str | None = None,
    entrypoints: list[str] | dict[str, Any] | None = None,
    owner_id: int | None = None,
    is_admin: bool = True,
    actor_name: str = "system",
) -> dict[str, Any]:
    """新增不可变版本（只增不改），并更新策略当前代码。

    B8-D：``mode=IR|CODE`` 必须先通过 PLAN + 执行快照校验；新契约版本必须
    带 PLAN 才落库。未传 mode 且无 PLAN/IR：保留旧 LEGACY 路径（B8-E 退役）。
    """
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
        contract_mode = "CODE" if ir is None and (source or isinstance(code, dict)) else "IR"
    if contract_mode == "CODE" and entrypoints is None:
        # 新版复用上一版入口映射：前端只改代码/参数时不得因缺 entrypoints 失败，
        # 也不得按类声明顺序猜；无历史映射则保持 None，由契约校验 fail-closed。
        entrypoints = await _latest_code_entrypoints(strategy_id)

    prepared: PreparedContract | None = None
    if contract_mode in ("IR", "CODE"):
        prepared = prepare_contract(
            kind=contract_mode,
            plan=plan,
            ir=ir,
            source_code=source,
            entrypoints=entrypoints,
            params_schema=params_schema,
            params=params,
        )

    if prepared is None:
        if not source.strip():
            raise StrategyContractError(
                422, "CODE_INVALID", "策略代码不能为空", path="/code"
            )
        validate_strategy_code(source)
        # INV-R10-13：``params.risk`` 非法 422 RISK_CONFIG_INVALID，版本不落库。
        params_dict = dict(params or {})
        parse_risk_config(params_dict)
        schema, schema_overridden = reserve_risk_schema(params_schema)
        version_code: str | None = source
        version_code_hash: str | None = code_hash(source)
    else:
        params_dict = prepared.params
        parse_risk_config(params_dict)
        schema, schema_overridden = reserve_risk_schema(prepared.params_schema)
        version_code = prepared.code
        version_code_hash = prepared.code_hash
    # 批次2/INV-B2-07：加版本写库前真实 dry-run；失败版本不落库，事务外执行。
    if prepared is not None:
        await ensure_prepared_dry_run(
            prepared, initial_capital=settings.initial_capital
        )
    async with database.session() as session:
        # F-102：同一策略的版本追加用行锁串行化；并发双击时后到请求
        # 能看到先到请求已提交的最新版本，命中下面的重复窗口后直接复用。
        strategy = await _get_strategy_row(session, strategy_id, for_update=True)
        _ensure_access(strategy.owner_id, owner_id, is_admin)
        if strategy.owner_id is not None and not is_admin:
            await ensure_version_create(session, strategy.owner_id, strategy.id)
        latest = (
            (
                await session.execute(
                    select(StrategyVersion)
                    .where(StrategyVersion.strategy_pk == strategy.id)
                    .order_by(StrategyVersion.version.desc())
                    .limit(1)
                )
            )
            .scalars()
            .one_or_none()
        )
        duplicate_version = (
            _is_duplicate_contract_version(
                latest,
                contract=prepared,
                params=params_dict,
                schema=schema,
                changelog=changelog,
            )
            if prepared is not None
            else _is_duplicate_version(
                latest,
                code=source,
                params=params_dict,
                schema=schema,
                changelog=changelog,
            )
        )
        if duplicate_version:
            all_versions = (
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
                list(all_versions),
                risk_editable=not await _has_active_instances(session, strategy.id),
                owner_username=await _owner_username(session, strategy.owner_id),
            )
        next_version = (latest.version + 1) if latest else 1
        version = StrategyVersion(
            strategy_pk=strategy.id,
            version=next_version,
            params=params_dict,
            code=version_code,
            code_hash=version_code_hash,
            params_schema=schema,
            changelog=changelog,
            kind=(prepared.kind if prepared is not None else "LEGACY"),
            plan=(prepared.plan if prepared is not None else None),
            plan_schema_version=(
                prepared.plan_schema_version if prepared is not None else None
            ),
            plan_hash=(prepared.plan_hash if prepared is not None else None),
            ir=(prepared.ir if prepared is not None else None),
            ir_schema_version=(
                prepared.ir_schema_version if prepared is not None else None
            ),
            compiled_hash=(
                prepared.compiled_hash if prepared is not None else None
            ),
            preset_ref=(prepared.preset_ref if prepared is not None else None),
            code_entrypoints=(
                prepared.code_entrypoints if prepared is not None else None
            ),
        )
        session.add(version)
        strategy.code = version_code or ""
        strategy.params_schema = schema
        # 维持既有语义：add_version 已把顶层 code/params_schema 更新为最新版本，
        # 当前版本指针同步跟随；C2 的显式切换端点/UI 不在本批范围。
        strategy.current_version = next_version
        strategy.status = "READY"
        if schema_overridden:
            session.add(
                AuditLog(
                    action="strategy.risk_schema_reserved",
                    actor=actor_name,
                    detail={"strategy_id": strategy_id, "version": next_version},
                )
            )
        await session.flush()
        all_versions = (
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
            list(all_versions),
            risk_editable=not await _has_active_instances(session, strategy.id),
            owner_username=await _owner_username(session, strategy.owner_id),
        )


async def switch_current_version(
    strategy_id: str,
    *,
    version: int,
    owner_id: int | None = None,
    is_admin: bool = True,
    actor_name: str = "system",
) -> dict[str, Any]:
    """C12：切换默认版本指针；运行中实例必须先停止（D-B1-10）。

    只影响新建实例/详情默认版本，不改变运行实例已绑版本。
    """
    async with database.session() as session:
        strategy = await _get_strategy_row(
            session, strategy_id, for_update=True
        )
        _ensure_access(strategy.owner_id, owner_id, is_admin)
        target = (
            await session.execute(
                select(StrategyVersion).where(
                    StrategyVersion.strategy_pk == strategy.id,
                    StrategyVersion.version == version,
                )
            )
        ).scalar_one_or_none()
        if target is None:
            raise StrategyContractError(
                422,
                "VERSION_NOT_FOUND",
                f"策略 {strategy_id} 不存在版本 {version}",
                strategy_id=strategy_id,
                version=version,
            )
        if await _has_active_instances(session, strategy.id):
            raise StrategyContractError(
                409,
                "INSTANCE_RUNNING",
                "该策略存在运行中实例，请先停止实例再切换版本",
                strategy_id=strategy_id,
                version=version,
            )
        strategy.current_version = version
        # C11：顶层 code/params_schema 必须与 current_version 保持一致。
        strategy.code = target.code
        strategy.params_schema = target.params_schema
        session.add(
            AuditLog(
                action="strategy.version.switch",
                actor=actor_name,
                detail={"strategy_id": strategy_id, "version": version},
            )
        )
        await session.flush()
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
            risk_editable=True,
            owner_username=await _owner_username(session, strategy.owner_id),
        )


async def delete_version(
    strategy_id: str,
    *,
    version: int,
    owner_id: int | None = None,
    is_admin: bool = True,
    actor_name: str = "system",
) -> dict[str, Any]:
    """C13：删除未被引用的版本；不级联实例/回测。

    ``strategy_logs`` 按实例而非版本关联，删除版本不改动日志。
    """
    async with database.session() as session:
        strategy = await _get_strategy_row(session, strategy_id, for_update=True)
        _ensure_access(strategy.owner_id, owner_id, is_admin)
        target = (
            await session.execute(
                select(StrategyVersion).where(
                    StrategyVersion.strategy_pk == strategy.id,
                    StrategyVersion.version == version,
                )
            )
        ).scalar_one_or_none()
        if target is None:
            raise StrategyContractError(
                404,
                "VERSION_NOT_FOUND",
                f"策略 {strategy_id} 不存在版本 {version}",
                strategy_id=strategy_id,
                version=version,
            )
        # 最后一个版本优先：删除后策略将没有任何版本，先切换也无意义。
        total = int(
            (
                await session.execute(
                    select(func.count(StrategyVersion.id)).where(
                        StrategyVersion.strategy_pk == strategy.id
                    )
                )
            ).scalar_one()
        )
        if total <= 1:
            raise StrategyContractError(
                409,
                "LAST_VERSION",
                "不能删除策略的最后一个版本",
                strategy_id=strategy_id,
                version=version,
            )
        in_use = (
            await session.execute(
                select(StrategyInstance.instance_id)
                .where(StrategyInstance.strategy_version_pk == target.id)
                .limit(1)
            )
        ).first()
        if in_use is not None:
            raise StrategyContractError(
                409,
                "VERSION_IN_USE",
                "该版本已被策略实例引用，不能删除",
                strategy_id=strategy_id,
                version=version,
            )
        in_backtest = (
            await session.execute(
                select(BacktestRun.id)
                .where(
                    BacktestRun.strategy_id == strategy.strategy_id,
                    BacktestRun.param_version == version,
                )
                .limit(1)
            )
        ).first()
        if in_backtest is not None:
            raise StrategyContractError(
                409,
                "VERSION_IN_BACKTEST",
                "该版本已被回测记录引用，不能删除",
                strategy_id=strategy_id,
                version=version,
            )
        if strategy.current_version == version:
            raise StrategyContractError(
                409,
                "VERSION_IS_CURRENT",
                "该版本是当前默认版本，请先切换到其他版本再删除",
                strategy_id=strategy_id,
                version=version,
            )
        await session.delete(target)
        session.add(
            AuditLog(
                action="strategy.version.delete",
                actor=actor_name,
                detail={"strategy_id": strategy_id, "version": version},
            )
        )
        return {"ok": True}
