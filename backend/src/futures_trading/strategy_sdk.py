"""用户策略 SDK：Strategy + CodeContext + 代码加载/校验。

本模块是用户策略的**顶层公开 API**，保持在 ``futures_trading`` 包根，不随平台内部
设施（沙箱/跨进程协议）迁入 ``futures_trading.platform``。

用户代码只依赖本模块和 Python 标准库：
- 不直接拿 CTP 连接、不直接写数据库；
- 通过 ``CodeContext`` 只读 ``bars/indicator/position/orders/state``；
- 用声明式 ``open/close/cancel/update_protective/set_phase/set_reason`` 发出意图；
- 回测/仿真/实盘共用同一套策略代码与 ``CodeContext`` 语义。

CODE 实盘在 bwrap worker 内执行（见 ``processes/live_sandbox_worker.py``），
CODE 回测由 ``StrategyRuntime`` 用同一 ``CodeContext`` 驱动。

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
from .strategy_sdk_views import InstrumentView as InstrumentView
from .strategy_sdk_views import MembershipView as MembershipView
from .trading.domain.model.position import Position
from .trading.domain.strategy_ir.indicators import SUPPORTED_INDICATORS

# 当前 SDK 版本：CODE 回测与 CODE 实盘共用这一版本（CodeContext +
# open/close/cancel/update_protective）。当前只有这一套 SDK。
SDK_VERSION = 1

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
    # 归属规则（只读）。
    ownership_rule: str | None = None

    @property
    def is_flat(self) -> bool:
        return self.quantity <= 0

    @property
    def signed_quantity(self) -> Decimal:
        return self.quantity if self.direction is Direction.LONG else -self.quantity


class SdkPrivateAccessError(ValidationError):
    """SDK 私有属性/动态访问命中（保存 422；运行时终止该实例）。"""

    code = "SDK_PRIVATE_ACCESS"

    def __init__(self, message: str) -> None:
        super().__init__(f"SDK_PRIVATE_ACCESS: {message}")


@dataclass(frozen=True)
class IndicatorValue:
    """SDK ``ctx.indicator`` 的不可变返回值。"""

    value: Decimal
    prev: Decimal | None
    bar_close_ts: datetime


@dataclass(frozen=True)
class OrderView:
    """SDK ``ctx.orders`` 的只读意图/订单视图。"""

    intent_id: str
    intent_key: str
    symbol: str
    action: str
    direction: str
    quantity: Decimal
    status: str
    reason: str | None = None
    # CODE 回测 resting LIMIT（B-02 P1）扩展字段；LIVE/SIM 当前为 None。
    limit_price: Decimal | None = None
    ttl_bars: int | None = None
    client_order_id: str | None = None
    order_id: str | None = None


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
    # PROTECTIVE_UPDATE：只声明价/量 + 保护单类型；实例/账号/合约
    # 由父进程注入，用户代码不能伪造归属。
    kind: str | None = None
    trigger_price: Decimal | None = None
    # CLOSE：部分平仓手数（手；None=全平）；PROTECTIVE_UPDATE：保护单数量。
    quantity: int | None = None
    # 参数非法时也随动作回传原因：worker 不抛异常，避免清空同 bar 其它
    # 合法动作；父进程读到 error 后只拒绝本条。
    error: str | None = None
    # B-02 P1（CODE 回测 resting LIMIT）：限价、有效执行 bar 数、幂等/撤单 ID。
    limit_price: Decimal | None = None
    ttl_bars: int | None = None
    client_order_id: str | None = None
    # Research single-account allocation: higher priority is funded first when
    # multiple OPEN intents compete at the same timestamp. None = 0 / neutral.
    priority: float | None = None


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
        "equity",
        "membership",
        "instrument",
        "instruments",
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
    equity: Callable[[], Any]
    membership: Callable[[], Any]
    instrument: Callable[..., Any]
    instruments: Callable[[], Any]

    def __init__(self, runtime: Any) -> None:
        def bars(symbol: str, timeframe: str, n: int) -> Any:
            return runtime.bars(symbol, timeframe, n)

        def indicator(name: str, symbol: str, timeframe: str, params: dict[str, Any]) -> Any:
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

        def equity() -> Any:
            value = getattr(runtime, "equity", None)
            if callable(value):
                value = value()
            if value is None:
                raise SdkPrivateAccessError("运行时未提供账户权益")
            return value

        def membership() -> Any:
            method = getattr(runtime, "membership", None)
            if callable(method):
                return method()
            raw_symbols = getattr(runtime, "symbols", None)
            if callable(raw_symbols):
                raw_symbols = raw_symbols()
            try:
                active = frozenset(str(item) for item in (raw_symbols or ()))
            except TypeError:
                active = frozenset()
            return MembershipView(active=active)

        def instruments() -> Any:
            method = getattr(runtime, "instruments", None)
            if callable(method):
                return method()
            raw = method if isinstance(method, Mapping) else {}
            return {str(key): value for key, value in raw.items()}

        def instrument(symbol: str) -> Any:
            method = getattr(runtime, "instrument", None)
            if callable(method):
                return method(symbol)
            return instruments().get(str(symbol))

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
        self.equity = equity
        self.membership = membership
        self.instrument = instrument
        self.instruments = instruments


class CodeContext:
    """SDK 上下文（CODE 运行时专用）：只读视图 + 声明式意图。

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
            "equity",
            "membership",
            "instrument",
            "instruments",
            "set_phase",
            "set_reason",
            "open",
            "open_limit",
            "cancel_order",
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

    def indicator(self, name: str, symbol: str, timeframe: str, **params: Any) -> IndicatorValue | None:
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

    @property
    def equity(self) -> Decimal:
        """只读账户权益（含浮盈；回测=BacktestBroker.equity）。"""
        ops = cast(_RuntimeOps, object.__getattribute__(self, "_ops"))
        return Decimal(str(ops.equity()))

    # ---- 滚动名单/品种元数据（只读） ----

    def membership(self) -> MembershipView:
        """当前生效/仅平仓/预置待生效名单与全局阻断标记（只读不可变视图）。"""
        ops = cast(_RuntimeOps, object.__getattribute__(self, "_ops"))
        return cast(MembershipView, ops.membership())

    def instrument(self, symbol: str) -> InstrumentView | None:
        """已订阅/已纳入品种的只读元数据；未知品种返回 None（不报错、不建仓）。"""
        ops = cast(_RuntimeOps, object.__getattribute__(self, "_ops"))
        return cast(InstrumentView | None, ops.instrument(str(symbol)))

    def instruments(self) -> Mapping[str, InstrumentView]:
        """当前 active ∪ exit-only ∪ staged 符号的全集元数据（只读 MappingProxy）。"""
        ops = cast(_RuntimeOps, object.__getattribute__(self, "_ops"))
        raw = cast(Mapping[str, InstrumentView], ops.instruments())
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
        priority: float | None = None,
    ) -> None:
        """声明开仓意图；不直接下单，由父进程走 ownership/intent/风控。

        ``lots`` 只支持 ``"risk"``（按风险预算计算）或正整数；其它值在
        保存时由静态门禁拒绝，运行时也会在此显式拒绝，避免静默按 1 手执行。
        """
        _check_lots_value(lots)
        priority_value: float | None = None
        if priority is not None:
            if isinstance(priority, bool):
                raise ValidationError("priority 必须为有限数字")
            try:
                priority_value = float(priority)
            except (TypeError, ValueError) as exc:
                raise ValidationError("priority 必须为有限数字") from exc
            if priority_value != priority_value or priority_value in (float("inf"), float("-inf")):
                raise ValidationError("priority 必须为有限数字")
        self.actions.append(
            IntentAction(
                action="OPEN",
                symbol=symbol,
                direction=_direction_text(direction),
                reason=reason,
                lots=lots,
                stop_loss=_coerce_price(stop_loss, "stop_loss"),
                take_profit=_coerce_price(take_profit, "take_profit"),
                priority=priority_value,
            )
        )

    def open_limit(
        self,
        symbol: str,
        direction: Direction | str,
        *,
        price: Decimal | int | float | str,
        ttl_bars: int,
        lots: str | int = "risk",
        stop_loss: Decimal | None = None,
        take_profit: Decimal | None = None,
        client_order_id: str | None = None,
        reason: str = "",
    ) -> str:
        """声明左侧 LIMIT 挂单意图（B-02 P1：仅 CODE 回测，LIVE/SIM 显式拒绝）。

        - 挂单在信号 bar 收盘后提交，**下一根执行 bar 起**才可成交；
        - ``price`` 为限价（信号复权空间，回测执行前换算回真实价）；
        - ``ttl_bars`` 为正整数执行 bar 数：到期末成交即撤销；
        - ``lots`` 与 ``ctx.open`` 同口径；``lots="risk"`` 同样必须给 ``stop_loss``；
        - ``client_order_id`` 省略时由 SDK 生成并返回；后续可用
          ``ctx.cancel_order(id)`` 撤单；重复 ID 在同一实例内拒绝；
        - LIVE/SIM 当前不支持 resting entry，父进程会写
          ``INTENT_REJECTED:RESTING_ENTRY_LIVE_UNSUPPORTED``，不会静默变成
          next_open 市价单。
        """
        direction_text = _direction_text(direction)
        _check_lots_value(lots)
        limit_price = _coerce_price(price, "price")
        if limit_price is None or limit_price <= 0:
            raise ValidationError("open_limit 的 price 必须为正数")
        _check_ttl_value(ttl_bars)
        if client_order_id is None:
            client_order_id = f"lim-{self.bar.ts.strftime('%Y%m%d%H%M')}-{symbol}-{len(self.actions) + 1}"
        client_order_id = _check_client_order_id(client_order_id)
        self.actions.append(
            IntentAction(
                action="OPEN_LIMIT",
                symbol=symbol,
                direction=direction_text,
                reason=reason,
                lots=lots,
                stop_loss=_coerce_price(stop_loss, "stop_loss"),
                take_profit=_coerce_price(take_profit, "take_profit"),
                limit_price=limit_price,
                ttl_bars=ttl_bars,
                client_order_id=client_order_id,
            )
        )
        return client_order_id

    def cancel_order(self, client_order_id: str) -> None:
        """声明撤销本实例的 resting 限价挂单（按 client_order_id 精确匹配）。"""
        self.actions.append(
            IntentAction(
                action="CANCEL_ORDER",
                symbol=self.symbol,
                client_order_id=_check_client_order_id(client_order_id),
                reason="cancel_limit",
            )
        )

    def close(
        self,
        symbol: str,
        *,
        lots: int | None = None,
        scope: str = "rule",
        reason: str = "",
    ) -> None:
        """声明平仓意图；默认全平，``lots=正整数`` 时只平指定手数。

        - 只允许平本规则 ownership（scope 仅支持 rule）；
        - ``lots`` 省略/None = 全平；正整数 = 部分平仓。父进程会再校验
          可平数量，超过可平手数整条拒绝（不静默缩到可平或全平）；
        - 协议沿用现有 ``IntentAction.quantity``（worker 已透传），不新增
          动作/字段；回测、SIM、LIVE 共用同一语义。
        """
        if scope != "rule":
            raise ValidationError("close 只支持 scope='rule'")
        _check_close_lots_value(lots)
        self.actions.append(IntentAction(action="CLOSE", symbol=symbol, quantity=lots, reason=reason))

    def cancel(self, symbol: str, *, intent_id: str | None = None, scope: str = "rule") -> None:
        """取消本规则本 symbol 的 PENDING intent（可按 intent_id 精确取消）。"""
        if scope != "rule":
            raise ValidationError("cancel 只支持 scope='rule'")
        self.actions.append(IntentAction(action="CANCEL", symbol=symbol, intent_id=intent_id))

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
                if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity <= 0:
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


