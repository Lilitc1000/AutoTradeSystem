"""成本配置契约：跨模块共享的费率/保证金值对象与 JSON 快照（kernel）。

``CostProfile``、四个配置枚举、``SlippageConfig`` 及 profile 快照 helper
是跨模块共享的只读配置契约。计算规则（``CostModel`` 及手续费/保证金/滑点
公式）仍留在 domain。

快照 JSON 的 key、值格式（Decimal→str、date→ISO、枚举→value）保持不变。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum

from .errors import CostProfileIncompleteError, ValidationError
from .types import ONE, ZERO

# 默认券商每手加收（交易所标准之上叠加，所有 offset 均加收）
DEFAULT_BROKER_PER_LOT_FEE = Decimal("0.01")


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
