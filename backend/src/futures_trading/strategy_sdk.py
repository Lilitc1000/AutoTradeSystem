"""用户策略 SDK：Strategy + Context + 代码加载/校验。

本模块是用户策略的**顶层公开 API**，保持在 ``futures_trading`` 包根，不随平台内部
设施（沙箱/跨进程协议）迁入 ``futures_trading.platform``。

用户代码只依赖本模块和 Python 标准库：
- 不直接拿 CTP 连接、不直接写数据库；
- 通过 Context 读历史/持仓、发出交易意图；
- 回测/仿真/实盘共用同一套策略代码与 Context 语义。

SDK v2 新增 ``CodeContext``：只读 ``bars/indicator/position/orders/state``
+ 声明式 ``open/close/cancel/update_protective/set_phase/set_reason``；CODE 实盘
在 bwrap worker 内执行（见 ``processes/live_sandbox_worker.py``），CODE 回测由
``StrategyRuntime`` 用同一 ``CodeContext`` 驱动。旧 ``Context.buy/sell`` 仅供
历史 v1 代码只读加载，CODE 保存/启动/回测一律由 ``sdk_version=2`` 校验拒绝。

注意：导入白名单只能防误用，不能防恶意代码；多用户场景最终仍需
独立容器/无凭证子进程作为安全边界。
"""

from __future__ import annotations

import ast
import hashlib
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from types import MappingProxyType
from typing import Any, cast

from futures_trading.common.order_contract import Direction

from .common.errors import ValidationError
from .common.market_data_dto import Bar
from .trading.domain.model.position import Position
from .trading.domain.model.signal import Signal
from .trading.domain.strategy_ir.indicators import SUPPORTED_INDICATORS

# 当前 SDK 版本：CODE 回测与 CODE 实盘共用这一版本（CodeContext +
# open/close/cancel/update_protective）。旧 v1 ``Context.buy/sell`` 仅供
# 历史只读代码加载，生产/回测入口必须显式传本常量，不再使用默认 v1。
SDK_VERSION = 2

# 只允许标准库 + 本 SDK。需要 numpy/pandas 时由平台显式加白名单。
ALLOWED_IMPORT_ROOTS = {
    "__future__",
    "abc",
    "collections",
    "copy",
    "dataclasses",
    "datetime",
    "decimal",
    "enum",
    "functools",
    "itertools",
    "json",
    "logging",
    "math",
    "statistics",
    "typing",
}


@dataclass(frozen=True)
class Subscription:
    """策略订阅：品种 + 周期字符串（1m/5m/15m/60m/day...）。"""

    symbol: str
    interval: str

    def __post_init__(self) -> None:
        if not self.symbol:
            raise ValidationError("订阅品种不能为空")
        if not self.interval:
            raise ValidationError("订阅周期不能为空")


@dataclass(frozen=True)
class PositionView:
    """策略看到的只读持仓视图。"""

    symbol: str
    contract: str
    direction: Direction
    quantity: Decimal
    avg_price: Decimal
    today_quantity: Decimal = Decimal("0")
    yesterday_quantity: Decimal = Decimal("0")
    # SDK v2：归属规则（只读）；v1 路径保持 None。
    ownership_rule: str | None = None

    @property
    def is_flat(self) -> bool:
        return self.quantity <= 0

    @property
    def signed_quantity(self) -> Decimal:
        return self.quantity if self.direction is Direction.LONG else -self.quantity