def _check_close_lots_value(lots: object) -> None:
    """平仓 lots 只允许省略（全平）或正整数；不接受 "risk"/bool/小数/负数。"""
    if lots is None:
        return
    if isinstance(lots, bool) or not isinstance(lots, int) or lots <= 0:
        raise ValidationError("close 的 lots 只支持正整数或省略（全平）")


def _check_ttl_value(ttl_bars: object) -> None:
    """open_limit 的 ttl_bars 只接受正整数（执行 bar 数，不是墙钟）。"""
    if isinstance(ttl_bars, bool) or not isinstance(ttl_bars, int) or ttl_bars <= 0:
        raise ValidationError("open_limit 的 ttl_bars 必须为正整数")


def _check_client_order_id(value: object) -> str:
    """client_order_id 非空、≤32 字符；用于撤单与幂等。"""
    if not isinstance(value, str) or not value.strip():
        raise ValidationError("client_order_id 必须为非空字符串")
    text = value.strip()
    if len(text) > 32:
        raise ValidationError("client_order_id 长度不能超过 32")
    return text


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
        raise ValidationError(f"direction 只能是 {Direction.LONG.value}/{Direction.SHORT.value}")
    return text


def _interval_name(minutes: int) -> str:
    # 必须返回 STRATEGY_PLAN/Parquet 的标准周期标签（60m/4h/day），
    # 不能返回 "1h" 等别名：策略常写 ``ctx.bars(symbol, ctx.interval)``，
    # 而 evaluation_timeframes 保存的是 "60m"，别名会触发
    # "周期 '1h' 不在评估周期内"（默认策略 dry-run 曾因此保存失败）。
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

    def on_start(self, ctx: CodeContext) -> None:  # noqa: B027 - 基类可选钩子默认空实现，允许子类按需覆盖 on_start
        """实例启动/恢复时调用；ctx.recovering 表示是否处于恢复模式。"""

    @abstractmethod
    def on_bar(self, ctx: CodeContext, bar: Bar) -> None:
        """收到一根已收盘 bar。"""

    def on_stop(self, ctx: CodeContext) -> None:  # noqa: B027 - 基类可选钩子默认空实现，允许子类按需覆盖 on_stop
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


