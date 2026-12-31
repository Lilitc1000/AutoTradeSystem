"""权威合约主数据服务：CTP/TQ 幂等合并 upsert、按品种+合约查询与挂牌校验。

设计（contract_master_source_research.md）：
- 新增独立 ``contract_masters`` 表（不改既有 ``instruments`` 语义）；
- CTP 是生命周期/日期/交易状态权威源；TQ 补涨跌停等日参数与缺失字段；
- 幂等 upsert 冲突合并，不互相清空已有字段；来源合成为 ``CTP``/``TQ``/``CTP+TQ``；
- Trade Guard 预检与真实出口共用 ``validate_contract_master``：未挂牌/未上市/
  已到期/不可交易/限价越界/限价单手数越界/主数据不完整均 fail-closed（空表不会跳过校验）；
- 开仓（OPEN）单笔上限与当日累计 ``open_limit`` 由 ``validate_open_limits`` 校验：
  LIMIT 用 ``open_max_limit_order_volume``、MARKET 用
  ``open_max_market_order_volume``；累计按账号+合约+交易日汇总 OPEN 尝试；
  字段缺失不拒绝（返回缺失字段名，由调用方记录可观测原因）；
- 撤单不经过本校验；平仓/保护单与新开仓一律校验（一致 T/ZQX：不可交易合约
  任何新报单都不得到达柜台）。

边界：不直接调用网络/CTP/TQ；数据采集在 scripts/data 与 trade_gateway/worker。
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ....common.beijing_time import to_cst
from ....common.instrument_registry import known_symbols
from ...infrastructure.persistence.models import ContractMaster
from .trade_guard_policy import TradeGuardBlocked

logger = logging.getLogger(__name__)

SOURCE_CTP = "CTP"
SOURCE_TQ = "TQ"
SOURCE_TEST = "TEST"

LIFE_PRE_LISTED = "PRE_LISTED"
LIFE_TRADING = "TRADING"
LIFE_SUSPENDED = "SUSPENDED"
LIFE_EXPIRED = "EXPIRED"
LIFE_DELISTED = "DELISTED"
LIFE_UNKNOWN = "UNKNOWN"

# 国内六大期货交易所；TQ 的 KQD/外盘等不写入合约主数据。
DOMESTIC_FUTURES_EXCHANGES = frozenset({"SHFE", "DCE", "CZCE", "CFFEX", "INE", "GFEX"})

# CTP 曾见过的活跃合约连续缺席 TQ 成功同步达到该次数才降级 DELISTED。
TQ_ABSENT_DEGRADE_THRESHOLD = 2

_NON_TRADING_LIFE = frozenset({LIFE_PRE_LISTED, LIFE_SUSPENDED, LIFE_EXPIRED, LIFE_DELISTED, LIFE_UNKNOWN})

# CTP InstLifePhase 常见取值映射（'0'未上市/'1'上市/'2'暂停交易/'3'到期/'4'退市）。
_CTP_LIFE_PHASE_MAP: dict[str, str] = {
    "0": LIFE_PRE_LISTED,
    "1": LIFE_TRADING,
    "2": LIFE_SUSPENDED,
    "3": LIFE_EXPIRED,
    "4": LIFE_DELISTED,
}


_SYMBOL_CANONICAL_CACHE: dict[str, str] | None = None


def bare_contract_code(raw: object) -> str:
    """去掉 TQ/CTP 合约代码的交易所前缀（``SHFE.ag2702`` → ``ag2702``）。

    系统 ``OrderCommand.contract`` 是裸代码；主数据落库必须与之一致。仅在存在
    最后一个 ``.`` 分隔符时取后缀，不改变普通裸代码。
    """
    text = str(raw or "").strip()
    if "." in text:
        text = text.rsplit(".", 1)[-1].strip()
    return text


def canonical_symbol(raw: object) -> str:
    """把来源 product_id 对齐现有品种注册表大小写（如 ``sf``→``SF``）。

    注册表无此品种时保留原值；不凭猜测创建新 symbol。
    """
    global _SYMBOL_CANONICAL_CACHE
    text = str(raw or "").strip()
    if not text:
        return text
    if _SYMBOL_CANONICAL_CACHE is None:
        _SYMBOL_CANONICAL_CACHE = {item.lower(): item for item in known_symbols()}
    return _SYMBOL_CANONICAL_CACHE.get(text.lower(), text)


def map_ctp_life_phase(raw: object) -> str | None:
    """CTP ``InstLifePhase`` 原始值 → 规范化生命周期；未知值返回 ``UNKNOWN``。"""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    return _CTP_LIFE_PHASE_MAP.get(text, LIFE_UNKNOWN)


@dataclass(frozen=True)
class ContractMasterInput:
    """一条待 upsert 的合约主数据（CTP/TQ 采集端已做字段类型归一）。"""

    exchange: str
    contract: str
    symbol: str
    name: str = ""
    tick_size: Decimal | None = None
    multiplier: Decimal | None = None
    open_date: date | None = None
    expire_date: date | None = None
    life_phase: str | None = None
    is_trading: bool | None = None
    upper_limit: Decimal | None = None
    lower_limit: Decimal | None = None
    max_limit_order_volume: int | None = None
    min_limit_order_volume: int | None = None
    open_limit: Decimal | None = None
    open_max_limit_order_volume: Decimal | None = None
    open_min_limit_order_volume: Decimal | None = None
    open_max_market_order_volume: Decimal | None = None
    open_min_market_order_volume: Decimal | None = None
    margin_rate: Decimal | None = None
    last_seen_ctp_at: datetime | None = None
    last_seen_tq_at: datetime | None = None
    tq_absent_count: int = 0
    raw: dict[str, Any] | None = None


def _json_safe(value: Any) -> Any:
    """把 raw 转成 JSONB 可序列化结构（Decimal/date/datetime 转字符串）。"""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_safe(item) for item in value]
    return str(value)


def parse_ctp_date(raw: object) -> date | None:
    """CTP ``YYYYMMDD`` 日期字符串/整数 → date；空/非法返回 None。"""
    if raw is None:
        return None
    text = str(raw).strip()
    if len(text) != 8 or not text.isdigit():
        return None
    try:
        return date(int(text[:4]), int(text[4:6]), int(text[6:8]))
    except ValueError:
        return None


def _optional_decimal(raw: object, *, positive: bool = False) -> Decimal | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        number = Decimal(text)
    except (ArithmeticError, ValueError):
        return None
    if not number.is_finite():
        return None
    if positive and number <= 0:
        return None
    return number


def _optional_int(raw: object, *, positive: bool = False) -> int | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        number = int(Decimal(text))
    except (ArithmeticError, ValueError):
        return None
    if positive and number <= 0:
        return None
    return number


def parse_ctp_instrument_row(row: Mapping[str, Any]) -> ContractMasterInput | None:
    """把 CTP ``ReqQryInstrument`` 快照行（字符串字段）解析为 ContractMasterInput。

    非期货产品（``ProductClass`` 存在且非 ``"1"``）或缺少 InstrumentID/
    ExchangeID/ProductID 的行返回 None；缺失/非法字段转 None 不阻断入库。
    """
    raw_contract = str(row.get("InstrumentID") or "").strip()
    contract = bare_contract_code(raw_contract)
    exchange = str(row.get("ExchangeID") or "").strip().upper()
    if not exchange and "." in raw_contract:
        exchange = raw_contract.rsplit(".", 1)[0].strip().upper()
    symbol = canonical_symbol(str(row.get("ProductID") or "").strip())
    if not contract or not exchange or not symbol:
        return None
    product_class = str(row.get("ProductClass") or "").strip()
    if product_class and product_class != "1":
        return None
    raw_is_trading = row.get("IsTrading")
    is_trading: bool | None
    if raw_is_trading is None or str(raw_is_trading).strip() == "":
        is_trading = None
    else:
        is_trading = str(raw_is_trading).strip() in {"1", "true", "True"}
    margin_rate = _optional_decimal(row.get("LongMarginRatio"), positive=True)
    if margin_rate is not None and margin_rate > 1:
        margin_rate = None
    return ContractMasterInput(
        exchange=exchange,
        contract=contract,
        symbol=symbol,
        name=str(row.get("InstrumentName") or symbol or contract).strip(),
        tick_size=_optional_decimal(row.get("PriceTick"), positive=True),
        multiplier=_optional_decimal(row.get("VolumeMultiple"), positive=True),
        open_date=parse_ctp_date(row.get("OpenDate")),
        expire_date=parse_ctp_date(row.get("ExpireDate")),
        life_phase=map_ctp_life_phase(row.get("InstLifePhase")),
        is_trading=is_trading,
        max_limit_order_volume=_optional_int(row.get("MaxLimitOrderVolume"), positive=True),
        min_limit_order_volume=_optional_int(row.get("MinLimitOrderVolume"), positive=True),
        margin_rate=margin_rate,
        raw={str(key): _json_safe(value) for key, value in row.items()},
    )


def _combine_source(existing: str | None, incoming: str) -> str:
    parts = {part for part in str(existing or "").split("+") if part}
    parts.add(incoming)
    ordered = [part for part in (SOURCE_CTP, SOURCE_TQ) if part in parts]
    ordered.extend(sorted(parts - {SOURCE_CTP, SOURCE_TQ}))
    return "+".join(ordered)


def _merge_raw(existing: Any, source: str, incoming: dict[str, Any] | None) -> Any:
    if incoming is None:
        return existing
    base = dict(existing) if isinstance(existing, dict) else {}
    base[source] = _json_safe(incoming)
    return base


def _apply_ctp(row: ContractMaster, record: ContractMasterInput) -> None:
    """CTP 权威字段覆盖（仅非 None/非空值；不清空既有 TQ 涨跌停等）。"""
    for field in (
        "exchange",
        "tick_size",
        "multiplier",
        "open_date",
        "expire_date",
        "life_phase",
        "is_trading",
        "max_limit_order_volume",
        "min_limit_order_volume",
        "margin_rate",
    ):
        value = getattr(record, field)
        if value is not None:
            setattr(row, field, value)
    if record.name:
        row.name = record.name


def _apply_tq(row: ContractMaster, record: ContractMasterInput, *, has_ctp: bool) -> None:
    """TQ 补涨跌停/开仓限额等日参数；无 CTP 时可刷新生命周期/日期，有 CTP 时只补空缺。

    TQ 是开仓限额日参数的唯一来源：非 None 即刷新，None 保留旧值（不清空）；
    CTP 合并路径不写 open_* 列，因此 CTP 刷新后 TQ 开仓限额仍在。
    """
    for field in (
        "upper_limit",
        "lower_limit",
        "open_limit",
        "open_max_limit_order_volume",
        "open_min_limit_order_volume",
        "open_max_market_order_volume",
        "open_min_market_order_volume",
    ):
        value = getattr(record, field)
        if value is not None:
            setattr(row, field, value)
    for field in (
        "exchange",
        "name",
        "tick_size",
        "multiplier",
        "max_limit_order_volume",
        "min_limit_order_volume",
        "margin_rate",
    ):
        value = getattr(record, field)
        if value is None or (field in {"exchange", "name"} and value == ""):
            continue
        current = getattr(row, field)
        if not has_ctp or current is None or (field in {"exchange", "name"} and not current):
            setattr(row, field, value)
    for field in ("open_date", "expire_date", "life_phase", "is_trading"):
        value = getattr(record, field)
        if value is None:
            continue
        current = getattr(row, field)
        if not has_ctp or current is None:
            setattr(row, field, value)


def _contract_is_active(row: ContractMaster) -> bool:
    """当前是否处于可交易活跃态（用于 TQ 缺席降级）。"""
    phase = str(row.life_phase or "").strip().upper() or None
    return (row.is_trading is True and phase in (None, LIFE_TRADING)) or (
        row.is_trading is None and phase == LIFE_TRADING
    )


async def _expire_past_contracts(session: AsyncSession, *, now: datetime) -> int:
    """expire_date < 当日（CST 自然日）→ EXPIRED/不可交易；到期日当天仍可交易。"""
    rows = (
        (
            await session.execute(
                select(ContractMaster).where(
                    ContractMaster.expire_date.is_not(None),
                    ContractMaster.expire_date < to_cst(now).date(),
                )
            )
        )
        .scalars()
        .all()
    )
    changed = 0
    for row in rows:
        if row.life_phase == LIFE_EXPIRED and row.is_trading is False:
            continue
        row.life_phase, row.is_trading, row.updated_at = LIFE_EXPIRED, False, now
        changed += 1
    return changed


async def _mark_tq_absent_contracts(session: AsyncSession, *, visible: set[tuple[str, str]], now: datetime) -> int:
    """推进 CTP 可见但本次 TQ 缺席的活跃合约计数；连续 2 次缺席 → DELISTED（幂等）。"""
    rows = (
        (await session.execute(select(ContractMaster).where(ContractMaster.last_seen_ctp_at.is_not(None))))
        .scalars()
        .all()
    )
    changed = 0
    for row in rows:
        if (str(row.symbol), str(row.contract)) in visible or not _contract_is_active(row):
            continue
        count = int(row.tq_absent_count or 0) + 1
        row.tq_absent_count, row.updated_at, changed = count, now, changed + 1
        if count >= TQ_ABSENT_DEGRADE_THRESHOLD:
            row.life_phase, row.is_trading = LIFE_DELISTED, False
            logger.info("合约 %s/%s 连续 %d 次 TQ 成功同步缺席，降级 DELISTED", row.symbol, row.contract, count)
    return changed


async def upsert_contract_masters(
    db: Any,
    records: Sequence[ContractMasterInput],
    *,
    source: str,
    source_ts: datetime | None = None,
    mark_absence: bool = True,
) -> int:
    """幂等批量 upsert（返回有效记录数）；CTP/TQ 冲突按来源规则合并。

    生命周期/可见性副作用（仅在本次有有效记录时执行，空/失败同步不触发）：
    - CTP 成功刷新：本次返回合约写 ``last_seen_ctp_at``；不因单账号快照缺席降级；
    - TQ 成功同步：本次可见合约写 ``last_seen_tq_at`` 并清零 ``tq_absent_count``；
      ``mark_absence=True`` 时，曾由 CTP 见过且当前活跃但本次缺席的合约累计缺席
      次数，连续 2 次成功同步缺席降级 ``DELISTED``/不可交易；TQ-only 不自动降级；
      部分快照（CLI ``--limit`` / 单次查询失败）应传 ``mark_absence=False``；
    - CTP/TQ 成功刷新/同步均把 ``expire_date < 当日``（CST 自然日，到期日当天
      仍可交易）置 ``EXPIRED``/``is_trading=False``。
    """
    now = source_ts or datetime.now(UTC)
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    normalized: dict[tuple[str, str], ContractMasterInput] = {}
    for record in records:
        contract = str(record.contract or "").strip()
        symbol = str(record.symbol or "").strip()
        exchange = str(record.exchange or "").strip()
        if not contract or not symbol or not exchange:
            logger.warning("跳过缺少 exchange/contract/symbol 的合约主数据：%r", record)
            continue
        normalized[(symbol, contract)] = ContractMasterInput(
            exchange=exchange,
            contract=contract,
            symbol=symbol,
            name=str(record.name or "").strip(),
            tick_size=record.tick_size,
            multiplier=record.multiplier,
            open_date=record.open_date,
            expire_date=record.expire_date,
            life_phase=(record.life_phase or None),
            is_trading=record.is_trading,
            upper_limit=record.upper_limit,
            lower_limit=record.lower_limit,
            max_limit_order_volume=record.max_limit_order_volume,
            min_limit_order_volume=record.min_limit_order_volume,
            open_limit=record.open_limit,
            open_max_limit_order_volume=record.open_max_limit_order_volume,
            open_min_limit_order_volume=record.open_min_limit_order_volume,
            open_max_market_order_volume=record.open_max_market_order_volume,
            open_min_market_order_volume=record.open_min_market_order_volume,
            margin_rate=record.margin_rate,
            last_seen_ctp_at=record.last_seen_ctp_at,
            last_seen_tq_at=record.last_seen_tq_at,
            tq_absent_count=max(0, int(record.tq_absent_count or 0)),
            raw=record.raw,
        )
    if not normalized:
        return 0
    is_tq_sync = source == SOURCE_TQ
    keys = list(normalized)
    async with db.session() as session:
        existing_rows = (
            (await session.execute(select(ContractMaster).where(ContractMaster.contract.in_([key[1] for key in keys]))))
            .scalars()
            .all()
        )
        existing = {(row.symbol, row.contract): row for row in existing_rows}
        for key in keys:
            record = normalized[key]
            row = existing.get(key)
            if row is None:
                row = ContractMaster(
                    exchange=record.exchange,
                    contract=record.contract,
                    symbol=record.symbol,
                    name=record.name,
                    tick_size=record.tick_size,
                    multiplier=record.multiplier,
                    open_date=record.open_date,
                    expire_date=record.expire_date,
                    life_phase=record.life_phase,
                    is_trading=record.is_trading,
                    upper_limit=record.upper_limit,
                    lower_limit=record.lower_limit,
                    max_limit_order_volume=record.max_limit_order_volume,
                    min_limit_order_volume=record.min_limit_order_volume,
                    open_limit=record.open_limit,
                    open_max_limit_order_volume=record.open_max_limit_order_volume,
                    open_min_limit_order_volume=record.open_min_limit_order_volume,
                    open_max_market_order_volume=record.open_max_market_order_volume,
                    open_min_market_order_volume=record.open_min_market_order_volume,
                    margin_rate=record.margin_rate,
                    last_seen_ctp_at=record.last_seen_ctp_at,
                    last_seen_tq_at=record.last_seen_tq_at,
                    tq_absent_count=max(0, int(record.tq_absent_count or 0)),
                    source=source,
                    source_ts=now,
                    updated_at=now,
                    raw=_merge_raw(None, source, record.raw),
                )
                if source == SOURCE_CTP:
                    row.last_seen_ctp_at = record.last_seen_ctp_at or now
                elif is_tq_sync:
                    row.last_seen_tq_at = record.last_seen_tq_at or now
                    row.tq_absent_count = 0
                session.add(row)
                existing[key] = row
                continue
            old_source = str(row.source or "")
            has_ctp = SOURCE_CTP in old_source.split("+")
            if source == SOURCE_CTP:
                _apply_ctp(row, record)
                row.last_seen_ctp_at = record.last_seen_ctp_at or now
            else:
                _apply_tq(row, record, has_ctp=has_ctp)
                if is_tq_sync:
                    row.last_seen_tq_at = record.last_seen_tq_at or now
                    row.tq_absent_count = 0
            row.source = _combine_source(old_source, source)
            row.source_ts = now
            row.updated_at = now
            row.raw = _merge_raw(row.raw, source, record.raw)
        if source == SOURCE_CTP or is_tq_sync:
            expired = await _expire_past_contracts(session, now=now)
            if expired:
                logger.info(
                    "合约主数据日期到期降级：%d 条（expire_date < %s）",
                    expired,
                    to_cst(now).date().isoformat(),
                )
        if is_tq_sync and mark_absence:
            absent = await _mark_tq_absent_contracts(session, visible=set(normalized), now=now)
            if absent:
                logger.info("TQ 成功同步缺席计数更新：%d 条", absent)
    return len(normalized)


async def load_contract_master(session: AsyncSession, symbol: str, contract: str) -> ContractMaster | None:
    """按 (symbol, contract) 精确查询合约主数据。"""
    return (
        await session.execute(
            select(ContractMaster).where(ContractMaster.symbol == str(symbol), ContractMaster.contract == str(contract))
        )
    ).scalar_one_or_none()


async def get_contract_master(db: Any, symbol: str, contract: str) -> ContractMaster | None:
    """开启短会话查询单条合约主数据（管理/同步/诊断用）。"""
    async with db.session() as session:
        return await load_contract_master(session, symbol, contract)


def validate_open_limits(
    master: ContractMaster,
    *,
    contract: str,
    price_type: str,
    quantity: Decimal,
    used_today: Decimal,
) -> list[str]:
    """校验 OPEN 单笔上限与当日累计 ``open_limit``；返回缺失字段名（不拒绝）。

    口径：
    - 单笔上限按最终指令 ``price_type`` 取字段：LIMIT 用
      ``open_max_limit_order_volume``，MARKET 用 ``open_max_market_order_volume``；
    - 执行器对带行情参考价的 MARKET 会先转成 LIMIT 追价再进入真实出口，
      此时出口按 LIMIT 口径复核；无行情时 MARKET 原样提交，才按市价口径校验；
      预检可能看到原始 MARKET 指令，最终以真实出口的最终指令为准；
    - 当日累计按调用方汇总的 ``used_today``（账号+合约+交易日、仅 OPEN 尝试，
      不含 NOT_SENT）加本次数量与 ``open_limit`` 比较；
    - 单笔用 LIMIT 字段缺省时不校单笔；``open_limit`` 缺省时不校累计；
      对应字段名加入返回列表，由调用方记录日志/attempt detail（缺失不拒绝）；
    - ``open_min_*`` 仅入库保留，不在此强制校验；
    - 超限抛 ``TradeGuardBlocked``：单笔 422 ``CONTRACT_OPEN_VOLUME_OUT_OF_BOUNDS``，
      累计 409 ``CONTRACT_OPEN_LIMIT_EXCEEDED``。
    """
    missing: list[str] = []
    quantity_value = Decimal(quantity)
    used_value = Decimal(used_today)
    price_type_text = str(price_type or "").strip().upper()
    is_market = price_type_text == "MARKET"
    volume_field = "open_max_market_order_volume" if is_market else "open_max_limit_order_volume"
    volume_label = "市价开仓单笔上限" if is_market else "限价开仓单笔上限"
    volume_limit = getattr(master, volume_field)
    if volume_limit is None:
        missing.append(volume_field)
    elif quantity_value > Decimal(volume_limit):
        raise TradeGuardBlocked(
            "CONTRACT_OPEN_VOLUME_OUT_OF_BOUNDS",
            f"交易保护：合约 {contract} 开仓单笔手数 {quantity_value} 超过{volume_label} {volume_limit} 手",
            http_status=422,
            context={
                "contract": contract,
                "price_type": price_type_text,
                "quantity": str(quantity_value),
                "limit": str(volume_limit),
                "field": volume_field,
            },
        )
    daily_limit = master.open_limit
    if daily_limit is None:
        missing.append("open_limit")
    else:
        new_total = used_value + quantity_value
        if new_total > Decimal(daily_limit):
            raise TradeGuardBlocked(
                "CONTRACT_OPEN_LIMIT_EXCEEDED",
                f"交易保护：合约 {contract} 当日累计开仓 {new_total} 手超过开仓限额 {daily_limit} 手",
                http_status=409,
                context={
                    "contract": contract,
                    "quantity": str(quantity_value),
                    "used_today": str(used_value),
                    "new_total": str(new_total),
                    "open_limit": str(daily_limit),
                },
            )
    return missing


def validate_contract_master(
    master: ContractMaster | None,
    *,
    contract: str,
    trading_day: date,
    quantity: Decimal,
    price_type: str,
    limit_price: Decimal | None,
) -> None:
    """校验最终 OrderCommand 的合约挂牌/交易日/限价边界；失败抛 TradeGuardBlocked。

    - 主数据缺失：CONTRACT_NOT_LISTED；
    - 未到上市日：CONTRACT_NOT_YET_LISTED；
    - 已过到期日（到期日当天仍可交易）：CONTRACT_EXPIRED；
    - 生命周期/交易状态不可交易：CONTRACT_NOT_TRADING；
    - 主数据缺到期日或交易状态不可判定：CONTRACT_MASTER_UNAVAILABLE；
    - LIMIT 且上下限非空时越界：LIMIT_PRICE_OUT_OF_BOUNDS（MARKET/无涨跌停跳过）；
    - LIMIT 且主数据含单笔手数上下限时越界：CONTRACT_ORDER_VOLUME_OUT_OF_BOUNDS
      （MARKET 跳过；字段缺失时不判定）。
    """
    if master is None:
        raise TradeGuardBlocked(
            "CONTRACT_NOT_LISTED",
            f"交易保护：合约 {contract} 未在合约主数据中（未挂牌或不可交易）",
            http_status=422,
            context={"contract": contract, "trading_day": trading_day.isoformat()},
        )
    if master.open_date is not None and trading_day < master.open_date:
        raise TradeGuardBlocked(
            "CONTRACT_NOT_YET_LISTED",
            f"交易保护：合约 {contract} 尚未上市（上市日 {master.open_date.isoformat()}）",
            http_status=422,
            context={
                "contract": contract,
                "trading_day": trading_day.isoformat(),
                "open_date": master.open_date.isoformat(),
            },
        )
    phase = str(master.life_phase or "").strip().upper() or None
    if phase == LIFE_PRE_LISTED:
        raise TradeGuardBlocked(
            "CONTRACT_NOT_YET_LISTED",
            f"交易保护：合约 {contract} 尚未上市",
            http_status=422,
            context={"contract": contract, "life_phase": phase},
        )
    if master.expire_date is None:
        raise TradeGuardBlocked(
            "CONTRACT_MASTER_UNAVAILABLE",
            f"交易保护：合约 {contract} 主数据缺少到期日，无法确认可交易状态",
            http_status=409,
            context={"contract": contract},
        )
    if trading_day > master.expire_date:
        raise TradeGuardBlocked(
            "CONTRACT_EXPIRED",
            f"交易保护：合约 {contract} 已到期（到期日 {master.expire_date.isoformat()}）",
            http_status=422,
            context={
                "contract": contract,
                "trading_day": trading_day.isoformat(),
                "expire_date": master.expire_date.isoformat(),
            },
        )
    if master.is_trading is None and phase is None:
        raise TradeGuardBlocked(
            "CONTRACT_MASTER_UNAVAILABLE",
            f"交易保护：合约 {contract} 主数据缺少交易状态，无法确认可交易",
            http_status=409,
            context={"contract": contract},
        )
    if (
        master.is_trading is False
        or (phase is not None and phase in _NON_TRADING_LIFE)
        or (master.is_trading is None and phase != LIFE_TRADING)
    ):
        raise TradeGuardBlocked(
            "CONTRACT_NOT_TRADING",
            f"交易保护：合约 {contract} 当前不可交易（交易状态停用）",
            http_status=422,
            context={
                "contract": contract,
                "is_trading": master.is_trading,
                "life_phase": phase,
            },
        )
    if str(price_type) == "LIMIT" and limit_price is not None:
        lower = master.lower_limit
        upper = master.upper_limit
        out_of_bounds = (lower is not None and limit_price < lower) or (upper is not None and limit_price > upper)
        if out_of_bounds:
            lower_text = str(lower) if lower is not None else "—"
            upper_text = str(upper) if upper is not None else "—"
            raise TradeGuardBlocked(
                "LIMIT_PRICE_OUT_OF_BOUNDS",
                f"交易保护：限价 {limit_price} 超出合约涨跌停范围 [{lower_text}, {upper_text}]",
                http_status=422,
                context={
                    "contract": contract,
                    "limit_price": str(limit_price),
                    "lower_limit": str(lower) if lower is not None else None,
                    "upper_limit": str(upper) if upper is not None else None,
                },
            )
    if str(price_type) == "LIMIT":
        quantity_value = Decimal(quantity)
        min_volume = master.min_limit_order_volume
        max_volume = master.max_limit_order_volume
        below_min = min_volume is not None and quantity_value < Decimal(min_volume)
        above_max = max_volume is not None and quantity_value > Decimal(max_volume)
        if below_min or above_max:
            min_text = str(min_volume) if min_volume is not None else "—"
            max_text = str(max_volume) if max_volume is not None else "—"
            raise TradeGuardBlocked(
                "CONTRACT_ORDER_VOLUME_OUT_OF_BOUNDS",
                f"交易保护：合约 {contract} 限价单手数 {quantity_value} 超出允许范围 [{min_text}, {max_text}]",
                http_status=422,
                context={
                    "contract": contract,
                    "quantity": str(quantity_value),
                    "min_limit_order_volume": min_volume,
                    "max_limit_order_volume": max_volume,
                },
            )


__all__ = [
    "LIFE_DELISTED",
    "LIFE_EXPIRED",
    "LIFE_PRE_LISTED",
    "LIFE_SUSPENDED",
    "LIFE_TRADING",
    "LIFE_UNKNOWN",
    "SOURCE_CTP",
    "SOURCE_TEST",
    "SOURCE_TQ",
    "DOMESTIC_FUTURES_EXCHANGES",
    "TQ_ABSENT_DEGRADE_THRESHOLD",
    "ContractMasterInput",
    "bare_contract_code",
    "canonical_symbol",
    "get_contract_master",
    "load_contract_master",
    "map_ctp_life_phase",
    "parse_ctp_date",
    "parse_ctp_instrument_row",
    "upsert_contract_masters",
    "validate_contract_master",
    "validate_open_limits",
]
