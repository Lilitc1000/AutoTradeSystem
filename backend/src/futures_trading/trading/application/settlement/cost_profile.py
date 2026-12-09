"""品种成本配置服务（Wave RC-B1，设计 §4/§8/§9/§11）。

职责：
- ``instrument_cost_profiles`` 版本化落库：按 ``(symbol, effective_from)`` 唯一，
  新增费率只插新版本、不覆盖旧行；``effective_from`` 必须晚于该品种最新版本，
  重复/乱序一律 409 ``COST_PROFILE_OVERLAP``；
- ORM 行 → domain ``CostProfile`` 严格转换：坏行（非法枚举、负费率、越界保证金、
  滑点 NONE 非 0）一律 fail-closed ``COST_PROFILE_INCOMPLETE``，不静默纠偏；
- 按交易日解析：``effective_from <= as_of`` 取最新版本；无版本
  ``COST_PROFILE_NOT_FOUND``，不用内置/近似值兜底（INV-COST-13）；
- ``build_backtest_cost_model`` 供 A2 回测冻结快照（经典/IR/CODE 同源）；
  ``build_cost_model`` 供后续实盘（RC-D）取当日版本，当前未接实盘。

迁移已 seed 常用品种的品种级 ``EXCHANGE_DEFAULT`` 基准（合约例外只写 note）；
未 seed 品种首次使用仍然 fail-closed，后续批次补齐/校准。
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from futures_trading.common.cost_contract import CommissionMode, CostProfile, CostSource, SlippageMode

from ....common.errors import DomainError
from ....common.trading_calendar import is_holiday_margin_day
from ...domain.service.cost_model import CostModel
from ...infrastructure.persistence.database import database
from ...infrastructure.persistence.models import InstrumentCostProfile

COST_PROFILE_NOT_FOUND = "COST_PROFILE_NOT_FOUND"
COST_PROFILE_INCOMPLETE = "COST_PROFILE_INCOMPLETE"
COST_PROFILE_OVERLAP = "COST_PROFILE_OVERLAP"
COST_PROFILE_FORBIDDEN = "COST_PROFILE_FORBIDDEN"

# 可由 API/内部调用写入的 profile 字段（version 由服务计算，不接受外部覆盖）。
_PROFILE_FIELDS = (
    "effective_from",
    "exchange",
    "commission_mode",
    "open_per_lot",
    "open_rate",
    "close_per_lot",
    "close_rate",
    "close_today_per_lot",
    "close_today_rate",
    "close_yesterday_per_lot",
    "close_yesterday_rate",
    "broker_per_lot_fee",
    "broker_rate",
    "min_commission_per_order",
    "margin_exchange_rate",
    "margin_broker_rate",
    "margin_holiday_rate",
    "margin_holiday_multiplier",
    "slippage_mode",
    "slippage_value",
    "source",
    "note",
)


class CostProfileError(Exception):
    """成本配置业务错误（稳定错误码 + HTTP 状态码，路由层转统一错误体）。"""

    def __init__(self, status_code: int, code: str, message: str, **context: Any) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.context = context


def _decimal(value: Decimal | None) -> str | None:
    return None if value is None else str(value)


def profile_view(profile: CostProfile) -> dict[str, Any]:
    """domain ``CostProfile`` → API 视图（Decimal 用字符串，禁止 float）。"""
    return {
        "symbol": profile.symbol,
        "effective_from": profile.effective_from.isoformat(),
        "exchange": profile.exchange,
        "commission_mode": profile.commission_mode.value,
        "open_per_lot": _decimal(profile.open_per_lot),
        "open_rate": _decimal(profile.open_rate),
        "close_per_lot": _decimal(profile.close_per_lot),
        "close_rate": _decimal(profile.close_rate),
        "close_today_per_lot": _decimal(profile.close_today_per_lot),
        "close_today_rate": _decimal(profile.close_today_rate),
        "close_yesterday_per_lot": _decimal(profile.close_yesterday_per_lot),
        "close_yesterday_rate": _decimal(profile.close_yesterday_rate),
        "broker_per_lot_fee": _decimal(profile.broker_per_lot_fee),
        "broker_rate": _decimal(profile.broker_rate),
        "min_commission_per_order": _decimal(profile.min_commission_per_order),
        "margin_exchange_rate": _decimal(profile.margin_exchange_rate),
        "margin_broker_rate": _decimal(profile.margin_broker_rate),
        "margin_holiday_rate": _decimal(profile.margin_holiday_rate),
        "margin_holiday_multiplier": _decimal(profile.margin_holiday_multiplier),
        "slippage_mode": profile.slippage_mode.value,
        "slippage_value": _decimal(profile.slippage_value),
        "source": profile.source.value,
        "version": profile.version,
        "note": profile.note,
    }


def row_to_profile(row: InstrumentCostProfile) -> CostProfile:
    """ORM 行 → domain 契约；任何非法/不完整都转 422，绝不回退默认值。"""
    try:
        return CostProfile(
            symbol=row.symbol,
            effective_from=row.effective_from,
            exchange=row.exchange,
            commission_mode=CommissionMode(row.commission_mode),
            open_per_lot=row.open_per_lot,
            open_rate=row.open_rate,
            close_per_lot=row.close_per_lot,
            close_rate=row.close_rate,
            close_today_per_lot=row.close_today_per_lot,
            close_today_rate=row.close_today_rate,
            close_yesterday_per_lot=row.close_yesterday_per_lot,
            close_yesterday_rate=row.close_yesterday_rate,
            broker_per_lot_fee=row.broker_per_lot_fee,
            broker_rate=row.broker_rate,
            min_commission_per_order=row.min_commission_per_order,
            margin_exchange_rate=row.margin_exchange_rate,
            margin_broker_rate=row.margin_broker_rate,
            margin_holiday_rate=row.margin_holiday_rate,
            margin_holiday_multiplier=row.margin_holiday_multiplier,
            slippage_mode=SlippageMode(row.slippage_mode),
            slippage_value=row.slippage_value,
            source=CostSource(row.source),
            version=row.version,
            note=row.note,
        )
    except (DomainError, TypeError, ValueError) as exc:
        raise CostProfileError(
            422,
            COST_PROFILE_INCOMPLETE,
            f"{row.symbol}@{row.effective_from} 成本配置行非法：{exc}",
            symbol=row.symbol,
            effective_from=str(row.effective_from),
        ) from exc


def _version_dict(row: InstrumentCostProfile) -> dict[str, Any]:
    """版本视图 = profile 契约 + 审计字段；坏行同样 fail-closed。"""
    data = profile_view(row_to_profile(row))
    data["created_by"] = row.created_by
    data["created_at"] = row.created_at.isoformat() if row.created_at is not None else None
    return data


def _profile_from_payload(
    symbol: str, payload: Mapping[str, Any], version: int
) -> CostProfile:
    """入参 → domain 契约；缺字段/非法值一律 422 ``COST_PROFILE_INCOMPLETE``。"""
    values = {name: payload[name] for name in _PROFILE_FIELDS if name in payload}
    values["symbol"] = symbol
    values["version"] = version
    try:
        profile = CostProfile(**values)
    except DomainError as exc:
        raise CostProfileError(
            422, COST_PROFILE_INCOMPLETE, f"成本配置非法：{exc}", symbol=symbol
        ) from exc
    except TypeError as exc:
        raise CostProfileError(
            422, COST_PROFILE_INCOMPLETE, f"成本配置缺少必填字段：{exc}", symbol=symbol
        ) from exc
    # 设计 §8：券商保证金不得低于交易所标准（DB CHECK 兜底，写库前先给稳定 422）。
    if (
        profile.margin_broker_rate is not None
        and profile.margin_broker_rate < profile.margin_exchange_rate
    ):
        raise CostProfileError(
            422,
            COST_PROFILE_INCOMPLETE,
            "margin_broker_rate 不能低于 margin_exchange_rate",
            symbol=symbol,
        )
    return profile


def _check_symbol(symbol: str) -> str:
    cleaned = (symbol or "").strip()
    if not cleaned:
        raise CostProfileError(422, COST_PROFILE_INCOMPLETE, "symbol 不能为空")
    return cleaned


def _check_as_of(as_of: date) -> date:
    if not isinstance(as_of, date) or isinstance(as_of, datetime):
        raise CostProfileError(422, COST_PROFILE_INCOMPLETE, "as_of 必须为日期")
    return as_of


async def _latest_row(
    session: AsyncSession, symbol: str, *, as_of: date | None = None
) -> InstrumentCostProfile | None:
    stmt = select(InstrumentCostProfile).where(InstrumentCostProfile.symbol == symbol)
    if as_of is not None:
        stmt = stmt.where(InstrumentCostProfile.effective_from <= as_of)
    stmt = stmt.order_by(InstrumentCostProfile.effective_from.desc()).limit(1)
    return (await session.execute(stmt)).scalar_one_or_none()


async def resolve_profile(symbol: str, as_of: date) -> CostProfile:
    """取 ``as_of`` 当日生效的版本；无版本 404，坏行 422（均不回退默认）。"""
    cleaned = _check_symbol(symbol)
    checked = _check_as_of(as_of)
    async with database.session() as session:
        row = await _latest_row(session, cleaned, as_of=checked)
    if row is None:
        raise CostProfileError(
            404,
            COST_PROFILE_NOT_FOUND,
            f"{cleaned} 在 {checked} 没有适用的成本配置（未配置 fail-closed）",
            symbol=cleaned,
            as_of=checked.isoformat(),
        )
    return row_to_profile(row)


async def list_versions(symbol: str) -> list[dict[str, Any]]:
    """该品种全部历史版本（新→旧）；无版本返回空列表（未配置是合法状态）。"""
    cleaned = _check_symbol(symbol)
    async with database.session() as session:
        rows = list(
            (
                await session.execute(
                    select(InstrumentCostProfile)
                    .where(InstrumentCostProfile.symbol == cleaned)
                    .order_by(InstrumentCostProfile.effective_from.desc())
                )
            ).scalars()
        )
    return [_version_dict(row) for row in rows]


async def create_version(
    symbol: str, payload: Mapping[str, Any], actor: str
) -> dict[str, Any]:
    """新增版本；``effective_from`` 必须晚于该品种最新版本，重复/乱序 409。

    事务内取 per-symbol advisory lock，串行化“查最新 + 插入”；唯一约束兜底并发。
    只插新行，不更新旧行（版本化不可变）。
    """
    cleaned = _check_symbol(symbol)
    effective_from = payload.get("effective_from")
    if not isinstance(effective_from, date) or isinstance(effective_from, datetime):
        raise CostProfileError(
            422, COST_PROFILE_INCOMPLETE, "effective_from 必须为日期", symbol=cleaned
        )

    async with database.session() as session:
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
            {"key": f"instrument_cost_profile:{cleaned}"},
        )
        latest = await _latest_row(session, cleaned)
        if latest is not None and effective_from <= latest.effective_from:
            raise CostProfileError(
                409,
                COST_PROFILE_OVERLAP,
                f"{cleaned} 已存在 {latest.effective_from} 版本，"
                f"新版本 effective_from={effective_from} 必须更晚（不允许覆盖/乱序）",
                symbol=cleaned,
                effective_from=effective_from.isoformat(),
                latest_effective_from=latest.effective_from.isoformat(),
            )
        version = 1 if latest is None else int(latest.version) + 1
        profile = _profile_from_payload(cleaned, payload, version)
        row = InstrumentCostProfile(
            symbol=profile.symbol,
            effective_from=profile.effective_from,
            exchange=profile.exchange,
            commission_mode=profile.commission_mode.value,
            open_per_lot=profile.open_per_lot,
            open_rate=profile.open_rate,
            close_per_lot=profile.close_per_lot,
            close_rate=profile.close_rate,
            close_today_per_lot=profile.close_today_per_lot,
            close_today_rate=profile.close_today_rate,
            close_yesterday_per_lot=profile.close_yesterday_per_lot,
            close_yesterday_rate=profile.close_yesterday_rate,
            broker_per_lot_fee=profile.broker_per_lot_fee,
            broker_rate=profile.broker_rate,
            min_commission_per_order=profile.min_commission_per_order,
            margin_exchange_rate=profile.margin_exchange_rate,
            margin_broker_rate=profile.margin_broker_rate,
            margin_holiday_rate=profile.margin_holiday_rate,
            margin_holiday_multiplier=profile.margin_holiday_multiplier,
            slippage_mode=profile.slippage_mode.value,
            slippage_value=profile.slippage_value,
            source=profile.source.value,
            version=profile.version,
            note=profile.note,
            created_by=actor,
        )
        session.add(row)
        try:
            await session.flush()
        except IntegrityError as exc:
            if "uq_instrument_cost_profiles_symbol_effective_from" in str(exc.orig):
                raise CostProfileError(
                    409,
                    COST_PROFILE_OVERLAP,
                    f"{cleaned}@{effective_from} 已存在成本配置版本",
                    symbol=cleaned,
                    effective_from=effective_from.isoformat(),
                ) from exc
            raise CostProfileError(
                422,
                COST_PROFILE_INCOMPLETE,
                f"{cleaned}@{effective_from} 成本配置违反数据库约束",
                symbol=cleaned,
                effective_from=effective_from.isoformat(),
            ) from exc
        result = _version_dict(row)
    return result


async def build_backtest_cost_model(
    symbols: list[str], as_of: date, *, start: date | None = None
) -> CostModel:
    """回测用 CostModel：加载每个品种 ``effective_from <= as_of`` 的**全部版本**。

    与 ``build_cost_model``（只取当日版本）不同，回测区间跨版本时必须让
    ``CostModel.resolve_profile`` 按 bar 交易日自然切换（INV-COST-3）。``start``
    仅用于校验区间，不裁剪历史版本（区间之前的最近版本仍是合法起点）。
    任一品种无版本 → 404 ``COST_PROFILE_NOT_FOUND``（任务 FAILED），不静默外推。
    """
    checked = _check_as_of(as_of)
    if start is not None and start > checked:
        raise CostProfileError(
            422,
            COST_PROFILE_INCOMPLETE,
            f"回测起始日 {start} 晚于成本解析日 {checked}",
        )
    cleaned = list(dict.fromkeys(_check_symbol(symbol) for symbol in symbols if symbol))
    if not cleaned:
        raise CostProfileError(422, COST_PROFILE_INCOMPLETE, "symbols 不能为空")
    profiles: list[CostProfile] = []
    async with database.session() as session:
        for symbol in cleaned:
            rows = list(
                (
                    await session.execute(
                        select(InstrumentCostProfile)
                        .where(
                            InstrumentCostProfile.symbol == symbol,
                            InstrumentCostProfile.effective_from <= checked,
                        )
                        .order_by(InstrumentCostProfile.effective_from.asc())
                    )
                ).scalars()
            )
            if not rows:
                raise CostProfileError(
                    404,
                    COST_PROFILE_NOT_FOUND,
                    f"{symbol} 在 {checked} 及之前没有成本配置（回测 fail-closed）",
                    symbol=symbol,
                    as_of=checked.isoformat(),
                )
            profiles.extend(row_to_profile(row) for row in rows)
    try:
        # A2：节假日保证金谓词与 sliver 统一走 common.trading_calendar，回测/实盘同源；
        # 不注入会让“profile 配了 holiday rate”在首次 margin_required 时 fail-closed。
        return CostModel(profiles, holiday_margin_day=is_holiday_margin_day)
    except DomainError as exc:
        raise CostProfileError(
            422, COST_PROFILE_INCOMPLETE, f"回测成本配置无法构造 CostModel：{exc}"
        ) from exc


async def build_cost_model(symbols: list[str], as_of: date) -> CostModel:
    """构造同一交易日的 ``CostModel``（供实盘 RC-D）；任一品种缺失即 fail-closed。

    回测应使用 ``build_backtest_cost_model``（加载区间全部版本）；本函数只取
    当日版本。滑点配置由 profile 自带（不一致时 ``CostModel`` 报错，不静默
    取某一个品种的值）。
    """
    checked = _check_as_of(as_of)
    cleaned = list(dict.fromkeys(_check_symbol(symbol) for symbol in symbols if symbol))
    if not cleaned:
        raise CostProfileError(422, COST_PROFILE_INCOMPLETE, "symbols 不能为空")
    profiles = [await resolve_profile(symbol, checked) for symbol in cleaned]
    try:
        return CostModel(profiles, holiday_margin_day=is_holiday_margin_day)
    except DomainError as exc:
        raise CostProfileError(
            422, COST_PROFILE_INCOMPLETE, f"成本配置无法构造 CostModel：{exc}"
        ) from exc
