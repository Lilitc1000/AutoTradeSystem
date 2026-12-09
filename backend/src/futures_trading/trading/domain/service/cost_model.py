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
from datetime import date
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

from ....common.cost_contract import (
    CloseBucket,
    CommissionMode,
    CostProfile,
    SlippageConfig,
    SlippageMode,
    _coerce_enum,
    profile_from_payload,
    profile_to_payload,
)
from ....common.errors import CostProfileIncompleteError, ValidationError
from ....common.order_contract import Direction, Offset
from ....common.types import ONE, ZERO, Money, Price
from ..errors import CostProfileNotFoundError

# 滑点 bps 分母
BPS_DENOMINATOR = Decimal("10000")
# 节假日保证金是否生效的判定：True = 当日按交易所节假日规则取保证金
HolidayMarginDay = Callable[[date], bool]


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