class Context:
    """策略回调上下文；由运行时构造，用户不直接实例化。"""

    def __init__(
        self,
        *,
        runtime: Any,
        bar: Bar,
        params: Mapping[str, Any],
        state: dict[str, Any],
        recovering: bool,
        now: datetime,
    ) -> None:
        self._runtime = runtime
        self._bar = bar
        self.params = dict(params)
        self.state = state
        self.recovering = recovering
        self.signals: list[Signal] = []
        self.logs: list[tuple[str, str]] = []
        self.now = now

    # ---- 行情/指标 ----

    @property
    def symbol(self) -> str:
        return self._bar.symbol

    @property
    def interval(self) -> str:
        return self._interval_name(self._bar.interval_minutes)

    @property
    def interval_minutes(self) -> int:
        return self._bar.interval_minutes

    @property
    def bar(self) -> Bar:
        return self._bar

    def history(self, symbol: str, interval: str | int | None = None, n: int = 200) -> list[Bar]:
        minutes = self._to_minutes(interval) if interval is not None else self._bar.interval_minutes
        return cast(list[Bar], self._runtime.history(symbol, minutes, n))

    def sma(self, symbol: str, interval: str | int | None, period: int) -> Decimal | None:
        bars = self.history(symbol, interval, max(period, 2))
        if len(bars) < period:
            return None
        return sum((Decimal(bar.close) for bar in bars[-period:]), Decimal("0")) / Decimal(period)

    def atr(self, symbol: str, interval: str | int | None, period: int = 14) -> Decimal | None:
        bars = self.history(symbol, interval, max(period, 2))
        if len(bars) < period:
            return None
        ranges = [
            max(
                Decimal(bar.high) - Decimal(bar.low),
                abs(Decimal(bar.high) - Decimal(bar.close)),
                abs(Decimal(bar.low) - Decimal(bar.close)),
            )
            for bar in bars[-period:]
        ]
        return sum(ranges, Decimal("0")) / Decimal(period)

    # ---- 账户/持仓 ----

    def position(self, symbol: str) -> PositionView | None:
        return cast(PositionView | None, self._runtime.position(symbol))

    def positions(self) -> list[PositionView]:
        return cast(list[PositionView], self._runtime.positions())

    @property
    def equity(self) -> Decimal:
        return cast(Decimal, self._runtime.equity)

    @property
    def available_margin(self) -> Decimal:
        return cast(Decimal, self._runtime.available_margin)

    # ---- 交易意图 ----

    def buy(
        self,
        symbol: str,
        *,
        lots: int = 1,
        reason: str = "",
        stop_loss: Decimal | None = None,
        take_profit: Decimal | None = None,
        trailing_ticks: Decimal | None = None,
        trailing_percent: Decimal | None = None,
    ) -> None:
        self._emit(
            symbol, Direction.LONG, reason, lots,
            stop_loss=stop_loss, take_profit=take_profit,
            trailing_ticks=trailing_ticks, trailing_percent=trailing_percent,
        )

    def sell(
        self,
        symbol: str,
        *,
        lots: int = 1,
        reason: str = "",
        stop_loss: Decimal | None = None,
        take_profit: Decimal | None = None,
        trailing_ticks: Decimal | None = None,
        trailing_percent: Decimal | None = None,
    ) -> None:
        self._emit(
            symbol, Direction.SHORT, reason, lots,
            stop_loss=stop_loss, take_profit=take_profit,
            trailing_ticks=trailing_ticks, trailing_percent=trailing_percent,
        )

    def close(self, symbol: str, *, reason: str = "") -> None:
        position = self.position(symbol)
        if position is None or position.is_flat:
            return
        # 恢复模式允许保护性平仓（不允许开新仓）。
        self._emit(symbol, position.direction.opposite, reason, 0, allow_recovery=True)

    def _emit(
        self,
        symbol: str,
        direction: Direction,
        reason: str,
        lots: int,
        *,
        allow_recovery: bool = False,
        stop_loss: Decimal | None = None,
        take_profit: Decimal | None = None,
        trailing_ticks: Decimal | None = None,
        trailing_percent: Decimal | None = None,
    ) -> None:
        if self.recovering and not allow_recovery:
            self.log(f"恢复模式忽略 {symbol} {direction} 信号", level="WARNING")
            return
        if lots < 0:
            raise ValidationError("lots 不能为负")
        # lots 目前由平台 SignalPipeline 统一按风险预算计算；SDK 先保留参数
        # 作为意图强弱/未来自定义仓位接口，不直接绕过风控。
        self.signals.append(
            Signal(
                instance_id=self._runtime.instance_id,
                symbol=symbol,
                direction=direction,
                ts=self._bar.ts,
                reason=reason or f"user-{direction.value.lower()}",
                stop_loss=stop_loss,
                take_profit=take_profit,
                trailing_mode=(
                    "TICKS" if trailing_ticks is not None
                    else "PERCENT" if trailing_percent is not None
                    else "NONE"
                ),
                trail_distance=trailing_ticks if trailing_ticks is not None else trailing_percent,
            )
        )

    # ---- 日志/状态 ----

    def log(self, message: str, level: str = "INFO") -> None:
        self.logs.append((level, message))
        self._runtime.log(message, level)

    def save_state(self, state: Mapping[str, Any]) -> None:
        self.state = dict(state)
        self._runtime.save_state(self.state)

    # ---- 内部 ----

    @staticmethod
    def _to_minutes(interval: str | int) -> int:
        if isinstance(interval, int):
            return interval
        if interval == "day":
            return 1440
        if interval.endswith("h"):
            return int(interval[:-1]) * 60
        return int(interval.removesuffix("m"))

    @staticmethod
    def _interval_name(minutes: int) -> str:
        # 与模块级/PLAN 周期标签一致：60 分钟必须返回 "60m" 而不是 "1h"。
        if minutes == 1440:
            return "day"
        if minutes == 240:
            return "4h"
        return f"{minutes}m"



class SdkPrivateAccessError(ValidationError):
    """SDK v2 私有属性/动态访问命中（保存 422；运行时终止该实例）。"""

    code = "SDK_PRIVATE_ACCESS"

    def __init__(self, message: str) -> None:
        super().__init__(f"SDK_PRIVATE_ACCESS: {message}")


