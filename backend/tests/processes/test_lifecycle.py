"""数据生命周期与停盘时段重采样的单测。"""

from __future__ import annotations

import pandas as pd

from futures_trading.trading.infrastructure.market_data.parquet_store import resample_bars


def _minute_rows(pairs: list[tuple[str, float]]) -> pd.DataFrame:
    """构造 1m bar（pair = 时间, 收盘价）。"""
    return pd.DataFrame(
        {
            "symbol": ["rb"] * len(pairs),
            "interval_minutes": [1] * len(pairs),
            "ts": pd.to_datetime([p[0] for p in pairs]),
            "open": [p[1] for p in pairs],
            "high": [p[1] + 2 for p in pairs],
            "low": [p[1] - 2 for p in pairs],
            "close": [p[1] for p in pairs],
            "volume": [100.0] * len(pairs),
            "open_interest": [1000.0] * len(pairs),
            "contract": ["rb2701"] * len(pairs),
        }
    )


class TestResampleWithSessionBreak:
    def test_break_1015_1030_keeps_clock_aligned_bars(self) -> None:
        """上午 10:15-10:30 休市：60m 仍按墙钟分桶，休市不产生新 bar。

        期货软件也是墙钟分桶（休市时段无数据，桶内只聚合有数据的部分），
        因此 10:00 桶应包含 10:00-10:15 与 10:30-11:00 两段。
        """
        df = _minute_rows(
            [
                ("2026-10-22 10:00:00", 3050.0),
                ("2026-10-22 10:10:00", 3052.0),
                # 10:15-10:30 休市（无数据）
                ("2026-10-22 10:35:00", 3055.0),
                ("2026-10-22 10:50:00", 3058.0),
                ("2026-10-22 11:10:00", 3060.0),
            ]
        )
        out = resample_bars(df, 60)
        bars = {str(row.ts): row for row in out.itertuples()}
        # 10:00 桶：10:00~10:59（含休市前后的两段）
        assert "2026-10-22 10:00:00" in bars
        bar10 = bars["2026-10-22 10:00:00"]
        assert bar10.open == 3050.0
        assert bar10.close == 3058.0  # 10:50 收盘（该桶最后一根）
        assert bar10.high == 3060.0  # 10:50 的 high(3058+2) vs 10:35 的 high → 取最大
        # 11:00 桶：11:10
        assert "2026-10-22 11:00:00" in bars
        assert bars["2026-10-22 11:00:00"].close == 3060.0

    def test_resample_1m_to_3m_and_5m(self) -> None:
        """1m → 3m / 5m（1m 可聚合出任意分钟周期；3m 不能聚合出 5m）。"""
        rows = [(f"2026-10-22 09:{m:02d}:00", 3050.0 + i) for i, m in enumerate(range(0, 30))]
        df = _minute_rows(rows)
        out3 = resample_bars(df, 3)
        out5 = resample_bars(df, 5)
        assert len(out3) == 10  # 30 分钟 / 3
        assert len(out5) == 6  # 30 分钟 / 5
        assert str(out3.iloc[0].ts) == "2026-10-22 09:00:00"


class TestLifecyclePrune:
    def test_prune_keeps_recent_days_only(self, monkeypatch) -> None:
        """生命周期裁剪：只保留最近 N 天（预览模式不写盘）。"""
        from scripts.data.lifecycle import prune

        # 相对当前时间构造：20 天前 3 根 + 最近 3 根（勿写死日期，否则会过期）
        now = pd.Timestamp.now()
        old = [(str(now - pd.Timedelta(days=20) + pd.Timedelta(minutes=i)), 3000.0 + i) for i in range(3)]
        new = [(str(now - pd.Timedelta(hours=1) + pd.Timedelta(minutes=i)), 3050.0 + i) for i in range(3)]

        saved: dict = {}

        def fake_load(_symbol: str, _interval: str) -> pd.DataFrame:
            return _minute_rows(old + new)

        def fake_save(df, _symbol: str, _interval: str) -> None:  # noqa: ANN001
            saved["df"] = df

        monkeypatch.setattr("scripts.data.lifecycle.load_bars_df", fake_load)
        monkeypatch.setattr("scripts.data.lifecycle.save_bars", fake_save)

        # 保留 7 天：20 天前的数据应被裁掉，今天保留；apply=False 不写盘
        kept = prune("min1", 7, ["rb"], apply=False)
        assert kept["rb"] == 3
        assert "df" not in saved  # 预览模式未写盘

        # apply=True 才写盘
        kept2 = prune("min1", 7, ["rb"], apply=True)
        assert kept2["rb"] == 3
        assert len(saved["df"]) == 3
