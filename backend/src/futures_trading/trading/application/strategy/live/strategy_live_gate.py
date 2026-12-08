"""B8-C4：LIVE 实盘门禁（环境/权限/能力/行情/交易会话），全部 fail-closed。

LIVE 不另写一套运行时：与 SIM 共用 ``IrLiveRuntime``/``CodeLiveRuntime``、
``OrderCommand`` 与 trade_gateway；本模块只回答“这次放不放行”：

- **启动门禁**（``evaluate_live_gate``）：实例绑定账号的
  ``effective_environment`` 必须与启动快照一致；LIVE 要求 owner 可用且
  ``live_enabled``、账号环境已声明、**tick 能力门禁未显式关闭**
  （``settings.live_execution_capability`` 默认 ``PASS``，D-B8-01；
  显式空/FAIL/其它值才阻断）。任一不满足即拒绝，不降级为 SIM/不明环境。
- **执行前行情门禁**（``live_quote_unavailable_reason``）：LIVE 只用本账号
  CTP 快照，且必须是 ``executable``；缺失/过期/未就绪/无权限一律
  ``quote_unavailable``，绝不回退 TQ/日线/旧价。
- **交易会话门禁**（``live_trade_session_blocked``）：读 trade_gateway 写的
  ``trade:reconcile:<account_id>``，``block=true``/缺失/损坏均视为交易链路
  不可用（fail-closed）；恢复后清除阻断。
- ``retained_only``：绑定账号已不是 active（仅 retained）时，实例允许启动
  但只能减仓/保护，禁止新开仓。

SIM 不检查能力/CTP 行情/对账键，保持原有受控运行路径；所有环境分支都
集中在门禁判定，运行时与执行链不出现 SIM 专属分支。
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from .....common.account_environment import ENVIRONMENT_UNKNOWN, normalize_environment
from .....common.settings import settings
from .....common.types import ZERO
from ....infrastructure.market_data.quote_reader import (
    ENVIRONMENT_LIVE,
    ENVIRONMENT_SIM,
    QuotePurpose,
    QuoteSnapshot,
    QuoteSnapshotReader,
)
from ....infrastructure.persistence.database import database
from ....infrastructure.persistence.models import TradeAccount, WebUser
from ...account import effective_environment, environment_warning
from .strategy_live_service import LiveInstance

logger = logging.getLogger(__name__)

# D-B8-01 tick 压测 PASS 的唯一放行值；默认 PASS（2026-11-24 用户决定），
# 显式空/其它值视为运维关闭。
LIVE_CAPABILITY_PASS = "PASS"

# 门禁错误码（与设计 §8.4 错误码一致；新增码只在 B8-C4 内部使用）。
CODE_CAPABILITY_UNAVAILABLE = "EXECUTION_CAPABILITY_UNAVAILABLE"
CODE_PERMISSION_LIVE_DISABLED = "PERMISSION_LIVE_DISABLED"
CODE_PERMISSION_USER_DISABLED = "PERMISSION_USER_DISABLED"
CODE_PERMISSION_OWNER_MISSING = "PERMISSION_OWNER_MISSING"
CODE_ACCOUNT_ENV_UNKNOWN = "PERMISSION_ACCOUNT_ENV_UNKNOWN"
CODE_ACCOUNT_OWNER_MISMATCH = "ACCOUNT_OWNER_MISMATCH"
CODE_ENV_MISMATCH = "EXECUTION_ENV_MISMATCH"

# 运行期阻断原因（与设计 §6.2 取消原因码保持前缀一致）。
BLOCK_QUOTE_UNAVAILABLE = "QUOTE_UNAVAILABLE"
BLOCK_TRADE_SESSION_UNAVAILABLE = "DATA_GAP"
# CTP-C：LIVE 该品种既无 CTP 也无 TQ final（bar 源不可用），暂停新 OPEN。
BLOCK_BAR_SOURCE_UNAVAILABLE = "BAR_SOURCE_UNAVAILABLE"

# 对账键：trade_gateway 每轮对账写 ``trade:reconcile:<account_id>``（TTL 120s）。
RECONCILE_STATUS_TTL_SECONDS = 120


@dataclass(frozen=True)
class LiveGateResult:
    """启动门禁结论；``allowed=False`` 时 ``reason_code`` 必须落审计。"""

    allowed: bool
    environment: str
    reason_code: str | None = None
    reason: str | None = None
    retained_only: bool = False
    capability_required: bool = False
    detail: dict[str, Any] = field(default_factory=dict)

    @property
    def is_live(self) -> bool:
        return self.environment == ENVIRONMENT_LIVE


def live_capability_passed() -> bool:
    """tick 压测能力门禁：只有显式 ``PASS`` 才放行 LIVE。"""
    return (
        str(getattr(settings, "live_execution_capability", "") or "").strip().upper()
        == LIVE_CAPABILITY_PASS
    )


async def evaluate_live_gate(live: LiveInstance) -> LiveGateResult:
    """启动前门禁：账号环境/归属/权限/能力；不满足一律拒绝启动。"""
    async with database.session() as session:
        account = await session.get(TradeAccount, int(live.account_id))
        owner = (
            await session.get(WebUser, int(account.owner_id))
            if account is not None and account.owner_id is not None
            else None
        )
    return evaluate_live_account_gate(
        instance_id=live.instance_id,
        instance_owner_id=live.owner_id,
        declared_environment=str(live.environment or ""),
        account=account,
        owner=owner,
    )


def evaluate_live_account_gate(
    *,
    instance_id: str,
    instance_owner_id: int | None,
    declared_environment: str,
    account: TradeAccount | None,
    owner: WebUser | None,
) -> LiveGateResult:
    """纯函数版启动门禁（supervisor 与 start API 共用同一判定）。

    P0：``start_instance`` 在返回 202/启动前同步调用本函数，LIVE 能力未
    PASS 或账号环境未声明时立即 422；supervisor 启动时仍再判定一次作为
    兜底（防止直接改 DB / 旧实例绕过 API）。
    """
    if account is None or account.owner_id is None:
        return LiveGateResult(
            allowed=False,
            environment=str(declared_environment or ""),
            reason_code=CODE_PERMISSION_OWNER_MISSING,
            reason="实例绑定账号不存在或没有归属用户，拒绝启动",
            detail={"account_id": getattr(account, "id", None), "instance_id": instance_id},
        )
    if instance_owner_id is not None and int(account.owner_id) != int(instance_owner_id):
        return LiveGateResult(
            allowed=False,
            environment=str(declared_environment or ""),
            reason_code=CODE_ACCOUNT_OWNER_MISMATCH,
            reason="实例归属与绑定账号归属不一致，拒绝跨账号启动",
            detail={
                "instance_id": instance_id,
                "instance_owner_id": instance_owner_id,
                "account_owner_id": int(account.owner_id),
                "account_id": int(account.id),
            },
        )
    if owner is None or str(owner.status) != "active":
        return LiveGateResult(
            allowed=False,
            environment=str(declared_environment or ""),
            reason_code=CODE_PERMISSION_USER_DISABLED,
            reason="实例归属用户不存在或已禁用，拒绝启动",
            detail={"instance_id": instance_id, "account_id": int(account.id)},
        )
    raw_environment = account.environment
    environment = effective_environment(raw_environment)
    detail: dict[str, Any] = {
        "instance_id": instance_id,
        "account_id": int(account.id),
        "owner_id": int(account.owner_id),
        "account_environment": raw_environment,
        "effective_environment": environment,
        "declared_environment": normalize_environment(raw_environment),
        "environment_warning": environment_warning(raw_environment, account.broker_id),
        "broker_id": account.broker_id,
        "live_enabled": bool(owner.live_enabled),
        "account_is_active": bool(account.is_active),
    }
    declared = str(declared_environment or "").strip().upper()
    # 启动快照必须与账号当前有效环境一致：允许“账号实际 SIM”时以 SIM 运行，
    # 但快照声称 SIM 而账号实际 LIVE/UNKNOWN 时禁止降级（fail-closed）。
    if declared == ENVIRONMENT_SIM and environment != ENVIRONMENT_SIM:
        return LiveGateResult(
            allowed=False,
            environment=environment,
            reason_code=CODE_ENV_MISMATCH,
            reason="实例启动快照声明 SIM，但绑定账号实际为 LIVE/未声明，禁止降级启动",
            detail=detail,
        )
    if declared not in (ENVIRONMENT_SIM, ENVIRONMENT_LIVE):
        return LiveGateResult(
            allowed=False,
            environment=environment,
            reason_code=CODE_ACCOUNT_ENV_UNKNOWN,
            reason="实例缺少合法执行环境快照，拒绝启动",
            detail=detail,
        )
    if environment == ENVIRONMENT_SIM:
        return LiveGateResult(allowed=True, environment=environment, detail=detail)
    # 账号环境缺失/非法：effective_environment 已按 LIVE fail-closed，且不再
    # 允许“未知环境”静默按 LIVE 跑实盘；必须先显式声明。
    if normalize_environment(raw_environment) == ENVIRONMENT_UNKNOWN:
        return LiveGateResult(
            allowed=False,
            environment=environment,
            reason_code=CODE_ACCOUNT_ENV_UNKNOWN,
            reason="交易账号未声明执行环境（LIVE/SIM），拒绝启动实盘实例",
            detail=detail,
        )
    if not bool(owner.live_enabled):
        return LiveGateResult(
            allowed=False,
            environment=environment,
            reason_code=CODE_PERMISSION_LIVE_DISABLED,
            reason="用户未获实盘授权（live_enabled=false），拒绝启动 LIVE 实例",
            detail=detail,
        )
    if not live_capability_passed():
        return LiveGateResult(
            allowed=False,
            environment=environment,
            reason_code=CODE_CAPABILITY_UNAVAILABLE,
            reason=(
                "LIVE 实盘运行未启用：tick 能力门禁未通过（D-B8-01），"
                "next_open 实盘不可用"
            ),
            capability_required=True,
            detail=detail,
        )
    return LiveGateResult(
        allowed=True,
        environment=environment,
        retained_only=not bool(account.is_active),
        capability_required=True,
        detail=detail,
    )


def quote_unavailable_reason(snapshot: QuoteSnapshot) -> str | None:
    """同源快照 → 不可执行原因；可执行返回 None。"""
    if snapshot.executable:
        return None
    reason = snapshot.reason.value if snapshot.reason is not None else "unavailable"
    return f"{snapshot.quality.value}:{reason}"


async def _read_live_execution_snapshot(
    *,
    account_id: int,
    symbol: str,
    contract: str,
    reader: QuoteSnapshotReader | None = None,
    capability_client: Any | None = None,
    bus: Any | None = None,
) -> QuoteSnapshot:
    """读取本账号 LIVE 执行快照（选源/价格共用同一入口）。"""
    if reader is not None:
        return await reader.read_async(
            environment=ENVIRONMENT_LIVE,
            account_id=int(account_id),
            symbol=symbol,
            contract=contract,
            purpose=QuotePurpose.EXECUTION,
        )
    from ....infrastructure.messaging.bus import MessageBus  # noqa: PLC0415

    temp_bus: MessageBus | None = None
    if bus is not None:
        quote_reader = QuoteSnapshotReader(
            bus=bus,
            capability_client=capability_client or getattr(bus, "client", None),
        )
    else:
        temp_bus = MessageBus()
        quote_reader = QuoteSnapshotReader(
            bus=temp_bus,
            capability_client=capability_client or temp_bus.client,
        )
    try:
        return await quote_reader.read_async(
            environment=ENVIRONMENT_LIVE,
            account_id=int(account_id),
            symbol=symbol,
            contract=contract,
            purpose=QuotePurpose.EXECUTION,
        )
    finally:
        if temp_bus is not None:
            await temp_bus.close()


async def live_quote_unavailable_reason(
    *,
    environment: str,
    account_id: int | None,
    symbol: str,
    contract: str | None,
    reader: QuoteSnapshotReader | None = None,
    capability_client: Any | None = None,
    bus: Any | None = None,
) -> str | None:
    """LIVE 执行前行情门禁；SIM 直接放行（不产生 SIM 专属执行分支）。

    无合约/非法账号一律不可执行（runtime 已先拒绝 9999 占位）。

    P0：必须注入 ``capability_client``（复用调用方 Redis 连接），否则
    ``session_down`` 不会优先于快照 TTL——断线后旧快照仍会被当成
    ``executable``。生产由 supervisor 传 ``bus``（读取快照与 capability
    共用同一连接）；独立调用时临时建 MessageBus，读完即关，避免连接泄漏。
    """
    if environment != ENVIRONMENT_LIVE:
        return None
    if not contract or not contract.strip() or account_id is None:
        return "unavailable:contract_missing"
    snapshot = await _read_live_execution_snapshot(
        account_id=int(account_id),
        symbol=symbol,
        contract=contract,
        reader=reader,
        capability_client=capability_client,
        bus=bus,
    )
    return quote_unavailable_reason(snapshot)


async def live_execution_price(
    *,
    environment: str,
    account_id: int | None,
    symbol: str,
    contract: str | None,
    reader: QuoteSnapshotReader | None = None,
    capability_client: Any | None = None,
    bus: Any | None = None,
) -> Decimal | None:
    """LIVE 本账号 CTP 执行报价（last）；不可执行/无价返回 None。

    CTP-C：TQ 回退 bar 只决定信号/执行时点，**普通开仓的执行价格必须取
    本账号 CTP 报价**；SIM 或不可执行时返回 None（调用方 fail-closed）。
    """
    if environment != ENVIRONMENT_LIVE:
        return None
    if not contract or not contract.strip() or account_id is None:
        return None
    snapshot = await _read_live_execution_snapshot(
        account_id=int(account_id),
        symbol=symbol,
        contract=contract,
        reader=reader,
        capability_client=capability_client,
        bus=bus,
    )
    if quote_unavailable_reason(snapshot) is not None:
        return None
    if snapshot.last is None:
        return None
    price = Decimal(snapshot.last)
    return price if price > ZERO else None


def reconcile_payload_blocked(payload: object) -> str | None:
    """解析 trade_gateway 对账状态：block/异常返回原因，健康返回 None。"""
    if not isinstance(payload, dict):
        return "RECONCILE_STATUS_INVALID"
    if bool(payload.get("block")):
        error = payload.get("error") or payload.get("status") or "reconciled=false"
        error_class = payload.get("error_class")
        return f"RECONCILE_BLOCKED:{error_class or 'UNKNOWN'}:{error}"
    if payload.get("ok") is not True:
        return "RECONCILE_STATUS_INVALID"
    return None


async def live_trade_session_blocked(
    *,
    environment: str,
    account_id: int | None,
    client: Any | None = None,
) -> str | None:
    """LIVE 交易会话门禁：对账状态缺失/阻断即停止新开仓（只减仓）。

    键由 trade_gateway 周期刷新（TTL 120s）；缺失不当作“健康”，避免网关
    尚未完成对账时放行实盘开仓。Redis 读失败同样 fail-closed。
    """
    if environment != ENVIRONMENT_LIVE:
        return None
    if account_id is None:
        return "RECONCILE_STATUS_MISSING:account"
    key = f"{settings.redis_key_prefix}:trade:reconcile:{int(account_id)}"
    try:
        raw = await client.get(key) if client is not None else None
        if raw is None:
            from ....infrastructure.messaging.bus import MessageBus  # noqa: PLC0415

            bus = MessageBus()
            try:
                raw = await bus.client.get(key)
            finally:
                await bus.close()
        if raw is None:
            return "RECONCILE_STATUS_MISSING"
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", errors="replace")
        return reconcile_payload_blocked(json.loads(raw))
    except Exception as exc:  # noqa: BLE001 - 交易链路不可判定必须 fail-closed
        logger.warning("读取交易对账状态失败 account=%s: %s", account_id, exc)
        return "RECONCILE_STATUS_UNAVAILABLE"


__all__ = [
    "BLOCK_BAR_SOURCE_UNAVAILABLE",
    "BLOCK_QUOTE_UNAVAILABLE",
    "BLOCK_TRADE_SESSION_UNAVAILABLE",
    "CODE_ACCOUNT_ENV_UNKNOWN",
    "CODE_ACCOUNT_OWNER_MISMATCH",
    "CODE_CAPABILITY_UNAVAILABLE",
    "CODE_ENV_MISMATCH",
    "CODE_PERMISSION_LIVE_DISABLED",
    "CODE_PERMISSION_OWNER_MISSING",
    "CODE_PERMISSION_USER_DISABLED",
    "LIVE_CAPABILITY_PASS",
    "RECONCILE_STATUS_TTL_SECONDS",
    "LiveGateResult",
    "evaluate_live_account_gate",
    "evaluate_live_gate",
    "live_capability_passed",
    "live_execution_price",
    "live_quote_unavailable_reason",
    "live_trade_session_blocked",
    "quote_unavailable_reason",
    "reconcile_payload_blocked",
]