@dataclass(frozen=True)
class IndicatorValue:
    """SDK v2 ``ctx.indicator`` 的不可变返回值。"""

    value: Decimal
    prev: Decimal | None
    bar_close_ts: datetime


@dataclass(frozen=True)
class OrderView:
    """SDK v2 ``ctx.orders`` 的只读意图/订单视图。"""

    intent_id: str
    intent_key: str
    symbol: str
    action: str
    direction: str
    quantity: Decimal
    status: str
    reason: str | None = None


@dataclass(frozen=True)
class IntentAction:
    """用户代码声明的交易动作；由父进程映射到 OrderIntent/撤单。"""

    action: str
    symbol: str
    direction: str | None = None
    reason: str = ""
    lots: str | int | None = None
    stop_loss: Decimal | None = None
    take_profit: Decimal | None = None
    intent_id: str | None = None
    # SDK v2 PROTECTIVE_UPDATE：只声明价/量 + 保护单类型；实例/账号/合约
    # 由父进程注入，用户代码不能伪造归属。
    kind: str | None = None
    trigger_price: Decimal | None = None
    quantity: int | None = None
    # 参数非法时也随动作回传原因：worker 不抛异常，避免清空同 bar 其它
    # 合法动作；父进程读到 error 后只拒绝本条。
    error: str | None = None


class _RuntimeOps:
    """CodeContext 的运行时转发函数集合。

    runtime 只被闭包捕获，**不保存在实例属性中**：即使
    ``object.__getattribute__(ctx, "_ops")`` 拿到本对象，也只能看到函数，
    取 runtime 仍需访问闭包（``__closure__`` 等全部是静态门禁拒绝的
    下划线属性），从而避免 ``object.__getattribute__(ctx, "_runtime")``
    直接拿到可写运行时。
    """

    __slots__ = (
        "bars",
        "indicator",
        "position",
        "positions",
        "orders",
        "state",
        "set_phase",
        "set_reason",
        "log",
        "save_state",
    )

    bars: Callable[..., Any]
    indicator: Callable[..., Any]
    position: Callable[..., Any]
    positions: Callable[..., Any]
    orders: Callable[..., Any]
    state: Callable[..., Any]
    set_phase: Callable[..., Any]
    set_reason: Callable[..., Any]
    log: Callable[..., Any]
    save_state: Callable[..., Any]

    def __init__(self, runtime: Any) -> None:
        def bars(symbol: str, timeframe: str, n: int) -> Any:
            return runtime.bars(symbol, timeframe, n)

        def indicator(
            name: str, symbol: str, timeframe: str, params: dict[str, Any]
        ) -> Any:
            return runtime.indicator(name, symbol, timeframe, params)

        def position(symbol: str) -> Any:
            return runtime.position(symbol)

        def positions() -> Any:
            return runtime.positions()

        def orders() -> Any:
            return runtime.orders()

        def state(symbol: str | None) -> Any:
            return runtime.state(symbol)

        def set_phase(value: str, symbol: str) -> None:
            runtime.set_phase(value, symbol)

        def set_reason(value: str, symbol: str) -> None:
            runtime.set_reason(value, symbol)

        def log(message: str, level: str) -> None:
            runtime.log(message, level)

        def save_state(state: dict[str, Any]) -> None:
            runtime.save_state(state)

        self.bars = bars
        self.indicator = indicator
        self.position = position
        self.positions = positions
        self.orders = orders
        self.state = state
        self.set_phase = set_phase
        self.set_reason = set_reason
        self.log = log
        self.save_state = save_state


