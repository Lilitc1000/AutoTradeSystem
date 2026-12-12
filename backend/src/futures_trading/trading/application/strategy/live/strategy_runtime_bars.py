"""``StrategyRuntime`` 的 ATR/context/bar 维护 mixin（CODE 回测内核）。

从 ``strategy_runtime`` 原样搬出：sizing ATR、SDK ``CodeContext`` 构造、
起始 bar、历史追加（provisional/partial 过滤与 final 水位）、主连合约归一。
行为与 ``_last_prices``/``_contract_symbols`` 写入口径不变（INV-ADJ-1、B-4）。
mixin 不定义 ``__init__`` / ``super()``；依赖在 ``_BarsBase`` 类级声明。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from typing import Any

from futures_trading.common.instrument import Instrument, is_contract_of

from .....common.contract_key import contract_key as _contract_key
from .....common.contract_key import is_month_contract as _is_month_contract
from .....common.types import ZERO, Price, Quantity
from .....strategy_sdk import Bar
from .strategy_runtime_types import HISTORY_LIMIT


class _BarsBase:
    subscriptions: dict[tuple[str, int], str]
    bars: dict[tuple[str, int], list[Bar]]
    instruments: dict[str, Instrument]
    params: dict[str, Any]
    state: dict[str, Any]
    recovering: bool
    _last_prices: dict[str, Price]
    _contract_symbols: dict[str, str]
    log: Callable[..., None]
    _sync_instrument: Callable[[str, str], Instrument]


class BarsMixin(_BarsBase):
    def _atr(self, symbol: str, minutes: int) -> Decimal:
        bars = self.bars.get((symbol, minutes), [])
        if len(bars) < 2:
            return Decimal("1")
        window = bars[-20:]
        # sizing ATR 必须是真实点数：adj bar（ratio 复权）的 TR 按当根 bar 的
        # adj_factor 折算回 raw（真实价 bar / difference 因子恒 1，逐位不变）。
        ranges = [
            max(
                Decimal(bar.high) - Decimal(bar.low),
                abs(Decimal(bar.high) - Decimal(bar.close)),
                abs(Decimal(bar.low) - Decimal(bar.close)),
            )
            / Decimal(bar.adj_factor)
            for bar in window
        ]
        atr = sum(ranges, ZERO) / Decimal(len(ranges))
        return atr if atr > ZERO else Decimal("1")

    def _start_bar(self) -> Bar:
        last = self._last_bar()
        if last is not None:
            return last
        key = next(iter(self.subscriptions))
        minutes = key[1]
        return Bar(
            symbol=key[0],
            interval_minutes=minutes,
            ts=datetime.now(),
            open=Price(ZERO),
            high=Price(ZERO),
            low=Price(ZERO),
            close=Price(ZERO),
            volume=Quantity(ZERO),
        )

    def _last_bar(self) -> Bar | None:
        for bars in self.bars.values():
            if bars:
                return bars[-1]
        return None

    def _append(self, bar: Bar) -> None:
        # tick 兜底的 provisional final 不得进入历史（会污染 ATR/信号）；
        # day 缺首根的 partial forming（open 失真）同理只展示，不进历史。
        if bar.provisional or bar.partial:
            return
        key = (bar.symbol, bar.interval_minutes)
        bars = self.bars.setdefault(key, [])
        if bars and bars[-1].ts == bar.ts:
            # F-82：已定稿的 final 不得被迟到的 forming 覆盖（历史/ATR 污染）。
            if bars[-1].final is True and bar.final is not True:
                return
            bars[-1] = bar
        else:
            bars.append(bar)
        if len(bars) > HISTORY_LIMIT:
            del bars[:-HISTORY_LIMIT]
        # INV-ADJ-1：mark-to-market 只吃真实价。回测 CODE 路径的信号 bar 是
        # adj 序列（ratio ×factor / difference +offset），若写入 _last_prices，
        # 权益曲线在信号行会被复权价污染（difference 基线里表现为 +offset×持仓
        # 的整行尖峰）；实盘/live bar 是 raw，行为不变。
        if not bar.adj:
            self._last_prices[bar.symbol] = bar.close
            if bar.contract:
                # B-4：contract 键统一小写，避免 TA/ta 双键（行为不变）。
                self._last_prices[_contract_key(bar.contract)] = bar.close
                if is_contract_of(bar.symbol, bar.contract):
                    # 反查表键也必须是身份键（P2）：raw 大写（TA505）会与
                    # _symbol_of(ta505) 分叉，CZCE 剥数字兜底得到 "ta"≠"TA"。
                    self._contract_symbols[_contract_key(bar.contract)] = bar.symbol

    def _normalize_contract(self, bar: Bar) -> Bar:
        """实时主连 payload 的 contract 不是可下单合约时，换成当前主力。

        tq_stream 优先发 underlying_symbol；旧数据/异常时用本地主力映射，
        查不到则保留 9999 占位（仍比 KQ/RBL8 这类连续序列安全）。
        """
        if is_contract_of(bar.symbol, bar.contract):
            if _is_month_contract(bar.symbol, bar.contract):
                # B-4 收口 B：真实月份合约是唯一真相，单向回写品种状态；
                # 连续码（9999/KQ/RBL8）永不作真相源。
                instrument = self.instruments.get(bar.symbol)
                if instrument is None or _contract_key(instrument.contract) != _contract_key(bar.contract):
                    # 单向：bar 月份合约 → registry 形式回写一次；之后键相等
                    # 不再写，故不会在 TA505/ta505 之间来回抖动。
                    self._sync_instrument(bar.symbol, bar.contract)
                canonical = _contract_key(bar.contract)
                if canonical != bar.contract:
                    # bar 本身也归一为内部身份键，供 pipeline/持仓/订单复用。
                    return replace(bar, contract=canonical)
            return bar
        instrument = self.instruments.get(bar.symbol)
        if instrument is not None:
            contract = instrument.contract
        else:
            # 延迟导入：main_contract_service 依赖 pandas；沙箱 worker 的
            # 常规路径只需要静态品种元数据，避免为极少数兜底场景常驻
            # OpenBLAS/pandas 内存。
            from ...market_data import resolve as resolve_main_contract

            contract = resolve_main_contract(bar.symbol)
        if not contract:
            # B-4（设计 §4.3）：无可用合约时行为不变，但必须显式告警，禁止静默。
            self.log(
                f"主连 bar 无法归一合约，保留原标签 {bar.symbol} {bar.contract}",
                "WARNING",
                bar.ts,
            )
            return bar
        canonical = _contract_key(contract)
        if canonical == bar.contract:
            return bar
        return replace(bar, contract=canonical)

    def _symbol_of(self, contract: str) -> str:
        known = self._contract_symbols.get(_contract_key(contract))
        if known:
            return known
        return "".join(ch for ch in contract if not ch.isdigit())
