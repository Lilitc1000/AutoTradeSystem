"""路 A 后复权序列验收（INV-ADJ-1/2/3）：真实 rb 全历史 + 合成 + 三路径对拍。

覆盖：
- TR/ATR 连续性（P1-2：跨根 TR 含前收）。单 bar TR（不含前收）对「同根
  四价同加 offset」逐位不变——raw 与 adj 的 TR/ATR 恒等，断言全空洞；跨根
  TR 只在 offset 变化的换月根出现差异，才能检验「换月点无 gap 尖峰」：
  ① raw 序列在换月根 TR 含 ≈gap 跳变（尖峰存在，问题真实）；
  ② adj 序列换月根 TR 与邻日同量级（尖峰消失）；
  ③ ATR(18) 在换月根前后连续（adj 侧无 gap 量级跳变）。
- adj/raw 差异仅限换月交易日：offset（adj−raw）为分段常数，日间变化只
  允许发生在换月交易日首根（夜盘品种 = 前一自然日 21:00），变化量 = −gap。
- 产物打标：被平移的 bar adj=True，未平移 bar adj=False（INV-ADJ-1）。
- 合成用例（P1-3a）：指标窗口恰好跨换月边界——raw 与 adj 的 SMA/ATR
  确定性地不同、adj 侧连续，证明 adj 路径真实生效而非恒等旁路。
- 三路径对拍（P2-2）：rb 2026-09-02 真实换月日，内置 engine / CODE 回测
  （adjust_bars 信号源）/ live IR runtime 三方 MA/ATR 逐位一致。
"""

from __future__ import annotations

import json
from collections import deque
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from futures_trading.common.instrument_registry import get_instrument
from futures_trading.common.market_data_dto import Bar
from futures_trading.common.trading_calendar import trading_day_of
from futures_trading.trading.application.roll import RollBook, RollEvent
from futures_trading.trading.application.strategy.backtest.engine import (
    BacktestConfig,
    BacktestEngine,
)
from futures_trading.trading.application.strategy.live.strategy_live_runtime import (
    LiveRollAdjuster,
    create_live_runtime,
)
from futures_trading.trading.application.strategy.signals import (
    SignalGenerator,
    TrendATRGenerator,
)
from futures_trading.trading.infrastructure.backtest.backtest_broker import (
    BacktestBroker,
)
from futures_trading.trading.infrastructure.backtest.market_data import (
    BacktestMarketData,
)
from futures_trading.trading.infrastructure.market_data.parquet_store import load_bars
from tests.application.test_strategy_live_runtime import _ir, _plan, _rule, _spec
from tests.support.cost import legacy_cost_model

SYMBOL = "rb"
ZERO = Decimal("0")


def _true_range(prev_close: Decimal | None, bar: Bar) -> Decimal:
    """跨根 TR（含前收，P1-2）：前收项让换月 gap 跳变进入 TR。

    单 bar TR 只用本根 OHLC——adj 是同根四价同加 offset，逐项抵消，raw 与
    adj 的 TR 恒等，任何尖峰断言都空洞；跨根 TR 在 offset 变化的换月根
    才出现 raw/adj 分叉。
    """
    tr = Decimal(bar.high) - Decimal(bar.low)
    if prev_close is not None:
        tr = max(
            tr,
            abs(Decimal(bar.high) - prev_close),
            abs(Decimal(bar.low) - prev_close),
        )
    return tr


def _atr_cross(series: list[Bar], end: int, period: int) -> Decimal:
    """series[:end+1] 上以 end 结尾的跨根 ATR(period)。"""
    trs = [
        _true_range(None if i == 0 else Decimal(series[i - 1].close), series[i])
        for i in range(end - period + 1, end + 1)
    ]
    return sum(trs, ZERO) / Decimal(len(trs))


def _extend_test_calendar_to_2024() -> None:
    """把测试日历缓存扩到 2024（rb 事件最早 2024-12-06），避免「日历不覆盖」

    掩盖复权本身的问题（conftest 夹具只造 2025-2027 + 当前年份的节假日）。
    """
    from futures_trading.common import trading_calendar

    cache = trading_calendar.CACHE_PATH
    payload = json.loads(cache.read_text(encoding="utf-8"))
    payload["holidays"] = sorted(
        {*payload.get("holidays", []), "2024-01-01", "2024-05-01"}
        | {f"2024-02-{day:02d}" for day in range(12, 17)}
        | {f"2024-10-{day:02d}" for day in range(1, 8)}
    )
    cache.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    trading_calendar.reset_cache()