class CodeContext:
    """SDK v2 上下文（CODE 运行时专用）：只读视图 + 声明式意图。

    - 不持有可写 runtime 引用：runtime 只被 :class:`_RuntimeOps` 的闭包捕获，
      实例 ``__slots__`` 里没有任何 runtime 字段；用户代码经属性访问私有名
      会在运行时抛 ``SdkPrivateAccessError``（并已被静态校验拒绝），即使
      ``object.__getattribute__`` 绕过自定义 ``__getattribute__`` 也拿不到
      runtime（该属性不存在）；
    - ``bars/indicator/position/orders/state`` 必须返回不可变视图；
    - ``open/close/cancel`` 只记录 ``IntentAction``，由父进程落库 + 风控 +
      执行窗口处理，worker 不直接下单。
    """

    # 公开 API 白名单：运行时只允许通过这些名字触达上下文。
    _PUBLIC_API = frozenset(
        {
            "symbol",
            "interval",
            "interval_minutes",
            "bar",
            "now",
            "recovering",
            "params",
            "actions",
            "logs",
            "bars",
            "indicator",
            "position",
            "positions",
            "orders",
            "state",
            "set_phase",
            "set_reason",
            "open",
            "close",
            "cancel",
            "update_protective",
            "log",
            "save_state",
        }
    )

    __slots__ = ("_bar", "_actions", "_state", "_ops", "params", "recovering", "now", "logs")

    def __init__(
        self,
        *,
        runtime: Any,
        bar: Bar,
        params: Mapping[str, Any],
        state: Mapping[str, Any],
        recovering: bool,
        now: datetime,
    ) -> None:
        object.__setattr__(self, "_bar", bar)
        object.__setattr__(self, "_actions", [])
        object.__setattr__(self, "_ops", _RuntimeOps(runtime))
        object.__setattr__(self, "params", dict(params))
        object.__setattr__(self, "recovering", bool(recovering))
        object.__setattr__(self, "now", now)
        object.__setattr__(self, "logs", [])
        object.__setattr__(self, "_state", dict(state))

    def __getattribute__(self, name: str) -> Any:
        public = object.__getattribute__(self, "_PUBLIC_API")
        if name not in public:
            raise SdkPrivateAccessError(f"禁止访问上下文私有属性 {name!r}")
        return object.__getattribute__(self, name)

    def __setattr__(self, name: str, value: Any) -> None:
        public = object.__getattribute__(self, "_PUBLIC_API")
        if name not in public or name in {"now", "recovering", "params"}:
            raise SdkPrivateAccessError(f"禁止改写上下文属性 {name!r}")
        object.__setattr__(self, name, value)

    @property
    def _runtime(self) -> Any:
        """陷阱属性：``object.__getattribute__(ctx, "_runtime")`` 也会被拒绝。

        实例本身不保存 runtime（只存在于 ``_RuntimeOps`` 闭包），此 data
        descriptor 让绕过自定义 ``__getattribute__`` 的路径同样抛
        ``SdkPrivateAccessError``，触发 worker 的实例终止逻辑。
        """
        raise SdkPrivateAccessError("禁止访问上下文私有属性 '_runtime'")

    # ---- 行情/指标 ----

    @property
    def symbol(self) -> str:
        bar = cast(Bar, object.__getattribute__(self, "_bar"))
        return bar.symbol

    @property
    def interval(self) -> str:
        bar = cast(Bar, object.__getattribute__(self, "_bar"))
        return _interval_name(bar.interval_minutes)

    @property
    def interval_minutes(self) -> int:
        bar = cast(Bar, object.__getattribute__(self, "_bar"))
        return bar.interval_minutes

    @property
    def bar(self) -> Bar:
        return cast(Bar, object.__getattribute__(self, "_bar"))

    @property
    def actions(self) -> list[IntentAction]:
        return cast(list[IntentAction], object.__getattribute__(self, "_actions"))

    def bars(self, symbol: str, timeframe: str, n: int = 200) -> tuple[Bar, ...]:
        """最近 n 根闭合 bar（不可变元组；不含 forming/未闭合 bar）。"""
        if n < 1:
            raise ValidationError("n 必须为正")
        ops = cast(_RuntimeOps, object.__getattribute__(self, "_ops"))
        return tuple(cast(Sequence[Bar], ops.bars(symbol, timeframe, n)))

    def indicator(
        self, name: str, symbol: str, timeframe: str, **params: Any
    ) -> IndicatorValue | None:
        """白名单指标在 ``timeframe`` 最近闭合 bar 上的值。"""
        if name not in SUPPORTED_INDICATORS:
            raise ValidationError(f"不支持的指标 {name!r}；可选 {SUPPORTED_INDICATORS}")
        ops = cast(_RuntimeOps, object.__getattribute__(self, "_ops"))
        return cast(IndicatorValue | None, ops.indicator(name, symbol, timeframe, dict(params)))

    # ---- 账户/持仓/订单 ----

    def position(self, symbol: str) -> PositionView | None:
        ops = cast(_RuntimeOps, object.__getattribute__(self, "_ops"))
        return cast(PositionView | None, ops.position(symbol))

    def positions(self) -> tuple[PositionView, ...]:
        ops = cast(_RuntimeOps, object.__getattribute__(self, "_ops"))
        return tuple(cast(Sequence[PositionView], ops.positions()))

    def orders(self, symbol: str | None = None) -> tuple[OrderView, ...]:
        """未完成 intent/order 只读列表（仅本实例；不含其他账号）。"""
        ops = cast(_RuntimeOps, object.__getattribute__(self, "_ops"))
        rows = cast(Sequence[OrderView], ops.orders())
        if symbol is None:
            return tuple(rows)
        return tuple(item for item in rows if item.symbol == symbol)

    def state(self, symbol: str | None = None) -> Mapping[str, Any]:
        """当前 (symbol, rule) 的只读 state 副本。"""
        ops = cast(_RuntimeOps, object.__getattribute__(self, "_ops"))
        raw = cast(Mapping[str, Any], ops.state(symbol))
        return MappingProxyType(dict(raw))

    # ---- 阶段/原因 ----

    def set_phase(self, value: str, symbol: str | None = None) -> None:
        """写用户可见阶段（不改变命名状态机）；变化由父进程写 PHASE_CHANGED。"""
        ops = cast(_RuntimeOps, object.__getattribute__(self, "_ops"))
        ops.set_phase(str(value), symbol or self.symbol)

    def set_reason(self, value: str, symbol: str | None = None) -> None:
        """设置后续 intent 的人类可读原因（长度上限由父进程校验）。"""
        ops = cast(_RuntimeOps, object.__getattribute__(self, "_ops"))
        ops.set_reason(str(value), symbol or self.symbol)

    # ---- 交易意图 ----

    def open(
        self,
        symbol: str,
        direction: Direction | str,
        *,
        lots: str | int = "risk",
        stop_loss: Decimal | None = None,
        take_profit: Decimal | None = None,
        reason: str = "",
    ) -> None:
        """声明开仓意图；不直接下单，由父进程走 ownership/intent/风控。

        ``lots`` 只支持 ``"risk"``（按风险预算计算）或正整数；其它值在
        保存时由静态门禁拒绝，运行时也会在此显式拒绝，避免静默按 1 手执行。
        """
        _check_lots_value(lots)
        self.actions.append(
            IntentAction(
                action="OPEN",
                symbol=symbol,
                direction=_direction_text(direction),
                reason=reason,
                lots=lots,
                stop_loss=_coerce_price(stop_loss, "stop_loss"),
                take_profit=_coerce_price(take_profit, "take_profit"),
            )
        )

    def close(self, symbol: str, *, scope: str = "rule", reason: str = "") -> None:
        """声明平仓意图；只允许平本规则 ownership（scope 仅支持 rule）。"""
        if scope != "rule":
            raise ValidationError("close 只支持 scope='rule'")
        self.actions.append(
            IntentAction(action="CLOSE", symbol=symbol, reason=reason)
        )

    def cancel(
        self, symbol: str, *, intent_id: str | None = None, scope: str = "rule"
    ) -> None:
        """取消本规则本 symbol 的 PENDING intent（可按 intent_id 精确取消）。"""
        if scope != "rule":
            raise ValidationError("cancel 只支持 scope='rule'")
        self.actions.append(
            IntentAction(
                action="CANCEL", symbol=symbol, intent_id=intent_id
            )
        )

    def update_protective(
        self,
        symbol: str,
        kind: str,
        *,
        trigger_price: Decimal | None = None,
        quantity: int | None = None,
        reason: str = "",
    ) -> None:
        """声明更新本实例已创建且仍 ARMED 的保护单（触发价/数量）。

        只声明 ``PROTECTIVE_UPDATE`` 动作，由父进程用实例冻结的
        ``instance_id + account_id`` 定位并执行；用户代码**不能**传入
        instance/account/owner/protective_id/contract，也不能改方向、合约、
        OCO 分组或兄弟腿。``trigger_price`` 与 ``quantity`` 至少提供一个，
        ``quantity`` 只接受正整数（手）。

        参数非法时**不抛异常**（否则 worker 会清空同 bar 已声明的 close/open
        等合法动作），而是记录一条带 ``error`` 的声明动作，由父进程只拒绝
        本条并保留其它动作。
        """
        normalized_kind = str(kind).strip().upper()
        normalized_symbol = str(symbol).strip()
        error: str | None = None
        price: Decimal | None = None
        normalized_quantity: int | None = None
        if normalized_kind not in {"STOP_LOSS", "TAKE_PROFIT"}:
            error = "kind 只支持 STOP_LOSS/TAKE_PROFIT"
        elif not normalized_symbol:
            error = "symbol 不能为空"
        else:
            try:
                price = _coerce_price(trigger_price, "trigger_price")
            except ValidationError as exc:
                error = str(exc)
            if price is not None and price <= 0:
                error = error or "trigger_price 必须为正"
            if quantity is not None:
                if (
                    isinstance(quantity, bool)
                    or not isinstance(quantity, int)
                    or quantity <= 0
                ):
                    error = error or "quantity 必须为正整数"
                else:
                    normalized_quantity = quantity
            if error is None and price is None and normalized_quantity is None:
                error = "update_protective 至少需要 trigger_price 或 quantity"
        self.actions.append(
            IntentAction(
                action="PROTECTIVE_UPDATE",
                symbol=normalized_symbol,
                kind=normalized_kind if normalized_kind else None,
                trigger_price=price,
                quantity=normalized_quantity,
                reason=reason,
                error=error,
            )
        )

    # ---- 日志/状态 ----

    def log(self, message: str, level: str = "INFO") -> None:
        self.logs.append((level, str(message)))
        ops = cast(_RuntimeOps, object.__getattribute__(self, "_ops"))
        ops.log(str(message), level)

    def save_state(self, state: Mapping[str, Any]) -> None:
        object.__setattr__(self, "_state", dict(state))
        ops = cast(_RuntimeOps, object.__getattribute__(self, "_ops"))
        ops.save_state(dict(state))


