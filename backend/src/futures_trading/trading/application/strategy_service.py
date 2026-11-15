"""策略库/版本/实例服务 + 运行日志。

M4-B 范围：策略代码托管、不可变版本、参数 schema、单实例启停状态。
运行由 strategy_supervisor/runner 消费 active instance；API 不执行用户代码。
"""

from __future__ import annotations

import copy
import logging
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, cast

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ...common.errors import ValidationError
from ...strategy_sdk import code_hash, validate_strategy_code
from ..infrastructure.persistence.database import database
from ..infrastructure.persistence.models import (
    AuditLog,
    BacktestRun,
    Order,
    RiskEvent,
    Strategy,
    StrategyInstance,
    StrategyLog,
    StrategyVersion,
    Trade,
    TradeAccount,
    WebUser,
)
from . import default_strategies
from .account_environment import effective_environment, environment_warning
from .margin_risk import (
    RiskConfigError,
    describe_risk,
    freeze_risk_limits,
    parse_risk_config,
)
from .pending_signal_service import (
    CANCEL_INSTANCE_STOPPED,
    DRAINING_STATUS,
    cancel_pending_for_instance_in_session,
)
from .projections import project_trades
from .quota_service import (
    ensure_instance_create,
    ensure_instance_start,
    ensure_strategy_create,
    ensure_version_create,
    lock_user_quota,
)

ACTIVE_STATUSES = ("STARTING", "RECOVERING", "RUNNING")
# W-MA-D：在线实例集合 = 正常活动 + 账号切换后的 DRAINING（仍消费减仓/保护）。
# 配额/“运行中”统计仍只用 ACTIVE_STATUSES（DRAINING 不占新 live 配额，Q3）。
ONLINE_STATUSES = (*ACTIVE_STATUSES, DRAINING_STATUS)
NO_ACTIVE_ACCOUNT_MESSAGE = "请先创建并激活交易账号"
# F-102：双击/网络重试的重复提交窗口。窗口内同内容的创建请求返回已有
# 结果，不产生第二条策略/版本/实例；超过窗口仍允许用户有意创建同配置对象。
DUPLICATE_SUBMIT_WINDOW_SECONDS = 10
# B7 / R-22：seed 副本的版本 changelog 标记；seed 副本不占用 F-102 新建重复窗口
# （否则「常用策略」默认名/默认代码会命中刚刚 seed 的副本并错误返回旧参数）。
SEED_COPY_CHANGELOG = "默认模板副本"
logger = logging.getLogger(__name__)

# R-10：``params.risk`` 由后端保留（§8.2.2）。策略代码/前端 schema 不得定义该键；
# 保存时覆盖并审计，避免用户 schema 与风控校验口径漂移。
RISK_PARAMS_SCHEMA: dict[str, Any] = {
    "risk": {
        "type": "object",
        "title": "保证金风控（系统保留）",
        "description": "由后端校验并随实例启动冻结；键缺失用默认，null 关闭该上限。",
        "properties": {
            "max_symbol_margin_pct": {
                "type": "string",
                "title": "单品种保证金占比上限",
                "default": "0.30",
            },
            "max_total_margin_pct": {
                "type": "string",
                "title": "策略总保证金占比上限",
                "default": "0.90",
            },
        },
    }
}


