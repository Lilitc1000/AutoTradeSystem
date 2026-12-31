"""换月检测：读 canonical 或首段前实时事件 → 按账号评估可计划性。

边界（设计 §4/§5/§14.1）：
- **只读**：不建计划、不发单、不改保护单/ownership；计划落库在 ``service``。
- 事件源唯一：canonical ``data/roll_events_validated.json``（离线重建，附
  ``roll_events_meta.json``）；只接受 ``verified=true`` 且
  ``validation`` 以 ``ok`` 开头的事件（数据中同时存在 ``ok`` 与 ``ok_tqsdk``，
  二者都是校验通过；``price_mismatch`` 等一律不判定）。
- 文件按 symbol 存事件数组、**没有显式去抖标记**：本模块按
  ``(symbol, old, new, ts)`` 去重；同品种同日出现多条矛盾 ``(old,new)`` 时
  不猜，只写观察/风险并由 service 转人工（设计 §4.2）。
- 事件窗口：按**交易日**归属 ``event_trading_day(event.event_ts) == day``
  （``day`` 是待检测的换月交易日；21:00 夜盘归下一交易日）。16:30 normal 用
  validated 事件，首段前 preopen 用主映射/实时快照事件，共用本检测。
  旧事件不每日重评——否则账号仓位变化后旧事件会作用于新开仓；判定失败当日不补判历史事件。
- 主力一致性（设计 §4.1）：每条 verified 事件建计划前必须与轻量主力解析器
  （TQ 快照 → ``data/main_contracts.json``，与 ``application.market_data.resolve``
  同口径）解析出的当前主力一致，且当前主力必须等于 ``new_contract``。
  解析不可用/不一致 → 只写 P1 并跳过该事件，不生成计划。
- 账号隔离：所有查询与候选都带 ``account_id``；计划/腿/审计/风险事件同样带账号。

可恢复/不可恢复（设计 §7 步骤 1）：
- 快照缺失/过期/对账未通过 → 不建计划，写 P1 ``ROLL_PRECHECK_UNAVAILABLE``，
  等下一轮检测（事件仍在窗口内），不猜测仓位。
- retained 账号不自动移仓（写 P1 ``ROLL_RETAINED_SKIPPED``）；disabled 不创建；
  旧合约无仓只记录观察（``roll.observed``）。
- 归属/今昨桶勾稽不成立 → 生成候选但标 ``precheck_blockers``，由 service 落
  ``MANUAL_REQUIRED``（口径 3：差额必须被外部/未知解释）。

行情口径：计划阶段只判断“是否可执行”；16:30 收盘后必然不可执行，属于可恢复
延后（``RollPolicy`` 的 ``deferred``），不阻断建计划。执行 bar 门禁在换月执行器。
"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from sqlalchemy import select

from futures_trading.common.instrument import Exchange
from futures_trading.common.order_contract import Direction

from ....common.beijing_time import now_cst, to_cst, trading_day_cst
from ....common.instrument_registry import get_instrument
from ....common.risk_ports import PositionSnapshot
from ....common.types import ZERO, Quantity
from ...domain.roll_policy import ProtectiveSpec
from ...infrastructure.market_data.parquet_store import DATA_ROOT
from ...infrastructure.market_data.quote_reader import QuotePurpose, QuoteSnapshotReader
from ...infrastructure.persistence.database import database
from ...infrastructure.persistence.models import (
    ProtectiveOrder,
    StrategyInstance,
    StrategyPositionOwnership,
    TradeAccount,
)
from ..account import AccountRuntimeRegistry
from ..execution import (
    ACCOUNT_LEVEL_INSTANCE_ID,
    SNAPSHOT_OK,
    BrokerPositionSnapshot,
    DerivedPosition,
    ExecutionPositionReadPort,
    read_broker_positions,
)

logger = logging.getLogger(__name__)

ROLL_EVENTS_VALIDATED_PATH = DATA_ROOT / "roll_events_validated.json"
# 占位 instance 不是真实成交归属：broker=柜台快照占位，account=账号级投影占位。
_LOCAL_PLACEHOLDER_INSTANCES = frozenset({"broker", ACCOUNT_LEVEL_INSTANCE_ID})
# 保护单活动态（与设计 §8 一致）。
PROTECTIVE_ACTIVE_STATUSES = ("ARMED", "TRIGGERED", "EXECUTING")

# 观察原因（审计/风险事件 detail.reason 使用，禁止只打日志）。
OBS_RETAINED = "RETAINED_ACCOUNT"
OBS_DISABLED = "ACCOUNT_DISABLED"
OBS_OWNER_MISSING = "ACCOUNT_OWNER_MISSING"
OBS_NO_POSITION = "OLD_CONTRACT_NO_POSITION"
OBS_SNAPSHOT_UNAVAILABLE = "SNAPSHOT_UNAVAILABLE"
OBS_EVENT_CONFLICT = "EVENT_CONFLICT"
OBS_EVENT_UNVERIFIED = "EVENT_UNVERIFIED"
OBS_INVALID_CONTRACT = "CONTRACT_INVALID"
OBS_MULTI_DIRECTION = "MULTI_DIRECTION_POSITION"
OBS_ACCOUNTS_UNAVAILABLE = "ACCOUNTS_UNAVAILABLE"
OBS_MAIN_CONTRACT_UNAVAILABLE = "MAIN_CONTRACT_UNAVAILABLE"
OBS_MAIN_CONTRACT_MISMATCH = "MAIN_CONTRACT_MISMATCH"
OBS_CANDIDATE_FAILED = "CANDIDATE_EVALUATION_FAILED"

# 归属勾稽硬阻断（可生成计划，但 service 必须落 MANUAL_REQUIRED）。
BLOCK_OWNERSHIP_INCONSISTENT = "OWNERSHIP_INCONSISTENT"
BLOCK_LOCAL_TOTAL_EXCEEDS_BROKER = "LOCAL_TOTAL_EXCEEDS_BROKER"
# 旧合约活动保护单不属于活动 ownership 实例、也不是手工组（instance_id IS NULL）：
# 归属无法确定，不得混组自动迁移（设计 §8）。
BLOCK_PROTECTIVE_OWNERSHIP_UNMATCHED = "PROTECTIVE_OWNERSHIP_UNMATCHED"

QuoteReadyProvider = Callable[[int, str, str, str], Awaitable[bool]]
MainContractProvider = Callable[[str], str]


@dataclass(frozen=True)
class ValidatedRollEvent:
    """validated 文件中的一条换月事件（未验证事件也保留，供显式告警）。"""

    symbol: str
    old_contract: str
    new_contract: str
    event_ts: datetime
    verified: bool
    validation: str

    @property
    def is_verified(self) -> bool:
        """verified=true 且 validation 以 ok 开头（ok / ok_tqsdk）。"""
        return self.verified and self.validation.lower().startswith("ok")


@dataclass(frozen=True)
class RollAccount:
    """检测用的账号视图（active/retained/disabled 判定来自 AccountRuntimeRegistry）。"""

    account_id: int
    owner_id: int | None
    environment: str
    is_active: bool
    is_retained: bool
    is_disabled: bool


@dataclass(frozen=True)
class RollCandidate:
    """可进入计划创建的候选（数量/方向已按柜台勾稽）。

    ``precheck_blockers`` 非空表示归属/本地投影勾稽不成立：不可自动执行，
    service 必须把计划置 ``MANUAL_REQUIRED`` 且不生成可执行腿。
    """

    account_id: int
    owner_id: int
    environment: str
    symbol: str
    old_contract: str
    new_contract: str
    direction: Direction
    event_ts: datetime
    net_qty: Quantity
    today_qty: Quantity
    yesterday_qty: Quantity
    broker_avg_price: Decimal | None
    strategy_qty: Quantity
    manual_qty: Quantity
    external_qty: Quantity
    protectives: tuple[ProtectiveSpec, ...]
    quote_ready: bool
    position_cap_remaining: Quantity | None
    position_cap_source: str
    precheck_blockers: tuple[str, ...] = ()
    # 本地成交加权均价（柜台均价缺失时的旧仓基准价兜底，设计 §8）。
    trades_avg_price: Decimal | None = None


@dataclass(frozen=True)
class RollObservation:
    """不该建计划的检测结果（无仓/retained/disabled/数据不可用等）。"""

    account_id: int | None
    symbol: str | None
    old_contract: str | None
    new_contract: str | None
    event_ts: datetime | None
    reason: str
    detail: str = ""


@dataclass(frozen=True)
class DetectionReport:
    """一次检测的完整结果（service 负责落审计/风险）。"""

    day: date
    candidates: tuple[RollCandidate, ...]
    observations: tuple[RollObservation, ...]
    event_errors: tuple[str, ...]
    events_considered: int


def load_validated_events(
    path: str | Path | None = None,
) -> tuple[list[ValidatedRollEvent], tuple[str, ...]]:
    """读取 validated 文件 → ``(events, errors)``。

    文件缺失/JSON 损坏/结构非法返回空事件 + 错误码（fail-closed，不回退未校验
    ``roll_events.json``）。单条事件缺字段/时间非法只跳过该条并记错误码，
    不阻断其它品种（历史脏行不阻塞当日判定）。
    """
    file = Path(path) if path is not None else ROLL_EVENTS_VALIDATED_PATH
    if not file.exists():
        return [], (f"validated_missing:{file}",)
    try:
        raw = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [], (f"validated_invalid:{exc}",)
    if not isinstance(raw, dict):
        return [], ("validated_invalid:not_a_mapping",)

    events: list[ValidatedRollEvent] = []
    errors: list[str] = []
    for symbol, rows in raw.items():
        if not isinstance(rows, list):
            errors.append(f"validated_invalid_symbol:{symbol}")
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            try:
                event_ts = datetime.fromisoformat(str(row["ts"]))
                if event_ts.tzinfo is None:
                    # validated 文件是容器本地时间（TZ=Asia/Shanghai），只 attach
                    # 时区、不做 +8 偏移（AGENTS 硬性约定 #1）。
                    event_ts = to_cst(event_ts)
                events.append(
                    ValidatedRollEvent(
                        symbol=str(symbol),
                        old_contract=str(row["old_contract"]),
                        new_contract=str(row["new_contract"]),
                        event_ts=event_ts,
                        verified=bool(row.get("verified", False)),
                        validation=str(row.get("validation", "")),
                    )
                )
            except (KeyError, TypeError, ValueError):
                errors.append(f"validated_row_invalid:{symbol}")
    return events, tuple(errors)


def contract_is_valid(symbol: str, contract: str) -> bool:
    """新/旧合约必须可下单：属于该品种、月份 01-12、非 9999 占位。

    郑商所 3 位月份（CF701），其它交易所 4 位（rb2701）；交易所元数据缺失
    一律拒绝（不猜测交易所规则）。
    """
    code = str(contract or "").strip().upper()
    sym = str(symbol or "").strip().upper()
    if not code or not sym or code.endswith("9999") or not code.startswith(sym):
        return False
    digits = code[len(sym) :]
    if not digits.isdigit():
        return False
    try:
        instrument = get_instrument(symbol)
    except KeyError:
        return False
    expected = 3 if instrument.exchange is Exchange.CZCE else 4
    if len(digits) != expected:
        return False
    return 1 <= int(digits[-2:]) <= 12


def event_trading_day(event_ts: datetime) -> date:
    """换月事件时刻 → 所属期货交易日（21:00 夜盘归下一交易日）。

    唯一口径走 ``trading_day_cst``（内部 ``trading_day_of`` + ``to_cst``：
    naive 按容器本地时间解释，不自行 +8；aware 先转 CST）。交易日历不可用
    或日期越界时抛出 ``TradingCalendarError``（fail-closed，不猜自然日），
    调用方不得吞掉后继续生成计划。
    """
    return trading_day_cst(event_ts)


def _latest_events(events: Sequence[ValidatedRollEvent], day: date) -> list[ValidatedRollEvent]:
    """只保留判定日（最近已收盘交易日）的事件 + 去重。

    按事件所属**交易日**过滤（``trading_day_of`` 口径，不是 ``event_ts.date()``）。
    旧事件不进入判定：账号仓位每日变化，重评过期事件会把换月计划作用到
    新开仓上（reviewer P1）。同一事件至多判定一次，由计划幂等兜底。
    交易日历不可用时 ``event_trading_day`` 抛错，整轮 fail-closed 不判定。
    """
    seen: set[tuple[str, str, str, datetime]] = set()
    out: list[ValidatedRollEvent] = []
    for event in events:
        if event_trading_day(event.event_ts) != day:
            continue
        key = (event.symbol, event.old_contract, event.new_contract, event.event_ts)
        if key in seen:
            continue
        seen.add(key)
        out.append(event)
    return out


def _default_main_contract(symbol: str) -> str:
    """轻量主力解析：TQ 快照 → 本地配置（与 ``application.market_data.resolve`` 同口径）。

    不 import ``main_contract_service``（顶层 pandas）；不返回交易所规则兜底或
    ``9999`` 占位——解析不可用返回空串，由检测显式写 P1，不回退猜测。
    """
    from ...infrastructure.ctp.subscription_manager import (  # noqa: PLC0415 - 延迟导入轻量主力解析，避免检测模块顶层引入 pandas
        _default_main_contract as resolve_light,
    )

    return str(resolve_light(symbol) or "").strip()


# 模块级可注入点（单测 monkeypatch；生产用轻量解析器）。
_main_contract_provider: MainContractProvider = _default_main_contract


def _resolve_main_contract(symbol: str) -> str:
    """解析当前主力；异常按“解析不可用”处理（fail-closed，不判定）。"""
    try:
        return str(_main_contract_provider(symbol) or "").strip()
    except Exception as exc:  # noqa: BLE001 - 解析失败只写 P1，不生成计划
        logger.warning("读取主力合约失败 symbol=%s: %s", symbol, exc)
        return ""


def _conflicted_symbols(events: Sequence[ValidatedRollEvent]) -> set[str]:
    """同一交易日同品种出现多条矛盾事件 → 不猜，人工处理。"""
    by_symbol: dict[tuple[str, date], set[tuple[str, str]]] = {}
    for event in events:
        key = (event.symbol, event_trading_day(event.event_ts))
        by_symbol.setdefault(key, set()).add((event.old_contract, event.new_contract))
    return {symbol for (symbol, _day), pairs in by_symbol.items() if len(pairs) > 1}


def _position_avg(positions: Sequence[DerivedPosition]) -> Decimal | None:
    """按数量加权柜台持仓均价；任一行缺失均价则整体不可信（返回 None）。

    口径（Q-R9 实现裁决）：均价取 ``broker_position_snapshot`` 的 OpenPrice
    优先、PositionPrice 兜底，今昨多行按数量加权；不用结算价。
    """
    total = ZERO
    weighted = ZERO
    for position in positions:
        quantity = Decimal(position.quantity)
        if position.avg_price is None:
            return None
        total += quantity
        weighted += Decimal(position.avg_price) * quantity
    if total <= ZERO:
        return None
    return weighted / total


async def _default_quote_ready(account_id: int, symbol: str, contract: str, environment: str) -> bool:
    """默认行情门禁：只认可执行快照（LIVE 认 CTP，SIM 按既有选源）。

    16:30 收盘后返回 False 属于正常；异常一律 fail-closed 返回 False。
    """
    if environment not in {"LIVE", "SIM"}:
        return False
    reader = QuoteSnapshotReader()
    try:
        snapshot = await reader.read_async(
            environment=environment,
            account_id=account_id,
            symbol=symbol,
            contract=contract,
            purpose=QuotePurpose.EXECUTION,
        )
    except Exception as exc:  # noqa: BLE001 - 行情不可用只延后，不阻断计划生成
        logger.warning("换月检测读取行情失败 account=%s symbol=%s: %s", account_id, symbol, exc)
        return False
    return snapshot.executable


# 模块级可注入点（单测通过 monkeypatch 替换，生产用默认实现）。
_quote_ready_provider: QuoteReadyProvider = _default_quote_ready


async def _runtime_accounts() -> tuple[list[RollAccount], str | None]:
    """active/retained/disabled 三分（口径唯一源 AccountRuntimeRegistry）。"""
    snapshot = await AccountRuntimeRegistry().snapshot(force=True)
    if not snapshot.accounts_available:
        return [], OBS_ACCOUNTS_UNAVAILABLE
    if not snapshot.known_ids:
        return [], None
    async with database.session() as session:
        rows = (
            await session.execute(
                select(
                    TradeAccount.id,
                    TradeAccount.owner_id,
                    TradeAccount.environment,
                ).where(TradeAccount.id.in_(snapshot.known_ids))
            )
        ).all()
    environment = {int(row[0]): str(row[2] or "UNKNOWN") for row in rows}
    owner = {int(row[0]): (int(row[1]) if row[1] is not None else None) for row in rows}
    out: list[RollAccount] = []
    for account_id in snapshot.known_ids:
        active = snapshot.is_active(account_id)
        disabled = account_id in snapshot.disabled_ids
        out.append(
            RollAccount(
                account_id=account_id,
                owner_id=owner.get(account_id),
                environment=environment.get(account_id, "UNKNOWN"),
                is_active=active and not disabled,
                is_retained=snapshot.is_retained(account_id) and not active,
                is_disabled=disabled,
            )
        )
    return out, None


async def _ownership_map(account_ids: set[int], symbols: set[str]) -> dict[tuple[int, str], StrategyPositionOwnership]:
    """活动 ownership 行（``released_at IS NULL``，账号+品种唯一）。"""
    if not account_ids or not symbols:
        return {}
    async with database.session() as session:
        rows = (
            await session.execute(
                select(StrategyPositionOwnership).where(
                    StrategyPositionOwnership.account_id.in_(account_ids),
                    StrategyPositionOwnership.symbol.in_(symbols),
                    StrategyPositionOwnership.released_at.is_(None),
                )
            )
        ).scalars()
    return {(int(row.account_id or -1), row.symbol): row for row in rows}


async def _protective_map(account_ids: set[int], contracts: set[str]) -> dict[tuple[int, str], list[ProtectiveOrder]]:
    """活动保护单（ARMED/TRIGGERED/EXECUTING），按账号+旧合约分组。"""
    if not account_ids or not contracts:
        return {}
    async with database.session() as session:
        rows = (
            await session.execute(
                select(ProtectiveOrder).where(
                    ProtectiveOrder.account_id.in_(account_ids),
                    ProtectiveOrder.contract.in_(contracts),
                    ProtectiveOrder.status.in_(PROTECTIVE_ACTIVE_STATUSES),
                )
            )
        ).scalars()
    out: dict[tuple[int, str], list[ProtectiveOrder]] = {}
    for row in rows:
        out.setdefault((int(row.account_id), row.contract), []).append(row)
    return out


async def _position_cap(instance_id: str | None, symbol: str, price: Decimal | None) -> tuple[Quantity | None, str]:
    """策略单品种手数上限（与 IR runtime ``_roll_position_cap`` 同源）。

    口径：``risk_limits.max_symbol_margin_pct × capital_slice / (价格 × 乘数 ×
    保证金率)``，向下取整。任一输入缺失（未冻结 risk_limits/无柜台均价/元数据
    缺失）→ ``None`` + ``NOT_CONFIGURED``，不静默按 0 或无限额处理。
    计划阶段用柜台均价近似；执行前由 executor 以执行 bar 价重算。
    """
    if instance_id is None or price is None or Decimal(price) <= ZERO:
        return None, "NOT_CONFIGURED"
    async with database.session() as session:
        instance = (
            await session.execute(select(StrategyInstance).where(StrategyInstance.instance_id == instance_id))
        ).scalar_one_or_none()
    if instance is None or not isinstance(instance.risk_limits, dict):
        return None, "NOT_CONFIGURED"
    raw_pct = instance.risk_limits.get("max_symbol_margin_pct")
    if raw_pct is None:
        return None, "NOT_CONFIGURED"
    try:
        pct = Decimal(str(raw_pct))
        instrument = get_instrument(symbol)
    except (ArithmeticError, ValueError, KeyError):
        return None, "NOT_CONFIGURED"
    margin_rate = Decimal(instrument.margin_rate)
    multiplier = Decimal(instrument.multiplier)
    if pct <= ZERO or margin_rate <= ZERO or multiplier <= ZERO:
        return None, "NOT_CONFIGURED"
    capital = Decimal(instance.capital_slice)
    per_lot = Decimal(price) * multiplier * margin_rate
    if per_lot <= ZERO or capital <= ZERO:
        return None, "NOT_CONFIGURED"
    cap = (capital * pct / per_lot).to_integral_value(rounding="ROUND_FLOOR")
    return Quantity(cap), "INSTANCE_RISK_LIMITS"


def _spec_from_row(row: ProtectiveOrder) -> ProtectiveSpec:
    return ProtectiveSpec(
        protective_id=row.protective_id,
        kind=row.kind,
        trigger_price=Decimal(row.trigger_price),
        trigger_when=row.trigger_when,
        quantity=Quantity(Decimal(row.quantity)),
        position_direction=Direction(str(row.position_direction).upper()),
        instance_id=row.instance_id,
        oco_group=row.oco_group,
        status=row.status,
    )


def _walk_direction(positions: Sequence[DerivedPosition]) -> Direction | None:
    """旧合约持仓方向；双向并存返回 None（由调用方转人工）。"""
    long_qty = sum((Decimal(p.quantity) for p in positions if p.direction == "LONG"), ZERO)
    short_qty = sum((Decimal(p.quantity) for p in positions if p.direction == "SHORT"), ZERO)
    if long_qty > ZERO and short_qty > ZERO:
        return None
    if long_qty > ZERO:
        return Direction.LONG
    if short_qty > ZERO:
        return Direction.SHORT
    return None


async def local_positions(account_id: int) -> list[PositionSnapshot]:
    """逐实例本地持仓投影（保留真实 instance_id，供移仓归属勾稽）。

    复用 execution 公开端口 ``ExecutionPositionReadPort.account_positions``
    （内部 ``project_trades``）；锁仓检查仍用 ``lock_guard.local_positions``
    的账号级净额口径，两者互不影响。
    """
    async with database.session() as session:
        return list(await ExecutionPositionReadPort().account_positions(session, account_id))


def _local_manual_qty(
    local: Sequence[DerivedPosition | PositionSnapshot],
    *,
    contract: str,
    direction: Direction,
    strategy_instances: set[str],
) -> Decimal:
    """本地成交投影中的手工仓数量（排除策略实例与占位 instance）。"""
    total = ZERO
    for position in local:
        if position.contract != contract or position.direction != direction.value:
            continue
        if position.instance_id in strategy_instances or position.instance_id in _LOCAL_PLACEHOLDER_INSTANCES:
            continue
        total += Decimal(position.quantity)
    return total


def _local_avg_price(
    local: Sequence[DerivedPosition | PositionSnapshot],
    *,
    contract: str,
    direction: Direction,
) -> Decimal | None:
    """本地成交加权均价（柜台均价缺失时的旧仓基准价兜底，设计 §8）。

    仅用真实本地成交投影（排除 broker/account 占位行）；任一行缺均价或数量非正
    返回 ``None``（数据不完整时 fail-closed，不用部分行凑均价）。
    """
    total = ZERO
    weighted = ZERO
    for position in local:
        if position.contract != contract or position.direction != direction.value:
            continue
        if position.instance_id in _LOCAL_PLACEHOLDER_INSTANCES:
            continue
        quantity = Decimal(position.quantity)
        if quantity <= ZERO:
            continue
        if position.avg_price is None:
            return None
        total += quantity
        weighted += Decimal(position.avg_price) * quantity
    if total <= ZERO:
        return None
    return weighted / total


def _filter_protectives(
    protectives: Sequence[ProtectiveOrder],
    *,
    ownership_instance_id: str | None,
) -> tuple[list[ProtectiveOrder], list[str]]:
    """按归属过滤旧合约活动保护单（设计 §8）。

    只保留两类：活动 ownership 实例的单（策略组）、``instance_id IS NULL``
    的单（手工组）。其它实例（已停/同 symbol 其它实例）归入不匹配，不混组；
    返回 ``(matched, unmatched_ids)``，调用方标 ``MANUAL_REQUIRED``。
    """
    matched: list[ProtectiveOrder] = []
    unmatched: list[str] = []
    for row in protectives:
        is_manual = row.instance_id is None
        is_owner_strategy = ownership_instance_id is not None and str(row.instance_id) == ownership_instance_id
        if is_manual or is_owner_strategy:
            matched.append(row)
        else:
            unmatched.append(str(row.protective_id))
    return matched, unmatched


async def _build_candidate(
    account: RollAccount,
    event: ValidatedRollEvent,
    *,
    snapshot: BrokerPositionSnapshot,
    ownership: StrategyPositionOwnership | None,
    protectives: Sequence[ProtectiveOrder],
    local: Sequence[DerivedPosition | PositionSnapshot],
) -> RollCandidate | RollObservation:
    """按设计 §5 唯一算法勾稽；返回候选或观察（不建计划）。"""
    rows = [position for position in snapshot.positions if position.contract == event.old_contract]
    if not rows:
        return RollObservation(
            account.account_id,
            event.symbol,
            event.old_contract,
            event.new_contract,
            event.event_ts,
            OBS_NO_POSITION,
        )
    direction = _walk_direction(rows)
    if direction is None:
        return RollObservation(
            account.account_id,
            event.symbol,
            event.old_contract,
            event.new_contract,
            event.event_ts,
            OBS_MULTI_DIRECTION,
        )
    side = [position for position in rows if position.direction == direction.value]
    net = sum((Decimal(position.quantity) for position in side), ZERO)
    today = sum((Decimal(position.today_quantity) for position in side), ZERO)
    yesterday = sum((Decimal(position.yesterday_quantity) for position in side), ZERO)
    avg = _position_avg(side)

    strategy_instances: set[str] = set()
    strategy = ZERO
    blockers: list[str] = []
    if ownership is not None:
        strategy_instances.add(str(ownership.instance_id))
        if Decimal(ownership.remaining_qty) > ZERO:
            if ownership.contract != event.old_contract or ownership.direction != direction.value:
                # 归属与柜台不一致：不把该 ownership 当策略仓，转人工（不猜测）。
                blockers.append(BLOCK_OWNERSHIP_INCONSISTENT)
            else:
                strategy = Decimal(ownership.remaining_qty)

    non_strategy = net - strategy
    if non_strategy < ZERO:
        # strategy 超过柜台净持仓：差额无法解释，交 policy/预检转人工。
        strategy = net
        non_strategy = ZERO
        blockers.append(BLOCK_OWNERSHIP_INCONSISTENT)
    local_manual = _local_manual_qty(
        local,
        contract=event.old_contract,
        direction=direction,
        strategy_instances=strategy_instances,
    )
    if local_manual > non_strategy:
        blockers.append(BLOCK_LOCAL_TOTAL_EXCEEDS_BROKER)
    external = non_strategy - local_manual
    if external < ZERO:
        external = ZERO

    instance_id = ownership.instance_id if ownership is not None and strategy > ZERO else None
    matched_protectives, unmatched_protectives = _filter_protectives(protectives, ownership_instance_id=instance_id)
    if unmatched_protectives:
        # 旧合约存在不属于活动 ownership/手工组的保护单：归属无法确定，
        # 不混组自动迁移，转人工（设计 §8）。
        blockers.append(BLOCK_PROTECTIVE_OWNERSHIP_UNMATCHED)
    cap, cap_source = await _position_cap(instance_id, event.symbol, avg)
    quote_ready = await _quote_ready_provider(account.account_id, event.symbol, event.old_contract, account.environment)
    trades_avg = _local_avg_price(local, contract=event.old_contract, direction=direction)
    return RollCandidate(
        account_id=account.account_id,
        owner_id=int(account.owner_id) if account.owner_id is not None else 0,
        environment=account.environment,
        symbol=event.symbol,
        old_contract=event.old_contract,
        new_contract=event.new_contract,
        direction=direction,
        event_ts=event.event_ts,
        net_qty=Quantity(net),
        today_qty=Quantity(today),
        yesterday_qty=Quantity(yesterday),
        broker_avg_price=avg,
        strategy_qty=Quantity(strategy),
        manual_qty=Quantity(non_strategy),
        external_qty=Quantity(external),
        protectives=tuple(_spec_from_row(row) for row in matched_protectives),
        quote_ready=quote_ready,
        position_cap_remaining=cap,
        position_cap_source=cap_source,
        precheck_blockers=tuple(dict.fromkeys(blockers)),
        trades_avg_price=trades_avg,
    )


async def evaluate_manual_candidate(
    *,
    account_id: int,
    symbol: str,
    old_contract: str,
    new_contract: str,
    event_ts: datetime | None = None,
) -> RollCandidate | RollObservation:
    """手工创建/运维预检：复用自动检测的账号状态/快照/归属勾稽（只读）。

    与 ``detect`` 的差异仅事件来源：手工入口不读 validated 文件，也不要求
    16:30 窗口与当前主力一致（显式人工操作，用于 SIM 验收/运维）；但仍校验
    合约合法、账号 active、柜台快照新鲜度与归属勾稽。retained/disabled/
    无 owner/无仓等返回观察（不建计划），由 service 统一映射错误码。
    """
    moment = event_ts or now_cst()
    if (
        not str(symbol).strip()
        or old_contract == new_contract
        or not contract_is_valid(symbol, old_contract)
        or not contract_is_valid(symbol, new_contract)
    ):
        return RollObservation(
            account_id,
            symbol,
            old_contract,
            new_contract,
            moment,
            OBS_INVALID_CONTRACT,
        )
    event = ValidatedRollEvent(
        symbol=symbol,
        old_contract=old_contract,
        new_contract=new_contract,
        event_ts=moment,
        verified=True,
        validation="ok_manual",
    )
    accounts, error = await _runtime_accounts()
    if error is not None:
        return RollObservation(account_id, symbol, old_contract, new_contract, moment, OBS_ACCOUNTS_UNAVAILABLE, error)
    account = next((item for item in accounts if item.account_id == account_id), None)
    if account is None:
        # 账号未纳入运行时（未激活/账号不存在/registry 不可用）：不能预检。
        return RollObservation(
            account_id,
            symbol,
            old_contract,
            new_contract,
            moment,
            OBS_ACCOUNTS_UNAVAILABLE,
            f"account {account_id} not in runtime registry",
        )
    if account.is_disabled:
        return RollObservation(account.account_id, symbol, old_contract, new_contract, moment, OBS_DISABLED)
    if account.owner_id is None:
        return RollObservation(account.account_id, symbol, old_contract, new_contract, moment, OBS_OWNER_MISSING)
    if account.is_retained:
        # 设计 §17：retained 账号不自动移仓；手工入口同样不建计划。
        return RollObservation(account.account_id, symbol, old_contract, new_contract, moment, OBS_RETAINED)
    snapshot = await read_broker_positions(account.account_id)
    if snapshot.state != SNAPSHOT_OK:
        return RollObservation(
            account.account_id,
            symbol,
            old_contract,
            new_contract,
            moment,
            OBS_SNAPSHOT_UNAVAILABLE,
            snapshot.detail,
        )
    try:
        local = await local_positions(account.account_id)
    except Exception as exc:  # noqa: BLE001 - 本地投影不可用 → 无法拆分，转人工预检
        return RollObservation(
            account.account_id,
            symbol,
            old_contract,
            new_contract,
            moment,
            OBS_SNAPSHOT_UNAVAILABLE,
            f"local_positions_failed:{exc}",
        )
    ownership = (await _ownership_map({account.account_id}, {symbol})).get((account.account_id, symbol))
    protectives = (await _protective_map({account.account_id}, {old_contract})).get(
        (account.account_id, old_contract), ()
    )
    try:
        return await _build_candidate(
            account,
            event,
            snapshot=snapshot,
            ownership=ownership,
            protectives=protectives,
            local=local,
        )
    except Exception as exc:  # noqa: BLE001 - 单账号评估失败只返回观察，不抛给 API 层
        return RollObservation(
            account.account_id,
            symbol,
            old_contract,
            new_contract,
            moment,
            OBS_CANDIDATE_FAILED,
            str(exc),
        )


async def detect(
    day: date,
    *,
    event_path: str | Path | None = None,
    events: Sequence[ValidatedRollEvent] | None = None,
) -> DetectionReport:
    """执行一次检测（只读）。``day`` 为维护判定日或盘前实时事件日。

    ``events`` 显式传入时用于盘前 live 事件，不读 validated 文件；缺省仍读
    canonical ``roll_events_validated.json``。
    """
    if events is None:
        loaded, event_errors = load_validated_events(event_path)
    else:
        loaded, event_errors = list(events), ()
    window = _latest_events(loaded, day)
    conflicts = _conflicted_symbols(window)
    main_contracts: dict[str, str] = {}
    accounts, accounts_error = await _runtime_accounts()
    candidates: list[RollCandidate] = []
    observations: list[RollObservation] = []

    if accounts_error is not None:
        observations.append(RollObservation(None, None, None, None, None, OBS_ACCOUNTS_UNAVAILABLE, accounts_error))
        return DetectionReport(day, (), tuple(observations), event_errors, len(window))

    verified = [event for event in window if event.is_verified]
    for event in window:
        if event.is_verified:
            continue
        observations.append(
            RollObservation(
                None,
                event.symbol,
                event.old_contract,
                event.new_contract,
                event.event_ts,
                OBS_EVENT_UNVERIFIED,
                event.validation,
            )
        )
    for event in verified:
        if event.symbol in conflicts:
            observations.append(
                RollObservation(
                    None,
                    event.symbol,
                    event.old_contract,
                    event.new_contract,
                    event.event_ts,
                    OBS_EVENT_CONFLICT,
                )
            )
            continue
        if not contract_is_valid(event.symbol, event.old_contract) or not contract_is_valid(
            event.symbol, event.new_contract
        ):
            observations.append(
                RollObservation(
                    None,
                    event.symbol,
                    event.old_contract,
                    event.new_contract,
                    event.event_ts,
                    OBS_INVALID_CONTRACT,
                )
            )
            continue
        if event.symbol not in main_contracts:
            main_contracts[event.symbol] = _resolve_main_contract(event.symbol)
        current_main = main_contracts[event.symbol]
        if not current_main:
            # 主力解析不可用（TQ 快照与本地配置都缺）：不猜，不判定。
            observations.append(
                RollObservation(
                    None,
                    event.symbol,
                    event.old_contract,
                    event.new_contract,
                    event.event_ts,
                    OBS_MAIN_CONTRACT_UNAVAILABLE,
                )
            )
            continue
        if current_main.upper() != event.new_contract.upper():
            # validated 事件 old/new 与当前主力不一致（过期/错误事件）：不生成计划。
            observations.append(
                RollObservation(
                    None,
                    event.symbol,
                    event.old_contract,
                    event.new_contract,
                    event.event_ts,
                    OBS_MAIN_CONTRACT_MISMATCH,
                    f"current_main={current_main}",
                )
            )
            continue
        symbols = {event.symbol}
        account_ids = {account.account_id for account in accounts if not account.is_disabled}
        ownerships = await _ownership_map(account_ids, symbols)
        protectives = await _protective_map(account_ids, {event.old_contract})
        for account in accounts:
            if account.is_disabled:
                observations.append(
                    RollObservation(
                        account.account_id,
                        event.symbol,
                        event.old_contract,
                        event.new_contract,
                        event.event_ts,
                        OBS_DISABLED,
                    )
                )
                continue
            if account.owner_id is None:
                observations.append(
                    RollObservation(
                        account.account_id,
                        event.symbol,
                        event.old_contract,
                        event.new_contract,
                        event.event_ts,
                        OBS_OWNER_MISSING,
                    )
                )
                continue
            snapshot = await read_broker_positions(account.account_id)
            if snapshot.state != SNAPSHOT_OK:
                observations.append(
                    RollObservation(
                        account.account_id,
                        event.symbol,
                        event.old_contract,
                        event.new_contract,
                        event.event_ts,
                        OBS_SNAPSHOT_UNAVAILABLE,
                        snapshot.detail,
                    )
                )
                continue
            if account.is_retained:
                reason = (
                    OBS_RETAINED
                    if any(p.contract == event.old_contract for p in snapshot.positions)
                    else OBS_NO_POSITION
                )
                # 无仓也必须留 observed（设计 §4.2），不得静默 continue。
                observations.append(
                    RollObservation(
                        account.account_id,
                        event.symbol,
                        event.old_contract,
                        event.new_contract,
                        event.event_ts,
                        reason,
                    )
                )
                continue
            try:
                local = await local_positions(account.account_id)
            except Exception as exc:  # noqa: BLE001 - 本地投影不可用 → 无法拆分，转人工
                observations.append(
                    RollObservation(
                        account.account_id,
                        event.symbol,
                        event.old_contract,
                        event.new_contract,
                        event.event_ts,
                        OBS_SNAPSHOT_UNAVAILABLE,
                        f"local_positions_failed:{exc}",
                    )
                )
                continue
            try:
                result = await _build_candidate(
                    account,
                    event,
                    snapshot=snapshot,
                    ownership=ownerships.get((account.account_id, event.symbol)),
                    protectives=protectives.get((account.account_id, event.old_contract), ()),
                    local=local,
                )
            except Exception as exc:  # noqa: BLE001 - 单账号评估失败不得中止整轮检测
                observations.append(
                    RollObservation(
                        account.account_id,
                        event.symbol,
                        event.old_contract,
                        event.new_contract,
                        event.event_ts,
                        OBS_CANDIDATE_FAILED,
                        str(exc),
                    )
                )
                continue
            if isinstance(result, RollCandidate):
                candidates.append(result)
            else:
                observations.append(result)
    return DetectionReport(
        day,
        tuple(candidates),
        tuple(observations),
        event_errors,
        len(window),
    )


__all__ = [
    "BLOCK_LOCAL_TOTAL_EXCEEDS_BROKER",
    "BLOCK_OWNERSHIP_INCONSISTENT",
    "BLOCK_PROTECTIVE_OWNERSHIP_UNMATCHED",
    "DetectionReport",
    "OBS_ACCOUNTS_UNAVAILABLE",
    "OBS_CANDIDATE_FAILED",
    "OBS_DISABLED",
    "OBS_EVENT_CONFLICT",
    "OBS_EVENT_UNVERIFIED",
    "OBS_INVALID_CONTRACT",
    "OBS_MAIN_CONTRACT_MISMATCH",
    "OBS_MAIN_CONTRACT_UNAVAILABLE",
    "OBS_MULTI_DIRECTION",
    "OBS_NO_POSITION",
    "OBS_OWNER_MISSING",
    "OBS_RETAINED",
    "OBS_SNAPSHOT_UNAVAILABLE",
    "ROLL_EVENTS_VALIDATED_PATH",
    "RollAccount",
    "RollCandidate",
    "RollObservation",
    "ValidatedRollEvent",
    "contract_is_valid",
    "detect",
    "evaluate_manual_candidate",
    "event_trading_day",
    "load_validated_events",
]