def _check_lots_value(lots: object) -> None:
    """lots 只允许 ``"risk"`` 或正整数；其它值显式拒绝（不静默按 1 手）。"""
    if isinstance(lots, bool):
        raise ValidationError("lots 只支持 'risk' 或正整数")
    if isinstance(lots, int):
        if lots <= 0:
            raise ValidationError("lots 必须为正整数")
        return
    if isinstance(lots, str) and lots.strip().lower() == "risk":
        return
    raise ValidationError("lots 只支持 'risk' 或正整数")


def _coerce_price(value: object, name: str) -> Decimal | None:
    """把用户传入的止损/止盈转成 Decimal；非法值显式拒绝。"""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValidationError(f"{name} 必须是数值")
    try:
        return Decimal(str(value))
    except (ArithmeticError, ValueError) as exc:
        raise ValidationError(f"{name} 必须是数值") from exc


def _direction_text(direction: Direction | str) -> str:
    if isinstance(direction, Direction):
        return direction.value
    text = str(direction).strip().upper()
    if text not in {Direction.LONG.value, Direction.SHORT.value}:
        raise ValidationError(
            f"direction 只能是 {Direction.LONG.value}/{Direction.SHORT.value}"
        )
    return text


def _interval_name(minutes: int) -> str:
    # 必须返回 STRATEGY_PLAN/Parquet 的标准周期标签（60m/4h/day），
    # 不能返回 "1h" 等别名：策略常写 ``ctx.bars(symbol, ctx.interval)``，
    # 而 evaluation_timeframes 保存的是 "60m"，别名会触发
    # "周期 '1h' 不在评估周期内"（默认模板 dry-run 曾因此保存失败）。
    if minutes == 1440:
        return "day"
    if minutes == 240:
        return "4h"
    return f"{minutes}m"


