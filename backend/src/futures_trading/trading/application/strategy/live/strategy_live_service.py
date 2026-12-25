"""IR/CODE 生产实例的加载与运行装配（SIM/LIVE 同构）。

只给 ``strategy_core`` 新路径读取冻结快照：

- ``load_live_instance`` 按 ``strategy_instances.runtime_kind`` 加载 IR/CODE；
  LEGACY/NULL 一律 ``LEGACY_STRATEGY_RETIRED``（不回退旧运行时）；
- 环境由 supervisor 的 ``strategy_live_gate`` 统一判定：SIM 走受控验证，
  LIVE 需要账号权限 + CTP 行情 + tick 能力门禁全部满足，否则
  ``EXECUTION_CAPABILITY_UNAVAILABLE`` fail-closed；
- 不做任何行情/下单 IO；历史预热与 Redis/DB 驱动在 supervisor 内完成。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from sqlalchemy import select

from .....common.errors import ValidationError
from ....domain.strategy_contract import StrategyContractViolation, timeframe_minutes
from ....domain.universe import LiveUniverse, instance_universe_mode
from ....infrastructure.persistence.database import database
from ....infrastructure.persistence.models import StrategyInstance, StrategyVersion
from ..universe.live_state import load_live_universe
from .strategy_live_runtime import LiveRuntimeSpec, load_live_spec_from_snapshot

RUNTIME_ENV_SIM = "SIM"
RUNTIME_ENV_LIVE = "LIVE"
LIVE_DISABLED_CODE = "EXECUTION_CAPABILITY_UNAVAILABLE"
LIVE_DISABLED_MESSAGE = (
    "LIVE 实盘运行未启用：账号权限或 tick 能力门禁未通过（D-B8-01），拒绝启动；不得降级为 SIM/replay 冒充实盘"
)


@dataclass(frozen=True)
class LiveInstance:
    """一个可进入生产 SIM 运行时的实例快照。"""

    instance_id: str
    owner_id: int | None
    account_id: int
    environment: str
    status: str
    spec: LiveRuntimeSpec
    symbols: tuple[str, ...]
    evaluation_timeframes: tuple[str, ...]
    execution_timeframe: str
    capital_slice: Decimal
    # auto_turnover：GateState 帧（当前 + 已预置 E）与订阅全集；static 为 None。
    universe: LiveUniverse | None = None

    @property
    def is_sim(self) -> bool:
        return self.environment == RUNTIME_ENV_SIM


async def load_live_instance(instance_id: str) -> LiveInstance | None:
    """从 DB 加载实例/冻结版本并构造 ``LiveInstance``。

    实例不存在返回 ``None``；LEGACY/NULL 或版本不一致抛
    ``StrategyContractViolation``（调用方停止实例并写审计，不启动旧运行时）。
    环境缺失不在此拒绝，由 supervisor 统一 fail-closed（便于审计原始值）。
    """
    async with database.session() as session:
        instance = (
            await session.execute(select(StrategyInstance).where(StrategyInstance.instance_id == instance_id))
        ).scalar_one_or_none()
        if instance is None:
            return None
        version = (
            await session.get(StrategyVersion, instance.strategy_version_pk)
            if instance.strategy_version_pk is not None
            else None
        )
        if version is None:
            raise StrategyContractViolation(
                "LEGACY_STRATEGY_RETIRED",
                "实例未绑定可运行版本，禁止启动",
                instance_id=instance_id,
            )
        spec = load_live_spec_from_snapshot(instance=instance, version=version)
        runtime_kind = str(instance.runtime_kind or "").strip().upper()
        if runtime_kind not in ("IR", "CODE"):
            raise StrategyContractViolation(
                "LEGACY_STRATEGY_RETIRED",
                "历史/未声明运行时的实例只读，不能加载 IR/CODE 运行时",
                instance_id=instance_id,
                kind=runtime_kind or "LEGACY",
            )
        environment = str(instance.execution_environment or "").strip().upper()
        if instance.account_id is None:
            raise ValidationError(f"实例 {instance_id} 缺少启动绑定的交易账号，拒绝启动")
        config = spec.runtime_config
        auto_mode = instance_universe_mode(instance.plan_snapshot, instance.runtime_config) == "auto_turnover"
        universe: LiveUniverse | None = None
        if auto_mode:
            # auto 符号集合只能来自实例 membership state / UniverseGate（不得回读 universe.symbols
            # 或订阅反推）；运行期 0 成员/0 订阅合法（启动 RUNNING 但不消费 bar）。
            universe = await load_live_universe(instance_id, now=datetime.now())
            if universe is None:
                raise StrategyContractViolation(
                    "UNIVERSE_STATE_MISSING",
                    "auto 实例缺少跟踪名单状态行（strategy_instance_universes），拒绝启动",
                    instance_id=instance_id,
                )
            symbols = list(universe.subscribed)
        else:
            symbols = _symbols(config, spec)
        evaluation = _timeframes(config, "evaluation_timeframes", "evaluation")
        execution = _timeframe(config, "execution_timeframe", "execution")
        if (not symbols and not auto_mode) or not evaluation or execution is None:
            raise ValidationError(f"实例 {instance_id} 的 runtime_config 缺少品种/评估周期/执行周期")
        for tf in evaluation:
            if timeframe_minutes(tf) < timeframe_minutes(execution):
                raise StrategyContractViolation(
                    "IR_EXECUTION_TIMEFRAME_INVALID",
                    "执行周期不能长于评估周期",
                    instance_id=instance_id,
                    execution=execution,
                    evaluation=tf,
                )
        return LiveInstance(
            instance_id=instance_id,
            owner_id=instance.owner_id,
            account_id=int(instance.account_id),
            environment=environment,
            status=str(instance.status or ""),
            spec=spec,
            symbols=tuple(symbols),
            evaluation_timeframes=tuple(evaluation),
            execution_timeframe=execution,
            capital_slice=Decimal(instance.capital_slice),
            universe=universe,
        )


def _symbols(config: dict[str, object], spec: LiveRuntimeSpec) -> list[str]:
    universe = config.get("universe")
    raw = universe.get("symbols") if isinstance(universe, dict) else universe
    symbols: list[str] = []
    if isinstance(raw, list):
        symbols = [str(item) for item in raw if str(item).strip()]
    if symbols:
        return symbols
    plan_universe = spec.plan.get("universe")
    raw = plan_universe.get("symbols") if isinstance(plan_universe, dict) else plan_universe
    return [str(item) for item in raw] if isinstance(raw, list) else []


def _timeframes(config: dict[str, object], primary: str, legacy: str) -> list[str]:
    value = config.get(primary) or config.get(legacy)
    if not isinstance(value, list):
        return []
    return [str(item) for item in value if str(item).strip()]


def _timeframe(config: dict[str, object], primary: str, legacy: str) -> str | None:
    value = config.get(primary) or config.get(legacy)
    return str(value) if isinstance(value, str) and value else None


__all__ = [
    "LIVE_DISABLED_CODE",
    "LIVE_DISABLED_MESSAGE",
    "LiveInstance",
    "RUNTIME_ENV_LIVE",
    "RUNTIME_ENV_SIM",
    "load_live_instance",
]