class TestRollAdjustSeries:
    def test_adj_series_spans_and_diff_days(self) -> None:
        _extend_test_calendar_to_2024()

        bars = load_bars(SYMBOL, "1m")
        if not bars:
            pytest.skip("rb 1m 行情不存在（数据目录未挂载）")
        book = RollBook.load(
            Path(__file__).resolve().parents[2] / "data" / "roll_events_validated.json"
        )
        events = book.events(SYMBOL)
        if not events:
            pytest.skip("rb 换月事件不存在")
        gap_by_td = {trading_day_of(event.ts): event.gap for event in events}
        adjusted = book.adjust_bars(bars, mode="difference")
        assert len(adjusted) == len(bars)

        last_td: date | None = None
        previous_offset: Decimal | None = None
        changed_tds: list[date] = []
        boundaries_checked = 0
        raw_prev_close: Decimal | None = None
        adj_prev_close: Decimal | None = None
        raw_trs: deque[Decimal] = deque(maxlen=18)
        adj_trs: deque[Decimal] = deque(maxlen=18)
        for raw, adj in zip(bars, adjusted, strict=False):
            td = trading_day_of(raw.ts)
            day_first = last_td != td
            last_td = td
            offset = Decimal(adj.close) - Decimal(raw.close)
            is_boundary = previous_offset is not None and offset != previous_offset
            # INV-ADJ-1：adj 打标只出现在真正被平移的 bar 上
            assert adj.adj is (offset != 0)
            # offset 只在换月交易日首根变化，且变化量 = −gap（difference）
            if is_boundary:
                assert day_first, f"offset 在非日首根变化 @ {raw.ts}"
                assert td in gap_by_td, f"offset 在非换月交易日变化 @ {raw.ts}"
                assert offset - previous_offset == -gap_by_td[td]
                changed_tds.append(td)
            # 跨根 TR（含前收）：非换月根 offset 相同 → raw/adj 逐位相等
            # （平移不变性本身成为断言）；换月根才允许分叉。
            raw_tr = _true_range(raw_prev_close, raw)
            adj_tr = _true_range(adj_prev_close, adj)
            if is_boundary:
                gap = gap_by_td[td]
                boundaries_checked += 1
                # P1-2 ①：尖峰存在于 raw——换月根跨根 TR 含 ≈|gap| 的跳变。
                # 负 gap（如 rb 2026-12-01 gap=-24）同样按幅度比较；offset
                # 变化仍按有符号 -gap 断言（见上方 is_boundary 分支）。
                assert raw_tr > adj_tr, f"换月根尖峰未在 raw TR 体现 @ {raw.ts}"
                assert raw_tr - adj_tr <= abs(gap), (
                    f"raw/adj TR 差超过 |gap| @ {raw.ts}"
                )
                assert raw_tr + adj_tr >= abs(gap), (
                    f"raw 换月根 TR 未含 |gap| 量级跳变 @ {raw.ts}"
                )
                # P1-2 ②：尖峰在 adj 消失——换月根 TR 与邻日同量级（< |gap|）
                assert adj_tr < abs(gap), (
                    f"adj 换月根 TR 仍有 |gap| 量级尖峰 @ {raw.ts}"
                )
            else:
                assert raw_tr == adj_tr, f"非换月根跨根 TR 应逐位相等 @ {raw.ts}"
            # P1-2 ③：ATR(18) 连续性——换月根前后 adj 侧无 gap 量级跳变
            if is_boundary and len(raw_trs) == raw_trs.maxlen:
                gap = gap_by_td[td]
                raw_atr_before = sum(raw_trs, ZERO) / Decimal(len(raw_trs))
                adj_atr_before = sum(adj_trs, ZERO) / Decimal(len(adj_trs))
                raw_trs.append(raw_tr)
                adj_trs.append(adj_tr)
                raw_atr_after = sum(raw_trs, ZERO) / Decimal(len(raw_trs))
                adj_atr_after = sum(adj_trs, ZERO) / Decimal(len(adj_trs))
                assert abs(adj_atr_after - adj_atr_before) < abs(gap), (
                    f"adj ATR(18) 换月根跳变达 |gap| 量级 @ {raw.ts}"
                )
                assert adj_atr_after - adj_atr_before < raw_atr_after - raw_atr_before, (
                    f"adj ATR(18) 不比 raw 连续 @ {raw.ts}"
                )
            else:
                raw_trs.append(raw_tr)
                adj_trs.append(adj_tr)
            previous_offset = offset
            raw_prev_close = Decimal(raw.close)
            adj_prev_close = Decimal(adj.close)
        # 数据覆盖到的每个换月交易日都恰好改变一次 offset（按时间升序），
        # 且每个边界都完成了尖峰断言（断言不空洞）
        bar_tds = {trading_day_of(bar.ts) for bar in bars}
        expected = [td for td in sorted(gap_by_td) if td in bar_tds]
        assert changed_tds == expected
        assert boundaries_checked == len(expected)


