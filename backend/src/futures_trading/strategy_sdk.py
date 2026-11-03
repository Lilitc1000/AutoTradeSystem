"""用户策略 SDK：Strategy + Context + 代码加载/校验。

用户代码只依赖本模块和 Python 标准库：
- 不直接拿 CTP 连接、不直接写数据库；
- 通过 Context 读历史/持仓、发出交易意图；
- 回测/仿真/实盘共用同一套策略代码与 Context 语义。

注意：导入白名单只能防误用，不能防恶意代码；多用户场景最终仍需
独立容器/无凭证子进程作为安全边界。
"""

from __future__ import annotations

import ast
import hashlib
from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, cast

from .common.errors import ValidationError
from .trading.application.dtos import Bar
from .trading.domain.model.position import Position
from .trading.domain.model.signal import Direction, Signal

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
        if minutes == 1440:
            return "day"
        if minutes % 60 == 0:
            return f"{minutes // 60}h"
        return f"{minutes}m"


class Strategy(ABC):
    """用户策略基类。"""

    name = "unnamed"
    params_schema: dict[str, Any] = {}
    supported_intervals: tuple[str, ...] = ()

    def on_start(self, ctx: Context) -> None:  # noqa: B027 - 可选钩子
        """实例启动/恢复时调用；ctx.recovering 表示是否处于恢复模式。"""

    @abstractmethod
    def on_bar(self, ctx: Context, bar: Bar) -> None:
        """收到一根已收盘 bar。"""

    def on_stop(self, ctx: Context) -> None:  # noqa: B027 - 可选钩子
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


def validate_strategy_code(code: str) -> None:
    """保存前校验：语法 + 导入白名单（不执行用户代码）。"""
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


def load_strategy(code: str, module_name: str = "user_strategy") -> LoadedStrategy:
    """在 runner 内加载用户代码（API 只做 validate，不调用本函数）。"""
    validate_strategy_code(code)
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
    "Bar",
    "Context",
    "LoadedStrategy",
    "PositionView",
    "Strategy",
    "Subscription",
    "code_hash",
    "load_strategy",
    "position_view",
    "validate_strategy_code",
]