class Strategy(ABC):
    """用户策略基类。"""

    name = "unnamed"
    params_schema: dict[str, Any] = {}
    supported_intervals: tuple[str, ...] = ()

    def on_start(self, ctx: Context | CodeContext) -> None:  # noqa: B027 - 可选钩子
        """实例启动/恢复时调用；ctx.recovering 表示是否处于恢复模式。"""

    @abstractmethod
    def on_bar(self, ctx: Context | CodeContext, bar: Bar) -> None:
        """收到一根已收盘 bar。"""

    def on_stop(self, ctx: Context | CodeContext) -> None:  # noqa: B027 - 可选钩子
        """实例停止时调用。"""


@dataclass(frozen=True)
class LoadedStrategy:
    """加载后的用户策略元数据。"""

    strategy: Strategy
    class_name: str
    params_schema: dict[str, Any]
    supported_intervals: tuple[str, ...]
    code_hash: str


def code_hash(code: str) -> str:
    return hashlib.sha256(code.encode("utf-8")).hexdigest()


# SDK v2（设计 §7.2）静态拒绝的动态调用/文件/网络入口；导入白名单已挡住
# os/socket/subprocess/importlib 等模块，这里再挡内建函数逃逸。
FORBIDDEN_CALLS = frozenset(
    {
        "__import__",
        "breakpoint",
        "compile",
        "delattr",
        "eval",
        "exec",
        "getattr",
        "globals",
        "input",
        "locals",
        "open",
        "setattr",
        "vars",
    }
)

# SDK v2 禁止的旧交易 API（INV-SDK-05）：只识别 `ctx.buy(...)`/`ctx.sell(...)`。
LEGACY_TRADING_METHODS = frozenset({"buy", "sell"})

# 敏感名字：除 FORBIDDEN_CALLS 外，还包括可绕过只读封装的类型/反射入口。
# 无论作为调用目标、赋值来源、别名还是参数名，出现即拒绝（防止
# ``f = getattr; f(ctx, "_runtime")`` 或 ``object.__getattribute__`` 绕过）。
SENSITIVE_NAME_REFS = frozenset(
    FORBIDDEN_CALLS
    | {
        "__bases__",
        "__base__",
        "__builtins__",
        "__class__",
        "__closure__",
        "__code__",
        "__dict__",
        "__globals__",
        "__getattribute__",
        "__loader__",
        "__mro__",
        "__setattr__",
        "__spec__",
        "__subclasses__",
        "object",
        "super",
        "type",
    }
)

# 字符串格式化也能通过 ``"{0.__class__}".format(ctx)`` 读取私有属性；SDK
# 代码不需要动态格式化，直接拒绝（f-string 中的属性访问已由 Attribute 规则拦截）。
FORBIDDEN_ATTRIBUTE_CALLS = frozenset({"format", "format_map"})



