"""策略接口与实现（SignalGenerator）。

策略是纯函数式的信号产生器：输入历史 bar 窗口 + 实例参数，输出 Signal 列表。
不含下单、仓位、风控——那些在 SignalPipeline（回测实盘共用）。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal

from futures_trading.common.order_contract import Direction

from ....common.errors import ValidationError
from ....common.market_data_dto import Bar
from ...domain.model.signal import Signal
from ...domain.model.strategy import StrategyInstance

# 止损触发比较容差（只吸收 ratio 复权 ×f/÷f 的 28 位有效数字舍入残差；
# 真实价格最小变动 >= 1e-4，见 TrendATRGenerator.on_bars 止损块注释）
_ADJ_TRIGGER_EPS = Decimal("1e-18")


class SignalGenerator(ABC):
    """策略信号产生器接口。"""

    @abstractmethod
    def on_bar(
        self,
        bars: Mapping[str, list[Bar]],
        instance: StrategyInstance,
        ts: datetime,
    ) -> list[Signal]:
        """基于截至 ts 的 bar 历史，产出交易意图。"""

    def on_bars(
        self,
        bars: Mapping[str, list[Bar]],
        instance: StrategyInstance,
        ts: datetime,
        new_bars: Mapping[str, Bar],
        *,
        adj_mode: str = "ratio",  # noqa: ARG002 - 接口参数，默认实现不消费
    ) -> list[Signal]:
        """事件驱动入口：只有 new_bars 中的品种在本次事件产生了新 bar。

        默认退回 on_bar（兼容旧策略）；新策略应覆盖本方法，避免在没有新
        bar 的品种上重复计算/重复产生信号。
        adj_mode 是指标序列的复权口径（引擎 config.roll_adjust），供策略
        把真实成交均价折算进 adj 价格空间（见 _entry_adj_price）。
        """
        if not new_bars:
            return []
        return self.on_bar(bars, instance, ts)

    def confirm_pending(
        self,
        *,
        signal: Signal,
        intent: str,
        bars: Mapping[str, list[Bar]],
        instance: StrategyInstance,
        new_bar: Bar | None,
        adj_mode: str = "ratio",
    ) -> bool | None:
        """慢执行重确认（批次 3 A2c）：True=条件仍成立，False=失效，None=数据不足。

        默认返回 ``None``（fail-closed）：策略未定义慢执行重确认时，pending
        按 ``SIGNAL_EXPIRED`` 终结，不得静默按旧信号成交。内置
        ``TrendATRGenerator`` 覆盖本方法；CODE/IR 不接入 pending。
        """
        del signal, intent, bars, instance, new_bar, adj_mode
        return None


class TrendATRGenerator(SignalGenerator):
    """趋势跟踪 + ATR 止损（简化海 turtle，设计文档 5.1 的主线策略）。

    开仓：SMA(fast) 上穿 SMA(slow) 做多，下穿做空。
    平仓：持仓中价格跌破/升破 entry ± N × ATR（跟踪止损）。
    仓位由 PositionSizer 按 ATR 计算（单笔风险恒定）。
    """

    def __init__(
        self,
        fast_window: int = 10,
        slow_window: int = 30,
        atr_window: int = 20,
        stop_multiplier: Decimal = Decimal("2"),
    ) -> None:
        if fast_window >= slow_window:
            raise ValueError("fast_window 必须小于 slow_window")
        if atr_window < 2:
            raise ValueError("atr_window 至少为 2")
        self.fast_window = fast_window
        self.slow_window = slow_window
        self.atr_window = atr_window
        self.stop_multiplier = stop_multiplier

    def on_bar(
        self,
        bars: Mapping[str, list[Bar]],
        instance: StrategyInstance,
        ts: datetime,
    ) -> list[Signal]:
        latest = {symbol: history[-1] for symbol, history in bars.items() if history}
        return self.on_bars(bars, instance, ts, latest)

    def on_bars(
        self,
        bars: Mapping[str, list[Bar]],
        instance: StrategyInstance,
        ts: datetime,
        new_bars: Mapping[str, Bar],
        *,
        adj_mode: str = "ratio",
    ) -> list[Signal]:
        signals: list[Signal] = []
        for symbol in new_bars:
            history = bars.get(symbol, [])
            if len(history) < self.slow_window + 1:
                continue
            window = history[-(self.slow_window + 1) :]
            fast_now = self._sma(window, self.fast_window)
            fast_prev = self._sma(window[:-1], self.fast_window)
            slow_now = self._sma(window, self.slow_window)
            slow_prev = self._sma(window[:-1], self.slow_window)
            # 止损距离必须按**真实点数** ATR 计（每根 TR ÷ 该根 adj_factor，
            # ratio/difference/none 三口径同值）：跨换月边界的窗口下，直接用
            # adj 空间 ATR 会因段间尺度差异（ratio 缩放 vs difference 平移）
            # 产生不同的真实止损距离（2026-11-27 rb 对拍 trade41 归因）。
            # 比较仍发生在 adj 空间——距离按当根 bar 因子换算回该根 adj 尺度
            # （与 _entry_adj_price 同源），真实止损价位三口径逐位一致。
            new_bar = new_bars.get(symbol)
            atr = self._atr_real(window, self.atr_window)
            if atr <= Decimal("0"):
                continue
            stop_distance = atr * self._current_bar_factor(
                history[-1] if history else None, new_bar, adj_mode
            )

            # 持仓检查：先处理止损（优先于新开仓）。
            # 路 A：bars 是后复权序列而 position.avg_price 是真实成交均价——
            # 先把均价折算进 adj 价格空间（同一根 bar 的 adj/raw 差值），
            # 再与 adj low/high 比较；混用两个价格空间会在换月前段到处假触发。
            position = instance.positions.get(self._contract_of(symbol, instance))
            if position is not None and not position.is_flat() and position.avg_price is not None:
                entry_adj = self._entry_adj_price(
                    history,
                    new_bar,
                    Decimal(position.avg_price),
                    adj_mode,
                )
                stop = self._stop_price(position.direction, entry_adj, stop_distance)
                last_bar = history[-1]
                # 止损触发用 low/high（盘中触及即触发，不只看收盘——日线下收盘收回会漏检）。
                # 比较带 1e-18 容差：ratio 复权的 ×f/÷f（28 位有效数字）在
                # 「high 与止损价精确相等」的临界会差出 ~1e-21 级残差，把 >= 翻成
                # 不触发（2026-11-27 rb 对拍 trade41 归因）；真实最小价距 >= 最小
                # 变动价位（>=1e-4），容差只吸收复权乘除舍入残差，不改变真实语义。
                touched = (
                    position.direction is Direction.LONG
                    and Decimal(last_bar.low) <= stop + _ADJ_TRIGGER_EPS
                ) or (
                    position.direction is Direction.SHORT
                    and Decimal(last_bar.high) >= stop - _ADJ_TRIGGER_EPS
                )
                if touched:
                    signals.append(
                        Signal(
                            instance.instance_id,
                            symbol,
                            position.direction.opposite,
                            ts,
                            reason=f"ATR 止损 {stop:.4g}",
                        )
                    )
                    continue

            # 均线交叉开仓
            if position is not None and not position.is_flat():
                continue  # 持仓中不开新仓
            if fast_prev <= slow_prev and fast_now > slow_now:
                signals.append(Signal(instance.instance_id, symbol, Direction.LONG, ts, reason="SMA 金叉"))
            elif fast_prev >= slow_prev and fast_now < slow_now:
                signals.append(Signal(instance.instance_id, symbol, Direction.SHORT, ts, reason="SMA 死叉"))
        return signals

    def confirm_pending(
        self,
        *,
        signal: Signal,
        intent: str,
        bars: Mapping[str, list[Bar]],
        instance: StrategyInstance,
        new_bar: Bar | None,
        adj_mode: str = "ratio",
    ) -> bool | None:
        """慢执行重确认：趋势仍成立（不是重新等交叉）或止损仍被触及。

        - OPEN：只看截断视图最后一根已收 signal bar 的 ``fast_sma/slow_sma``；
          ``fast > slow`` 对应 LONG、``fast < slow`` 对应 SHORT，相等即失效。
        - CLOSE：要求原持仓仍在，且截断视图最后一根 signal bar 的 low/high
          仍触及按生成器同口径重算的止损价。
        - 数据不足（不足 ``slow_window + 1`` 或 ATR 不可算）返回 ``None``，
          由 runtime 记 ``SIGNAL_EXPIRED``；绝不读 execution bar 的
          high/low/close，也不使用 ``close_ts > exec_bar.ts`` 的 signal bar。
        """
        history = bars.get(signal.symbol, [])
        if len(history) < self.slow_window + 1:
            return None
        window = history[-(self.slow_window + 1) :]
        atr = self._atr_real(window, self.atr_window)
        if atr <= Decimal("0"):
            return None
        if intent == "CLOSE":
            position = instance.positions.get(
                self._contract_of(signal.symbol, instance)
            )
            if (
                position is None
                or position.is_flat()
                or position.avg_price is None
            ):
                return False
            stop_distance = atr * self._current_bar_factor(
                history[-1], new_bar, adj_mode
            )
            entry_adj = self._entry_adj_price(
                history,
                new_bar,
                Decimal(position.avg_price),
                adj_mode,
            )
            stop = self._stop_price(position.direction, entry_adj, stop_distance)
            last_bar = history[-1]
            if position.direction is Direction.LONG:
                return Decimal(last_bar.low) <= stop + _ADJ_TRIGGER_EPS
            return Decimal(last_bar.high) >= stop - _ADJ_TRIGGER_EPS

        fast_now = self._sma(window, self.fast_window)
        slow_now = self._sma(window, self.slow_window)
        if fast_now == slow_now:
            return False
        still_long = fast_now > slow_now
        return still_long is (signal.direction is Direction.LONG)

    def _stop_price(self, direction: Direction, entry: Decimal, atr: Decimal) -> Decimal:
        distance = atr * self.stop_multiplier
        return entry - distance if direction is Direction.LONG else entry + distance

    @staticmethod
    def _contract_of(symbol: str, instance: StrategyInstance) -> str:
        """简化：持仓 key 直接用 symbol（单合约回测；换月由数据层拼接处理）。"""
        for contract in instance.positions:
            if contract.startswith(symbol):
                return contract
        return symbol

    @staticmethod
    def _atr_real(window: list[Bar], period: int) -> Decimal:
        """真实点数 ATR：每根 TR ÷ 该根 bar 的 adj_factor（P1-1/ratio 默认）。

        TR 全部是单根 bar 内的距离：ratio 段内 adj = raw × factor，difference
        平移不改距离（factor 恒 1），除以当根因子即还原 raw TR——与 raw 序列
        ATR、difference adj ATR 逐位一致（仅存 28 位有效数字舍入残差）。
        """
        if len(window) < period:
            return Decimal("0")
        trs = [
            max(
                Decimal(b.high) - Decimal(b.low),
                abs(Decimal(b.high) - Decimal(b.close)),
                abs(Decimal(b.low) - Decimal(b.close)),
            )
            / Decimal(b.adj_factor)
            for b in window[-period:]
        ]
        return sum(trs, Decimal("0")) / Decimal(period)

    @staticmethod
    def _current_bar_factor(
        adj_bar: Bar | None, raw_bar: Bar | None, adj_mode: str
    ) -> Decimal:
        """当根 bar 的 adj/raw 尺度因子：真实点数止损距离换算回 adj 空间。

        ratio：同根 bar 的 adj/raw close 比值（与 _entry_adj_price 同源）；
        difference 平移不改尺度 → 恒 1；none/喂原始序列恒 1。
        """
        if adj_mode != "ratio" or adj_bar is None or raw_bar is None:
            return Decimal("1")
        raw_close = Decimal(raw_bar.close)
        if raw_close == 0:
            raise ValidationError("ratio 复权折算遇到 raw close=0（fail-closed）")
        return Decimal(adj_bar.close) / raw_close

    @staticmethod
    def _entry_adj_price(
        history: list[Bar],
        new_bar: Bar | None,
        avg_price: Decimal,
        adj_mode: str,
    ) -> Decimal:
        """把真实成交均价折算进 adj 价格空间（P1-1：按复权口径折算）。

        ``history[-1]`` 与 ``new_bar`` 是同一根 bar 的 adj/raw 两种形态（引擎
        先写 adj 历史再调 generator，``new_bars`` 永远是真实价 bar）：

        - difference：``adj = raw + (adj_close - raw_close)``（平移量口径）；
        - ratio：``adj = raw * (adj_close / raw_close)``——engine/roll 的 ratio
          复权是同一根 bar 四价同乘一个因子，加法折算会算出假止损，必须按
          乘法因子折算（P1-1）；
        - none / 喂原始序列 / 无事件品种：两式均恒等，行为不变。
        """
        if new_bar is None or not history:
            return avg_price
        adj_close = Decimal(history[-1].close)
        raw_close = Decimal(new_bar.close)
        if adj_mode == "ratio":
            if raw_close == 0:
                raise ValidationError("ratio 复权折算遇到 raw close=0（fail-closed）")
            return avg_price * adj_close / raw_close
        return avg_price + adj_close - raw_close

    @staticmethod
    def _sma(window: list[Bar], period: int) -> Decimal:
        if len(window) < period:
            return Decimal("0")
        return sum((Decimal(b.close) for b in window[-period:]), Decimal("0")) / Decimal(period)


GENERATORS = {
    "TREND_ATR": TrendATRGenerator,
}


def make_generator(strategy_type: str, params: Mapping[str, object]) -> SignalGenerator:
    """按策略类型和参数构造信号产生器。"""
    cls = GENERATORS.get(strategy_type)
    if cls is None:
        raise ValueError(f"未知策略类型 {strategy_type}（已注册: {list(GENERATORS)}）")
    known = {"fast_window", "slow_window", "atr_window", "stop_multiplier"}
    kwargs = {k: v for k, v in params.items() if k in known}
    if "stop_multiplier" in kwargs and not isinstance(kwargs["stop_multiplier"], Decimal):
        kwargs["stop_multiplier"] = Decimal(str(kwargs["stop_multiplier"]))
    return cls(**kwargs)  # type: ignore[arg-type]