class TestSyntheticWindowStraddlesBoundary:
    """P1-3a：合成用例——指标窗口恰好跨换月边界，证明 adj 路径真实生效。

    若 adjust_bars 是恒等旁路，raw 与 adj 算出的指标完全相同。这里构造
    slow=60 窗口跨边界（事件在窗口中部）：SMA60 差值可解析计算
    （gap × 窗口内边界前根数 / 60 = 48 × 20 / 60 = 16 点），跨根 ATR(18)
    在换月根分叉；窗口不跨边界（SMA12）则恒等——差异只能来自换月边界。
    """

    GAP = Decimal("48")

    def _bar(self, ts: datetime, close: Decimal, contract: str) -> Bar:
        return Bar(
            symbol=SYMBOL,
            interval_minutes=1,
            ts=ts,
            open=close,
            high=close + Decimal("2"),
            low=close - Decimal("2"),
            close=close,
            volume=Decimal("100"),
            contract=contract,
        )

    def _bars(self) -> list[Bar]:
        bars = [
            self._bar(
                datetime(2026, 3, 5, 9, 0) + timedelta(minutes=index),
                Decimal(3000 + index),
                "rb2603",
            )
            for index in range(60)
        ]
        # td2 起新合约：首根 close = 旧末根 + gap，随后正常行走
        bars.extend(
            self._bar(
                datetime(2026, 3, 6, 9, 0) + timedelta(minutes=index),
                Decimal(3059) + self.GAP + index,
                "rb2610",
            )
            for index in range(40)
        )
        return bars

    def _book(self) -> RollBook:
        return RollBook(
            {
                SYMBOL: [
                    RollEvent(
                        symbol=SYMBOL,
                        ts=datetime(2026, 3, 6, 9, 0),
                        old_contract="rb2603",
                        new_contract="rb2610",
                        old_price=Decimal("3059"),
                        new_price=Decimal("3107"),
                        verified=True,
                    )
                ]
            }
        )

    def test_window_straddling_boundary_changes_indicators(self) -> None:
        raw = self._bars()
        adjusted = self._book().adjust_bars(raw, mode="difference")
        assert len(adjusted) == len(raw)
        # 边界连续性：adj 侧换月根与前根衔接（差值 0），raw 侧跳变 = gap
        assert Decimal(adjusted[60].close) == Decimal(adjusted[59].close)
        assert Decimal(raw[60].close) - Decimal(raw[59].close) == self.GAP
        # 产物打标：边界前 +48（adj=True），换月根起保持真实价（adj=False）
        assert adjusted[0].adj is True
        assert adjusted[60].adj is False

        # SMA(60) 末根窗口（40..99）跨边界：边界前 20 根 +48 → 差值解析确定
        raw_sma = TrendATRGenerator._sma(raw, 60)
        adj_sma = TrendATRGenerator._sma(adjusted, 60)
        assert adj_sma - raw_sma == self.GAP * Decimal(20) / Decimal(60)
        # 对照：SMA(12) 末根窗口（88..99）不跨边界 → 恒等
        assert TrendATRGenerator._sma(raw, 12) == TrendATRGenerator._sma(adjusted, 12)

        # 跨根 ATR(18) 在换月根分叉：raw 含 gap 尖峰，adj 正常量级
        raw_atr = _atr_cross(raw, 60, 18)
        adj_atr = _atr_cross(adjusted, 60, 18)
        assert raw_atr > adj_atr
        # 分叉来源 = 换月根单根 TR：raw 含 gap 跳变（high−prev = gap+2），
        # adj 连续（TR = 正常波幅 4）
        assert _true_range(Decimal(raw[59].close), raw[60]) == self.GAP + Decimal("2")
        assert _true_range(Decimal(adjusted[59].close), adjusted[60]) == Decimal("4")