def validate_strategy_code(code: str, *, sdk_version: int = 1) -> None:
    """保存前校验：语法 + 导入白名单（不执行用户代码）。

    ``sdk_version=2`` 额外执行 CODE 安全边界（设计 §7.2）：禁止私有属性访问、
    动态访问/文件/网络内建、旧 ``buy/sell`` 交易 API。静态校验与运行时沙箱
    双重 fail-closed。
    """
    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        raise ValidationError(f"策略代码语法错误：{exc.msg}（第 {exc.lineno} 行）") from exc
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                _check_import(alias.name, node.lineno)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            _check_import(module, node.lineno)
    if sdk_version >= 2:
        _check_sdk_v2_ast(tree)


def strategy_class_names(code: str) -> set[str]:
    """从源码 AST 收集直接继承 ``Strategy`` 的类名（不执行用户代码）。"""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return set()
    names: set[str] = set()
    for node in tree.body:
        if not isinstance(node, ast.ClassDef):
            continue
        for base in node.bases:
            name = ""
            if isinstance(base, ast.Name):
                name = base.id
            elif isinstance(base, ast.Attribute):
                name = base.attr
            if name == "Strategy":
                names.add(node.name)
                break
    return names


def _check_import(module: str, lineno: int) -> None:
    root = module.split(".", 1)[0]
    if root in ALLOWED_IMPORT_ROOTS:
        return
    if module == "futures_trading.strategy_sdk":
        return
    raise ValidationError(
        f"第 {lineno} 行导入了不允许的模块 {module!r}；"
        f"只允许标准库和 futures_trading.strategy_sdk"
    )


def _check_sdk_v2_ast(tree: ast.AST) -> None:
    """SDK v2 静态安全边界：私有属性/动态访问/旧交易 API 命中即 422。"""
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr.startswith("_"):
            raise SdkPrivateAccessError(
                f"第 {node.lineno} 行禁止访问私有属性 {node.attr!r}"
            )
        if isinstance(node, ast.Name) and node.id in SENSITIVE_NAME_REFS:
            # 不仅是调用：别名/赋值/作为参数传递同样会绕过运行时防护。
            raise SdkPrivateAccessError(
                f"第 {node.lineno} 行禁止引用敏感名字 {node.id!r}"
            )
        if isinstance(node, ast.arg) and node.arg in SENSITIVE_NAME_REFS:
            raise SdkPrivateAccessError(
                f"第 {node.lineno} 行禁止用敏感名字 {node.arg!r} 作为参数"
            )
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name) and func.id in FORBIDDEN_CALLS:
                raise SdkPrivateAccessError(
                    f"第 {node.lineno} 行禁止调用动态/文件/网络入口 {func.id!r}"
                )
            if (
                isinstance(func, ast.Attribute)
                and func.attr in FORBIDDEN_ATTRIBUTE_CALLS
            ):
                raise SdkPrivateAccessError(
                    f"第 {node.lineno} 行禁止使用 {func.attr!r} 动态读取属性"
                )
            if (
                isinstance(func, ast.Attribute)
                and isinstance(func.value, ast.Name)
                and func.value.id == "ctx"
                and func.attr in LEGACY_TRADING_METHODS
            ):
                raise ValidationError(
                    f"第 {node.lineno} 行使用了旧 SDK API ctx.{func.attr}()；"
                    "CODE 版本必须使用 SDK v2 的 open/close/cancel"
                )
            if isinstance(func, ast.Attribute) and func.attr == "open":
                _check_open_lots_call(node)


def _check_open_lots_call(node: ast.Call) -> None:
    """``open`` 的 lots/stop_loss 组合必须在保存/启动时显式可执行。

    - ``lots`` 常量只允许 ``"risk"`` 或正整数；
    - ``lots="risk"``（含默认不写）必须提供 ``stop_loss``，否则运行期
      无法计算风险手数，保存即 422（不允许静默回退 1 手）。
    """
    lots_keyword = next(
        (keyword for keyword in node.keywords if keyword.arg == "lots"), None
    )
    if lots_keyword is not None:
        value_node = lots_keyword.value
        if (
            isinstance(value_node, ast.UnaryOp)
            and isinstance(value_node.op, ast.USub)
            and isinstance(value_node.operand, ast.Constant)
            and isinstance(value_node.operand.value, int)
        ):
            raise ValidationError(
                f"第 {value_node.lineno} 行 lots 只支持 'risk' 或正整数"
            )
        if isinstance(value_node, ast.Constant):
            value = value_node.value
            valid = (
                isinstance(value, str) and value.strip().lower() == "risk"
            ) or (
                isinstance(value, int) and not isinstance(value, bool) and value > 0
            )
            if not valid:
                raise ValidationError(
                    f"第 {value_node.lineno} 行 lots 只支持 'risk' 或正整数"
                )
    lots_is_risk = lots_keyword is None or (
        isinstance(lots_keyword.value, ast.Constant)
        and isinstance(lots_keyword.value.value, str)
        and lots_keyword.value.value.strip().lower() == "risk"
    )
    if not lots_is_risk:
        return
    stop_keyword = next(
        (keyword for keyword in node.keywords if keyword.arg == "stop_loss"), None
    )
    has_stop = stop_keyword is not None and not (
        isinstance(stop_keyword.value, ast.Constant)
        and stop_keyword.value.value is None
    )
    if not has_stop:
        raise ValidationError(
            f"第 {node.lineno} 行 lots='risk' 必须同时提供 stop_loss，"
            "否则无法计算风险手数；固定手数请显式传 lots=正整数"
        )



