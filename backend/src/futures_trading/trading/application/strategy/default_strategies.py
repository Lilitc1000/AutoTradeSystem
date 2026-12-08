"""内置策略模板注册表（B7.2 / R-22、R-24）。

模板是「常用策略」的唯一真相源：常量模块承载 code / params_schema /
default_params / 默认品种 / 支持周期；前端只能通过
``GET /api/strategies/templates`` 读取（不返回 code），不得内置副本。

种子策略（``seed_default_strategy``）与「常用策略」创建都从这里取模板；
模板不可用时 fail-closed（用户创建整体回滚 / 创建请求 422），禁止回退到
前端内置模板或旧「内置策略」入口。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

DEFAULT_TEMPLATE_KEY = "DEFAULT_TREND_ATR"

# 默认模板代码：只依赖标准库与 futures_trading.strategy_sdk（SDK 白名单）。
# 保留为常量并由启动校验；用户可编辑副本源码，模板本身不在运行时被直接执行。
TREND_ATR_CODE = '''
from decimal import Decimal

from futures_trading.strategy_sdk import Bar, CodeContext, Strategy


class DefaultTrendAtr(Strategy):
    """默认趋势策略：SMA 交叉开仓 + ATR 固定止损（SDK v2）。"""

    name = "默认趋势策略"
    supported_intervals = ("15m", "60m")

    def on_start(self, ctx: CodeContext) -> None:
        ctx.log("默认趋势策略启动")

    def on_bar(self, ctx: CodeContext, bar: Bar) -> None:
        fast_window = int(ctx.params.get("fast_window", 12))
        slow_window = int(ctx.params.get("slow_window", 34))
        atr_window = int(ctx.params.get("atr_window", 18))
        stop_multiplier = Decimal(str(ctx.params.get("stop_multiplier", 2)))
        if fast_window >= slow_window or atr_window < 2:
            ctx.log("参数非法：fast_window 必须小于 slow_window 且 atr_window >= 2", "WARNING")
            return
        timeframe = ctx.interval
        bars = ctx.bars(bar.symbol, timeframe, slow_window + 2)
        if len(bars) < slow_window + 1:
            return
        closes = [Decimal(str(item.close)) for item in bars]
        fast_now = _sma(closes, fast_window)
        fast_prev = _sma(closes[:-1], fast_window)
        slow_now = _sma(closes, slow_window)
        slow_prev = _sma(closes[:-1], slow_window)
        atr_value = ctx.indicator("atr", bar.symbol, timeframe, period=atr_window)
        if atr_value is None or atr_value.value <= Decimal("0"):
            return
        position = ctx.position(bar.symbol)
        flat = position is None or position.is_flat
        distance = atr_value.value * stop_multiplier
        close = Decimal(str(bar.close))
        if fast_prev <= slow_prev and fast_now > slow_now and flat:
            ctx.open(bar.symbol, "LONG", reason="SMA 金叉", stop_loss=close - distance)
        elif fast_prev >= slow_prev and fast_now < slow_now and flat:
            ctx.open(bar.symbol, "SHORT", reason="SMA 死叉", stop_loss=close + distance)


def _sma(closes: list[Decimal], period: int) -> Decimal:
    if len(closes) < period:
        return Decimal("0")
    return sum(closes[-period:], Decimal("0")) / Decimal(period)
'''.strip()

TREND_ATR_PARAMS_SCHEMA: dict[str, Any] = {
    "fast_window": {
        "type": "int",
        "label": "快速均线窗口",
        "default": 12,
        "min": 2,
    },
    "slow_window": {
        "type": "int",
        "label": "慢速均线窗口",
        "default": 34,
        "min": 3,
    },
    "atr_window": {
        "type": "int",
        "label": "ATR 窗口",
        "default": 18,
        "min": 2,
    },
    "stop_multiplier": {
        "type": "float",
        "label": "止损 ATR 倍数",
        "default": 2,
        "min": 0.5,
        "step": 0.1,
    },
}

TREND_ATR_DEFAULT_PARAMS: dict[str, Any] = {
    "fast_window": 12,
    "slow_window": 34,
    "atr_window": 18,
    "stop_multiplier": 2,
}


@dataclass(frozen=True)
class StrategyTemplate:
    """只读策略模板元数据；``code`` 仅服务端使用，不经 API 返回。"""

    key: str
    name: str
    description: str
    code: str
    params_schema: dict[str, Any] = field(default_factory=dict)
    default_params: dict[str, Any] = field(default_factory=dict)
    default_universe: tuple[str, ...] = ()
    supported_intervals: tuple[str, ...] = ()
    enabled: bool = True

    def public_dict(self) -> dict[str, Any]:
        """对外序列化（B7 §4.2）：不包含 code。"""
        return {
            "key": self.key,
            "name": self.name,
            "description": self.description,
            "params_schema": self.params_schema,
            "default_params": dict(self.default_params),
            "default_universe": list(self.default_universe),
            "supported_intervals": list(self.supported_intervals),
        }


_TEMPLATES: dict[str, StrategyTemplate] = {
    DEFAULT_TEMPLATE_KEY: StrategyTemplate(
        key=DEFAULT_TEMPLATE_KEY,
        name="默认趋势策略",
        description="趋势跟踪 + ATR 止损；创建后为用户自己的可编辑副本",
        code=TREND_ATR_CODE,
        params_schema=TREND_ATR_PARAMS_SCHEMA,
        default_params=TREND_ATR_DEFAULT_PARAMS,
        default_universe=("rb",),
        supported_intervals=("15m", "60m"),
    ),
}


def get_template(key: str) -> StrategyTemplate | None:
    """按 key 取模板（含禁用模板；调用方需自行判定 enabled）。"""
    return _TEMPLATES.get(str(key).strip())


def list_enabled_templates() -> list[StrategyTemplate]:
    """启用模板列表（保持注册顺序）。"""
    return [template for template in _TEMPLATES.values() if template.enabled]


def list_template_payloads() -> list[dict[str, Any]]:
    """``GET /api/strategies/templates`` 的响应列表（不含 code）。"""
    return [template.public_dict() for template in list_enabled_templates()]


def validate_template_registry() -> None:
    """启动校验：至少一个启用的默认模板且元数据完整（fail-fast）。"""
    enabled = list_enabled_templates()
    if not enabled:
        raise RuntimeError("策略模板注册表为空或全部禁用：至少需要一个可用模板")
    if get_template(DEFAULT_TEMPLATE_KEY) is None:
        raise RuntimeError(f"缺少默认模板 {DEFAULT_TEMPLATE_KEY}")
    default_template = get_template(DEFAULT_TEMPLATE_KEY)
    if default_template is not None and not default_template.enabled:
        raise RuntimeError(f"默认模板 {DEFAULT_TEMPLATE_KEY} 被禁用")
    for template in enabled:
        if not template.code.strip():
            raise RuntimeError(f"模板 {template.key} 缺少策略代码")
        if not template.supported_intervals:
            raise RuntimeError(f"模板 {template.key} 缺少支持周期")
        unknown = set(template.default_params) - set(template.params_schema)
        if unknown:
            raise RuntimeError(f"模板 {template.key} 默认参数不在 schema 中：{sorted(unknown)}")
        for key, schema in template.params_schema.items():
            label = schema.get("label") or schema.get("title") if isinstance(schema, dict) else None
            if not str(label or "").strip():
                raise RuntimeError(f"模板 {template.key} 参数 {key} 缺少 label/title")


__all__ = [
    "DEFAULT_TEMPLATE_KEY",
    "StrategyTemplate",
    "get_template",
    "list_enabled_templates",
    "list_template_payloads",
    "validate_template_registry",
]