class StrategyContractError(ValidationError):
    """策略/版本/实例契约错误（C10–C15）：路由映射为统一 ``{code,message,context}``。"""

    def __init__(
        self, status_code: int, code: str, message: str, **context: object
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.context = dict(context)


def _reserve_risk_schema(
    params_schema: dict[str, Any] | None,
) -> tuple[dict[str, Any], bool]:
    """覆盖 ``params_schema.risk`` 为只读保留 schema；返回 (schema, 是否覆盖用户定义)。"""
    schema = dict(params_schema or {})
    existing = schema.get("risk")
    overridden = "risk" in schema and existing != RISK_PARAMS_SCHEMA["risk"]
    schema["risk"] = copy.deepcopy(RISK_PARAMS_SCHEMA["risk"])
    return schema, overridden


def _validate_schema_labels(params_schema: dict[str, Any]) -> None:
    """B7 / R-24 C03：新建策略的每个 schema 字段必须有非空 label 或 title。

    ``risk`` 是系统保留键，前端不渲染、也不要求用户填写显示名。
    """
    missing = [
        str(key)
        for key, field in params_schema.items()
        if key != "risk"
        and (
            not isinstance(field, dict)
            or not str(field.get("label") or field.get("title") or "").strip()
        )
    ]
    if missing:
        raise StrategyContractError(
            422,
            "PARAM_SCHEMA_LABEL_REQUIRED",
            "参数定义缺少显示名称（label/title）",
            fields=missing,
        )


def _param_type(field: dict[str, Any]) -> str:
    """归一化 schema 字段类型（与前端 ``normalizeParamType`` 保持一致）。"""
    raw = str(field.get("type") or "").strip().lower()
    if raw in {"int", "integer", "long"}:
        return "int"
    if raw in {"float", "number", "double", "decimal"}:
        return "float"
    if raw in {"bool", "boolean"}:
        return "bool"
    if raw in {"enum", "select", "choice", "options"}:
        return "enum"
    if raw:
        return "string"
    default = field.get("default", field.get("value"))
    if isinstance(default, bool):
        return "bool"
    if isinstance(default, int):
        return "int"
    if isinstance(default, float):
        return "float"
    return "string"


def _enum_token(value: Any) -> str:
    """枚举值比较口径：布尔转小写字符串，其余 ``str``（前端 Select 会把布尔转字符串）。"""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _enum_values(field: dict[str, Any]) -> set[str]:
    """收集 schema 枚举可选值；兼容 ``options``/``enum``/``choices`` 三种写法。"""
    raw = field.get("options")
    if raw is None:
        raw = field.get("enum")
    if raw is None:
        raw = field.get("choices")
    values: set[str] = set()
    if isinstance(raw, dict):
        # 前端 ``normalizeParamOptions`` 对 `{key: label}` 取 key 作为值。
        values.update(_enum_token(key) for key in raw)
    elif isinstance(raw, (list, tuple)):
        for item in raw:
            if isinstance(item, dict):
                option = item.get("value", item.get("key"))
                if option is not None:
                    values.add(_enum_token(option))
            elif item is not None:
                values.add(_enum_token(item))
    return values


def _param_bound(field: dict[str, Any], primary: str, alias: str) -> Any:
    value = field.get(primary)
    return field.get(alias) if value is None else value


def _param_value_error(field: dict[str, Any], value: Any) -> str | None:
    """按模板 schema 校验单个参数值；返回中文原因，``None`` = 通过。"""
    kind = _param_type(field)
    if kind == "int":
        if isinstance(value, bool) or not isinstance(value, int):
            return "必须是整数"
    elif kind == "float":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return "必须是数字"
    elif kind == "bool":
        if not isinstance(value, bool):
            return "必须是开/关"
    elif kind == "enum":
        options = _enum_values(field)
        if not options:
            return "枚举未定义可选值"
        if _enum_token(value) not in options:
            return "取值不在可选范围"
    elif not isinstance(value, str):
        return "必须是文本"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        minimum = _param_bound(field, "min", "minimum")
        maximum = _param_bound(field, "max", "maximum")
        if (
            isinstance(minimum, (int, float))
            and not isinstance(minimum, bool)
            and value < minimum
        ):
            return f"不能小于 {minimum}"
        if (
            isinstance(maximum, (int, float))
            and not isinstance(maximum, bool)
            and value > maximum
        ):
            return f"不能大于 {maximum}"
    return None


def _merge_template_params(
    template: default_strategies.StrategyTemplate,
    params: dict[str, Any] | None,
) -> dict[str, Any]:
    """模板默认参数 + 表单参数，并按模板 schema 校验。

    - 拒绝模板 schema 外的键（``risk`` 为系统保留例外，交由 ``parse_risk_config``）；
    - 缺失字段回落 schema ``default``；无默认且 ``required`` 的字段必须由用户提交；
    - 校验 ``type``（int/float/bool/enum/string）、``min``/``max``；
    - 任一非法抛 422，策略与版本都不落库。
    """
    merged = {**template.default_params, **dict(params or {})}
    schema = template.params_schema
    allowed = set(schema) | {"risk"}
    unknown = sorted(str(key) for key in merged if key not in allowed)
    if unknown:
        raise StrategyContractError(
            422,
            "PARAM_UNKNOWN_KEY",
            "参数包含模板未定义的键",
            fields=unknown,
        )
    for key, field in schema.items():
        if key not in merged and isinstance(field, dict) and "default" in field:
            merged[key] = field["default"]
    invalid: dict[str, str] = {}
    for key, field in schema.items():
        if not isinstance(field, dict):
            continue
        if key not in merged:
            if field.get("required") is True:
                invalid[key] = "缺少必填参数"
            continue
        reason = _param_value_error(field, merged[key])
        if reason is not None:
            invalid[key] = reason
    if invalid:
        raise StrategyContractError(
            422,
            "PARAM_INVALID",
            "参数值不符合模板定义",
            fields=sorted(invalid),
            reasons=invalid,
            template_key=template.key,
        )
    return merged

# F-87：权限撤销留痕（audit_log.action / risk_events.rule 共用的风险规则名）。
PERMISSION_REVOKED_RULE = "PERMISSION_REVOKED"
PERMISSION_USER_DISABLED = "用户已被管理员禁用"
PERMISSION_LIVE_DISABLED = "实盘权限已关闭"
PERMISSION_OWNER_MISSING = "实例缺少有效归属用户"
PERMISSION_USER_DELETED = "用户已被删除"
# B-014：手动单目标账号环境缺失/UNKNOWN/非法，按 LIVE 处理且实盘权限关闭。
PERMISSION_ACCOUNT_ENV_UNKNOWN = "账号环境未知，已按实盘处理且实盘权限已关闭"


def _require_str(value: object, name: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise ValidationError(f"{name} 不能为空")
    return text


def parse_subscriptions(raw: list[Any]) -> list[dict[str, str]]:
    """支持 [{"symbol":"rb","interval":"15m"}] 或 ["rb@15m"]。"""
    out: list[dict[str, str]] = []
    for item in raw:
        if isinstance(item, str):
            try:
                symbol, interval = item.split("@", 1)
            except ValueError as exc:
                raise ValidationError(f"订阅格式应为 symbol@interval：{item}") from exc
        elif isinstance(item, dict):
            symbol = str(item.get("symbol", ""))
            interval = str(item.get("interval", ""))
        else:
            raise ValidationError(f"非法订阅项：{item!r}")
        symbol = _require_str(symbol, "订阅品种")
        interval = _require_str(interval, "订阅周期")
        normalized = {"symbol": symbol, "interval": interval}
        if normalized not in out:
            out.append(normalized)
    if not out:
        raise ValidationError("至少需要一个订阅")
    return out


async def create_strategy(
    *,
    name: str,
    code: str = "",
    template_key: str | None = None,
    params_schema: dict[str, Any] | None = None,
    universe: list[str] | None = None,
    params: dict[str, Any] | None = None,
    owner_id: int | None = None,
    is_admin: bool = True,
    actor_name: str = "system",
) -> dict[str, Any]:
    """创建策略 + 首版（版本 1）。

    B7 / R-24：``template_key`` 模式由服务端注入模板 code/schema/默认参数，
    前端只提交名称/品种/参数；自定义模式沿用 code + params_schema 契约。
    """
    name = _require_str(name, "策略名称")
    template_key = str(template_key or "").strip() or None
    template: default_strategies.StrategyTemplate | None = None
    source_template_key: str | None = None
    if template_key is not None:
        if str(code or "").strip():
            raise StrategyContractError(
                422,
                "TEMPLATE_CODE_CONFLICT",
                "使用模板创建时不能同时提交策略代码",
                template_key=template_key,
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
        code = template.code
        params_schema = template.params_schema
        params_dict = _merge_template_params(template, params)
        source_template_key = template.key
    else:
        code = str(code or "")
        if not code.strip():
            raise ValidationError("策略代码不能为空")
        params_dict = dict(params or {})
        _validate_schema_labels(dict(params_schema or {}))
    validate_strategy_code(code)
    # INV-R10-13：首版 params.risk 非法即拒绝，策略/版本都不落库。
    parse_risk_config(params_dict)
    schema, schema_overridden = _reserve_risk_schema(params_schema)
    strategy_id = f"stg-{uuid.uuid4().hex[:12]}"
    symbols = list(dict.fromkeys(universe or []))
    async with database.session() as session:
        # F-102：admin 虽跳过配额，也必须在同一锁内做重复提交检查，
        # 否则双击会生成两个同名同代码策略。
        if owner_id is not None:
            await lock_user_quota(session, owner_id)
        if owner_id is not None and not is_admin:
            await ensure_strategy_create(session, owner_id)
        duplicate = await _find_recent_duplicate_strategy(
            session,
            owner_id=owner_id,
            name=name,
            code=code,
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
                return _strategy_dict(
                    duplicate,
                    list(versions),
                    risk_editable=not await _has_active_instances(session, duplicate.id),
                    owner_username=await _owner_username(session, duplicate.owner_id),
                )
        if source_template_key is not None and owner_id is not None:
            # B7 / R-22：同一用户同一模板最多一份副本；seed 副本也占用该约束。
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
            code=code,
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
            code=code,
            code_hash=code_hash(code),
            params_schema=schema,
            changelog="初始版本",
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
        return _strategy_dict(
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
    """在用户创建事务内复制默认策略模板（B7 / R-22）。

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
    # 与配额/重复提交共用 per-user advisory lock；seed 不检查配额（R-22 S07）。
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
        return _strategy_brief(existing)
    if user.default_strategy_seeded_at is not None:
        # 已 seed 过但副本被用户删除：禁止 lazy seed / 重建（INV-B7-S05）。
        return None
    schema, _ = _reserve_risk_schema(template.params_schema)
    strategy = Strategy(
        strategy_id=f"stg-{uuid.uuid4().hex[:12]}",
        name=template.name,
        owner_id=owner_id,
        type="USER",
        universe=list(template.default_universe),
        code=template.code,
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
            params=dict(template.default_params),
            code=template.code,
            code_hash=code_hash(template.code),
            params_schema=schema,
            changelog=SEED_COPY_CHANGELOG,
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
    return _strategy_brief(strategy)


async def add_version(
    strategy_id: str,
    *,
    code: str,
    params_schema: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
    changelog: str = "",
    owner_id: int | None = None,
    is_admin: bool = True,
    actor_name: str = "system",
) -> dict[str, Any]:
    """新增不可变版本（只增不改），并更新策略当前代码。"""
    validate_strategy_code(code)
    # INV-R10-13：``params.risk`` 非法 422 RISK_CONFIG_INVALID，版本不落库。
    params_dict = dict(params or {})
    parse_risk_config(params_dict)
    schema, schema_overridden = _reserve_risk_schema(params_schema)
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
        if _is_duplicate_version(
            latest,
            code=code,
            params=params_dict,
            schema=schema,
            changelog=changelog,
        ):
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
            return _strategy_dict(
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
            code=code,
            code_hash=code_hash(code),
            params_schema=schema,
            changelog=changelog,
        )
        session.add(version)
        strategy.code = code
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
        return _strategy_dict(
            strategy,
            list(all_versions),
            risk_editable=not await _has_active_instances(session, strategy.id),
            owner_username=await _owner_username(session, strategy.owner_id),
        )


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
            data = _strategy_brief(row)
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
        return _strategy_dict(
            strategy,
            list(versions),
            risk_editable=not await _has_active_instances(session, strategy.id),
            owner_username=await _owner_username(session, strategy.owner_id),
        )


async def create_instance(
    strategy_id: str,
    *,
    version: int,
    subscriptions: list[Any],
    capital_slice: Decimal = Decimal("1000000"),
    params: dict[str, Any] | None = None,
    owner_id: int | None = None,
    is_admin: bool = True,
) -> dict[str, Any]:
    """创建 STOPPED 实例；启动由 start_instance 绑定账号后显式触发。

    B-016/D-16-3=A：创建时不查账号、不选模式，允许先配置后开账号；实例
    ``account_id/execution_environment/bound_at`` 均为 NULL，``mode`` 写 SIM
    legacy 占位（不参与任何判定）。
    """
    if not capital_slice.is_finite() or capital_slice <= 0:
        # NaN/Infinity 的 <= 0 比较可能为 False（NaN），必须显式 is_finite。
        raise ValidationError("资金切片必须为正且有限")
    subs = parse_subscriptions(subscriptions)
    universe = list(dict.fromkeys(item["symbol"] for item in subs))
    async with database.session() as session:
        # F-102：策略行锁串行化实例创建，避免双击在“查重 + 插入”之间各建一条。
        strategy = await _get_strategy_row(session, strategy_id, for_update=True)
        _ensure_access(strategy.owner_id, owner_id, is_admin)
        if strategy.owner_id is not None and not is_admin:
            await ensure_instance_create(
                session,
                strategy.owner_id,
                # 配额按去重品种计数：同品种多周期只占一个品种额度。
                symbols=len(universe),
            )
        strategy_version = (
            await session.execute(
                select(StrategyVersion).where(
                    StrategyVersion.strategy_pk == strategy.id,
                    StrategyVersion.version == version,
                )
            )
        ).scalar_one_or_none()
        if strategy_version is None:
            raise ValidationError(f"策略 {strategy_id} 不存在版本 {version}")
        duplicate = await _find_recent_duplicate_instance(
            session,
            owner_id=strategy.owner_id,
            strategy_pk=strategy.id,
            version=version,
            subscriptions=subs,
            capital_slice=capital_slice,
            now=datetime.now(UTC),
        )
        if duplicate is not None:
            return _instance_dict(duplicate, strategy, strategy_version, params)
        strategy.universe = list(dict.fromkeys([*strategy.universe, *universe]))
        instance = StrategyInstance(
            instance_id=f"si-{uuid.uuid4().hex[:12]}",
            owner_id=strategy.owner_id,
            strategy_pk=strategy.id,
            strategy_version_pk=strategy_version.id,
            param_version=version,
            mode="SIM",  # legacy 占位：执行环境由 start_instance 绑定账号决定。
            status="STOPPED",
            subscriptions=subs,
            state={},
            capital_slice=capital_slice,
            slice_peak=capital_slice,
            daily_pnl=Decimal("0"),
        )
        session.add(instance)
        await session.flush()
        return _instance_dict(instance, strategy, strategy_version, params)


async def list_instances(
    *, owner_id: int | None = None, is_admin: bool = True
) -> list[dict[str, Any]]:
    async with database.session() as session:
        stmt = select(StrategyInstance).order_by(StrategyInstance.created_at.desc())
        if not is_admin:
            stmt = stmt.where(StrategyInstance.owner_id == owner_id)
        rows = (await session.execute(stmt)).scalars().all()
        return [_instance_brief(row) for row in rows]


async def start_instance(
    instance_id: str,
    *,
    actor_id: int | None = None,
    actor_name: str = "system",
    is_admin: bool = True,
) -> dict[str, Any]:
    """启动并绑定实例 owner 当前 active 交易账号（B-016 唯一绑定点）。

    - 已 STARTING/RECOVERING/RUNNING 的实例重复 start 幂等返回，不改绑定；
    - 无 active 账号同步拒绝（实例保持 STOPPED，不写 STARTING），写
      ``strategy.start_rejected`` 审计；
    - 环境由 ``effective_environment(bound_account.environment)`` 推导并写快照，
      LIVE 且非管理员要求 owner ``live_enabled=true``；
    - 实盘配额按“绑定 LIVE 账号的活动实例数”在启动时校验（D-16-8）；
      F-102=A：管理员同样受 ``max_live_instances`` 限制，不允许在运行时跳过。

    F-87 / D-87-5：对 owner 行取 ``FOR SHARE``，与用户禁用/撤销的
    ``FOR UPDATE`` 串行；``web_users`` 行锁与 per-user 配额 advisory lock
    共同防止并发 start 突破配额。
    """
    async with database.session() as session:
        instance = await _get_instance_row(session, instance_id, for_update=True)
        _ensure_access(instance.owner_id, actor_id, is_admin)
        if instance.status in ACTIVE_STATUSES:
            # INV-16-3：重复 start 幂等，绑定不变；仅对升级前遗留的 NULL
            # risk_limits 做一次性补冻结，已有值不重写（INV-R10-2）。
            await ensure_risk_limits_frozen(session, instance)
            return _instance_brief(instance)
        # R-10：启动时在**同一事务**读取绑定版本的 params.risk，校验后冻结到
        # strategy_instances.risk_limits；非法/读取失败 → 实例保持 STOPPED。
        version = (
            await session.get(StrategyVersion, instance.strategy_version_pk)
            if instance.strategy_version_pk is not None
            else None
        )
        if version is None:
            # 历史实例（B-015 前创建）没有版本绑定：没有可读配置，按默认
            # 30%/90% 冻结，而不是拒绝启动（与“旧版本无 params.risk=默认”一致）。
            risk_config = parse_risk_config({})
        else:
            try:
                risk_config = parse_risk_config(version.params or {})
            except RiskConfigError as exc:
                await record_audit(
                    "strategy.start_rejected",
                    actor_name,
                    {
                        "instance_id": instance_id,
                        "owner_id": instance.owner_id,
                        "reason_code": exc.code,
                        "reason": exc.message,
                    },
                )
                raise StrategyContractError(
                    422,
                    exc.code,
                    exc.message,
                    instance_id=instance_id,
                ) from exc
        instance.risk_limits = freeze_risk_limits(
            risk_config, version=int(version.version) if version is not None else None
        )
        owner = await _lock_active_owner(session, instance.owner_id, instance_id=instance_id)
        account = await _get_active_account(session, instance.owner_id)
        if account is None:
            await record_audit(
                "strategy.start_rejected",
                actor_name,
                {
                    "instance_id": instance_id,
                    "owner_id": instance.owner_id,
                    "reason_code": "NO_ACTIVE_ACCOUNT",
                    "reason": NO_ACTIVE_ACCOUNT_MESSAGE,
                },
            )
            raise ValidationError(NO_ACTIVE_ACCOUNT_MESSAGE)
        environment = effective_environment(account.environment)
        if environment == "LIVE" and not is_admin and not bool(owner.live_enabled):
            await record_audit(
                "strategy.start_rejected",
                actor_name,
                {
                    "instance_id": instance_id,
                    "owner_id": instance.owner_id,
                    "account_id": int(account.id),
                    "reason_code": "LIVE_DISABLED",
                    "reason": PERMISSION_LIVE_DISABLED,
                    "environment": environment,
                },
            )
            raise ValidationError("实盘权限已关闭，不能启动绑定实盘账号的实例；请联系管理员")
        if instance.owner_id is not None:
            try:
                await ensure_instance_start(
                    session, instance.owner_id, environment=environment
                )
            except ValidationError as exc:
                await record_audit(
                    "strategy.start_rejected",
                    actor_name,
                    {
                        "instance_id": instance_id,
                        "owner_id": instance.owner_id,
                        "account_id": int(account.id),
                        "reason_code": "QUOTA_EXCEEDED",
                        "reason": str(exc),
                        "environment": environment,
                    },
                )
                raise
        old_account_id = instance.account_id
        now = datetime.now(UTC)
        instance.account_id = int(account.id)
        instance.execution_environment = environment
        instance.bound_at = now
        instance.status = "STARTING"
        instance.last_error = None
        instance.updated_at = now
        session.add(
            AuditLog(
                action="strategy.start",
                actor=actor_name,
                detail={
                    "instance_id": instance_id,
                    "owner_id": instance.owner_id,
                    "account_id": int(account.id),
                    "environment": environment,
                    "old_account_id": old_account_id,
                    "account_environment": account.environment,
                    "environment_warning": environment_warning(
                        account.environment, account.broker_id
                    ),
                },
            )
        )
        await session.flush()
        return _instance_brief(instance)


async def _get_active_account(
    session: AsyncSession, owner_id: int | None
) -> TradeAccount | None:
    """事务内读取 owner 当前 active 账号（与 start 绑定同事务，避免竞态）。"""
    if owner_id is None:
        return None
    row = (
        await session.execute(
            select(TradeAccount)
            .where(TradeAccount.owner_id == owner_id, TradeAccount.is_active.is_(True))
            .order_by(TradeAccount.id)
            .limit(1)
        )
    ).scalars().first()
    return cast(TradeAccount | None, row)


async def ensure_risk_limits_frozen(
    session: AsyncSession, instance: StrategyInstance
) -> None:
    """risk_limits 为 NULL 时一次性冻结绑定版本（升级前 RUNNING 遗留）。

    - 只补 NULL，绝不重写已有快照（INV-R10-2）；
    - 无版本绑定的历史实例按默认 30%/90% 冻结；
    - 历史版本配置非法时不写快照，仅告警，出口后续按 R10_DATA_UNAVAILABLE
      fail-closed（不在恢复链路抛异常拖垮实例）。
    """
    if instance.risk_limits is not None:
        return
    version = (
        await session.get(StrategyVersion, instance.strategy_version_pk)
        if instance.strategy_version_pk is not None
        else None
    )
    try:
        config = parse_risk_config(version.params if version is not None else {})
    except RiskConfigError as exc:
        logger.warning(
            "实例 %s 绑定版本风控配置非法，无法补冻结: %s",
            instance.instance_id,
            exc.message,
        )
        return
    instance.risk_limits = freeze_risk_limits(
        config, version=int(version.version) if version is not None else None
    )


async def _lock_active_owner(
    session: AsyncSession, owner_id: int | None, *, instance_id: str
) -> WebUser:
    """启动前锁定并校验实例 owner（INV-87-7 fail-closed）。"""
    if owner_id is None:
        raise ValidationError(f"策略实例 {instance_id} 缺少归属用户，拒绝启动")
    owner = (
        await session.execute(
            select(WebUser).where(WebUser.id == owner_id).with_for_update(read=True)
        )
    ).scalar_one_or_none()
    if owner is None or owner.status != "active":
        raise ValidationError("用户已被管理员禁用，不能启动策略实例")
    return cast(WebUser, owner)


async def stop_instance(
    instance_id: str,
    *,
    actor_id: int | None = None,
    actor_name: str = "system",
    is_admin: bool = True,
) -> dict[str, Any]:
    """主动停止：状态与 ACTIVE PENDING 取消在同一事务内提交（INV-16-9）。"""
    async with database.session() as session:
        instance = await _get_instance_row(session, instance_id, for_update=True)
        _ensure_access(instance.owner_id, actor_id, is_admin)
        instance.status = "STOPPED"
        instance.updated_at = datetime.now(UTC)
        # F-82 A1-6c / INV-82-12 / INV-16-9：主动停止必须取消该实例 ACTIVE
        # PENDING（含 EXECUTING），否则重新 start 后旧意图会被恢复执行。
        await cancel_pending_for_instance_in_session(
            session, instance_id, reason=CANCEL_INSTANCE_STOPPED, actor=actor_name
        )
        session.add(
            AuditLog(
                action="strategy.stop",
                actor=actor_name,
                detail={"instance_id": instance_id, "source": "user"},
            )
        )
        await session.flush()
        return _instance_brief(instance)


async def delete_instance(
    instance_id: str,
    *,
    actor_id: int | None = None,
    actor_name: str = "system",
    is_admin: bool = True,
) -> dict[str, Any]:
    """F-53：删除已停止实例；运行中实例必须先停止。

    ``strategy_logs`` 只有 ``instance_id`` 字符串列、没有外键（见 models），
    因此不能依赖 DB 级联：在同一事务内按 ``instance_id`` 显式删除日志。
    历史订单/成交/信号/风险事件是账本与审计，不随实例删除。
    """
    async with database.session() as session:
        instance = await _get_instance_row(session, instance_id, for_update=True)
        _ensure_access(instance.owner_id, actor_id, is_admin)
        if instance.status in ONLINE_STATUSES:
            raise StrategyContractError(
                409,
                "INSTANCE_RUNNING",
                "实例运行中（含 DRAINING），请先停止再删除",
                instance_id=instance_id,
                status=instance.status,
            )
        deleted_logs = int(
            (
                await session.execute(
                    select(func.count(StrategyLog.id)).where(
                        StrategyLog.instance_id == instance_id
                    )
                )
            ).scalar_one()
        )
        await session.execute(
            delete(StrategyLog).where(StrategyLog.instance_id == instance_id)
        )
        session.add(
            AuditLog(
                action="strategy.instance.delete",
                actor=actor_name,
                detail={
                    "instance_id": instance_id,
                    "owner_id": instance.owner_id,
                    "strategy_pk": instance.strategy_pk,
                    "param_version": instance.param_version,
                    "deleted_logs": deleted_logs,
                },
            )
        )
        await session.delete(instance)
        await session.flush()
        return {"ok": True}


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
        return _strategy_dict(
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


async def delete_strategy(
    strategy_id: str,
    *,
    owner_id: int | None = None,
    is_admin: bool = True,
    actor_name: str = "system",
) -> dict[str, Any]:
    """C14：显式检查实例/进行中回测后删除策略与版本（禁止依赖 ORM 级联删实例）。

    策略删除要求实例数为 0；B7 / R-22 起只有 PENDING/RUNNING 回测阻塞删除，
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


async def _run_strategy_instances(
    strategy_id: str,
    *,
    start: bool,
    actor_id: int | None,
    actor_name: str,
    is_admin: bool,
) -> dict[str, Any]:
    """C15：对该策略全部实例复用实例级 start/stop，返回成功/失败明细。"""
    async with database.session() as session:
        strategy = await _get_strategy_row(session, strategy_id)
        _ensure_access(strategy.owner_id, actor_id, is_admin)
        instance_ids = list(
            (
                await session.execute(
                    select(StrategyInstance.instance_id)
                    .where(StrategyInstance.strategy_pk == strategy.id)
                    .order_by(StrategyInstance.created_at)
                )
            )
            .scalars()
            .all()
        )
    if not instance_ids:
        raise StrategyContractError(
            409, "NO_INSTANCE", "该策略没有实例", strategy_id=strategy_id
        )
    results: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    for instance_id in instance_ids:
        try:
            brief = (
                await start_instance(
                    instance_id,
                    actor_id=actor_id,
                    actor_name=actor_name,
                    is_admin=is_admin,
                )
                if start
                else await stop_instance(
                    instance_id,
                    actor_id=actor_id,
                    actor_name=actor_name,
                    is_admin=is_admin,
                )
            )
            results.append(
                {"instance_id": instance_id, "status": brief["status"]}
            )
        except ValidationError as exc:
            failed.append(
                {
                    "instance_id": instance_id,
                    "code": (
                        getattr(exc, "code", None)
                        or (
                            "INSTANCE_START_FAILED"
                            if start
                            else "INSTANCE_STOP_FAILED"
                        )
                    ),
                    "message": str(exc),
                }
            )
    await record_audit(
        "strategy.start_all" if start else "strategy.stop_all",
        actor_name,
        {
            "strategy_id": strategy_id,
            "requested": len(instance_ids),
            "ok": len(results),
            "failed": [item["instance_id"] for item in failed],
        },
    )
    return {"results": results, "failed": failed}


async def start_strategy_instances(
    strategy_id: str,
    *,
    actor_id: int | None = None,
    actor_name: str = "system",
    is_admin: bool = True,
) -> dict[str, Any]:
    return await _run_strategy_instances(
        strategy_id,
        start=True,
        actor_id=actor_id,
        actor_name=actor_name,
        is_admin=is_admin,
    )


async def stop_strategy_instances(
    strategy_id: str,
    *,
    actor_id: int | None = None,
    actor_name: str = "system",
    is_admin: bool = True,
) -> dict[str, Any]:
    return await _run_strategy_instances(
        strategy_id,
        start=False,
        actor_id=actor_id,
        actor_name=actor_name,
        is_admin=is_admin,
    )


async def stop_instances_by_owner(
    owner_id: int | None,
    *,
    reason: str,
    last_error: str,
    live_only: bool = False,
    actor: str = "system",
    session: AsyncSession | None = None,
) -> list[str]:
    """F-87 权限撤销的唯一写点：按 owner 批量停止活动实例。

    - ``owner_id=None`` 只停 owner 缺失的实例（INV-87-7 fail-closed）；
    - ``live_only=True`` 只停 LIVE（关闭 live_enabled，D-87-2）；
    - 幂等：只处理在线实例（STARTING/RECOVERING/RUNNING/DRAINING），已 STOPPED
      不重复写审计；DRAINING 同样必须在权限撤销时停止并取消 PENDING；
    - ``session`` 传入时复用调用方事务（用户更新与停实例原子提交）；
    - 审计/风险事件写入失败不回滚停止结果（INV-87-5），只告警。
    """
    if session is not None:
        return await _stop_instances_by_owner(
            session,
            owner_id,
            reason=reason,
            last_error=last_error,
            live_only=live_only,
            actor=actor,
        )
    async with database.session() as own_session:
        return await _stop_instances_by_owner(
            own_session,
            owner_id,
            reason=reason,
            last_error=last_error,
            live_only=live_only,
            actor=actor,
        )


async def _stop_instances_by_owner(
    session: AsyncSession,
    owner_id: int | None,
    *,
    reason: str,
    last_error: str,
    live_only: bool,
    actor: str,
) -> list[str]:
    owner_filter = (
        StrategyInstance.owner_id.is_(None)
        if owner_id is None
        else StrategyInstance.owner_id == owner_id
    )
    stmt = select(StrategyInstance).where(
        owner_filter, StrategyInstance.status.in_(ONLINE_STATUSES)
    )
    rows = list((await session.execute(stmt.with_for_update())).scalars().all())
    if live_only:
        # B-016：按绑定账号 effective_environment 判定；无绑定/账号缺失按
        # LIVE fail-closed。行锁已覆盖同 owner 全部活动实例，避免 join 锁歧义。
        envs: dict[int, str | None] = {}
        account_ids = {int(row.account_id) for row in rows if row.account_id is not None}
        if account_ids:
            env_rows = (
                await session.execute(
                    select(TradeAccount.id, TradeAccount.environment).where(
                        TradeAccount.id.in_(account_ids)
                    )
                )
            ).all()
            envs = {int(account_id): environment for account_id, environment in env_rows}
        rows = [
            row
            for row in rows
            if effective_environment(envs.get(int(row.account_id)) if row.account_id else None)
            == "LIVE"
        ]
    if not rows:
        return []

    now = datetime.now(UTC)
    instance_ids = [row.instance_id for row in rows]
    for row in rows:
        row.status = "STOPPED"
        row.last_error = last_error
        row.updated_at = now
    await session.flush()

    # INV-16-9：停止必须取消 ACTIVE PENDING。单实例失败用 savepoint 隔离，
    # 不得回滚“已停止”这一安全结果（INV-87-5）。
    for instance_id in instance_ids:
        try:
            async with session.begin_nested():
                await cancel_pending_for_instance_in_session(
                    session,
                    instance_id,
                    reason=reason,
                    actor=actor,
                )
        except Exception as exc:  # noqa: BLE001 - 停止已生效，PENDING 交巡检兜底
            logger.error("停止实例 %s 后取消 PENDING 失败（巡检兜底）：%s", instance_id, exc)

    detail = {
        "target_user_id": owner_id,
        "instance_ids": instance_ids,
        "reason": reason,
        "actor": actor,
    }
    # 审计失败不得回滚“已停止”这一安全结果：放进 savepoint 单独提交。
    try:
        async with session.begin_nested():
            session.add(
                AuditLog(
                    action="strategy.permission_revoked",
                    actor=actor,
                    detail=dict(detail),
                )
            )
            for instance_id in instance_ids:
                session.add(
                    RiskEvent(
                        rule=PERMISSION_REVOKED_RULE,
                        severity="P0",
                        instance_id=instance_id,
                        detail=dict(detail),
                    )
                )
    except Exception as exc:  # noqa: BLE001 - INV-87-5：审计失败不回滚停止
        logger.error(
            "权限撤销审计写入失败（实例已停止）owner=%s instances=%s: %s",
            owner_id,
            instance_ids,
            exc,
        )
    return instance_ids


async def list_permission_revoked_owners() -> list[dict[str, Any]]:
    """F-87 supervisor 巡检：单条 JOIN 查出权限已不合规的活动实例。

    返回按 owner 去重的 ``{owner_id, reason, live_only}``：
    - owner 缺失/用户不存在 → 全停；
    - 用户 disabled → 全停（含 SIM/LIVE，D-87-1）；
    - 用户 active 但绑定 LIVE（或无绑定/账号缺失，fail-closed）
      ``live_enabled=false`` → 只停 LIVE（D-87-2 / INV-16-5）。
    """
    async with database.session() as session:
        rows = (
            await session.execute(
                select(
                    StrategyInstance.owner_id,
                    TradeAccount.environment.label("account_environment"),
                    WebUser.status.label("user_status"),
                    WebUser.live_enabled.label("live_enabled"),
                )
                .outerjoin(WebUser, WebUser.id == StrategyInstance.owner_id)
                .outerjoin(
                    TradeAccount, TradeAccount.id == StrategyInstance.account_id
                )
                .where(StrategyInstance.status.in_(ONLINE_STATUSES))
            )
        ).all()

    grouped: dict[int | None, dict[str, Any]] = {}
    for row in rows:
        owner_id = row.owner_id
        if owner_id is None or row.user_status is None:
            grouped[owner_id] = {
                "owner_id": owner_id,
                "reason": PERMISSION_OWNER_MISSING,
                "live_only": False,
            }
            continue
        if str(row.user_status) != "active":
            grouped[owner_id] = {
                "owner_id": owner_id,
                "reason": PERMISSION_USER_DISABLED,
                "live_only": False,
            }
            continue
        if (
            effective_environment(row.account_environment) == "LIVE"
            and not bool(row.live_enabled)
        ):
            grouped.setdefault(
                owner_id,
                {
                    "owner_id": owner_id,
                    "reason": PERMISSION_LIVE_DISABLED,
                    "live_only": True,
                },
            )
    return list(grouped.values())



async def get_active_instances() -> list[dict[str, Any]]:
    """supervisor 启动/巡检时取全部在线实例（含 DRAINING）。

    DRAINING 必须被 supervisor 加载，才能继续消费已落库 CLOSE PENDING 与保护单。
    """
    async with database.session() as session:
        instances = (
            (
                await session.execute(
                    select(StrategyInstance)
                    .where(StrategyInstance.status.in_(ONLINE_STATUSES))
                    .order_by(StrategyInstance.updated_at.desc())
                )
            )
            .scalars()
            .all()
        )
        result: list[dict[str, Any]] = []
        for instance in instances:
            strategy = await session.get(Strategy, instance.strategy_pk)
            version = (
                await session.get(StrategyVersion, instance.strategy_version_pk)
                if instance.strategy_version_pk
                else None
            )
            if strategy is None:
                continue
            result.append(_instance_dict(instance, strategy, version, None))
        return result


async def get_active_instance() -> dict[str, Any] | None:
    """兼容旧调用：返回一个活动实例（新 supervisor 用 get_active_instances）。"""
    rows = await get_active_instances()
    return rows[0] if rows else None


async def load_runtime_payload(
    instance_id: str, *, account_id: int | None = None
) -> dict[str, Any] | None:
    """supervisor 启动/恢复所需完整快照：代码、参数、订阅、持仓、state。

    ``account_id`` 非空时只恢复该账号的成交/持仓，避免多账号实例把 A/B
    仓位混在一起；为空仅用于历史/异常的无绑定账号实例（不会执行 PENDING）。
    """
    async with database.session() as session:
        instance = (
            await session.execute(
                select(StrategyInstance).where(StrategyInstance.instance_id == instance_id)
            )
        ).scalar_one_or_none()
        if instance is None:
            return None
        strategy = await session.get(Strategy, instance.strategy_pk)
        version = (
            await session.get(StrategyVersion, instance.strategy_version_pk)
            if instance.strategy_version_pk
            else None
        )
        if strategy is None:
            return None
        trade_stmt = (
            select(Trade, Order)
            .join(Order, Trade.order_pk == Order.id)
            .where(Order.instance_id == instance_id)
            .order_by(Trade.ts)
        )
        if account_id is not None:
            trade_stmt = trade_stmt.where(Order.account_id == account_id)
        rows = (await session.execute(trade_stmt)).all()
        trade_dicts: list[dict[str, object]] = [
            {
                "instance_id": order.instance_id,
                "contract": order.contract,
                "symbol": order.symbol,
                "direction": order.direction,
                "offset": order.offset,
                "quantity": str(trade.quantity),
                "price": str(trade.price),
                "ts": trade.ts.isoformat(),
            }
            for trade, order in rows
        ]
        projection = project_trades(trade_dicts)
        positions = [
            {
                "contract": position.contract,
                "symbol": position.symbol,
                "direction": position.direction,
                "quantity": str(position.quantity),
                "avg_price": str(position.avg_price),
                "today_quantity": str(position.today_quantity),
                "yesterday_quantity": str(position.yesterday_quantity),
            }
            for position in projection.positions
            if position.instance_id == instance_id and position.quantity > 0
        ]
        data = _instance_dict(instance, strategy, version, None)
        data["positions"] = positions
        data["runtime_account_id"] = account_id
        return data


async def owner_exists(owner_id: int) -> bool:
    """C10：admin 指定 ``owner_id`` 时校验存在性（不存在 404，不泄露资源）。"""
    async with database.session() as session:
        row = (
            await session.execute(
                select(WebUser.id).where(WebUser.id == owner_id)
            )
        ).first()
        return row is not None


async def record_audit(action: str, actor: str, detail: dict[str, Any]) -> None:
    """事故/人工干预审计（append-only）。"""
    async with database.session() as session:
        session.add(AuditLog(action=action, actor=actor, detail=dict(detail)))


async def record_risk_event(
    rule: str,
    severity: str,
    instance_id: str | None,
    detail: dict[str, Any],
) -> None:
    """写策略运行期风险事件（append-only，P0 隔离事件等）。"""
    async with database.session() as session:
        session.add(
            RiskEvent(
                rule=rule,
                severity=severity,
                instance_id=instance_id,
                detail=dict(detail),
            )
        )


async def get_instance_status(instance_id: str) -> str | None:
    async with database.session() as session:
        instance = (
            await session.execute(
                select(StrategyInstance).where(StrategyInstance.instance_id == instance_id)
            )
        ).scalar_one_or_none()
        return instance.status if instance else None


async def save_state(
    instance_id: str,
    state: dict[str, Any],
    last_bar_ts: datetime | None = None,
    daily_pnl: Decimal | None = None,
) -> None:
    async with database.session() as session:
        instance = await _get_instance_row(session, instance_id)
        instance.state = dict(state)
        instance.last_bar_ts = last_bar_ts or instance.last_bar_ts
        if daily_pnl is not None:
            instance.daily_pnl = daily_pnl
        instance.updated_at = datetime.now(UTC)


async def heartbeat(instance_id: str) -> None:
    async with database.session() as session:
        instance = await _get_instance_row(session, instance_id)
        instance.last_heartbeat_at = datetime.now(UTC)


async def set_instance_status(instance_id: str, status: str, error: str | None = None) -> None:
    async with database.session() as session:
        instance = await _get_instance_row(session, instance_id)
        instance.status = status
        instance.last_error = error
        instance.updated_at = datetime.now(UTC)
        # R-10：进程升级后恢复/首次进入 RUNNING 时补冻结 NULL 快照；
        # 已有值不重写（升级前已 RUNNING 的实例必须能正常继续开仓）。
        if status.upper() == "RUNNING":
            await ensure_risk_limits_frozen(session, instance)
        # F-82 A1-6c / INV-82-12 / INV-16-9：任何 STOPPED 终态（账号切换/
        # 无激活账号/日切歧义）统一取消 ACTIVE PENDING；RECOVERING 不取消
        # （崩溃恢复保留意图）。
        if status.upper() == "STOPPED":
            await cancel_pending_for_instance_in_session(
                session, instance_id, reason=CANCEL_INSTANCE_STOPPED, actor="system"
            )


async def log_message(
    instance_id: str,
    message: str,
    level: str = "INFO",
    ts: datetime | None = None,
) -> None:
    async with database.session() as session:
        session.add(
            StrategyLog(
                instance_id=instance_id,
                level=level.upper(),
                message=message,
                ts=ts or datetime.now(UTC),
            )
        )


async def list_logs(
    instance_id: str,
    limit: int = 100,
    *,
    owner_id: int | None = None,
    is_admin: bool = True,
) -> list[dict[str, Any]]:
    async with database.session() as session:
        instance = await _get_instance_row(session, instance_id)
        _ensure_access(instance.owner_id, owner_id, is_admin)
        rows = (
            (
                await session.execute(
                    select(StrategyLog)
                    .where(StrategyLog.instance_id == instance_id)
                    .order_by(StrategyLog.ts.desc())
                    .limit(limit)
                )
            )
            .scalars()
            .all()
        )
        return [
            {
                "ts": row.ts.isoformat(),
                "level": row.level,
                "message": row.message,
            }
            for row in rows
        ]


async def _find_recent_duplicate_strategy(
    session: AsyncSession,
    *,
    owner_id: int | None,
    name: str,
    code: str,
    now: datetime,
) -> Strategy | None:
    """F-102：窗口内同 owner + 同名 + 同代码的策略视为重复提交。"""
    cutoff = now - timedelta(seconds=DUPLICATE_SUBMIT_WINDOW_SECONDS)
    stmt = select(Strategy).where(
        Strategy.name == name,
        Strategy.code == code,
        Strategy.created_at >= cutoff,
    )
    stmt = (
        stmt.where(Strategy.owner_id.is_(None))
        if owner_id is None
        else stmt.where(Strategy.owner_id == owner_id)
    )
    row = (
        await session.execute(stmt.order_by(Strategy.created_at.desc()).limit(1))
    ).scalars().first()
    return cast(Strategy | None, row)


def _is_duplicate_version(
    latest: StrategyVersion | None,
    *,
    code: str,
    params: dict[str, Any],
    schema: dict[str, Any],
    changelog: str,
) -> bool:
    """F-102：窗口内最新版本内容完全一致 → 双击/重试，不新增版本。

    changelog 也必须一致：同代码不同说明是用户有意追加的版本，不属于重复提交。
    """
    if latest is None:
        return False
    cutoff = datetime.now(UTC) - timedelta(seconds=DUPLICATE_SUBMIT_WINDOW_SECONDS)
    created_at = latest.created_at
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=UTC)
    return (
        created_at >= cutoff
        and latest.code_hash == code_hash(code)
        and latest.params == params
        and (latest.params_schema or {}) == schema
        and (latest.changelog or "") == changelog
    )


async def _find_recent_duplicate_instance(
    session: AsyncSession,
    *,
    owner_id: int | None,
    strategy_pk: int,
    version: int,
    subscriptions: list[dict[str, str]],
    capital_slice: Decimal,
    now: datetime,
) -> StrategyInstance | None:
    """F-102：窗口内同 owner/策略/版本/订阅/资金切片的 STOPPED 实例即重复。"""
    cutoff = now - timedelta(seconds=DUPLICATE_SUBMIT_WINDOW_SECONDS)
    stmt = select(StrategyInstance).where(
        StrategyInstance.strategy_pk == strategy_pk,
        StrategyInstance.param_version == version,
        StrategyInstance.subscriptions == subscriptions,
        StrategyInstance.capital_slice == capital_slice,
        StrategyInstance.status == "STOPPED",
        StrategyInstance.created_at >= cutoff,
    )
    stmt = (
        stmt.where(StrategyInstance.owner_id.is_(None))
        if owner_id is None
        else stmt.where(StrategyInstance.owner_id == owner_id)
    )
    row = (
        await session.execute(
            stmt.order_by(StrategyInstance.created_at.desc()).limit(1)
        )
    ).scalars().first()
    return cast(StrategyInstance | None, row)


async def _get_strategy_row(
    session: Any, strategy_id: str, *, for_update: bool = False
) -> Strategy:
    stmt = select(Strategy).where(Strategy.strategy_id == strategy_id)
    if for_update:
        stmt = stmt.with_for_update()
    row = (await session.execute(stmt)).scalar_one_or_none()
    if row is None:
        raise ValidationError(f"策略 {strategy_id} 不存在")
    return cast(Strategy, row)


async def _get_instance_row(
    session: Any, instance_id: str, *, for_update: bool = False
) -> StrategyInstance:
    stmt = select(StrategyInstance).where(
        StrategyInstance.instance_id == instance_id
    )
    if for_update:
        stmt = stmt.with_for_update()
    row = (await session.execute(stmt)).scalar_one_or_none()
    if row is None:
        raise ValidationError(f"策略实例 {instance_id} 不存在")
    return cast(StrategyInstance, row)


def _ensure_access(owner_id: int | None, user_id: int | None, is_admin: bool) -> None:
    if is_admin:
        return
    if owner_id is None or owner_id != user_id:
        raise ValidationError("无权访问该策略资源")


async def _has_active_instances(session: AsyncSession, strategy_pk: int) -> bool:
    """C11：任一实例活动 → 风控配置只读（risk_editable=false）。"""
    row = (
        await session.execute(
            select(StrategyInstance.id)
            .where(
                StrategyInstance.strategy_pk == strategy_pk,
                StrategyInstance.status.in_(ACTIVE_STATUSES),
            )
            .limit(1)
        )
    ).first()
    return row is not None


def _instance_summary(statuses: list[str]) -> dict[str, Any]:
    """C10/C15：实例聚合状态（任一 ACTIVE=running；全 STOPPED=stopped；否则 mixed）。"""
    total = len(statuses)
    running = sum(1 for status in statuses if status in ACTIVE_STATUSES)
    if running:
        state = "running"
    elif total == 0 or all(status == "STOPPED" for status in statuses):
        state = "stopped"
    else:
        state = "mixed"
    return {
        "total": total,
        "running": running,
        "mixed": 0 < running < total,
        "status": state,
    }


async def _owner_username(
    session: AsyncSession, owner_id: int | None
) -> str | None:
    """C10/C11：策略归属用户名；owner 为空/用户不存在返回 None（不崩）。"""
    if owner_id is None:
        return None
    username = (
        await session.execute(
            select(WebUser.username).where(WebUser.id == owner_id)
        )
    ).scalar_one_or_none()
    return str(username) if username is not None else None


async def _owner_usernames(
    session: AsyncSession, owner_ids: list[int | None]
) -> dict[int, str]:
    """批量取归属用户名，避免列表 N+1；查不到的用户不在结果中。"""
    ids = {int(owner_id) for owner_id in owner_ids if owner_id is not None}
    if not ids:
        return {}
    rows = (
        await session.execute(
            select(WebUser.id, WebUser.username).where(WebUser.id.in_(ids))
        )
    ).all()
    return {int(user_id): str(username) for user_id, username in rows}


async def _instance_summaries(
    session: AsyncSession, strategy_pks: list[int]
) -> dict[int, dict[str, Any]]:
    if not strategy_pks:
        return {}
    rows = (
        await session.execute(
            select(StrategyInstance.strategy_pk, StrategyInstance.status).where(
                StrategyInstance.strategy_pk.in_(strategy_pks)
            )
        )
    ).all()
    grouped: dict[int, list[str]] = {}
    for strategy_pk, status in rows:
        grouped.setdefault(int(strategy_pk), []).append(str(status))
    return {
        strategy_pk: _instance_summary(statuses)
        for strategy_pk, statuses in grouped.items()
    }


async def _strategy_updated_at(
    session: AsyncSession, strategy_pks: list[int]
) -> dict[int, datetime]:
    """C10 ``updated_at``：以最新版本创建时间派生（Strategy 无该列，不新增 migration）。"""
    if not strategy_pks:
        return {}
    rows = (
        await session.execute(
            select(
                StrategyVersion.strategy_pk,
                func.max(StrategyVersion.created_at),
            )
            .where(StrategyVersion.strategy_pk.in_(strategy_pks))
            .group_by(StrategyVersion.strategy_pk)
        )
    ).all()
    return {
        int(strategy_pk): updated_at
        for strategy_pk, updated_at in rows
        if updated_at is not None
    }


def _fmt_decimal(value: Decimal) -> str:
    return format(Decimal(value).normalize(), "f")


def _strategy_brief(row: Strategy) -> dict[str, Any]:
    return {
        "id": row.id,
        "strategy_id": row.strategy_id,
        # C10/C11：admin 需要确认策略归属；username 由调用方批量/单条查询补充。
        "owner_id": row.owner_id,
        "name": row.name,
        "type": row.type,
        "universe": row.universe,
        "status": row.status,
        "source_template_key": row.source_template_key,
        "created_at": row.created_at.isoformat(),
    }


def _strategy_dict(
    row: Strategy,
    versions: list[StrategyVersion],
    *,
    risk_editable: bool = True,
    owner_username: str | None = None,
) -> dict[str, Any]:
    data = _strategy_brief(row)
    data["owner_username"] = owner_username
    # C1-0 的默认版本指针；C19 未显式指定版本时据此回测。
    data["current_version"] = row.current_version
    # C11：顶层 code/params_schema 必须与 current_version 对应（切换/删除/新增后同步）。
    current = next(
        (version for version in versions if version.version == row.current_version),
        None,
    )
    data["code"] = (current.code if current else row.code) or ""
    data["params_schema"] = (
        current.params_schema if current else row.params_schema
    ) or {}
    # §8.2：生效值 = 当前版本 params.risk 合并默认；running 实例存在时只读。
    risk_limits, risk_source = describe_risk(current.params if current else None)
    data["risk_limits"] = risk_limits
    data["risk_source"] = risk_source
    data["risk_editable"] = risk_editable
    data["versions"] = [
        {
            "version": version.version,
            "params": version.params,
            "code": version.code or "",
            "code_hash": version.code_hash,
            "params_schema": version.params_schema or {},
            "changelog": version.changelog or "",
            "created_at": version.created_at.isoformat(),
        }
        for version in versions
    ]
    return data


def _instance_brief(row: StrategyInstance) -> dict[str, Any]:
    return {
        "instance_id": row.instance_id,
        "owner_id": row.owner_id,
        "strategy_pk": row.strategy_pk,
        "strategy_version_pk": row.strategy_version_pk,
        "param_version": row.param_version,
        "mode": row.mode,  # legacy：仅展示，不参与执行/权限判定。
        "account_id": row.account_id,
        "execution_environment": row.execution_environment,
        "bound_at": row.bound_at.isoformat() if row.bound_at else None,
        "status": row.status,
        "subscriptions": row.subscriptions,
        "capital_slice": _fmt_decimal(row.capital_slice),
        "slice_peak": _fmt_decimal(row.slice_peak),
        "daily_pnl": _fmt_decimal(row.daily_pnl),
        "state": row.state,
        # §8.2.7：实例冻结的 R-10 配置（只读；NULL = 从未启动）。
        "risk_limits": row.risk_limits,
        "last_bar_ts": row.last_bar_ts.isoformat() if row.last_bar_ts else None,
        "last_heartbeat_at": row.last_heartbeat_at.isoformat() if row.last_heartbeat_at else None,
        "last_error": row.last_error,
        "created_at": row.created_at.isoformat(),
        "updated_at": row.updated_at.isoformat(),
    }


def _instance_dict(
    row: StrategyInstance,
    strategy: Strategy,
    version: StrategyVersion | None,
    params: dict[str, Any] | None,
) -> dict[str, Any]:
    data = _instance_brief(row)
    data["strategy_id"] = strategy.strategy_id
    data["strategy_name"] = strategy.name or strategy.strategy_id
    data["code"] = (version.code if version else strategy.code) or ""
    data["params"] = dict(params or (version.params if version else {}))
    data["params_schema"] = (version.params_schema if version else strategy.params_schema) or {}
    return data


__all__ = [
    "ACTIVE_STATUSES",
    "ONLINE_STATUSES",
    "RISK_PARAMS_SCHEMA",
    "PERMISSION_ACCOUNT_ENV_UNKNOWN",
    "PERMISSION_LIVE_DISABLED",
    "PERMISSION_OWNER_MISSING",
    "PERMISSION_REVOKED_RULE",
    "PERMISSION_USER_DELETED",
    "PERMISSION_USER_DISABLED",
    "StrategyContractError",
    "add_version",
    "create_instance",
    "create_strategy",
    "delete_strategy",
    "ensure_risk_limits_frozen",
    "delete_version",
    "get_active_instance",
    "get_active_instances",
    "get_instance_status",
    "get_strategy",
    "heartbeat",
    "list_instances",
    "list_logs",
    "list_permission_revoked_owners",
    "list_strategies",
    "load_runtime_payload",
    "log_message",
    "owner_exists",
    "parse_subscriptions",
    "record_audit",
    "record_risk_event",
    "save_state",
    "seed_default_strategy",
    "set_instance_status",
    "start_instance",
    "start_strategy_instances",
    "stop_instance",
    "stop_strategy_instances",
    "switch_current_version",
    "stop_instances_by_owner",
]
