"""交易账号服务（M3-e1）：CRUD + 连接测试 + 激活账号解析。

- 凭证 Fernet 加密落库（common.crypto）；列表/查询**永不返回明文**
- 连接测试：起一次性 td worker（lifetime 短），等 READY（认证→登录→
  结算单确认全过）即成功——与生产 CtpTradeGateway 同代码路径
- 激活账号唯一（设激活即原子撤销其他）
- B-014：``environment`` 显式三态（LIVE/SIM/UNKNOWN）；创建/变更写
  ``account.environment_changed`` 审计，视图返回只读 effective/warning。
- B3.5：账号写操作成功/拒绝均审计（``account.updated`` / ``deleted`` /
  ``tested`` / ``write_denied``），detail 只含归属/作用域/字段名，不含凭证。
- 认证开关：``auth_required`` 默认 true（SimNow 等看穿式认证柜台），
  false（NSight 等）时允许 AppID/AuthCode 为空；开关不影响连接链，CTP
  仍走 ReqAuthenticate 并发送实际值（空值即空串），不按 BrokerID 猜测。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ...common.account_environment import normalize_environment
from ...common.crypto import decrypt, encrypt
from ...common.errors import ValidationError
from ...common.settings import settings
from ...common.types import ZERO
from ..infrastructure.ctp.ctp_session_profile import (
    DEFAULT_PROFILE,
    parse_ctp_session_profile,
)
from ..infrastructure.ctp.field_limits import validate_ctp_config, validate_ctp_fields
from ..infrastructure.persistence.database import database
from ..infrastructure.persistence.models import (
    AuditLog,
    Order,
    ProtectiveOrder,
    StrategyInstance,
    StrategyOrderIntent,
    Trade,
    TradeAccount,
    WebUser,
)
from ..infrastructure.trading_sessions import in_trading_window
from .account_environment import effective_environment, environment_warning
from .account_runtime import (
    AccountRuntimeRegistry,
    AccountRuntimeSnapshot,
)
from .account_write_scope import (
    GLOBAL_SCOPE_ADMIN_ONLY,
    AccountWriteScopeError,
    WriteScope,
)
from .broker_snapshot import read_broker_position_snapshot, snapshot_is_fresh
from .projections import project_account_trades
from .strategy_intent_service import (
    CANCEL_ACCOUNT_INACTIVE,
    CANCEL_INSTANCE_STOPPED,
    INTENT_ACTIVE_STATUSES,
    cancel_intents_for_account_in_session,
    cancel_intents_for_instance_in_session,
    cancel_open_intents_for_account,
)
from .strategy_service import ACTIVE_STATUSES, DRAINING_STATUS

logger = logging.getLogger(__name__)

# 受控切换把旧实例转 DRAINING：不再产生新 OPEN，继续消费已落库减仓意图。
SWITCH_DRAINING_MESSAGE = "交易账号切换，实例转为 DRAINING，仅继续执行已落库减仓意图"
ACCOUNT_DELETED_STOPPED_MESSAGE = "交易账号已删除，实例已停止"
ACTIVE_ORDER_STATUSES = ("PENDING", "SUBMITTED", "PARTIAL")


class AccountEnvironmentLockedError(Exception):
    """账号仍有绑定实例（任何状态），禁止管理员纠正环境。"""

    def __init__(self, account_id: int, instance_count: int) -> None:
        self.account_id = account_id
        self.instance_count = instance_count
        super().__init__(
            f"账号 {account_id} 仍被 {instance_count} 个策略实例绑定（含已停止实例），"
            "请先解绑/删除实例后再纠正环境"
        )


class ActiveInstancesRunningError(Exception):
    """有活动策略实例时默认拒绝切换账号（INV-16-8）。"""

    def __init__(self, instance_ids: Sequence[str]) -> None:
        self.instance_ids = list(instance_ids)
        super().__init__(
            f"有 {len(self.instance_ids)} 个策略实例正在运行，请先停止后再切换交易账号"
        )


class AccountCapacityError(Exception):
    """切换后行情会话数将超过 ``md_max_accounts``（服务端复核，fail-closed）。"""

    def __init__(self, projected: int, max_accounts: int) -> None:
        self.projected = int(projected)
        self.max_accounts = int(max_accounts)
        super().__init__(
            f"切换后需保留 {self.projected} 个行情会话，超过上限 {self.max_accounts}；"
            "请先处理旧账号敞口或调整容量配置"
        )


class AccountRuntimeUnavailableError(Exception):
    """运行态判定不可用，无法安全确认 retained 会话数（禁止放行切换）。"""

    def __init__(self) -> None:
        super().__init__("账号运行态判定不可用，无法确认切换后的会话容量；请稍后重试")

# 连接测试等待上限（秒）——与 CtpTradeGateway._drain_until_ready 一致
_TEST_TIMEOUT = 25
_TEST_LIFETIME = 40  # worker 存活上限（兜底自杀）
_RETRY_DELAY = 60  # SIGSEGV 后等会话释放再重试（秒）——柜台侧会话注销约 1-2 分钟
_PROBE_COOLDOWN = 60  # 两次探测之间的最小间隔（CTP 会话释放窗口，柜台侧 1-2 分钟）
_LAST_PROBE_END = 0.0  # 上次探测结束时刻（进程内节流）
_AUDIT_MSG_LIMIT = 200  # 连接测试审计只留结果摘要，避免细节膨胀/夹带凭证


@asynccontextmanager
async def _session() -> AsyncIterator[Any]:
    async with database.session() as session:
        yield session


def _to_view(row: TradeAccount) -> dict[str, Any]:
    """行 → 前端视图（脱敏：无任何密文字段；附只读环境判定）。"""
    return {
        "id": row.id,
        "owner_id": row.owner_id,
        "name": row.name,
        "broker_id": row.broker_id,
        "environment": normalize_environment(row.environment),
        "effective_environment": effective_environment(row.environment),
        "environment_warning": environment_warning(row.environment, row.broker_id),
        "ctp_session_profile": row.ctp_session_profile or DEFAULT_PROFILE.value,
        "user_id": row.user_id,
        "app_id": row.app_id or "",
        "auth_required": _auth_required_of(row),
        "md_front": row.md_front,
        "trade_front": row.trade_front,
        "is_active": row.is_active,
        "has_auth_code": bool(row.encrypted_auth_code),
        "last_test_ok": row.last_test_ok,
        "last_test_at": row.last_test_at.isoformat() if row.last_test_at else None,
        "last_test_msg": row.last_test_msg,
        "created_at": row.created_at.isoformat(),
    }


def _account_config(
    row: TradeAccount,
    *,
    is_active: bool,
    retained_reasons: Sequence[str],
) -> dict[str, Any]:
    """账号行 → 网关配置（已解密；凭证只存在于内存，不写日志）。"""
    return {
        "account_id": row.id,
        "owner_id": row.owner_id,
        # F80-B：行情读端按账号环境选源（LIVE 只读 CTP），必须随账号
        # 配置一起下发，禁止调用方自行推断环境。
        "environment": normalize_environment(row.environment),
        "ctp_session_profile": (row.ctp_session_profile or DEFAULT_PROFILE.value),
        "user_id": row.user_id,
        "broker_id": row.broker_id,
        "password": decrypt(row.encrypted_password),
        "app_id": row.app_id or "",
        "auth_code": decrypt(row.encrypted_auth_code) if row.encrypted_auth_code else "",
        "md_front": row.md_front,
        "trade_front": row.trade_front,
        # W-MA-B：网关据此决定会话是否可接新单；retained 会话不关闭。
        "is_active": bool(is_active),
        "retained_reasons": list(retained_reasons),
    }


def _scope_actor(scope: WriteScope | None, fallback: str = "system") -> str:
    """WriteScope → 审计 actor（``role:id``，用户名变更不影响归因）。

    B3.5：新增/收紧的账号写审计统一用稳定 actor；``scope=None`` 仅出现在
    进程内部调用（如创建账号后的自动激活），沿用调用方传入的 fallback。
    """
    if scope is None or scope.actor_id is None:
        return fallback
    return f"{scope.actor_role or 'unknown'}:{scope.actor_id}"


def _write_scope_audit_fields(
    scope: WriteScope | None, *, target_owner_id: int | None
) -> dict[str, Any]:
    """审计 detail 的写作用域字段（B3-C：scope/actor/跨 owner 标记）。"""
    actor_id = scope.actor_id if scope is not None else None
    return {
        "scope_mode": scope.mode if scope is not None else "system",
        "view_owner_id": scope.view_owner_id if scope is not None else None,
        "actor_id": actor_id,
        "actor_role": scope.actor_role if scope is not None else "system",
        "cross_owner": bool(scope is not None and target_owner_id != actor_id),
    }


def _environment_audit_detail(
    row: TradeAccount,
    *,
    old: str | None,
    new: str,
    reason: str,
    instance_count: int = 0,
    scope: WriteScope | None = None,
) -> dict[str, Any]:
    """环境创建/变更审计 detail（INV-87-15：可追溯 actor/账号/新旧值与警告）。

    ``scope`` 只在管理员环境纠正（写接口）传入，创建路径保持原 detail。
    """
    detail: dict[str, Any] = {
        "account_id": row.id,
        "owner_id": row.owner_id,
        "old_environment": old,
        "new_environment": new,
        "effective_environment": effective_environment(new),
        "broker_id": row.broker_id,
        "environment_warning": environment_warning(new, row.broker_id),
        "instance_count": instance_count,
        "reason": reason,
    }
    if scope is not None:
        detail.update(_write_scope_audit_fields(scope, target_owner_id=row.owner_id))
    return detail


async def record_account_write_denied(
    *,
    scope: WriteScope | None,
    account_id: int,
    reason: str,
    operation: str,
    method: str | None = None,
    path: str | None = None,
) -> None:
    """记录被 owner scope 拒绝的账号写请求（``account.write_denied``）。

    路由层捕获 ``AccountWriteScopeError``/``KeyError`` 或 scope 解析失败
    （403/422）后调用；detail 只含归属/作用域、原因码与路由 method/path
    （不含 query、密码、auth_code 或请求 payload）。审计失败由调用方尽力
    处理，绝不改变原 403/404/422。
    """
    async with _session() as session:
        row = await session.get(TradeAccount, account_id)
        target_owner_id = row.owner_id if row is not None else None
        session.add(
            AuditLog(
                action="account.write_denied",
                actor=_scope_actor(scope),
                detail={
                    **_write_scope_audit_fields(
                        scope, target_owner_id=target_owner_id
                    ),
                    "account_id": account_id,
                    "owner_id": target_owner_id,
                    "target_owner_id": target_owner_id,
                    "reason": reason,
                    "operation": operation,
                    "method": method,
                    "path": path,
                },
            )
        )


def _ensure_access(row: TradeAccount, owner_id: int | None, is_admin: bool) -> None:
    """只读接口/只读预检的归属校验：admin 可看任意账号。

    写操作禁止使用本函数（admin 会直接放行），必须走 ``_ensure_write_scope``。
    """
    if is_admin:
        return
    if row.owner_id is None or row.owner_id != owner_id:
        raise KeyError(f"账号不存在: {row.id}")


def _ensure_write_scope(scope: WriteScope | None, row: TradeAccount) -> None:
    """账号写操作 owner scope 校验（B3-C）。

    ``scope=None`` 只允许进程内部系统调用（如创建账号后的自动激活），
    HTTP 写接口必须显式解析 scope 后传入；普通用户越权仍抛 ``KeyError``
    保持 404 口径。

    锁内二次复核必须用 ``session.get(..., populate_existing=True)`` 重新读取：
    ``Session.get`` 命中 identity map 时默认直接返回缓存（连 SQL 都不发），
    否则锁与复核都会落空（B3-C reviewer 一般项）。
    """
    if scope is None:
        return
    scope.ensure_can_write(row.owner_id, account_id=int(row.id))


async def _ensure_test_scope(account_id: int, *, scope: WriteScope | None) -> None:
    """连接测试的写 scope 预检：必须在冷却等待/启动 worker 之前 fail-closed。

    B3-C：test 有 worker/DB 副作用，他人账号/越权请求不应被
    ``_PROBE_COOLDOWN`` 拖住数十秒才返回 403/404，也不能先起 worker。
    探测结束写 ``last_test_*`` 前仍会再次复核（防探测期间并发转移）。
    """
    async with _session() as session:
        row = await session.get(TradeAccount, account_id)
        if row is None:
            raise KeyError(f"账号不存在: {account_id}")
        _ensure_write_scope(scope, row)


# 必填文本字段：strip 后为空一律拒绝（F-115 复审：`" "` 会写坏 CTP 配置）。
# label 只用于错误文案；错误信息绝不包含提交值本身。
# app_id 的必填性由 auth_required 决定（关闭认证的 NSight 账号允许为空），
# 因此不在通用循环里处理，见 _optional_ctp_text。
_REQUIRED_TEXT_FIELDS: dict[str, str] = {
    "name": "账号名称",
    "broker_id": "经纪商代码（broker_id）",
    "user_id": "资金账号（user_id）",
    "app_id": "应用标识（app_id）",
    "md_front": "行情前置（md_front）",
    "trade_front": "交易前置（trade_front）",
}


# DB 列长按**字符数**（PostgreSQL varchar(n)）；PATCH 曾缺这一层，
# 超长会直接触发 asyncpg DataError/500。CTP 字节上限另由 field_limits 校验。
_DB_TEXT_LIMITS: dict[str, int] = {
    "name": 64,
    "md_front": 128,
    "trade_front": 128,
}

# AppID/AuthCode 的错误文案：auth_code 不在 _REQUIRED_TEXT_FIELDS 里
# （它的必填性随账号开关变化），但错误信息仍需可读标签。
_CTP_AUTH_FIELD_LABELS: dict[str, str] = {
    "app_id": "应用标识（app_id）",
    "auth_code": "认证码（auth_code）",
}


def _auth_required_value(value: Any) -> bool:
    """解析认证开关：None 按默认 true；只接受 bool（字符串 "false" 不静默转义）。"""
    if value is None:
        return True
    if isinstance(value, bool):
        return value
    raise ValidationError("认证开关（auth_required）必须为布尔值")


def _auth_required_of(row: TradeAccount) -> bool:
    """读取账号认证开关；列值缺失/NULL 按 true fail-closed（历史行）。"""
    return True if row.auth_required is None else bool(row.auth_required)


def _optional_ctp_text(field: str, value: Any, *, required: bool, strip: bool) -> str:
    """按认证开关校验 AppID/AuthCode：required 时空值 422，否则归一为空串。

    - ``strip=True`` 用于 app_id；auth_code 不 strip（前后空格可能是值的一部分），
      但全空白在关闭认证时仍归一为空串，避免无意义空白写库/被加密。
    - 错误只含字段名，不回显提交值（凭证只走环境/加密表，AGENTS #7）。
    """
    text = "" if value is None else str(value)
    if strip:
        text = text.strip()
    if not text.strip():
        if required:
            raise ValidationError(f"{_CTP_AUTH_FIELD_LABELS[field]}不能为空")
        return ""
    return text


def _ctp_session_profile_value(value: Any) -> str:
    """CTP 服务窗口 profile 校验（F80-D）：非法值 422，不静默回落。

    只影响 CTP 行情/交易的建连窗口，不参与账号环境/权限判定；
    未提交（None/空白）按 STANDARD。
    """
    try:
        return parse_ctp_session_profile(value).value
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc


def _strip_required(field: str, value: Any) -> str:
    """strip 后必须非空、不超 DB 列长；错误只含字段名/长度，不含提交值。"""
    text = "" if value is None else str(value).strip()
    if not text:
        raise ValidationError(f"{_REQUIRED_TEXT_FIELDS[field]}不能为空")
    limit = _DB_TEXT_LIMITS.get(field)
    if limit is not None and len(text) > limit:
        raise ValidationError(
            f"{_REQUIRED_TEXT_FIELDS[field]}（{field}）超过上限："
            f"{len(text)} 字符 > {limit} 字符"
        )
    return text


async def _drain_instances_for_switch(
    session: AsyncSession,
    instances: Sequence[StrategyInstance],
    *,
    actor: str,
    target_account_id: int,
) -> list[str]:
    """受控切换：旧实例转 DRAINING，不取消 OPEN intent（W-MA-A/B 新决策）。

    - 旧实例不再产生新 OPEN 意图（DRAINING 门控由 strategy_core 消费，W-MA-D）；
    - 切换提交后仅取消旧账号未执行的 OPEN intent；
    - ``action=CLOSE`` 的减仓 intent 保留，由 DRAINING 实例继续执行；
    - 保护单/平仓/撤单不因切换取消（由 trade_gateway retained 会话承载）。
    """
    now = datetime.now(UTC)
    instance_ids: list[str] = []
    for instance in instances:
        instance.status = DRAINING_STATUS
        instance.last_error = SWITCH_DRAINING_MESSAGE
        instance.updated_at = now
        session.add(
            AuditLog(
                action="strategy.draining",
                actor=actor,
                detail={
                    "instance_id": instance.instance_id,
                    "owner_id": instance.owner_id,
                    "bound_account_id": instance.account_id,
                    "target_account_id": target_account_id,
                    "source": "account_switch",
                },
            )
        )
        instance_ids.append(instance.instance_id)
    await session.flush()
    return instance_ids


async def _ensure_switch_capacity(
    previous_account_ids: Sequence[int], target_account_id: int
) -> None:
    """切换前服务端复核 active∪retained 会话数；判定失败/超限均 fail-closed。"""
    try:
        snapshot = await AccountRuntimeRegistry().snapshot(
            force=True, assume_inactive={int(value) for value in previous_account_ids}
        )
    except Exception as exc:  # noqa: BLE001 - 判定失败不得放行切换
        raise AccountRuntimeUnavailableError() from exc
    if not snapshot.accounts_available:
        raise AccountRuntimeUnavailableError()
    projected = set(snapshot.retained_ids) | {int(target_account_id)}
    if len(projected) > settings.md_max_accounts:
        raise AccountCapacityError(len(projected), settings.md_max_accounts)


async def _count_broker_positions(account_id: int) -> tuple[bool, int]:
    """按柜台持仓快照统计持仓行数；快照不可用或行数据非法时返回 ``(False, 0)``。

    口径与 ``GET /api/trading/positions`` 的 BROKER 分支一致：快照存在且可
    解析即视为可用，只统计 ``Position > 0`` 的行（同合约多方向各计一行）。
    """
    rows_by_account, checked_at, ok, available, error = (
        await read_broker_position_snapshot([account_id])
    )
    if not available or error is not None:
        if error is not None:
            logger.warning("切换预检柜台持仓快照不可用 account=%s：%s", account_id, error)
        return False, 0
    if not ok:
        logger.warning("切换预检柜台持仓快照 ok=false account=%s：不当作 0 持仓", account_id)
        return False, 0
    if not snapshot_is_fresh(checked_at):
        logger.warning(
            "切换预检柜台持仓快照过期/时间非法 account=%s checked_at=%s",
            account_id,
            checked_at,
        )
        return False, 0
    count = 0
    for row in rows_by_account.get(account_id, []):
        try:
            quantity = Decimal(str(row.get("Position", "0") or "0"))
        except (InvalidOperation, ValueError):
            # 行数据非法时整批视为不可用，不能少计后当成“持仓数”上报。
            logger.warning(
                "切换预检柜台持仓行数量非法 account=%s contract=%s",
                account_id,
                row.get("InstrumentID"),
            )
            return False, 0
        if quantity > ZERO:
            count += 1
    return True, count


async def _count_local_positions(
    session: AsyncSession, account_id: int
) -> tuple[bool, int]:
    """按本地成交**账号级**投影统计该账号当前持仓（LOCAL 口径，柜台不可用时兜底）。"""
    try:
        async with session.begin_nested():
            rows = (
                await session.execute(
                    select(Trade, Order)
                    .join(Order, Trade.order_pk == Order.id)
                    .where(func.coalesce(Trade.account_id, Order.account_id) == account_id)
                    .order_by(Trade.ts)
                )
            ).all()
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
        count = 0
        for item in project_account_trades(trade_dicts).positions:
            if item.quantity > 0:
                count += 1
        return True, count
    except Exception as exc:  # noqa: BLE001 - 预检数据不可用不阻断切换
        logger.warning("切换预检本地持仓查询失败 account=%s：%s", account_id, exc)
        return False, 0


async def _count_account_positions(
    session: AsyncSession, account_id: int
) -> tuple[bool, int]:
    """预检持仓计数：柜台快照优先，不可用时回退本地成交投影。

    柜台口径与 ``GET /api/trading/positions?account_id=...`` 的 BROKER 一致。
    回退本地时 ``available`` 保持 False，避免把“柜台数据不可用”报成
    ``0 + available=True``（F-10 真实验收：318 柜台有 2 仓却报 0）。
    """
    broker_available, broker_count = await _count_broker_positions(account_id)
    if broker_available:
        return True, broker_count
    local_available, local_count = await _count_local_positions(session, account_id)
    if not local_available:
        return False, 0
    return False, local_count


async def _count_account_protective(
    session: AsyncSession, account_id: int
) -> tuple[bool, int]:
    """统计该账号在线保护单数（ARMED/TRIGGERED/EXECUTING）。"""
    try:
        async with session.begin_nested():
            count = (
                await session.execute(
                    select(func.count())
                    .select_from(ProtectiveOrder)
                    .where(
                        ProtectiveOrder.account_id == account_id,
                        ProtectiveOrder.status.in_(
                            ("ARMED", "TRIGGERED", "EXECUTING")
                        ),
                    )
                )
            ).scalar_one()
        return True, int(count)
    except Exception as exc:  # noqa: BLE001 - 预检数据不可用不阻断切换
        logger.warning("切换预检保护单查询失败 account=%s：%s", account_id, exc)
        return False, 0


async def _count_account_pending(
    session: AsyncSession, account_id: int
) -> tuple[bool, int]:
    """统计该账号活动 intent（PENDING/EXECUTING/UNKNOWN）。"""
    try:
        async with session.begin_nested():
            count = (
                await session.execute(
                    select(func.count())
                    .select_from(StrategyOrderIntent)
                    .where(
                        StrategyOrderIntent.account_id == account_id,
                        StrategyOrderIntent.status.in_(INTENT_ACTIVE_STATUSES),
                    )
                )
            ).scalar_one()
        return True, int(count)
    except Exception as exc:  # noqa: BLE001 - 预检数据不可用不阻断切换
        logger.warning("切换预检 intent 查询失败 account=%s：%s", account_id, exc)
        return False, 0


async def _count_account_orders(session: AsyncSession, account_id: int) -> tuple[bool, int]:
    """统计该账号活动挂单数（PENDING/SUBMITTED/PARTIAL）。"""
    try:
        async with session.begin_nested():
            count = (
                await session.execute(
                    select(func.count())
                    .select_from(Order)
                    .where(
                        Order.account_id == account_id,
                        Order.status.in_(ACTIVE_ORDER_STATUSES),
                    )
                )
            ).scalar_one()
        return True, int(count)
    except Exception as exc:  # noqa: BLE001 - 预检数据不可用不阻断切换
        logger.warning("切换预检挂单查询失败 account=%s：%s", account_id, exc)
        return False, 0


class AccountService:
    """账号 CRUD + 连接测试（worker 启动器可注入——测试用 Fake）。"""

    def __init__(self, worker_runner: Any = None) -> None:
        # worker_runner(queue, config) → None：起认证探针进程（测试注入 Fake）
        self._worker_runner = worker_runner

    # ---- CRUD ----

    async def list_accounts(
        self,
        *,
        owner_id: int | None = None,
        is_admin: bool = True,
        owner_filter: int | None = None,
    ) -> list[dict[str, Any]]:
        """账号列表（含 owner 名称）。

        ``owner_filter`` 显式按 owner 收窄（管理员默认看全部）；普通用户固定
        只看 ``owner_id`` 自己的账号。P2-01 的“管理员默认只看自己”由路由层
        传入 ``owner_filter`` 决定，不改本服务的既有全量语义。
        """
        async with _session() as session:
            stmt = (
                select(TradeAccount, WebUser.username)
                .outerjoin(WebUser, WebUser.id == TradeAccount.owner_id)
                .order_by(TradeAccount.id)
            )
            if owner_filter is not None:
                stmt = stmt.where(TradeAccount.owner_id == owner_filter)
            elif not is_admin:
                stmt = stmt.where(TradeAccount.owner_id == owner_id)
            rows = (await session.execute(stmt)).all()
        views: list[dict[str, Any]] = []
        for row, owner_name in rows:
            view = _to_view(row)
            view["owner_name"] = owner_name
            views.append(view)
        snapshot = await self._runtime_snapshot()
        for view in views:
            account_id = int(view["id"])
            if snapshot is None:
                # 判定不可用：非 active 账号按“保护中”保守展示，绝不显示为空闲。
                view["runtime_state"] = (
                    "ACTIVE" if view["is_active"] else "RETAINED"
                )
                view["retained_reasons"] = []
                view["runtime_state_available"] = False
                continue
            reasons = list(snapshot.reasons_for(account_id))
            if snapshot.is_active(account_id):
                state = "ACTIVE"
            elif snapshot.is_retained(account_id):
                state = "RETAINED"
            else:
                state = "IDLE"
            view["runtime_state"] = state
            view["retained_reasons"] = reasons
            view["runtime_state_available"] = snapshot.accounts_available
        return views

    @staticmethod
    async def get_owner_name(owner_id: int) -> str | None:
        """owner 用户名（列表筛选上下文）；用户不存在返回 None。"""
        async with _session() as session:
            row = await session.get(WebUser, int(owner_id))
        return str(row.username) if row is not None else None

    @staticmethod
    async def _runtime_snapshot() -> Any:
        """实时运行态快照；查询失败返回 None（调用方按保守口径展示）。"""
        try:
            return await AccountRuntimeRegistry().snapshot()
        except Exception as exc:  # noqa: BLE001 - 展示降级不得让列表 500
            logger.warning("账号列表运行态判定失败，按保守口径展示：%s", exc)
            return None

    async def create_account(
        self,
        payload: dict[str, Any],
        *,
        owner_id: int | None = None,
        actor: str = "system",
    ) -> dict[str, Any]:
        # F-115：CTP SWIG setter 按 UTF-8 字节限长；服务层是唯一校验口径，
        # 避免绕过 API 的调用把非法账号写库（worker 之后 TypeError 重启）。
        # 校验用实际写入值（strip 后）；auth_required=true 时 AppID/AuthCode
        # 必填，false（NSight 等）时空值归一为空串且不加密；密码不 strip
        # （前后空格可能是密码的一部分），空密码拒绝。
        auth_required = _auth_required_value(payload.get("auth_required"))
        name = _strip_required("name", payload.get("name"))
        broker_id = _strip_required("broker_id", payload.get("broker_id", "9999"))
        user_id = _strip_required("user_id", payload.get("user_id"))
        app_id_raw = payload.get("app_id")
        if app_id_raw is None and auth_required:
            # 开启认证时保留 SimNow 常用默认；关闭认证时缺省即空（不替用户填）。
            app_id_raw = "simnow_client_test"
        app_id = _optional_ctp_text(
            "app_id", app_id_raw, required=auth_required, strip=True
        )
        md_front = _strip_required("md_front", payload.get("md_front"))
        trade_front = _strip_required("trade_front", payload.get("trade_front"))
        auth_code = _optional_ctp_text(
            "auth_code", payload.get("auth_code"), required=auth_required, strip=False
        )
        password_raw = payload.get("password")
        if not isinstance(password_raw, str) or password_raw == "":
            raise ValidationError("交易密码（password）不能为空")
        password = password_raw
        validate_ctp_fields(
            {
                "broker_id": broker_id,
                "user_id": user_id,
                "app_id": app_id,
                "auth_code": auth_code,
                "password": password,
            }
        )
        row = TradeAccount(
            owner_id=owner_id,
            name=name,
            broker_id=broker_id,
            environment=normalize_environment(payload.get("environment")),
            ctp_session_profile=_ctp_session_profile_value(
                payload.get("ctp_session_profile")
            ),
            user_id=user_id,
            encrypted_password=encrypt(password),
            app_id=app_id,
            # 空值直接存空串：避免 encrypt("") 产生非空密文，导致
            # has_auth_code 误报（F-57）并让“空 = 未配置”语义失真。
            encrypted_auth_code=encrypt(auth_code) if auth_code else "",
            auth_required=auth_required,
            md_front=md_front,
            trade_front=trade_front,
        )
        async with _session() as session:
            session.add(row)
            await session.flush()
            # INV-87-15：环境字段的创建必须可追溯（省略 → UNKNOWN 也留痕）。
            session.add(
                AuditLog(
                    action="account.environment_changed",
                    actor=actor,
                    detail=_environment_audit_detail(
                        row, old=None, new=row.environment, reason="create"
                    ),
                )
            )
            await session.commit()
            await session.refresh(row)
            view = _to_view(row)
        # 每个 owner 的首个账号自动激活（省得用户手动点）。若既有活动策略实例
        # （异常/外部改库留下的无 active 半状态），自动激活会被受控切换拒绝：
        # 账号创建本身已提交，这里跳过激活并返回可读原因，不能 500 或回滚已创建行。
        view["auto_activated"] = False
        if not await self.get_active_id(owner_id=owner_id):
            try:
                await self.activate(row.id, actor=actor)
            except ActiveInstancesRunningError as exc:
                logger.warning(
                    "账号 %s 创建成功但自动激活跳过（存在活动实例 %s）：%s",
                    row.id,
                    exc.instance_ids,
                    exc,
                )
                view["is_active"] = False
                view["activation_skipped_reason"] = str(exc)
                view["active_instance_ids"] = exc.instance_ids
            else:
                view["is_active"] = True
                view["auto_activated"] = True
        return view

    async def update_account(
        self,
        account_id: int,
        payload: dict[str, Any],
        *,
        scope: WriteScope | None = None,
    ) -> dict[str, Any]:
        async with _session() as session:
            row = await session.get(TradeAccount, account_id)
            if row is None:
                raise KeyError(f"账号不存在: {account_id}")
            _ensure_write_scope(scope, row)
            # B3-C：写权限检查后必须在锁内二次复核归属，防止并发转移/删除
            # 让“检查时属于自己、写入时已属他人”的窗口放行。
            # populate_existing=True：必须是真正的 SELECT ... FOR UPDATE，
            # 不能命中 identity map 直接返回旧归属。
            row = await session.get(
                TradeAccount,
                account_id,
                with_for_update=True,
                populate_existing=True,
            )
            if row is None:
                raise KeyError(f"账号不存在: {account_id}")
            _ensure_write_scope(scope, row)
            # 用户确认：environment 不可通过普通编辑修改（owner/admin 都不行），
            # 只能走 admin-only 环境纠正接口。旧表单回显当前值属于 no-op，允许通过。
            if "environment" in payload:
                requested_environment = normalize_environment(payload["environment"])
                if requested_environment != normalize_environment(row.environment):
                    raise ValidationError(
                        "账号环境不可通过普通编辑修改；如需纠正请联系管理员使用环境纠正接口"
                    )
            # 认证开关：payload 显式提供才修改；None 不修改。历史 NULL 按 true。
            requested_auth_required = payload.get("auth_required")
            old_auth_required = _auth_required_of(row)
            auth_required = (
                _auth_required_value(requested_auth_required)
                if requested_auth_required is not None
                else old_auth_required
            )
            # F-115：PATCH 显式传入的必填文本字段 strip 后为空一律拒绝；
            # 以前 user_id="" 静默跳过、broker_id="" 却写入空串，语义不一致。
            # app_id 例外：关闭认证时允许清空，由 _optional_ctp_text 按开关校验。
            updates: dict[str, Any] = {}
            for field in _REQUIRED_TEXT_FIELDS:
                if field == "app_id":
                    continue
                if field in payload and payload[field] is not None:
                    updates[field] = _strip_required(field, payload[field])
            app_id_value = payload.get("app_id")
            if app_id_value is not None:
                updates["app_id"] = _optional_ctp_text(
                    "app_id", app_id_value, required=auth_required, strip=True
                )
            elif auth_required and not (row.app_id or "").strip():
                # 只改开关（false → true）但库里的 AppID 为空：必须补填。
                raise ValidationError("应用标识（app_id）不能为空")
            # 密码空串 = 不修改（表单未填）；auth_code 省略/None = 不修改。
            # auth_required=true 时显式空串/空白拒绝；false 时显式空串 = 清空。
            # 两者都不 strip：认证码/密码可能包含有意义的前后空格。
            password_value = payload.get("password")
            auth_code_value = payload.get("auth_code")
            pending_ctp: dict[str, Any] = {
                field: updates[field]
                for field in ("broker_id", "user_id", "app_id")
                if field in updates
            }
            if isinstance(password_value, str) and password_value != "":
                pending_ctp["password"] = password_value
            auth_code_text: str | None = None
            if auth_code_value is not None:
                auth_code_text = _optional_ctp_text(
                    "auth_code", auth_code_value, required=auth_required, strip=False
                )
                if auth_code_text:
                    pending_ctp["auth_code"] = auth_code_text
            elif auth_required:
                # 只改开关（false → true）但库里的 AuthCode 为空：必须补填。
                current_auth_code = (
                    decrypt(row.encrypted_auth_code) if row.encrypted_auth_code else ""
                )
                if not current_auth_code.strip():
                    raise ValidationError("认证码（auth_code）不能为空")
            validate_ctp_fields(pending_ctp)
            changed_fields: list[str] = []
            for field, value in updates.items():
                if getattr(row, field) != value:
                    changed_fields.append(field)
                setattr(row, field, value)
            if auth_required != old_auth_required:
                changed_fields.append("auth_required")
            row.auth_required = auth_required
            password_changed = (
                isinstance(password_value, str) and password_value != ""
            )
            if password_changed and isinstance(password_value, str):
                row.encrypted_password = encrypt(password_value)
                changed_fields.append("password")
            auth_code_changed = auth_code_text is not None
            if auth_code_text is not None:
                # 关闭认证时显式空串 = 清空；空值不加密（F-57：避免非空密文伪装已配置）。
                row.encrypted_auth_code = encrypt(auth_code_text) if auth_code_text else ""
                changed_fields.append("auth_code")
            # F80-D：profile 只影响 CTP 建连窗口；非法值 422，不静默回落。
            if payload.get("ctp_session_profile") is not None:
                new_profile = _ctp_session_profile_value(
                    payload["ctp_session_profile"]
                )
                if row.ctp_session_profile != new_profile:
                    changed_fields.append("ctp_session_profile")
                row.ctp_session_profile = new_profile
            # 配置/名称变更后上次测试结果失效——避免旧的“失败”长期挂在卡片上
            row.last_test_ok = None
            row.last_test_at = None
            row.last_test_msg = None
            row.updated_at = datetime.now(UTC)
            # B3.5：成功写与业务同事务提交；detail 只记字段名与布尔，不含值。
            session.add(
                AuditLog(
                    action="account.updated",
                    actor=_scope_actor(scope),
                    detail={
                        **_write_scope_audit_fields(
                            scope, target_owner_id=row.owner_id
                        ),
                        "account_id": account_id,
                        "owner_id": row.owner_id,
                        "changed_fields": changed_fields,
                        "password_changed": password_changed,
                        "auth_code_changed": auth_code_changed,
                    },
                )
            )
            await session.commit()
            await session.refresh(row)
            return _to_view(row)

    async def correct_environment(
        self,
        account_id: int,
        environment: str,
        *,
        scope: WriteScope,
        actor: str = "system",
    ) -> dict[str, Any]:
        """管理员纠正账号环境（owner 不可调用，普通 PATCH 也不可修改）。

        仅当账号没有任何绑定实例（``strategy_instances.account_id``，任何状态）
        时允许；有绑定返回明确错误，避免修改正在/曾经运行实例的环境快照。
        审计包含 actor/old/new/effective/broker/warning/instance_count。

        B3-C：这是写操作——普通用户 403；``owner_id`` 只读视图 403；
        跨 owner 仅 ``scope=global`` 的 admin 可写，global 不绕过“无绑定实例”。
        """
        if not scope.is_admin:
            raise AccountWriteScopeError(
                GLOBAL_SCOPE_ADMIN_ONLY, "仅管理员可纠正账号环境"
            )
        new_environment = normalize_environment(environment)
        if new_environment not in {"SIM", "LIVE"}:
            raise ValidationError("环境纠正只能选择 SIM 或 LIVE")
        async with _session() as session:
            row = await session.get(TradeAccount, account_id)
            if row is None:
                raise KeyError(f"账号不存在: {account_id}")
            _ensure_write_scope(scope, row)
            # 锁序：先 web_users（与 start_instance 的 FOR SHARE 串行），再账号行，
            # 防止“计数 0 → 并发 start 绑定 → 环境被改写”的竞态。
            if row.owner_id is not None:
                await session.execute(
                    select(WebUser).where(WebUser.id == row.owner_id).with_for_update()
                )
            row = await session.get(
                TradeAccount,
                account_id,
                with_for_update=True,
                populate_existing=True,
            )
            if row is None:
                raise KeyError(f"账号不存在: {account_id}")
            # 锁内复核：并发转移/删除后不得继续用旧归属放行。
            _ensure_write_scope(scope, row)
            instance_count = int(
                (
                    await session.execute(
                        select(func.count())
                        .select_from(StrategyInstance)
                        .where(StrategyInstance.account_id == account_id)
                    )
                ).scalar_one()
            )
            if instance_count:
                raise AccountEnvironmentLockedError(account_id, instance_count)
            old_environment = normalize_environment(row.environment)
            row.environment = new_environment
            row.last_test_ok = None
            row.last_test_at = None
            row.last_test_msg = None
            row.updated_at = datetime.now(UTC)
            session.add(
                AuditLog(
                    action="account.environment_changed",
                    actor=_scope_actor(scope, fallback=actor),
                    detail=_environment_audit_detail(
                        row,
                        old=old_environment,
                        new=new_environment,
                        reason="admin_correction",
                        instance_count=0,
                        scope=scope,
                    ),
                )
            )
            await session.commit()
            await session.refresh(row)
            return _to_view(row)

    async def delete_account(
        self, account_id: int, *, scope: WriteScope | None = None
    ) -> None:
        """删除账号（D-16-9=A）：先在同一事务内停实例/取消 PENDING，再删除。

        FK ``ON DELETE SET NULL`` 只影响历史列；运行中的实例必须在删除前
        显式 STOPPED，避免出现“实例无绑定但仍在跑”的半状态。
        B3-C：锁前/锁内两次 owner scope 校验，反悔即回滚，不产生删除副作用。
        """
        async with _session() as session:
            row = await session.get(TradeAccount, account_id)
            if row is None:
                raise KeyError(f"账号不存在: {account_id}")
            _ensure_write_scope(scope, row)
            if row.owner_id is not None:
                await session.execute(
                    select(WebUser).where(WebUser.id == row.owner_id).with_for_update()
                )
            row = await session.get(
                TradeAccount,
                account_id,
                with_for_update=True,
                populate_existing=True,
            )
            if row is None:
                return
            _ensure_write_scope(scope, row)
            # 记录该 account_id 下全部实例（不仅 ACTIVE）：删除后 FK SET NULL
            # 会清空所有绑定，审计必须覆盖每个被清空的历史归属。
            instances = list(
                (
                    await session.execute(
                        select(StrategyInstance)
                        .where(StrategyInstance.account_id == account_id)
                        .with_for_update()
                    )
                )
                .scalars()
                .all()
            )
            # DRAINING 实例同样在线（继续消费减仓意图）：删除账号必须先停止，
            # 否则 FK SET NULL 后会留下“无绑定但仍在 DRAINING”的半状态。
            active_instances = [
                instance
                for instance in instances
                if instance.status in (*ACTIVE_STATUSES, DRAINING_STATUS)
            ]
            now = datetime.now(UTC)
            for instance in active_instances:
                instance.status = "STOPPED"
                instance.last_error = ACCOUNT_DELETED_STOPPED_MESSAGE
                instance.updated_at = now
                await cancel_intents_for_instance_in_session(
                    session,
                    instance.instance_id,
                    reason=CANCEL_INSTANCE_STOPPED,
                    actor="system",
                )
                session.add(
                    AuditLog(
                        action="strategy.stop",
                        actor="system",
                        detail={
                            "instance_id": instance.instance_id,
                            "owner_id": instance.owner_id,
                            "bound_account_id": instance.account_id,
                            "deleted_account_id": account_id,
                            "source": "account_delete",
                        },
                    )
                )
            if instances:
                session.add(
                    AuditLog(
                        action="strategy.instance.account_cleared",
                        actor="system",
                        detail={
                            "account_id": account_id,
                            "owner_id": row.owner_id,
                            "instance_ids": [
                                instance.instance_id for instance in instances
                            ],
                            "active_instance_ids": [
                                instance.instance_id for instance in active_instances
                            ],
                        },
                    )
                )
            # F-82 A1-6c / INV-82-15：删除前取消该账号全部活动 intent；
            # 否则 FK SET NULL 后记录变成无账号历史行，无法再被安全执行。
            await cancel_intents_for_account_in_session(
                session, account_id, reason=CANCEL_ACCOUNT_INACTIVE, actor="system"
            )
            # B3.5：删除成功审计与业务删除同事务提交；只记 id/名称/实例清单。
            session.add(
                AuditLog(
                    action="account.deleted",
                    actor=_scope_actor(scope),
                    detail={
                        **_write_scope_audit_fields(
                            scope, target_owner_id=row.owner_id
                        ),
                        "account_id": account_id,
                        "owner_id": row.owner_id,
                        "deleted_name": row.name,
                        "instances_cleared": [
                            instance.instance_id for instance in instances
                        ],
                        "active_instances_stopped": [
                            instance.instance_id for instance in active_instances
                        ],
                    },
                )
            )
            await session.flush()
            await session.delete(row)
            await session.flush()

    async def activate(
        self,
        account_id: int,
        *,
        scope: WriteScope | None = None,
        stop_instances: bool = False,
        actor: str = "system",
    ) -> dict[str, Any]:
        """设为该 owner 的激活账号（原子撤销同 owner 其他）。

        W-MA-A/B 受控切换（覆盖 B-016 的“停实例 + 取消全部 intent”）：
        - 目标已是 active → 幂等返回，不要求停实例、不取消 intent/不广播；
        - 有活动实例且 ``stop_instances=false`` → 抛 ``ActiveInstancesRunningError``
          （路由映射 409），active 不变；
        - ``stop_instances=true`` → 同一事务内旧实例转 ``DRAINING`` + 切 active；
          提交后只取消旧账号未执行的 OPEN intent，``CLOSE`` 减仓意图与
          保护单保留（用户 2026-11-13 裁决，设计页 Q2 已同步）；
        - 任一步失败整批回滚，不自动重启实例。
        """
        draining_instance_ids: list[str] = []
        previous_account_ids: list[int] = []
        retained_previous_ids: list[int] = []
        changed = False
        async with _session() as session:
            row = await session.get(TradeAccount, account_id)
            if row is None:
                raise KeyError(f"账号不存在: {account_id}")
            _ensure_write_scope(scope, row)
            target_owner_id = row.owner_id
            # 锁序与 start_instance 一致：先 web_users，再 trade_accounts。
            if target_owner_id is not None:
                await session.execute(
                    select(WebUser)
                    .where(WebUser.id == target_owner_id)
                    .with_for_update()
                )
            row = await session.get(
                TradeAccount,
                account_id,
                with_for_update=True,
                populate_existing=True,
            )
            if row is None:  # 并发删除
                raise KeyError(f"账号不存在: {account_id}")
            # 锁后再次复核归属（防止并发转移账号绕过前置校验）。
            _ensure_write_scope(scope, row)
            if bool(row.is_active):
                view = _to_view(row)
            else:
                owner_filter = (
                    TradeAccount.owner_id.is_(None)
                    if target_owner_id is None
                    else TradeAccount.owner_id == target_owner_id
                )
                instance_filter = (
                    StrategyInstance.owner_id.is_(None)
                    if target_owner_id is None
                    else StrategyInstance.owner_id == target_owner_id
                )
                instances = list(
                    (
                        await session.execute(
                            select(StrategyInstance)
                            .where(
                                instance_filter,
                                StrategyInstance.status.in_(
                                    (*ACTIVE_STATUSES, DRAINING_STATUS)
                                ),
                            )
                            .with_for_update()
                        )
                    )
                    .scalars()
                    .all()
                )
                # 已有 DRAINING 实例不阻塞切换（不再产生新意图），保持原状态。
                active_instances = [
                    instance
                    for instance in instances
                    if instance.status in ACTIVE_STATUSES
                ]
                if active_instances and not stop_instances:
                    raise ActiveInstancesRunningError(
                        [instance.instance_id for instance in active_instances]
                    )
                if active_instances:
                    draining_instance_ids = await _drain_instances_for_switch(
                        session,
                        active_instances,
                        actor=actor,
                        target_account_id=account_id,
                    )
                previous_account_ids = [
                    int(value)
                    for value in (
                        await session.execute(
                            select(TradeAccount.id).where(
                                owner_filter,
                                TradeAccount.is_active.is_(True),
                                TradeAccount.id != account_id,
                            )
                        )
                    )
                    .scalars()
                    .all()
                ]
                # W-MA 收口：服务端复核切换后的行情会话容量（不能只靠前端预检）。
                await _ensure_switch_capacity(previous_account_ids, account_id)
                await session.execute(
                    update(TradeAccount).where(owner_filter).values(is_active=False)
                )
                row.is_active = True
                session.add(
                    AuditLog(
                        action="account.switch",
                        actor=_scope_actor(scope, fallback=actor),
                        detail={
                            "old_account_ids": previous_account_ids,
                            "new_account_id": account_id,
                            "owner_id": target_owner_id,
                            "draining_instance_ids": draining_instance_ids,
                            "stop_instances": stop_instances,
                            **_write_scope_audit_fields(
                                scope, target_owner_id=target_owner_id
                            ),
                        },
                    )
                )
                changed = True
                view = _to_view(row)
        if changed:
            # W-MA-A：切换后旧账号只取消未执行的 OPEN intent；减仓
            # intent 与保护单继续由 retained/DRAINING 通道执行。提交后失败不影响
            # 切换结果，巡检兜底。
            for previous_id in previous_account_ids:
                try:
                    await cancel_open_intents_for_account(previous_id, actor="system")
                except Exception as exc:  # noqa: BLE001 - 切换已提交，巡检兜底
                    logger.error(
                        "旧账号 %s OPEN intent 取消失败（巡检兜底）：%s", previous_id, exc
                    )
            retained_previous_ids = await self._retained_ids(previous_account_ids)
        view["changed"] = changed
        view["draining_instance_ids"] = draining_instance_ids
        view["retained_previous_ids"] = retained_previous_ids
        return view

    @staticmethod
    async def _retained_ids(account_ids: Sequence[int]) -> list[int]:
        """切换后旧账号中仍 retained 的 id（判定失败返回空，不阻断切换结果）。"""
        if not account_ids:
            return []
        try:
            snapshot = await AccountRuntimeRegistry().snapshot(force=True)
        except Exception as exc:  # noqa: BLE001 - 展示信息失败不影响切换
            logger.warning("切换后 retained 判定失败（不回滚切换）：%s", exc)
            return []
        wanted = {int(value) for value in account_ids}
        return sorted(account_id for account_id in snapshot.retained_ids if account_id in wanted)

    async def switch_preflight(
        self,
        target_account_id: int,
        *,
        owner_id: int | None = None,
        is_admin: bool = True,
    ) -> dict[str, Any]:
        """只读切换预检：活动实例 + 当前账号持仓/挂单数（D-16-5=A）。

        持仓计数优先柜台快照（与 ``GET /api/trading/positions`` 的 BROKER
        口径一致）；快照不可用时回退本地成交投影并把 ``positions_available``
        置 False。挂单计数取本地订单表。查询失败只影响对应 ``*_available``，
        不阻断切换（INV-16-8/旧数据提示）。
        """
        async with _session() as session:
            target = await session.get(TradeAccount, target_account_id)
            if target is None:
                raise KeyError(f"账号不存在: {target_account_id}")
            _ensure_access(target, owner_id, is_admin)
            target_owner_id = target.owner_id
            owner_filter = (
                TradeAccount.owner_id.is_(None)
                if target_owner_id is None
                else TradeAccount.owner_id == target_owner_id
            )
            current_account_id = (
                await session.execute(
                    select(TradeAccount.id)
                    .where(owner_filter, TradeAccount.is_active.is_(True))
                    .order_by(TradeAccount.id)
                    .limit(1)
                )
            ).scalars().first()
            instance_filter = (
                StrategyInstance.owner_id.is_(None)
                if target_owner_id is None
                else StrategyInstance.owner_id == target_owner_id
            )
            active_instances = [
                {"instance_id": instance.instance_id, "status": instance.status}
                for instance in (
                    (
                        await session.execute(
                            select(StrategyInstance)
                            .where(
                                instance_filter,
                                StrategyInstance.status.in_(
                                    (*ACTIVE_STATUSES, DRAINING_STATUS)
                                ),
                            )
                            .order_by(StrategyInstance.instance_id)
                        )
                    )
                    .scalars()
                    .all()
                )
            ]
            owner_status = (
                (
                    await session.execute(
                        select(WebUser.status).where(WebUser.id == target_owner_id)
                    )
                ).scalar_one_or_none()
                if target_owner_id is not None
                else None
            )
            current_positions_count = 0
            current_orders_count = 0
            current_protective_count = 0
            current_pending_count = 0
            positions_available = True
            orders_available = True
            protective_available = True
            pending_available = True
            if current_account_id is not None:
                account_id = int(current_account_id)
                positions_available, current_positions_count = await _count_account_positions(
                    session, account_id
                )
                orders_available, current_orders_count = await _count_account_orders(
                    session, account_id
                )
                protective_available, current_protective_count = (
                    await _count_account_protective(session, account_id)
                )
                pending_available, current_pending_count = await _count_account_pending(
                    session, account_id
                )
            current_id = int(current_account_id) if current_account_id is not None else None
            snapshot = await self._runtime_snapshot_with_assumed_inactive(current_id)
            runtime_available = bool(
                snapshot is not None and snapshot.accounts_available
            )
            if not runtime_available:
                # 判定不可用：预检按“切换后旧账号仍保留”保守展示，容量未知即阻断，
                # 绝不用“只知道 target”的低估值放行（reviewer 一般项 1）。
                retained_after_switch = current_id is not None
                retained_reasons: list[str] = []
                projected_md_sessions: int | None = None
                capacity_ok = False
                blocked_reason: str | None = "UNKNOWN"
            else:
                assert snapshot is not None
                retained_after_switch = (
                    current_id is not None and snapshot.is_retained(current_id)
                )
                retained_reasons = (
                    list(snapshot.reasons_for(current_id))
                    if current_id is not None
                    else []
                )
                projected_ids = set(snapshot.retained_ids) | {target_account_id}
                projected_md_sessions = len(projected_ids)
                capacity_ok = projected_md_sessions <= settings.md_max_accounts
                blocked_reason = None
                if not capacity_ok:
                    blocked_reason = "MD_CAPACITY"
            if str(owner_status or "").lower() == "disabled":
                blocked_reason = "OWNER_DISABLED"
            return {
                "current_account_id": current_id,
                "target_account_id": target_account_id,
                "active_instances": active_instances,
                "current_positions_count": current_positions_count,
                "current_orders_count": current_orders_count,
                "current_protective_count": current_protective_count,
                "current_pending_count": current_pending_count,
                "positions_available": positions_available,
                "orders_available": orders_available,
                "protective_available": protective_available,
                "pending_available": pending_available,
                "retained_after_switch": retained_after_switch,
                "retained_reasons": retained_reasons,
                "projected_md_sessions": projected_md_sessions,
                "capacity_ok": capacity_ok,
                "blocked_reason": blocked_reason,
            }

    @staticmethod
    async def _runtime_snapshot_with_assumed_inactive(
        account_id: int | None,
    ) -> Any:
        """预检：把当前账号按“切换后非 active”重新判定 retained。"""
        if account_id is None:
            return None
        try:
            return await AccountRuntimeRegistry().snapshot(
                force=True, assume_inactive={account_id}
            )
        except Exception as exc:  # noqa: BLE001 - 预检降级不阻断切换
            logger.warning("切换预检 retained 判定失败：%s", exc)
            return None

    async def get_active_id(self, *, owner_id: int | None = None) -> int | None:
        async with _session() as session:
            stmt = select(TradeAccount.id).where(TradeAccount.is_active.is_(True))
            if owner_id is not None:
                stmt = stmt.where(TradeAccount.owner_id == owner_id)
            row = (await session.execute(stmt.limit(1))).scalars().first()
        return int(row) if row is not None else None

    async def get_active_account(self, *, owner_id: int | None = None) -> TradeAccount | None:
        """激活账号行（调用方负责解密——勿跨会话持有 ORM 对象）。"""
        account_id = await self.get_active_id(owner_id=owner_id)
        if account_id is None:
            return None
        async with _session() as session:
            row: TradeAccount | None = await session.get(TradeAccount, account_id)
            return row

    async def active_config_dict(self, *, owner_id: int | None = None) -> dict[str, Any] | None:
        """激活账号 → CtpConfig 入参（已解密）；无激活账号返回 None。"""
        account = await self.get_active_account(owner_id=owner_id)
        if account is None:
            return None
        return {
            "broker_id": account.broker_id,
            "user_id": account.user_id,
            "password": decrypt(account.encrypted_password),
            "app_id": account.app_id or "",
            "auth_code": decrypt(account.encrypted_auth_code) if account.encrypted_auth_code else "",
            "md_front": account.md_front,
            "trade_front": account.trade_front,
        }

    async def active_configs(self) -> list[dict[str, Any]]:
        """全部激活账号 → 供行情单账号会话等调用方（active-only）。

        W-MA-C 会把 md 会话升级为 active ∪ retained；交易出口必须使用
        ``runtime_configs()``，不得用本方法关闭 retained 会话。
        """
        async with _session() as session:
            rows = (
                await session.execute(
                    select(TradeAccount)
                    .where(TradeAccount.is_active.is_(True))
                    .order_by(TradeAccount.id)
                )
            ).scalars().all()
        return [_account_config(row, is_active=True, retained_reasons=()) for row in rows]

    async def runtime_configs(self) -> list[dict[str, Any]]:
        """active ∪ retained 账号 → 供 trade_gateway 建立/保留执行会话。"""
        configs, _snapshot = await self.runtime_configs_with_state()
        return configs

    async def runtime_configs_with_state(
        self,
    ) -> tuple[list[dict[str, Any]], AccountRuntimeSnapshot]:
        """返回配置 + 同一次运行态快照（供网关识别 disabled/deleted 账号）。

        ``is_active=False`` 的会话是 retained：只允许平仓/撤单/保护/对账，禁止
        新开仓。运行态判定失败时抛错，调用方必须保留现有会话而不是当成无账号
        （INV-MA-5）。
        """
        snapshot = await AccountRuntimeRegistry().snapshot(force=True)
        if not snapshot.accounts_available:
            raise RuntimeError("账号运行态判定失败，保留现有交易会话")
        account_ids = sorted(set(snapshot.retained_ids) | set(snapshot.active_ids))
        if not account_ids:
            return [], snapshot
        async with _session() as session:
            rows = (
                await session.execute(
                    select(TradeAccount)
                    .where(TradeAccount.id.in_(account_ids))
                    .order_by(TradeAccount.id)
                )
            ).scalars().all()
        return (
            [
                _account_config(
                    row,
                    is_active=int(row.id) in snapshot.active_ids,
                    retained_reasons=snapshot.reasons_for(int(row.id)),
                )
                for row in rows
            ],
            snapshot,
        )

    # ---- 连接测试 ----

    async def test_connection(
        self, account_id: int, *, scope: WriteScope | None = None
    ) -> dict[str, Any]:
        """起一次性 td worker 验证凭证（READY=认证+登录+结算单确认全过）。

        与生产同代码路径（run_ctp_worker mode="td"）——测试通过的账号
        就是能交易的账号。结果落库（last_test_ok/at/msg）。

        偶发 SIGSEGV(-11)：上一个 CTP 会话未完全释放就起新 worker 会撞
        （密集重试必然遇到）——等一会儿重试一次再下结论，避免把时序问题
        误报成"凭证错误"。

        B3-C：test 有 worker/DB 副作用，归为写操作；探测期间账号可能被
        并发转移/删除，写 ``last_test_*`` 前必须再次复核 scope（失败即不落库）。
        scope 预检必须先于冷却等待：越权/不存在立即 403/404，不等 worker 窗口。
        """
        await _ensure_test_scope(account_id, scope=scope)
        ok, msg, worker = await self._probe_once(account_id, scope=scope)
        if not ok and getattr(worker, "exitcode", None) == -11:
            await asyncio.sleep(_RETRY_DELAY)
            ok, msg, worker = await self._probe_once(account_id, scope=scope)

        async with _session() as session:
            row = await session.get(TradeAccount, account_id)
            if row is not None:
                _ensure_write_scope(scope, row)
                row.last_test_ok = ok
                row.last_test_at = datetime.now(UTC)
                row.last_test_msg = msg
                # B3.5：测试结果与审计同事务；msg 截断且不含凭证。
                session.add(
                    AuditLog(
                        action="account.tested",
                        actor=_scope_actor(scope),
                        detail={
                            **_write_scope_audit_fields(
                                scope, target_owner_id=row.owner_id
                            ),
                            "account_id": account_id,
                            "owner_id": row.owner_id,
                            "ok": ok,
                            "msg": msg[:_AUDIT_MSG_LIMIT],
                        },
                    )
                )
                await session.commit()
        return {"ok": ok, "msg": msg}

    async def _probe_once(
        self, account_id: int, *, scope: WriteScope | None = None
    ) -> tuple[bool, str, Any]:
        """单次探测：起 worker → 等 READY → 收尾。返回 (ok, msg, worker)。

        探测前先过冷却窗口：CTP 会话在 worker 退出后仍需一段时间才在
        柜台侧释放（崩溃时更是没有 Release，要等超时）——紧接着起新
        worker 会撞上旧会话并 SIGSEGV。
        """
        global _LAST_PROBE_END  # noqa: PLW0603 - 进程内节流标记
        import multiprocessing
        import queue as _queue
        import time

        wait = _PROBE_COOLDOWN - (time.monotonic() - _LAST_PROBE_END)
        if wait > 0:
            await asyncio.sleep(wait)

        async with _session() as session:
            row = await session.get(TradeAccount, account_id)
            if row is None:
                raise KeyError(f"账号不存在: {account_id}")
            _ensure_write_scope(scope, row)
            config = {
                "broker_id": row.broker_id,
                "user_id": row.user_id,
                "password": decrypt(row.encrypted_password),
                "app_id": row.app_id or "",
                "auth_code": decrypt(row.encrypted_auth_code) if row.encrypted_auth_code else "",
                "md_front": row.md_front,
                "trade_front": row.trade_front,
            }

        ok = False
        msg = ""
        runner = self._worker_runner or _default_runner
        # 用真 CtpConfig——与生产同构（自造 duck-typed config 曾导致卡死）
        from ..infrastructure.ctp.adapters import CtpConfig  # noqa: PLC0415

        ctp_config = CtpConfig(**config)
        # F-115：探测走 td 认证链，按交易路径全字段校验（构造期不再统一校验）。
        validate_ctp_config(ctp_config, mode="td")
        ctx = multiprocessing.get_context("spawn")
        q: Any = ctx.Queue()
        cmd_q: Any = ctx.Queue()
        worker = ctx.Process(
            target=runner,
            args=(q, cmd_q, ctp_config, [], _TEST_LIFETIME, "td"),
            name="ctp-account-probe",
            daemon=True,
        )
        worker.start()
        try:
            deadline = time.monotonic() + _TEST_TIMEOUT
            while time.monotonic() < deadline and worker.is_alive():
                try:
                    item = q.get(timeout=0.2)
                except _queue.Empty:
                    continue
                if isinstance(item, dict) and item.get("type") == "ready":
                    ok = True
                    msg = "认证/登录/结算单确认全部通过"
                    break
            if not ok:
                sim_front = ":30001" in config["trade_front"] or ":30011" in config["trade_front"]
                if sim_front and not in_trading_window(["rb", "IF"]):
                    msg = "非交易时段：SimNow 仿真前置可能未开放；请改用 7x24 前置（40011/40001）或交易时段重试"
                elif not worker.is_alive():
                    msg = f"worker 提前退出（exitcode={worker.exitcode}）——凭证或会话未释放"
                else:
                    msg = f"超时（{_TEST_TIMEOUT}s 未就绪）——柜台无响应或凭证错误"
        finally:
            if worker.is_alive():
                worker.terminate()
                # Release() 需要网络往返——给足时间，否则会话非优雅关闭
                worker.join(timeout=15)
            else:
                worker.join(timeout=1)  # 回收僵尸
            _LAST_PROBE_END = time.monotonic()
        return ok, msg, worker


def _default_runner(*args: Any, **kwargs: Any) -> None:
    """默认 worker 入口（延迟 import 防循环）。"""
    from ..infrastructure.ctp.worker import run_ctp_worker

    run_ctp_worker(*args, **kwargs)
