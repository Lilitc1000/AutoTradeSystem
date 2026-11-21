"""成本模型领域服务：手续费、保证金、滑点的唯一计算出口。

职责（`docs/features/trading-cost-model-design.md` §4）：
- 按 ``(symbol, effective_from)`` 版本化费率，按交易日解析适用版本；
- 手续费 = 交易所标准（按手 / 按额 / 组合）+ 券商每手加收（默认 0.01 元/手）
  + 券商按额加收（默认 0），再取单笔最低手续费；
- 保证金 = ``max(交易所标准, 券商实收)``；券商为空即交易所标准、不加收；
  节前最后交易日按交易所公告/规则覆盖（``margin_holiday_rate``，仅在交易所
  明确按倍数时用 ``margin_holiday_multiplier``）；
- 滑点默认 NONE（0），TICKS/BPS 只向不利方向偏移。

不变量（INV-COST-1/2/5/6/7/8/15）：
- 金额一律 Decimal；乘数由调用方从 ``Instrument`` 取，缺失即报错，不回落到 1；
- 平今/平昨必须由调用方给出桶，桶未知或桶费率缺失一律 fail-closed，
  不拿通用平仓费率兜底；
- 不保留旧 1 tick / 10 元默认值，也不读取旧回测参数。

边界：本层不访问 DB/网络，不造版本、不 seed 数据。节假日是否"节前最后交易日"
由调用方注入纯谓词（``common.trading_calendar`` 含文件/网络 IO，domain 不直接依赖）。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from enum import StrEnum

from ....common.errors import ValidationError
from ....common.types import ONE, ZERO, Money, Price
from ..errors import CostProfileIncompleteError, CostProfileNotFoundError
from ..model.order import Offset
from ..model.signal import Direction

# 默认券商每手加收（交易所标准之上叠加，所有 offset 均加收）
DEFAULT_BROKER_PER_LOT_FEE = Decimal("0.01")
# 滑点 bps 分母
BPS_DENOMINATOR = Decimal("10000")
# 节假日保证金是否生效的判定：True = 当日按交易所节假日规则取保证金
HolidayMarginDay = Callable[[date], bool]


class CommissionMode(StrEnum):
    """交易所标准手续费的计费模式。"""

    PER_LOT = "PER_LOT"  # 按手
    BY_NOTIONAL = "BY_NOTIONAL"  # 按成交额
    PER_LOT_PLUS_NOTIONAL = "PER_LOT_PLUS_NOTIONAL"  # 组合


class CloseBucket(StrEnum):
    """平仓持仓桶：平今/平昨必须显式给出。"""

    TODAY = "TODAY"
    YESTERDAY = "YESTERDAY"


class SlippageMode(StrEnum):
    """滑点模式（三选一）。"""

    NONE = "NONE"
    TICKS = "TICKS"
    BPS = "BPS"


class CostSource(StrEnum):
    """费率来源（报告必须披露，未校准不得宣称实盘同源）。"""

    EXCHANGE_DEFAULT = "EXCHANGE_DEFAULT"
    EXCHANGE_RULE = "EXCHANGE_RULE"
    BROKER_SETTLEMENT = "BROKER_SETTLEMENT"
    MANUAL = "MANUAL"


def _coerce_enum[EnumT: StrEnum](value: StrEnum | str, enum_type: type[EnumT], field: str) -> EnumT:
    """把 DB/JSON 传入的字符串收敛为枚举；非法值 fail-closed。"""
    if isinstance(value, enum_type):
        return value
    try:
        return enum_type(value)
    except ValueError as exc:
        raise ValidationError(f"{field} 非法：{value!r}") from exc


def _require_non_negative(value: Decimal | None, field: str) -> None:
    if value is None:
        raise ValidationError(f"{field} 不能为空")
    if not isinstance(value, Decimal):
        raise ValidationError(f"{field} 必须为 Decimal，收到 {type(value).__name__}")
    if value < ZERO:
        raise ValidationError(f"{field} 不能为负，收到 {value}")


@dataclass(frozen=True, kw_only=True)
class SlippageConfig:
    """滑点参数：NONE（默认，0）/ TICKS / BPS。"""

    mode: SlippageMode = SlippageMode.NONE
    value: Decimal = ZERO

    def __post_init__(self) -> None:
        mode = _coerce_enum(self.mode, SlippageMode, "slippage_mode")
        object.__setattr__(self, "mode", mode)
        _require_non_negative(self.value, "slippage_value")
        if mode is SlippageMode.NONE and self.value != ZERO:
            raise ValidationError("slippage_mode=NONE 时 slippage_value 必须为 0")


@dataclass(frozen=True, kw_only=True)
class CostProfile:
    """某品种在某交易日生效的费率与保证金配置版本（只读契约）。

    未配置的开/平费率字段按 0 处理；``close_today_*`` / ``close_yesterday_*``
    默认 ``None`` 表示该桶未配置——调用方要求该桶时 fail-closed，不拿
    ``close_*`` 兜底（用户口径：平今/平昨按桶，缺桶 fail-closed）。
    """

    symbol: str
    effective_from: date  # 生效交易日（含）
    exchange: str
    commission_mode: CommissionMode
    margin_exchange_rate: Decimal  # 交易所标准，(0, 1]；缺失是硬错误
    open_per_lot: Decimal = ZERO
    open_rate: Decimal = ZERO
    # 通用平仓费率：仅作为契约字段/构建器输入，不用于今昨桶兜底
    close_per_lot: Decimal = ZERO
    close_rate: Decimal = ZERO
    close_today_per_lot: Decimal | None = None
    close_today_rate: Decimal | None = None
    close_yesterday_per_lot: Decimal | None = None
    close_yesterday_rate: Decimal | None = None
    broker_per_lot_fee: Decimal = DEFAULT_BROKER_PER_LOT_FEE
    broker_rate: Decimal | None = ZERO
    min_commission_per_order: Decimal = ZERO
    margin_broker_rate: Decimal | None = None  # 空 = 交易所标准，不加收
    margin_holiday_rate: Decimal | None = None  # 交易所公告/规则对应的节假日费率
    margin_holiday_multiplier: Decimal = ONE  # 仅交易所明确按倍数时使用
    slippage_mode: SlippageMode = SlippageMode.NONE
    slippage_value: Decimal = ZERO
    source: CostSource = CostSource.EXCHANGE_DEFAULT
    version: int = 1
    note: str | None = None

    def __post_init__(self) -> None:
        if not self.symbol:
            raise ValidationError("symbol 不能为空")
        if not self.exchange:
            raise ValidationError("exchange 不能为空")
        if not isinstance(self.effective_from, date) or isinstance(self.effective_from, datetime):
            raise ValidationError("effective_from 必须为 date（不接受 datetime）")
        object.__setattr__(
            self, "commission_mode", _coerce_enum(self.commission_mode, CommissionMode, "commission_mode")
        )
        object.__setattr__(self, "slippage_mode", _coerce_enum(self.slippage_mode, SlippageMode, "slippage_mode"))
        object.__setattr__(self, "source", _coerce_enum(self.source, CostSource, "source"))

        for field in (
            "open_per_lot",
            "open_rate",
            "close_per_lot",
            "close_rate",
            "broker_per_lot_fee",
            "min_commission_per_order",
        ):
            _require_non_negative(getattr(self, field), field)
        for field in (
            "close_today_per_lot",
            "close_today_rate",
            "close_yesterday_per_lot",
            "close_yesterday_rate",
            "broker_rate",
        ):
            value = getattr(self, field)
            if value is not None:
                _require_non_negative(value, field)

        # 保证金率：交易所标准缺失必须硬失败，不默认 0（INV-COST-6）
        if self.margin_exchange_rate is None:
            raise CostProfileIncompleteError("margin_exchange_rate 缺失：交易所保证金率是硬性字段（INV-COST-6）")
        _require_non_negative(self.margin_exchange_rate, "margin_exchange_rate")
        if not ZERO < self.margin_exchange_rate <= ONE:
            raise ValidationError(f"margin_exchange_rate 必须在 (0, 1]，收到 {self.margin_exchange_rate}")
        for field in ("margin_broker_rate", "margin_holiday_rate"):
            value = getattr(self, field)
            if value is None:
                continue
            _require_non_negative(value, field)
            if not ZERO < value <= ONE:
                raise ValidationError(f"{field} 必须在 (0, 1]，收到 {value}")
        _require_non_negative(self.margin_holiday_multiplier, "margin_holiday_multiplier")
        if self.margin_holiday_multiplier <= ZERO:
            raise ValidationError("margin_holiday_multiplier 必须为正")

        # 滑点：NONE 与数值互斥（INV-COST-8）
        _require_non_negative(self.slippage_value, "slippage_value")
        if self.slippage_mode is SlippageMode.NONE and self.slippage_value != ZERO:
            raise ValidationError("slippage_mode=NONE 时 slippage_value 必须为 0")
        if not isinstance(self.version, int) or isinstance(self.version, bool) or self.version < 1:
            raise ValidationError(f"version 必须为正整数，收到 {self.version!r}")


@dataclass(frozen=True, kw_only=True)
class CommissionDetail:
    """单笔手续费构成（设计 §7 ``fee_detail``；不改变 ``commission`` 口径）。

    公式与 ``CostModel.commission`` 完全同源：``exchange_fee`` 为交易所标准，
    券商每手/按额加收单列，``min_applied`` 表示本笔按最低手续费收取。
    ``close_bucket`` 仅平仓有值；开仓为 ``None``。
    """

    symbol: str
    offset: str
    commission_mode: CommissionMode
    close_bucket: CloseBucket | None
    per_lot: Decimal | None
    rate: Decimal | None
    exchange_fee: Decimal
    broker_per_lot_fee: Decimal
    broker_rate: Decimal
    min_commission_per_order: Decimal
    min_applied: bool
    total: Decimal

    def to_dict(self) -> dict[str, object]:
        """JSONB/PG 可序列化明细（Decimal 一律字符串，前端按字符串渲染）。"""
        return {
            "symbol": self.symbol,
            "offset": self.offset,
            "commission_mode": self.commission_mode.value,
            "close_bucket": (
                self.close_bucket.value if self.close_bucket is not None else None
            ),
            "per_lot": _plain(self.per_lot) if self.per_lot is not None else None,
            "rate": _plain(self.rate) if self.rate is not None else None,
            "exchange_fee": _plain(self.exchange_fee),
            "broker_per_lot_fee": _plain(self.broker_per_lot_fee),
            "broker_rate": _plain(self.broker_rate),
            "min_commission_per_order": _plain(self.min_commission_per_order),
            "min_applied": self.min_applied,
            "total": _plain(self.total),
        }


class CostModel:
    """成本计算唯一出口（经典回测 / IR 回测 / 实盘保证金校验共用）。

    ``profiles`` 可含多品种、多版本；``slippage`` 不显式给时要求所有 profile
    的滑点配置一致（默认即 NONE），避免静默取某一个品种的值。
    """

    profiles: tuple[CostProfile, ...]
    slippage: SlippageConfig
    holiday_margin_day: HolidayMarginDay | None

    def __init__(
        self,
        profiles: Iterable[CostProfile],
        *,
        slippage: SlippageConfig | None = None,
        holiday_margin_day: HolidayMarginDay | None = None,
    ) -> None:
        profile_tuple = tuple(profiles)
        if not profile_tuple:
            raise ValidationError("CostModel 至少需要一个 CostProfile")
        seen: set[tuple[str, date]] = set()
        for profile in profile_tuple:
            key = (profile.symbol, profile.effective_from)
            if key in seen:
                raise ValidationError(
                    f"CostProfile 重复：(symbol={profile.symbol}, effective_from={profile.effective_from})"
                )
            seen.add(key)

        if slippage is None:
            distinct = {(p.slippage_mode, p.slippage_value) for p in profile_tuple}
            if len(distinct) != 1:
                raise ValidationError("profiles 的滑点配置不一致，必须显式传入 slippage")
            mode, value = next(iter(distinct))
            slippage = SlippageConfig(mode=mode, value=value)

        self.profiles = profile_tuple
        self.slippage = slippage
        self.holiday_margin_day = holiday_margin_day

    # ------------------------------------------------------------------ 版本解析

    def resolve_profile(self, symbol: str, trade_date: date) -> CostProfile:
        """取 ``effective_from <= trade_date`` 的最新版本；无版本 fail-closed。"""
        if not symbol:
            raise ValidationError("symbol 不能为空")
        applicable = [p for p in self.profiles if p.symbol == symbol and p.effective_from <= trade_date]
        if not applicable:
            raise CostProfileNotFoundError(f"缺少 {symbol} 在 {trade_date} 适用的成本配置")
        return max(applicable, key=lambda p: p.effective_from)

    # ------------------------------------------------------------------ 手续费

    def commission(
        self,
        offset: Offset,
        close_bucket: CloseBucket | str | None,
        price: Decimal,
        quantity: Decimal,
        multiplier: Decimal | None,
        *,
        symbol: str,
        trade_date: date,
    ) -> Money:
        """单笔成交手续费（与 ``commission_detail`` 同一公式，不重复计算）。"""
        return Money(
            self.commission_detail(
                offset,
                close_bucket,
                price,
                quantity,
                multiplier,
                symbol=symbol,
                trade_date=trade_date,
            ).total
        )

    def commission_detail(
        self,
        offset: Offset,
        close_bucket: CloseBucket | str | None,
        price: Decimal,
        quantity: Decimal,
        multiplier: Decimal | None,
        *,
        symbol: str,
        trade_date: date,
    ) -> CommissionDetail:
        """单笔成交手续费 + 构成明细（设计 §7 ``fee_detail``）。

        ``offset=CLOSE``（通用）必须给 ``close_bucket``；给不出即 fail-closed。
        ``commission_mode`` 决定取按手/按额/组合字段；桶字段缺失报错。
        """
        _require_positive(price, "price")
        _require_positive(quantity, "quantity")
        mult = _require_multiplier(multiplier)
        profile = self.resolve_profile(symbol, trade_date)

        per_lot, rate, label = self._select_rates(profile, offset, close_bucket)
        notional = Decimal(price) * mult * Decimal(quantity)
        exchange_fee = _exchange_standard_fee(profile.commission_mode, per_lot, rate, notional, quantity, label)
        broker_rate = ZERO if profile.broker_rate is None else profile.broker_rate
        fee = exchange_fee + profile.broker_per_lot_fee * Decimal(quantity) + broker_rate * notional
        min_applied = fee < profile.min_commission_per_order
        if min_applied:
            fee = profile.min_commission_per_order
        return CommissionDetail(
            symbol=symbol,
            offset=str(getattr(offset, "value", offset)),
            commission_mode=profile.commission_mode,
            close_bucket=self._detail_bucket(offset, close_bucket),
            per_lot=per_lot,
            rate=rate,
            exchange_fee=exchange_fee,
            broker_per_lot_fee=profile.broker_per_lot_fee,
            broker_rate=broker_rate,
            min_commission_per_order=profile.min_commission_per_order,
            min_applied=min_applied,
            total=fee,
        )

    @staticmethod
    def _detail_bucket(
        offset: Offset, close_bucket: CloseBucket | str | None
    ) -> CloseBucket | None:
        """明细里的今昨桶：开仓 None；平今/平昨按 offset 收敛。"""
        if offset is Offset.OPEN:
            return None
        if offset is Offset.CLOSE_TODAY:
            return CloseBucket.TODAY
        if offset is Offset.CLOSE_YESTERDAY:
            return CloseBucket.YESTERDAY
        if close_bucket is None:
            # _select_rates 已对通用 CLOSE 缺桶 fail-closed；此处仅收窄类型。
            raise CostProfileIncompleteError(
                "通用平仓 CLOSE 必须给出 close_bucket（TODAY/YESTERDAY）"
            )
        return _coerce_enum(close_bucket, CloseBucket, "close_bucket")

    @staticmethod
    def _select_rates(
        profile: CostProfile, offset: Offset, close_bucket: CloseBucket | str | None
    ) -> tuple[Decimal | None, Decimal | None, str]:
        """按开平/今昨桶选择费率字段，返回 (per_lot, rate, 字段前缀)。"""
        if offset is Offset.OPEN:
            return profile.open_per_lot, profile.open_rate, "open"
        if offset is Offset.CLOSE:
            if close_bucket is None:
                raise CostProfileIncompleteError(
                    f"通用平仓 CLOSE 必须给出 close_bucket（TODAY/YESTERDAY），symbol={profile.symbol}"
                )
            return CostModel._bucket_rates(profile, close_bucket)
        if offset is Offset.CLOSE_TODAY:
            if close_bucket is not None:
                bucket = _coerce_enum(close_bucket, CloseBucket, "close_bucket")
                if bucket is not CloseBucket.TODAY:
                    raise ValidationError(f"offset=CLOSE_TODAY 与 close_bucket={bucket.value} 冲突")
            return CostModel._bucket_rates(profile, CloseBucket.TODAY)
        if offset is Offset.CLOSE_YESTERDAY:
            if close_bucket is not None:
                bucket = _coerce_enum(close_bucket, CloseBucket, "close_bucket")
                if bucket is not CloseBucket.YESTERDAY:
                    raise ValidationError(f"offset=CLOSE_YESTERDAY 与 close_bucket={bucket.value} 冲突")
            return CostModel._bucket_rates(profile, CloseBucket.YESTERDAY)
        raise ValidationError(f"未知开平标志：{offset!r}")

    @staticmethod
    def _bucket_rates(
        profile: CostProfile, bucket: CloseBucket | str
    ) -> tuple[Decimal | None, Decimal | None, str]:
        resolved = _coerce_enum(bucket, CloseBucket, "close_bucket")
        if resolved is CloseBucket.TODAY:
            return profile.close_today_per_lot, profile.close_today_rate, "close_today"
        if resolved is CloseBucket.YESTERDAY:
            return profile.close_yesterday_per_lot, profile.close_yesterday_rate, "close_yesterday"
        # 枚举只剩 TODAY/YESTERDAY；新增桶必须在此显式支持，不得静默归入平昨
        raise ValidationError(f"未知平仓桶：{bucket!r}")

    # ------------------------------------------------------------------ 保证金

    def effective_margin_rate(self, symbol: str, trade_date: date) -> tuple[Decimal, CostProfile]:
        """该交易日生效的保证金率（``max(交易所, 券商)``，节前按交易所规则）。

        返回 ``(rate, profile)``：审计/展示需要知道来源版本，但**不得**在调用方
        复算公式（INV-COST-1，公式只在 ``margin_required`` / 本方法）。
        """
        profile = self.resolve_profile(symbol, trade_date)

        exchange_rate = profile.margin_exchange_rate
        if exchange_rate is None:  # pragma: no cover - __post_init__ 已拦截，防御性
            raise CostProfileIncompleteError(f"{symbol} 缺少 margin_exchange_rate")
        broker_rate = exchange_rate if profile.margin_broker_rate is None else profile.margin_broker_rate
        rate = max(exchange_rate, broker_rate)

        uses_holiday_rule = profile.margin_holiday_rate is not None or profile.margin_holiday_multiplier != ONE
        if uses_holiday_rule:
            if self.holiday_margin_day is None:
                raise CostProfileIncompleteError(
                    f"{symbol}@{trade_date} 配置了节假日保证金，但未注入交易日历判定，无法判断是否节前最后交易日"
                )
            if self.holiday_margin_day(trade_date):
                if profile.margin_holiday_rate is not None:
                    rate = profile.margin_holiday_rate
                else:
                    rate = rate * profile.margin_holiday_multiplier
        return rate, profile

    def margin_required(
        self,
        price: Decimal,
        quantity: Decimal,
        multiplier: Decimal | None,
        trade_date: date,
        *,
        symbol: str,
    ) -> Money:
        """按交易日适用的 profile 估算保证金占用（交易所标准优先，节假日覆盖）。"""
        _require_positive(price, "price")
        _require_positive(quantity, "quantity")
        mult = _require_multiplier(multiplier)
        rate, _profile = self.effective_margin_rate(symbol, trade_date)
        return Money(Decimal(price) * mult * Decimal(quantity) * rate)

    # ------------------------------------------------------------------ 滑点

    def slippage_price(self, intended: Price, direction: Direction, tick_size: Decimal) -> Price:
        """成交价滑点：NONE 原价；TICKS/BPS 只向不利方向偏移。

        价格与 tick 必须是 Decimal；TICKS 的 value 必须是整数 tick 数；
        任何计算结果 <=0 都报错，不返回非正成交价。
        """
        if not isinstance(intended, Decimal):
            raise ValidationError(f"intended 必须为 Decimal，收到 {type(intended).__name__}")
        _require_positive(tick_size, "tick_size")
        if direction is not Direction.LONG and direction is not Direction.SHORT:
            raise ValidationError(f"direction 非法：{direction!r}")
        config = self.slippage
        if config.mode is SlippageMode.NONE or config.value == ZERO:
            return _checked_price(Decimal(intended))
        if config.mode is SlippageMode.TICKS:
            if config.value != config.value.to_integral_value():
                raise ValidationError(f"TICKS 滑点必须为整数 tick 数，收到 {config.value}")
            delta = config.value * tick_size
            px = Decimal(intended) + delta if direction is Direction.LONG else Decimal(intended) - delta
            return _checked_price(px)
        if config.mode is SlippageMode.BPS:
            offset = Decimal(intended) * config.value / BPS_DENOMINATOR
            if offset == ZERO:
                return _checked_price(Decimal(intended))
            rounding = ROUND_CEILING if direction is Direction.LONG else ROUND_FLOOR
            return _checked_price(_align_to_tick(Decimal(intended), offset, tick_size, direction, rounding))
        raise ValidationError(f"未知滑点模式：{config.mode!r}")


def _checked_price(value: Decimal) -> Price:
    """滑点后的成交价必须为正（BPS 极端值不得产生负价）。"""
    if value <= ZERO:
        raise ValidationError(f"滑点后成交价必须为正，收到 {value}")
    return Price(value)


def _plain(value: Decimal) -> str:
    """Decimal → 无科学计数法字符串（fee_detail 披露用，避免 1E-8）。"""
    text = format(Decimal(value), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _require_positive(value: Decimal | None, field: str) -> None:
    if value is None:
        raise CostProfileIncompleteError(f"缺少 {field}（必须由调用方从 Instrument 提供，不得回落默认值）")
    if not isinstance(value, Decimal):
        raise ValidationError(f"{field} 必须为 Decimal，收到 {type(value).__name__}")
    if value <= ZERO:
        raise ValidationError(f"{field} 必须为正，收到 {value}")


def _require_multiplier(multiplier: Decimal | None) -> Decimal:
    if multiplier is None:
        raise CostProfileIncompleteError("缺少合约乘数 multiplier（必须来自 Instrument，不得回落到 1）")
    if not isinstance(multiplier, Decimal):
        raise ValidationError(f"multiplier 必须为 Decimal，收到 {type(multiplier).__name__}")
    if multiplier <= ZERO:
        raise ValidationError(f"multiplier 必须为正，收到 {multiplier}")
    return multiplier


def _exchange_standard_fee(
    mode: CommissionMode,
    per_lot: Decimal | None,
    rate: Decimal | None,
    notional: Decimal,
    quantity: Decimal,
    label: str,
) -> Decimal:
    """交易所标准手续费；模式所需字段缺失即 fail-closed。"""
    needs_per_lot = mode in (CommissionMode.PER_LOT, CommissionMode.PER_LOT_PLUS_NOTIONAL)
    needs_rate = mode in (CommissionMode.BY_NOTIONAL, CommissionMode.PER_LOT_PLUS_NOTIONAL)
    fee = ZERO
    if needs_per_lot:
        if per_lot is None:
            raise CostProfileIncompleteError(f"{label}_per_lot 未配置（commission_mode={mode.value}）")
        fee += per_lot * quantity
    if needs_rate:
        if rate is None:
            raise CostProfileIncompleteError(f"{label}_rate 未配置（commission_mode={mode.value}）")
        fee += notional * rate
    return fee


def _align_to_tick(
    intended: Decimal,
    offset: Decimal,
    tick_size: Decimal,
    direction: Direction,
    rounding: str,
) -> Decimal:
    """BPS 滑点：先偏移，再按 tick 向不利方向取整。"""
    shifted = intended + offset if direction is Direction.LONG else intended - offset
    ticks = (shifted / tick_size).to_integral_value(rounding=rounding)
    return ticks * tick_size


# ---------------------------------------------------------------- 快照/报告

_PROFILE_SNAPSHOT_FIELDS = (
    "symbol",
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
    "version",
    "note",
)


def _snapshot_value(value: object) -> object:
    """快照值稳定序列化：date → ISO、Decimal → str、枚举 → value。"""
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, StrEnum):
        return value.value
    if isinstance(value, date):
        return value.isoformat()
    return value


def profile_to_payload(profile: CostProfile) -> dict[str, object]:
    """``CostProfile`` → 纯 JSON 快照（bwrap/报告/哈希共用，不含回调）。"""
    return {
        name: _snapshot_value(getattr(profile, name))
        for name in _PROFILE_SNAPSHOT_FIELDS
    }


def _required_decimal(payload: Mapping[str, object], key: str) -> Decimal:
    if key not in payload or payload[key] is None:
        raise ValidationError(f"成本快照缺少 {key}")
    return Decimal(str(payload[key]))


def _optional_decimal(payload: Mapping[str, object], key: str) -> Decimal | None:
    value = payload.get(key)
    return None if value is None else Decimal(str(value))


def profile_from_payload(payload: Mapping[str, object]) -> CostProfile:
    """纯 JSON 快照 → ``CostProfile``；字段缺失/非法由构造函数 fail-closed。"""
    try:
        return CostProfile(
            symbol=str(payload["symbol"]),
            effective_from=date.fromisoformat(str(payload["effective_from"])),
            exchange=str(payload["exchange"]),
            commission_mode=_coerce_enum(
                str(payload["commission_mode"]), CommissionMode, "commission_mode"
            ),
            open_per_lot=_required_decimal(payload, "open_per_lot"),
            open_rate=_required_decimal(payload, "open_rate"),
            close_per_lot=_required_decimal(payload, "close_per_lot"),
            close_rate=_required_decimal(payload, "close_rate"),
            close_today_per_lot=_optional_decimal(payload, "close_today_per_lot"),
            close_today_rate=_optional_decimal(payload, "close_today_rate"),
            close_yesterday_per_lot=_optional_decimal(payload, "close_yesterday_per_lot"),
            close_yesterday_rate=_optional_decimal(payload, "close_yesterday_rate"),
            broker_per_lot_fee=_required_decimal(payload, "broker_per_lot_fee"),
            broker_rate=_optional_decimal(payload, "broker_rate"),
            min_commission_per_order=_required_decimal(payload, "min_commission_per_order"),
            margin_exchange_rate=_required_decimal(payload, "margin_exchange_rate"),
            margin_broker_rate=_optional_decimal(payload, "margin_broker_rate"),
            margin_holiday_rate=_optional_decimal(payload, "margin_holiday_rate"),
            margin_holiday_multiplier=_required_decimal(payload, "margin_holiday_multiplier"),
            slippage_mode=_coerce_enum(
                str(payload["slippage_mode"]), SlippageMode, "slippage_mode"
            ),
            slippage_value=_required_decimal(payload, "slippage_value"),
            source=_coerce_enum(str(payload["source"]), CostSource, "source"),
            version=int(str(payload["version"])),
            note=None if payload.get("note") is None else str(payload["note"]),
        )
    except KeyError as exc:
        raise ValidationError(f"成本快照字段缺失：{exc.args[0]}") from exc


def cost_model_to_snapshot(model: CostModel) -> dict[str, object]:
    """``CostModel`` → 可跨进程序列化的快照（profile 按 symbol/生效日排序）。"""
    return {
        "profiles": [
            profile_to_payload(profile)
            for profile in sorted(model.profiles, key=lambda item: (item.symbol, item.effective_from))
        ],
        "slippage": {
            "mode": model.slippage.mode.value,
            "value": str(model.slippage.value),
        },
    }


def cost_model_from_snapshot(
    payload: Mapping[str, object],
    *,
    holiday_margin_day: HolidayMarginDay | None = None,
) -> CostModel:
    """快照 → ``CostModel``（bwrap worker 用；节假日谓词由调用方注入）。"""
    raw_profiles = payload.get("profiles")
    if not isinstance(raw_profiles, list) or not raw_profiles:
        raise ValidationError("成本快照缺少 profiles")
    try:
        profiles = [
            profile_from_payload(item)
            for item in raw_profiles
            if isinstance(item, Mapping)
        ]
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"成本快照 profile 非法：{exc}") from exc
    if len(profiles) != len(raw_profiles):
        raise ValidationError("成本快照 profile 条目不是对象")
    raw_slippage = payload.get("slippage")
    if not isinstance(raw_slippage, Mapping):
        raise ValidationError("成本快照缺少 slippage")
    slippage = SlippageConfig(
        mode=_coerce_enum(str(raw_slippage["mode"]), SlippageMode, "slippage_mode"),
        value=Decimal(str(raw_slippage["value"])),
    )
    return CostModel(profiles, slippage=slippage, holiday_margin_day=holiday_margin_day)


def cost_snapshot_hash(model: CostModel) -> str:
    """快照稳定哈希（profile 版本 + 全部参数 + 滑点，排序后 SHA-256）。"""
    encoded = json.dumps(
        cost_model_to_snapshot(model),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def profile_report_value(
    profiles: Iterable[CostProfile], field: str, *, enum: bool = False
) -> str | dict[str, str]:
    """报告字段：所有 profile 一致返回单值，不一致返回 ``symbol → 值``。

    多品种计费模式/券商加收可能不同，报告不得静默取某一个品种冒充全局值。
    """
    rendered: dict[str, str] = {}
    for profile in profiles:
        value = getattr(profile, field)
        rendered[profile.symbol] = value.value if enum else str(value)
    if not rendered:
        return ""
    if len(set(rendered.values())) == 1:
        return next(iter(rendered.values()))
    return rendered