def load_strategy(
    code: str, module_name: str = "user_strategy", *, sdk_version: int = 1
) -> LoadedStrategy:
    """在 runner 内加载用户代码（API 只做 validate，不调用本函数）。"""
    validate_strategy_code(code, sdk_version=sdk_version)
    namespace: dict[str, Any] = {"__name__": module_name}
    try:
        exec(compile(code, module_name, "exec"), namespace)  # noqa: S102 - 受信代码；多用户需容器隔离
    except Exception as exc:  # noqa: BLE001 - 用户代码异常转业务错误
        raise ValidationError(f"策略加载失败：{type(exc).__name__}: {exc}") from exc

    classes = [
        value
        for value in namespace.values()
        if isinstance(value, type)
        and issubclass(value, Strategy)
        and value is not Strategy
        and value.__module__ == module_name
    ]
    if len(classes) != 1:
        raise ValidationError(f"策略代码必须且只能定义一个 Strategy 子类，实际 {len(classes)} 个")
    cls = classes[0]
    try:
        instance = cls()
    except Exception as exc:  # noqa: BLE001
        raise ValidationError(f"策略实例化失败：{type(exc).__name__}: {exc}") from exc

    schema = getattr(instance, "params_schema", {})
    if not isinstance(schema, dict):
        raise ValidationError("params_schema 必须是 dict")
    intervals = tuple(str(item) for item in getattr(instance, "supported_intervals", ()))
    return LoadedStrategy(
        strategy=instance,
        class_name=cls.__name__,
        params_schema=dict(schema),
        supported_intervals=intervals,
        code_hash=code_hash(code),
    )


def load_code_entrypoints(
    code: str,
    entrypoints: Mapping[str, str],
    *,
    module_name: str = "user_strategy_live",
    sdk_version: int = 2,
) -> dict[str, Strategy]:
    """按 ``code.entrypoints`` 类名实例化 CODE 入口（父进程/沙箱共用）。

    - 入口 key 必须与 PLAN ``rules[].id`` 一一对应（调用方已校验）；
    - 类必须存在于源码、是 ``Strategy`` 子类且定义在本模块内，不依赖声明顺序；
    - ``sdk_version=2`` 先做静态安全校验，再执行用户代码。
    """
    validate_strategy_code(code, sdk_version=sdk_version)
    namespace: dict[str, Any] = {"__name__": module_name}
    try:
        exec(compile(code, module_name, "exec"), namespace)  # noqa: S102 - 受控加载；沙箱另有限制
    except SdkPrivateAccessError:
        raise
    except Exception as exc:  # noqa: BLE001 - 用户代码异常转业务错误
        raise ValidationError(f"策略加载失败：{type(exc).__name__}: {exc}") from exc
    loaded: dict[str, Strategy] = {}
    for rule_id, class_name in entrypoints.items():
        cls = namespace.get(class_name)
        if (
            not isinstance(cls, type)
            or not issubclass(cls, Strategy)
            or cls is Strategy
            or getattr(cls, "__module__", None) != module_name
        ):
            raise ValidationError(
                f"入口类 {class_name!r} 不存在或不是 Strategy 子类（rule={rule_id}）"
            )
        try:
            loaded[rule_id] = cls()
        except SdkPrivateAccessError:
            raise
        except Exception as exc:  # noqa: BLE001 - 用户代码异常转业务错误
            raise ValidationError(
                f"策略入口 {class_name} 实例化失败：{type(exc).__name__}: {exc}"
            ) from exc
    return loaded


def position_view(position: Position, symbol: str) -> PositionView:
    """domain Position → SDK 只读视图。"""
    return PositionView(
        symbol=symbol,
        contract=position.contract,
        direction=position.direction,
        quantity=Decimal(position.quantity),
        avg_price=Decimal(position.avg_price or 0),
        today_quantity=Decimal(position.today_quantity),
        yesterday_quantity=Decimal(position.yesterday_quantity),
    )


__all__ = [
    "ALLOWED_IMPORT_ROOTS",
    "SDK_VERSION",
    "Bar",
    "CodeContext",
    "Context",
    "IndicatorValue",
    "IntentAction",
    "LoadedStrategy",
    "OrderView",
    "PositionView",
    "SdkPrivateAccessError",
    "Strategy",
    "Subscription",
    "code_hash",
    "load_code_entrypoints",
    "load_strategy",
    "position_view",
    "strategy_class_names",
    "validate_strategy_code",
]