# 静态拒绝的动态调用/文件/网络入口；导入白名单已挡住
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


def validate_strategy_code(code: str) -> None:
    """保存前校验：语法 + 导入白名单（不执行用户代码）。

    额外执行 CODE 安全边界（设计 §7.2）：禁止私有属性访问、动态访问/文件/
    网络内建。静态校验与运行时沙箱双重 fail-closed。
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
    _check_strategy_ast(tree)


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
    raise ValidationError(f"第 {lineno} 行导入了不允许的模块 {module!r}；只允许标准库和 futures_trading.strategy_sdk")


def _check_strategy_ast(tree: ast.AST) -> None:
    """CODE 静态安全边界：私有属性/动态访问命中即 422。"""
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr.startswith("_"):
            raise SdkPrivateAccessError(f"第 {node.lineno} 行禁止访问私有属性 {node.attr!r}")
        if isinstance(node, ast.Name) and node.id in SENSITIVE_NAME_REFS:
            # 不仅是调用：别名/赋值/作为参数传递同样会绕过运行时防护。
            raise SdkPrivateAccessError(f"第 {node.lineno} 行禁止引用敏感名字 {node.id!r}")
        if isinstance(node, ast.arg) and node.arg in SENSITIVE_NAME_REFS:
            raise SdkPrivateAccessError(f"第 {node.lineno} 行禁止用敏感名字 {node.arg!r} 作为参数")
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name) and func.id in FORBIDDEN_CALLS:
                raise SdkPrivateAccessError(f"第 {node.lineno} 行禁止调用动态/文件/网络入口 {func.id!r}")
            if isinstance(func, ast.Attribute) and func.attr in FORBIDDEN_ATTRIBUTE_CALLS:
                raise SdkPrivateAccessError(f"第 {node.lineno} 行禁止使用 {func.attr!r} 动态读取属性")
            if isinstance(func, ast.Attribute) and func.attr == "open":
                _check_open_lots_call(node)
            if isinstance(func, ast.Attribute) and func.attr == "open_limit":
                _check_open_limit_call(node)
            if isinstance(func, ast.Attribute) and func.attr == "close":
                _check_close_lots_call(node)


def _check_open_limit_call(node: ast.Call) -> None:
    """open_limit 常量参数检查：lots/stop 同 open；ttl/price/client id 非法即 422。"""
    _check_open_lots_call(node)
    for keyword in node.keywords:
        value_node = keyword.value
        if keyword.arg == "ttl_bars" and isinstance(value_node, ast.Constant):
            value = value_node.value
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValidationError(f"第 {value_node.lineno} 行 open_limit 的 ttl_bars 必须为正整数")
        if keyword.arg == "price" and isinstance(value_node, ast.Constant):
            value = value_node.value
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                if not (isinstance(value, str) and value.strip()):
                    raise ValidationError(f"第 {value_node.lineno} 行 open_limit 的 price 必须为正数")
            elif value <= 0:
                raise ValidationError(f"第 {value_node.lineno} 行 open_limit 的 price 必须为正数")
        if keyword.arg == "client_order_id" and isinstance(value_node, ast.Constant):
            value = value_node.value
            if not isinstance(value, str) or not value.strip() or len(value.strip()) > 32:
                raise ValidationError(f"第 {value_node.lineno} 行 client_order_id 必须为非空且不超过 32 字符")


def _check_close_lots_call(node: ast.Call) -> None:
    """``close`` 的 lots 常量只允许正整数/None；动态表达式由运行时校验。"""
    lots_keyword = next((keyword for keyword in node.keywords if keyword.arg == "lots"), None)
    if lots_keyword is None:
        return
    value_node = lots_keyword.value
    if isinstance(value_node, ast.Constant):
        value = value_node.value
        if value is None:
            return
        valid = isinstance(value, int) and not isinstance(value, bool) and value > 0
        if not valid:
            raise ValidationError(f"第 {value_node.lineno} 行 close 的 lots 只支持正整数或省略（全平）")
    elif (
        isinstance(value_node, ast.UnaryOp)
        and isinstance(value_node.op, ast.USub)
        and isinstance(value_node.operand, ast.Constant)
        and isinstance(value_node.operand.value, int)
    ):
        raise ValidationError(f"第 {value_node.lineno} 行 close 的 lots 只支持正整数或省略（全平）")


def _check_open_lots_call(node: ast.Call) -> None:
    """``open`` 的 lots/stop_loss 组合必须在保存/启动时显式可执行。

    - ``lots`` 常量只允许 ``"risk"`` 或正整数；
    - ``lots="risk"``（含默认不写）必须提供 ``stop_loss``，否则运行期
      无法计算风险手数，保存即 422（不允许静默回退 1 手）。
    """
    lots_keyword = next((keyword for keyword in node.keywords if keyword.arg == "lots"), None)
    if lots_keyword is not None:
        value_node = lots_keyword.value
        if (
            isinstance(value_node, ast.UnaryOp)
            and isinstance(value_node.op, ast.USub)
            and isinstance(value_node.operand, ast.Constant)
            and isinstance(value_node.operand.value, int)
        ):
            raise ValidationError(f"第 {value_node.lineno} 行 lots 只支持 'risk' 或正整数")
        if isinstance(value_node, ast.Constant):
            value = value_node.value
            valid = (isinstance(value, str) and value.strip().lower() == "risk") or (
                isinstance(value, int) and not isinstance(value, bool) and value > 0
            )
            if not valid:
                raise ValidationError(f"第 {value_node.lineno} 行 lots 只支持 'risk' 或正整数")
    lots_is_risk = lots_keyword is None or (
        isinstance(lots_keyword.value, ast.Constant)
        and isinstance(lots_keyword.value.value, str)
        and lots_keyword.value.value.strip().lower() == "risk"
    )
    if not lots_is_risk:
        return
    stop_keyword = next((keyword for keyword in node.keywords if keyword.arg == "stop_loss"), None)
    has_stop = stop_keyword is not None and not (
        isinstance(stop_keyword.value, ast.Constant) and stop_keyword.value.value is None
    )
    if not has_stop:
        raise ValidationError(
            f"第 {node.lineno} 行 lots='risk' 必须同时提供 stop_loss，"
            "否则无法计算风险手数；固定手数请显式传 lots=正整数"
        )


def load_strategy(code: str, module_name: str = "user_strategy") -> LoadedStrategy:
    """在 runner 内加载用户代码（API 只做 validate，不调用本函数）。"""
    validate_strategy_code(code)
    namespace: dict[str, Any] = {"__name__": module_name}
    try:
        exec(compile(code, module_name, "exec"), namespace)  # noqa: S102 - 受信代码；多用户需容器隔离
    except Exception as exc:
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
    except Exception as exc:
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
) -> dict[str, Strategy]:
    """按 ``code.entrypoints`` 类名实例化 CODE 入口（父进程/沙箱共用）。

    - 入口 key 必须与 PLAN ``rules[].id`` 一一对应（调用方已校验）；
    - 类必须存在于源码、是 ``Strategy`` 子类且定义在本模块内，不依赖声明顺序；
    - 先做静态安全校验，再执行用户代码。
    """
    validate_strategy_code(code)
    namespace: dict[str, Any] = {"__name__": module_name}
    try:
        exec(compile(code, module_name, "exec"), namespace)  # noqa: S102 - 受控加载；沙箱另有限制
    except SdkPrivateAccessError:
        raise
    except Exception as exc:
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
            raise ValidationError(f"入口类 {class_name!r} 不存在或不是 Strategy 子类（rule={rule_id}）")
        try:
            loaded[rule_id] = cls()
        except SdkPrivateAccessError:
            raise
        except Exception as exc:
            raise ValidationError(f"策略入口 {class_name} 实例化失败：{type(exc).__name__}: {exc}") from exc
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
    "IndicatorValue",
    "InstrumentView",
    "IntentAction",
    "LoadedStrategy",
    "MembershipView",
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
