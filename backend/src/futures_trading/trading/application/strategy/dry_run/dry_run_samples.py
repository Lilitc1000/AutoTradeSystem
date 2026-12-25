"""策略 dry-run 的确定性样例数据（唯一实现，不接实时行情/网络）。

设计依据已归档；样例口径见 `docs/agents/backend.md`：

- ``default``：PLAN universe 前 2 个品种 ×（evaluation 前 2 个周期 + execution
  周期）× 24 根；固定起始 ``2026-01-05 09:00``（容器本地 naive，遵 AGENTS #1），
  OHLC/volume 由 symbol/timeframe/index 确定性推导，``final=True``，
  ``contract=<symbol>2601``。
- ``minimal``：1 品种 × execution 周期 × 1 根，只用于最小启动/快速检查。

本模块**只造数据**：不读 Parquet、不连 Redis/CTP、不依赖网络；品种元数据
缺失（``get_instrument`` KeyError）或周期非法即抛 ``DryRunSampleError``
（``DRY_RUN_SAMPLE_UNAVAILABLE``），由 dry-run 编排 fail-closed 映射，绝不
用真实行情或默认品种兜底。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from .....common.instrument_registry import get_instrument
from .....common.market_data_dto import Bar
from .....common.types import Price, Quantity
from ....domain.strategy_contract import timeframe_minutes
from ....domain.universe import is_auto_universe
from ..live.strategy_live_runtime import LiveRuntimeSpec
from ..live.strategy_live_runtime_helpers import _plan_symbols, _runtime_list, _runtime_text

DRY_RUN_SAMPLE_UNAVAILABLE = "DRY_RUN_SAMPLE_UNAVAILABLE"
SAMPLE_PROFILES: tuple[str, ...] = ("default", "minimal")
# auto_turnover 的 R-09 dry-run 固定合成样本（标记 active；不读真实名单/DB/网络）。
AUTO_SYNTHETIC_SYMBOLS: tuple[str, ...] = ("rb", "i", "TA")
AUTO_SYMBOL_LIMIT = len(AUTO_SYNTHETIC_SYMBOLS)
# 固定起始时间（本地 naive）。样例只要求确定性，不要求落在真实交易日历窗口；
# 运行时按 naive 本地时间比较（C5 口径）。
SAMPLE_START = datetime(2026, 1, 5, 9, 0)
DEFAULT_SYMBOL_LIMIT = 2
DEFAULT_EVALUATION_LIMIT = 2
DEFAULT_BARS_PER_SERIES = 24
MINIMAL_BARS_PER_SERIES = 1
# 上界：max(static 2 品种, auto 3 个合成品种) ×（2 评估 + 1 执行）× 24 根；
# dry-run 编排用它做有界检查（auto 固定 rb/i/TA 全部 active）。
MAX_SAMPLE_BARS = (
    max(DEFAULT_SYMBOL_LIMIT, AUTO_SYMBOL_LIMIT) * (DEFAULT_EVALUATION_LIMIT + 1) * DEFAULT_BARS_PER_SERIES
)


class DryRunSampleError(Exception):
    """样例不可构造（品种元数据缺失/周期非法等），调用方 fail-closed。"""

    code = DRY_RUN_SAMPLE_UNAVAILABLE


@dataclass(frozen=True)
class DryRunSample:
    """一次 dry-run 使用的确定性样例快照。"""

    profile: str
    simulated: bool
    symbols: tuple[str, ...]
    timeframes: tuple[str, ...]
    contracts: tuple[str, ...]
    bars: dict[tuple[str, str], tuple[Bar, ...]]
    bar_count: int

    def to_dict(self) -> dict[str, object]:
        """响应/证据用摘要（不含逐根 bar，避免响应膨胀）。"""
        return {
            "profile": self.profile,
            "simulated": self.simulated,
            "symbols": list(self.symbols),
            "timeframes": list(self.timeframes),
            "contracts": list(self.contracts),
            "bars": self.bar_count,
        }


def build_dry_run_sample(
    spec: LiveRuntimeSpec,
    *,
    profile: str,
) -> DryRunSample:
    """按 profile 构造确定性样例 bar；不可构造即 ``DryRunSampleError``。"""
    token = str(profile or "").strip().lower()
    if token not in SAMPLE_PROFILES:
        raise DryRunSampleError(f"不支持的样例 profile {profile!r}（只允许 default/minimal）")

    auto_plan = is_auto_universe(spec.plan.get("universe"))
    # auto 没有 universe.symbols；R-09 固定合成样本 rb/i/TA 并标记 active，绝不使用
    # 真实当前名单/默认池/DB/网络；static 仍取 PLAN symbols（旧行为不变）。
    symbols = list(AUTO_SYNTHETIC_SYMBOLS) if auto_plan else _plan_symbols(spec.plan)
    if not symbols:
        raise DryRunSampleError("PLAN universe 为空，无法构造 dry-run 样例")
    try:
        evaluation = _runtime_list(spec.runtime_config, "evaluation_timeframes", "evaluation")
        execution = _runtime_text(spec.runtime_config, "execution_timeframe", "execution")
    except Exception as exc:
        raise DryRunSampleError(f"无法从 runtime_config 解析周期：{exc}") from exc

    if token == "minimal":
        chosen_symbols = symbols[:1]
        chosen_timeframes = _dedupe((execution,))
        bar_count_per_series = MINIMAL_BARS_PER_SERIES
    else:
        chosen_symbols = symbols[: AUTO_SYMBOL_LIMIT if auto_plan else DEFAULT_SYMBOL_LIMIT]
        chosen_timeframes = _dedupe((*evaluation[:DEFAULT_EVALUATION_LIMIT], execution))
        bar_count_per_series = DEFAULT_BARS_PER_SERIES

    contracts: list[str] = []
    bases: dict[str, Decimal] = {}
    for symbol in chosen_symbols:
        try:
            get_instrument(symbol)
        except KeyError as exc:
            raise DryRunSampleError(f"品种 {symbol!r} 缺少合约元数据，无法构造样例") from exc
        contracts.append(f"{symbol}2601")
        bases[symbol] = _base_price(symbol)

    bars: dict[tuple[str, str], tuple[Bar, ...]] = {}
    for symbol in chosen_symbols:
        for timeframe in chosen_timeframes:
            try:
                minutes = timeframe_minutes(timeframe)
            except Exception as exc:
                raise DryRunSampleError(f"样例周期 {timeframe!r} 不可用：{exc}") from exc
            bars[(symbol, timeframe)] = tuple(
                _make_bar(
                    symbol=symbol,
                    contract=f"{symbol}2601",
                    minutes=minutes,
                    index=index,
                    base=bases[symbol],
                )
                for index in range(bar_count_per_series)
            )

    total = sum(len(series) for series in bars.values())
    return DryRunSample(
        profile=token,
        simulated=True,
        symbols=tuple(chosen_symbols),
        timeframes=chosen_timeframes,
        contracts=tuple(contracts),
        bars=bars,
        bar_count=total,
    )


def _dedupe(values: tuple[str, ...]) -> tuple[str, ...]:
    """保序去重（execution 与 evaluation 可能相同）。"""
    return tuple(dict.fromkeys(values))


def _base_price(symbol: str) -> Decimal:
    """按 symbol 稳定推导基准价（2000~4999），保证跨进程/多次调用一致。"""
    digest = hashlib.sha256(symbol.encode("utf-8")).hexdigest()
    return Decimal(2000 + int(digest[:8], 16) % 3000)


def _make_bar(
    *,
    symbol: str,
    contract: str,
    minutes: int,
    index: int,
    base: Decimal,
) -> Bar:
    """生成第 index 根确定性 final bar（OHLC 自洽、价格恒正）。"""
    open_price = base + Decimal(index * 2)
    high = open_price + Decimal("10")
    low = open_price - Decimal("10")
    close = open_price + Decimal("3")
    return Bar(
        symbol=symbol,
        interval_minutes=minutes,
        ts=SAMPLE_START + timedelta(minutes=minutes * index),
        open=Price(open_price),
        high=Price(high),
        low=Price(low),
        close=Price(close),
        volume=Quantity(Decimal(100 + index)),
        open_interest=Quantity(Decimal(1000 + index)),
        contract=contract,
        final=True,
    )


def sample_to_payload(sample: DryRunSample | None) -> dict[str, Any] | None:
    """响应/证据摘要；无样例时返回 None。"""
    return sample.to_dict() if sample is not None else None
