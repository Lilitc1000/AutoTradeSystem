"""build_intervals 合并逻辑单测（F-104：历史 contract/OI 不被覆盖）。"""

from __future__ import annotations

import pandas as pd
import pytest

from scripts.data.build_intervals import TARGETS_1M, _check_no_nan_overwrite, build_symbol


def _bars(rows: list[tuple[str, float, object, float]]) -> pd.DataFrame:
    """构造 bar DataFrame（row = ts, close, contract, open_interest）。"""
    return pd.DataFrame(
        {
            "symbol": ["rb"] * len(rows),
            "interval_minutes": [1] * len(rows),
            "ts": pd.to_datetime([r[0] for r in rows]),
            "open": [r[1] for r in rows],
            "high": [r[1] + 2 for r in rows],
            "low": [r[1] - 2 for r in rows],
            "close": [r[1] for r in rows],
            "volume": [100.0] * len(rows),
            "open_interest": [r[3] for r in rows],
            "contract": [r[2] for r in rows],
        }
    )


class TestBuildIntervalsMerge:
    """1m 聚合只覆盖自身覆盖范围；历史行 contract/OI 保留原值。"""

    def test_history_contract_and_oi_are_preserved(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # 1m 只覆盖 2026-10-22 09:00-09:04（换月后 rb2701）
        df1 = _bars(
            [
                ("2026-10-22 09:00", 3500.0, "rb2701", 1000.0),
                ("2026-10-22 09:01", 3501.0, "rb2701", 1001.0),
                ("2026-10-22 09:02", 3502.0, "rb2701", 1002.0),
                ("2026-10-22 09:03", 3503.0, "rb2701", 1003.0),
                ("2026-10-22 09:04", 3504.0, "rb2701", 1004.0),
            ]
        )
        # 现有 5m：包含 1m 未覆盖的历史行（rb2610）+ 与 1m 同 ts 的旧行
        existing = _bars(
            [
                ("2026-10-20 09:00", 3400.0, "rb2610", 500.0),
                ("2026-10-22 09:00", 3490.0, "rb2610", 500.0),
            ]
        )
        saved: dict[str, pd.DataFrame] = {}

        def fake_load(_symbol: str, interval: str) -> pd.DataFrame | None:
            if interval == "1m":
                return df1
            if interval == "5m":
                return existing
            return None

        def fake_save(df: pd.DataFrame, _symbol: str, interval: str) -> None:
            saved[interval] = df

        monkeypatch.setattr("scripts.data.build_intervals.load_bars_df", fake_load)
        monkeypatch.setattr("scripts.data.build_intervals.save_bars", fake_save)

        assert build_symbol("rb") == len(TARGETS_1M)

        out = saved["5m"].set_index("ts")
        # 历史行（1m 未覆盖）：contract/OI 原样保留
        old = out.loc[pd.Timestamp("2026-10-20 09:00")]
        assert old["contract"] == "rb2610"
        assert old["open_interest"] == 500.0
        # 同 ts 行：OHLCV/contract/OI 用 1m 聚合覆盖
        new = out.loc[pd.Timestamp("2026-10-22 09:00")]
        assert new["close"] == 3504.0
        assert new["contract"] == "rb2701"
        assert new["open_interest"] == 1004.0
        # 历史行不被整列 NaN 清空
        assert out["open_interest"].notna().all()
        assert out["contract"].notna().all()

    def test_nan_oi_from_1m_does_not_clear_history(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # TDX 来源 1m 无 OI（整列 NaN）：不得把已有历史 OI 覆盖成 NaN
        df1 = _bars(
            [
                ("2026-10-22 09:00", 3500.0, "rb2701", float("nan")),
                ("2026-10-22 09:01", 3501.0, "rb2701", float("nan")),
            ]
        )
        existing = _bars(
            [
                ("2026-10-20 09:00", 3400.0, "rb2610", 500.0),
                ("2026-10-22 09:00", 3490.0, "rb2610", 500.0),
            ]
        )
        saved: dict[str, pd.DataFrame] = {}

        def fake_load(_symbol: str, interval: str) -> pd.DataFrame | None:
            if interval == "1m":
                return df1
            if interval == "5m":
                return existing
            return None

        def fake_save(df: pd.DataFrame, _symbol: str, interval: str) -> None:
            saved[interval] = df

        monkeypatch.setattr("scripts.data.build_intervals.load_bars_df", fake_load)
        monkeypatch.setattr("scripts.data.build_intervals.save_bars", fake_save)

        build_symbol("rb")

        out = saved["5m"].set_index("ts")
        assert out.loc[pd.Timestamp("2026-10-20 09:00"), "open_interest"] == 500.0
        assert out.loc[pd.Timestamp("2026-10-22 09:00"), "open_interest"] == 500.0

    def test_swap_boundary_nan_is_not_ffilled(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """换月边界桶 contract/OI 全 NaN：不得用前一桶 ffill，历史值可回填。"""
        df1 = _bars(
            [
                ("2026-10-22 09:00", 3500.0, "rb2701", 1000.0),
                ("2026-10-22 09:01", 3501.0, "rb2701", 1001.0),
                ("2026-10-22 09:02", 3502.0, "rb2701", 1002.0),
                ("2026-10-22 09:03", 3503.0, "rb2701", 1003.0),
                ("2026-10-22 09:04", 3504.0, "rb2701", 1004.0),
                # 换月边界：整个 09:05 桶 contract/OI 缺失，ffill 会错误沿用上一桶 rb2701
                ("2026-10-22 09:05", 3505.0, float("nan"), float("nan")),
                ("2026-10-22 09:06", 3506.0, float("nan"), float("nan")),
                ("2026-10-22 09:07", 3507.0, float("nan"), float("nan")),
                ("2026-10-22 09:08", 3508.0, float("nan"), float("nan")),
                ("2026-10-22 09:09", 3509.0, float("nan"), float("nan")),
            ]
        )
        existing = _bars(
            [
                ("2026-10-22 09:00", 3490.0, "rb2610", 500.0),
                ("2026-10-22 09:05", 3495.0, "rb2610", 500.0),
            ]
        )
        saved: dict[str, pd.DataFrame] = {}

        def fake_load(_symbol: str, interval: str) -> pd.DataFrame | None:
            if interval == "1m":
                return df1
            if interval == "5m":
                return existing
            return None

        def fake_save(df: pd.DataFrame, _symbol: str, interval: str) -> None:
            saved[interval] = df

        monkeypatch.setattr("scripts.data.build_intervals.load_bars_df", fake_load)
        monkeypatch.setattr("scripts.data.build_intervals.save_bars", fake_save)

        build_symbol("rb")

        out = saved["5m"].set_index("ts")
        # 09:00 桶正常用 1m 值
        assert out.loc[pd.Timestamp("2026-10-22 09:00"), "contract"] == "rb2701"
        # 09:05 桶 NaN 不被 ffill 成 rb2701；由历史行 rb2610 回填
        assert out.loc[pd.Timestamp("2026-10-22 09:05"), "contract"] == "rb2610"
        assert out.loc[pd.Timestamp("2026-10-22 09:05"), "open_interest"] == 500.0

    def test_swap_boundary_nan_stays_nan_without_history(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """无历史值时不 ffill，NaN 保持并交给数据校验暴露。"""
        df1 = _bars(
            [
                ("2026-10-22 09:00", 3500.0, "rb2701", 1000.0),
                ("2026-10-22 09:01", 3501.0, "rb2701", 1001.0),
                ("2026-10-22 09:02", 3502.0, "rb2701", 1002.0),
                ("2026-10-22 09:03", 3503.0, "rb2701", 1003.0),
                ("2026-10-22 09:04", 3504.0, "rb2701", 1004.0),
                ("2026-10-22 09:05", 3505.0, float("nan"), float("nan")),
            ]
        )
        existing = _bars([("2026-10-22 09:00", 3490.0, "rb2610", 500.0)])
        saved: dict[str, pd.DataFrame] = {}

        def fake_load(_symbol: str, interval: str) -> pd.DataFrame | None:
            if interval == "1m":
                return df1
            if interval == "5m":
                return existing
            return None

        def fake_save(df: pd.DataFrame, _symbol: str, interval: str) -> None:
            saved[interval] = df

        monkeypatch.setattr("scripts.data.build_intervals.load_bars_df", fake_load)
        monkeypatch.setattr("scripts.data.build_intervals.save_bars", fake_save)

        build_symbol("rb")

        out = saved["5m"].set_index("ts")
        assert pd.isna(out.loc[pd.Timestamp("2026-10-22 09:05"), "contract"])
        assert pd.isna(out.loc[pd.Timestamp("2026-10-22 09:05"), "open_interest"])

    def test_nan_overwrite_guard_raises(self) -> None:
        before = pd.DataFrame(
            {"contract": ["rb2610"], "open_interest": [500.0]},
            index=pd.to_datetime(["2026-10-20 09:00"]),
        )
        after = pd.DataFrame(
            {"contract": [None], "open_interest": [float("nan")]},
            index=pd.to_datetime(["2026-10-20 09:00"]),
        )
        with pytest.raises(ValueError, match="被 NaN 覆盖"):
            _check_no_nan_overwrite(before, after, ("contract", "open_interest"))

    def test_nan_overwrite_guard_allows_clean_merge(self) -> None:
        before = pd.DataFrame(
            {"contract": ["rb2610"], "open_interest": [500.0]},
            index=pd.to_datetime(["2026-10-20 09:00"]),
        )
        after = before.copy()
        _check_no_nan_overwrite(before, after, ("contract", "open_interest"))