class _WindowProbe(SignalGenerator):
    """INV-ADJ-3 探针：记录每根新 bar 时刻喂给策略的 adj 窗口（末 60 根）。"""

    def __init__(self) -> None:
        self.windows: dict[datetime, list[Bar]] = {}

    def on_bar(self, _bars, _instance, _ts):  # noqa: ANN001, ANN202
        return []

    def on_bars(self, bars, _instance, _ts, new_bars, *, adj_mode="difference"):  # noqa: ANN001, ANN202
        del adj_mode
        for symbol, new_bar in new_bars.items():
            history = bars.get(symbol, [])
            if history:
                self.windows[new_bar.ts] = list(history[-60:])
        return []


class TestThreePathParityRealData:
    """P2-2：真实换月日（rb 2026-09-02）三路径 MA/ATR 对拍（INV-ADJ-3）。

    三方：
    - 内置：BacktestEngine 喂给 generator 的 adj 序列（探针捕获窗口）；
    - CODE 回测：strategy_backtest.signal_bars = RollBook.adjust_bars 产物
      （CODE 指标直接消费该序列，同源即逐位一致）；
    - live IR：IrLiveRuntime seed 精确复权 + LiveRollAdjuster 换月交易日
      首根增量平移（strategy_core 实盘装配同一路径）。

    CODE live（CodeLiveRuntime 沙箱重放）依赖 bwrap 沙箱，单测环境 ENOENT
    不可用（real-bwrap 13 例同因）→ 降级为 IR-live：三方对拍仍覆盖
    「复权序列生产（roll.py）— 回测消费（engine）— 实盘增量平移（live）」
    全部三条 adj 路径。
    """

    ROLL_TD = date(2026, 9, 2)

    def _slice(self) -> list[Bar]:
        bars = load_bars(SYMBOL, "1m")
        if not bars:
            pytest.skip("rb 1m 行情不存在（数据目录未挂载）")
        start = datetime(2026, 8, 27)
        end = datetime(2026, 9, 4)
        return [b for b in bars if start <= b.ts < end]

    def _engine_adj_windows(self, slice_bars: list[Bar]) -> dict[datetime, list[Bar]]:
        full = RollBook.load(
            Path(__file__).resolve().parents[2] / "data" / "roll_events_validated.json"
        )
        # 与 expected/live 同事件窗口：更晚换月会改变更早段的 ratio 基准。
        book = RollBook(
            {
                SYMBOL: [
                    event
                    for event in full.events(SYMBOL)
                    if trading_day_of(event.ts) <= self.ROLL_TD
                ]
            }
        )
        instrument = get_instrument(SYMBOL)
        cost_model = legacy_cost_model()
        config = BacktestConfig(
            universe=(SYMBOL,),
            params={},
            cost_model=cost_model,
            interval="1m",
            roll_book=book,
        )
        broker = BacktestBroker(
            initial_capital=Decimal("1000000"),
            cost_model=cost_model,
            instruments={SYMBOL: instrument},
        )
        engine = BacktestEngine(
            config,
            BacktestMarketData({SYMBOL: slice_bars}),
            broker,
            {SYMBOL: instrument},
        )
        probe = _WindowProbe()
        engine.generator = probe
        engine.run()
        return probe.windows

    def test_ma_atr_equal_across_three_paths(self) -> None:
        _extend_test_calendar_to_2024()
        slice_bars = self._slice()
        if not slice_bars:
            pytest.skip("rb 2026-09 切片为空")
        book = RollBook.load(
            Path(__file__).resolve().parents[2] / "data" / "roll_events_validated.json"
        )
        events = book.events(SYMBOL)
        if not events:
            pytest.skip("rb 换月事件不存在")
        # ratio 默认（2026-11-27 对齐 TB）：三方对拍按 ratio 口径逐位一致。
        # 只用窗口内事件（td <= 本切片换月日）构造 expected：全量事件源里若已有
        # 更晚换月（如 rb 2026-12-01），最新段基准会改变更早段的 ratio 因子，
        # 而 live 增量路径只应用本窗口事件；对拍必须在同一事件窗口内。
        window_events = [
            event for event in events if trading_day_of(event.ts) <= self.ROLL_TD
        ]
        expected = RollBook({SYMBOL: window_events}).adjust_bars(slice_bars)
        index_of = {bar.ts: i for i, bar in enumerate(expected)}

        # 路径 1（内置）：探针捕获喂给策略的 adj 窗口
        windows = self._engine_adj_windows(slice_bars)

        # 路径 3（live IR）：seed（td < 换月交易日）按 scoped 事件精确复权
        seed = [b for b in slice_bars if trading_day_of(b.ts) < self.ROLL_TD]
        live_bars = [b for b in slice_bars if trading_day_of(b.ts) == self.ROLL_TD]
        assert seed and live_bars, "切片未覆盖换月交易日两侧"
        seed_td = trading_day_of(seed[-1].ts)
        scoped = RollBook(
            {SYMBOL: [e for e in events if trading_day_of(e.ts) <= seed_td]}
        )
        seed_adj = scoped.adjust_bars(seed)  # 默认 ratio
        # seed 段只吸收 td <= seed_td 的事件（本窗口内 offset=0，真实装配语义）；
        # 未吸收的 09-02 事件延迟到换月交易日首根由 adjuster 增量平移
        assert seed_adj[-1].adj is False
        spec = _spec(
            plan=_plan(evaluation=["1m"]),
            ir=_ir(evaluation=["1m"], rules=[_rule(timeframes=["1m"], evaluate_on=["1m"])]),
        )
        runtime = create_live_runtime(spec, bars={(SYMBOL, "1m"): seed_adj})
        runtime.seed_history({(SYMBOL, "1m"): seed_adj})
        adjuster = LiveRollAdjuster(SYMBOL, events)
        adjuster.mark_seeded(seed_td)
        pending = adjuster.on_bar_trading_day(trading_day_of(live_bars[0].ts))
        assert len(pending) == 1, "换月交易日首根只应触发 09-02 一个事件"
        # ratio 默认：阶跃一次且方向 = new/old
        factor = pending[0][0].new_price / pending[0][0].old_price
        assert pending[0][1] == {"factor": factor}
        # 同段内 adj/raw 因子恒定：seed 段全部一致（本窗口 scoped 无更晚
        # 事件 → 恒 1），换月日首根（新段）恒 1（最新段保持真实价）
        seed_factors = {Decimal(b.adj_factor) for b in seed_adj}
        assert len(seed_factors) == 1, "同段内 adj/raw 因子必须恒定"
        assert live_bars[0].adj is False
        assert live_bars[0].adj_factor == Decimal("1")
        runtime.shift_symbol_history(SYMBOL, **pending[0][1])
        for bar in live_bars:
            assert runtime.register_bar(bar)
        stored = runtime._closed[(SYMBOL, "1m")]  # noqa: SLF001 - 对拍需读指标窗口

        # 三方序列逐位一致（live IR 增量平移 == adjust_bars 全量重算）。
        # live 只注册到换月交易日收盘，expected 取同一前缀对比。
        expected_head = expected[: index_of[live_bars[-1].ts] + 1]
        assert len(stored) == len(expected_head)
        for got, want in zip(stored, expected_head, strict=False):
            assert (got.ts, got.open, got.high, got.low, got.close, got.adj) == (
                want.ts,
                want.open,
                want.high,
                want.low,
                want.close,
                want.adj,
            )
        # 换月日首根起 adj == raw（最新段保持真实价，INV-ADJ-2）
        first_live = expected[index_of[live_bars[0].ts]]
        assert first_live.adj is False
        assert Decimal(first_live.close) == Decimal(live_bars[0].close)

        def ma_at(series: list[Bar], end: int) -> Decimal:
            return TrendATRGenerator._sma(series[: end + 1], 5)

        def atr_at(series: list[Bar], end: int) -> Decimal:
            return _atr_cross(series, end, 5)

        # 三方在换月日首根/中段/末根的 MA(5)/ATR(5) 逐位一致
        sample_ts = [live_bars[0].ts, live_bars[len(live_bars) // 2].ts, live_bars[-1].ts]
        for ts in sample_ts:
            idx = index_of[ts]
            window = windows[ts]
            engine_ma = ma_at(window, len(window) - 1)
            engine_atr = atr_at(window, len(window) - 1)
            assert (engine_ma, engine_atr) == (
                ma_at(expected, idx),
                atr_at(expected, idx),
            ), f"内置 vs CODE(adj_bars) MA/ATR 不一致 @ {ts}"
            assert (ma_at(stored, idx), atr_at(stored, idx)) == (
                ma_at(expected, idx),
                atr_at(expected, idx),
            ), f"live IR vs CODE(adj_bars) MA/ATR 不一致 @ {ts}"
