"""`resolve_l7_underlying` 的纯函数与匹配策略测试。

覆盖：TQ 1m UTC→CST 归一、L7 自然日分组、1m 精确匹配（close/volume/OI）、
同比例歧义与低匹配不判、日线近似 medium/unknown、merge 保留旧日期、fake
api 拉取跳过连续合约且单合约失败不中断。**不触网**：只构造 DataFrame/纯函数。
"""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path

import pandas as pd
import pytest

from scripts.data import resolve_l7_underlying as script

DAY = date(2026, 11, 20)


def _cst_ns(year: int, month: int, day: int, hour: int, minute: int) -> int:
    """CST 墙上时间 → TQ 的 UTC 纳秒纪元（模拟 get_kline_serial 返回值）。"""
    return int(pd.Timestamp(datetime(year, month, day, hour, minute), tz="Asia/Shanghai").value)


def _l7(ts: datetime, close: float, volume: float, oi: float) -> script.L7Minute:
    return script.L7Minute(
        ts=ts, open=close - 5, high=close + 5, low=close - 10, close=close, volume=volume, open_interest=oi
    )


def _tq(ts: datetime, close: float, volume: float, oi: float) -> script.TqMinute:
    return script.TqMinute(
        ts=ts, open=close + 100, high=close + 105, low=close - 100, close=close, volume=volume, close_oi=oi
    )


def _l7_series(count: int = 3) -> list[script.L7Minute]:
    start = datetime(2026, 11, 20, 9, 0)
    return [
        _l7(start.replace(minute=index), 3500.0 + index, 100.0 + index, 60000.0 + index)
        for index in range(count)
    ]


def _minute_index(bars: list[script.L7Minute], *, close_shift: float = 0.0, oi_shift: float = 0.0) -> dict:
    return {
        bar.ts: _tq(bar.ts, bar.close + close_shift, bar.volume, bar.open_interest + oi_shift)
        for bar in bars
    }


# ---------------------------------------------------------------------------
# 时间归一
# ---------------------------------------------------------------------------


def test_normalize_tq_minute_ts_utc_to_cst() -> None:
    """TQ 1m UTC 01:00 = CST 09:00；不得手工 +8 二次偏移。"""
    assert script.normalize_tq_minute_ts(_cst_ns(2026, 11, 20, 9, 0)) == datetime(2026, 11, 20, 9, 0)
    # UTC 2026-11-20 01:00 → CST 09:00
    utc_ns = int(pd.Timestamp("2026-11-20 01:00:00", tz="UTC").value)
    assert script.normalize_tq_minute_ts(utc_ns) == datetime(2026, 11, 20, 9, 0)


def test_normalize_tq_minute_ts_invalid_returns_none() -> None:
    assert script.normalize_tq_minute_ts(0) is None
    assert script.normalize_tq_minute_ts(None) is None
    assert script.normalize_tq_minute_ts("not-a-timestamp") is None


def test_normalize_tq_daily_date_utc16_to_next_day() -> None:
    """TQ 日线 UTC 16:00 对应下一 CST 交易日。"""
    raw = int(pd.Timestamp("2026-11-19 16:00:00", tz="UTC").value)
    assert script.normalize_tq_daily_date(raw) == DAY


# ---------------------------------------------------------------------------
# 分组与提取
# ---------------------------------------------------------------------------


def test_group_l7_by_day_uses_bar_natural_day() -> None:
    """组键 = bar ts 的 CST 自然日：21:00 归当日，02:30 归次日。"""
    bars = [
        _l7(datetime(2026, 11, 20, 21, 0), 1, 1, 1),
        _l7(datetime(2026, 11, 21, 2, 30), 1, 1, 1),
        _l7(datetime(2026, 11, 21, 9, 0), 1, 1, 1),
    ]

    grouped = script.group_l7_by_day(bars)

    assert sorted(grouped) == [date(2026, 11, 20), date(2026, 11, 21)]
    assert [bar.ts.hour for bar in grouped[date(2026, 11, 21)]] == [2, 9]


def test_extract_l7_minutes_skips_invalid_ts() -> None:
    frame = pd.DataFrame(
        {
            "ts": [datetime(2026, 11, 20, 9, 0), "bad"],
            "open": [1.0, 2.0],
            "high": [1.0, 2.0],
            "low": [1.0, 2.0],
            "close": [1.0, 2.0],
            "volume": [1.0, 2.0],
            "open_interest": [1.0, 2.0],
        }
    )

    bars = script.extract_l7_minutes(frame)

    assert len(bars) == 1
    assert bars[0].ts == datetime(2026, 11, 20, 9, 0)


def test_extract_tq_minutes_uses_utc_to_cst() -> None:
    frame = pd.DataFrame(
        {
            "datetime": [_cst_ns(2026, 11, 20, 9, 0), 0],
            "open": [3500.0, 1.0],
            "high": [3501.0, 1.0],
            "low": [3499.0, 1.0],
            "close": [3500.0, 1.0],
            "volume": [10.0, 1.0],
            "close_oi": [100.0, 1.0],
        }
    )

    bars = script.extract_tq_minutes(frame)

    assert len(bars) == 1
    assert bars[0].ts == datetime(2026, 11, 20, 9, 0)


# ---------------------------------------------------------------------------
# 1m 精确匹配与候选选择
# ---------------------------------------------------------------------------


def test_score_minutes_requires_close_volume_and_oi() -> None:
    l7 = _l7_series(3)
    index = _minute_index(l7)
    # open/high/low 故意不同，但 close/volume/OI 一致 → core 全匹配、strict=0
    index[l7[0].ts] = _tq(l7[0].ts, l7[0].close, l7[0].volume, l7[0].open_interest)

    score = script.score_minutes("jd2612", l7, index)

    assert score.matched == 3
    assert score.strict_matched == 0
    assert score.total == 3
    assert score.present == 3
    assert score.ratio == 1.0


def test_score_minutes_missing_l7_oi_uses_close_and_volume() -> None:
    """L7 早期 OI 为 NaN 时只比 close+volume；OI 缺失不计入不一致。"""
    l7 = [
        script.L7Minute(
            ts=datetime(2026, 11, 20, 9, 0),
            open=1.0,
            high=1.0,
            low=1.0,
            close=3500.0,
            volume=100.0,
            open_interest=float("nan"),
        )
    ]
    index = {l7[0].ts: _tq(l7[0].ts, 3500.0, 100.0, 99999.0)}

    score = script.score_minutes("jd2612", l7, index)

    assert score.matched == 1
    assert score.oi_missing == 1


def test_score_minutes_missing_l7_oi_still_requires_volume() -> None:
    l7 = [
        script.L7Minute(
            ts=datetime(2026, 11, 20, 9, 0),
            open=1.0,
            high=1.0,
            low=1.0,
            close=3500.0,
            volume=100.0,
            open_interest=float("nan"),
        )
    ]
    index = {l7[0].ts: _tq(l7[0].ts, 3500.0, 999.0, 99999.0)}

    score = script.score_minutes("jd2612", l7, index)

    assert score.matched == 0
    assert score.oi_missing == 0


def test_score_minutes_counts_missing_ts_but_not_match() -> None:
    l7 = _l7_series(3)
    index = _minute_index(l7)
    index.pop(l7[0].ts)

    score = script.score_minutes("jd2612", l7, index)

    assert score.matched == 2
    assert score.present == 2
    assert score.matched < score.total


def test_choose_from_minute_scores_picks_unique_leader() -> None:
    l7 = _l7_series(3)
    scores = {
        "jd2612": script.score_minutes("jd2612", l7, _minute_index(l7)),
        "jd2701": script.score_minutes("jd2701", l7, _minute_index(l7, close_shift=50.0)),
    }

    choice = script.choose_from_minute_scores(scores)

    assert choice.contract == "jd2612"
    assert choice.status == "exact"


def test_choose_from_minute_scores_tie_is_ambiguous() -> None:
    l7 = _l7_series(3)
    index = _minute_index(l7)
    scores = {
        "jd2612": script.score_minutes("jd2612", l7, index),
        "jd2701": script.score_minutes("jd2701", l7, index),
    }

    choice = script.choose_from_minute_scores(scores)

    assert choice.contract is None
    assert choice.status == "ambiguous"


def test_choose_from_minute_scores_below_threshold_is_none() -> None:
    l7 = _l7_series(3)
    index = _minute_index(l7, close_shift=50.0)
    # 只让一根匹配
    index[l7[0].ts] = _tq(l7[0].ts, l7[0].close, l7[0].volume, l7[0].open_interest)
    scores = {"jd2612": script.score_minutes("jd2612", l7, index)}

    choice = script.choose_from_minute_scores(scores, min_ratio=0.5, min_bars=3)

    assert choice.contract is None
    assert choice.status == "none"


def test_resolve_day_exact_1m_selects_contract() -> None:
    l7 = _l7_series(3)

    result = script.resolve_day(
        DAY,
        l7,
        {
            "jd2612": _minute_index(l7),
            "jd2701": _minute_index(l7, close_shift=50.0),
        },
        {},
        {},
    )

    assert result.contract == "jd2612"
    assert result.confidence == "exact"
    assert result.source == "exact_1m"
    assert result.matched == 3
    assert result.as_dict()["scores"][0]["contract"] == "jd2612"


def test_resolve_day_tie_is_unknown() -> None:
    l7 = _l7_series(3)
    index = _minute_index(l7)

    result = script.resolve_day(
        DAY,
        l7,
        {"jd2612": index, "jd2701": index},
        {},
        {},
    )

    assert result.contract is None
    assert result.confidence == "unknown"
    assert result.source == "unknown"
    assert "minute_ambiguous" in result.reason


# ---------------------------------------------------------------------------
# 日线近似
# ---------------------------------------------------------------------------


def _l7_daily(day: date = DAY, close: float = 3500.0, oi: float = 60000.0) -> dict:
    return {day: script.L7Daily(day=day, close=close, volume=1000.0, open_interest=oi)}


def test_resolve_day_daily_exact_is_medium() -> None:
    """1m 无数据时用日线 close/OI 近似，唯一则 medium。"""
    l7 = _l7_series(3)
    daily = {
        "jd2612": {DAY: script.TqDaily(day=DAY, close=3500.0, close_oi=60000.0)},
        "jd2701": {DAY: script.TqDaily(day=DAY, close=3300.0, close_oi=200000.0)},
    }

    result = script.resolve_day(DAY, l7, {}, daily, _l7_daily())

    assert result.contract == "jd2612"
    assert result.confidence == "medium"
    assert result.source == "daily_approx"
    assert result.reason == "daily_exact"
    assert result.l7_reference is not None
    assert result.l7_reference.source == "l7_day"


def test_resolve_day_daily_nearest_within_threshold() -> None:
    l7 = _l7_series(3)
    daily = {
        "jd2612": {DAY: script.TqDaily(day=DAY, close=3505.0, close_oi=61000.0)},
        "jd2701": {DAY: script.TqDaily(day=DAY, close=3200.0, close_oi=200000.0)},
    }

    result = script.resolve_day(DAY, l7, {}, daily, _l7_daily())

    assert result.contract == "jd2612"
    assert result.confidence == "medium"
    assert result.reason == "daily_nearest"


def test_resolve_day_daily_oi_missing_only_accepts_exact_close() -> None:
    """L7 OI 缺失时只接受 close 完全相等，不允许用 0 冒充 OI。"""
    l7 = _l7_series(3)
    daily = {
        "jd2612": {DAY: script.TqDaily(day=DAY, close=3500.0, close_oi=60000.0)},
        "jd2701": {DAY: script.TqDaily(day=DAY, close=3500.0, close_oi=200000.0)},
    }
    l7_daily = {DAY: script.L7Daily(day=DAY, close=3500.0, volume=1.0, open_interest=float("nan"))}

    result = script.resolve_day(DAY, l7, {}, daily, l7_daily)

    # 两个合约 close 都完全相等且 OI 不可比 → 歧义，不猜
    assert result.contract is None
    assert result.confidence == "unknown"
    assert "daily_ambiguous" in result.reason


def test_resolve_day_daily_tie_is_unknown() -> None:
    l7 = _l7_series(3)
    bar = script.TqDaily(day=DAY, close=3500.0, close_oi=60000.0)
    daily = {"jd2612": {DAY: bar}, "jd2701": {DAY: bar}}

    result = script.resolve_day(DAY, l7, {}, daily, _l7_daily())

    assert result.contract is None
    assert result.confidence == "unknown"
    assert "daily_ambiguous" in result.reason


def test_resolve_day_without_daily_reference_is_unknown() -> None:
    l7 = _l7_series(3)

    result = script.resolve_day(DAY, l7, {}, {}, {})

    assert result.contract is None
    assert result.confidence == "unknown"
    assert result.reason == "daily_unresolved:no_daily_candidate"


def test_l7_reference_prefers_day_then_falls_back_to_last_1m() -> None:
    l7 = _l7_series(3)
    assert script.l7_reference_for(DAY, l7, _l7_daily()).source == "l7_day"

    fallback = script.l7_reference_for(DAY, l7, {})
    assert fallback is not None
    assert fallback.source == "l7_last_1m"
    assert fallback.close == l7[-1].close


# ---------------------------------------------------------------------------
# 输出合并与读取
# ---------------------------------------------------------------------------


def test_merge_results_keeps_old_symbols_and_dates() -> None:
    existing = {
        "jd": {"2026-11-19": {"contract": "jd2612"}, "2026-11-20": {"contract": "jd2612"}},
        "rb": {"2026-11-20": {"contract": "rb2701"}},
    }
    new = {"jd": {"2026-11-20": {"contract": "jd2702"}, "2026-11-23": {"contract": "jd2702"}}}

    merged = script.merge_results(existing, new)

    assert merged["jd"]["2026-11-19"] == {"contract": "jd2612"}
    assert merged["jd"]["2026-11-20"] == {"contract": "jd2702"}
    assert merged["jd"]["2026-11-23"] == {"contract": "jd2702"}
    assert merged["rb"] == existing["rb"]


def test_load_existing_ignores_audit_and_rejects_corrupt(tmp_path: Path) -> None:
    path = tmp_path / "l7.json"
    path.write_text(
        f'{{"jd": {{"2026-11-20": {{"contract": "jd2612"}}}}, "{script.AUDIT_KEY}": {{"x": 1}}}}',
        encoding="utf-8",
    )
    assert script._load_existing(path) == {"jd": {"2026-11-20": {"contract": "jd2612"}}}

    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError):
        script._load_existing(broken)


def test_read_l7_minutes_missing_file_returns_empty(tmp_path: Path) -> None:
    bars, path = script.read_l7_minutes(tmp_path, "jd")

    assert bars == []
    assert not path.exists()


# ---------------------------------------------------------------------------
# fake API（不触网）：跳过连续码、单合约失败不中断
# ---------------------------------------------------------------------------


class _FakeApi:
    def __init__(self) -> None:
        self.requested: list[tuple[str, int]] = []

    def query_quotes(self, **_kwargs: object) -> list[str]:
        return ["DCE.jd2612", "DCE.jd9999", "DCE.jd2701"]

    def get_kline_serial(self, symbol: str, seconds: int, data_length: int) -> pd.DataFrame:
        self.requested.append((symbol, seconds))
        _ = data_length
        if symbol == "DCE.jd2701":
            raise RuntimeError("boom")
        if seconds == 60:
            return pd.DataFrame(
                {
                    "datetime": [_cst_ns(2026, 11, 20, 9, 0)],
                    "open": [3500.0],
                    "high": [3501.0],
                    "low": [3499.0],
                    "close": [3500.0],
                    "volume": [10.0],
                    "close_oi": [100.0],
                }
            )
        return pd.DataFrame(
            {
                "datetime": [int(pd.Timestamp("2026-11-19 16:00:00", tz="UTC").value)],
                "close": [3500.0],
                "close_oi": [100.0],
            }
        )


def test_fetch_tq_data_skips_continuous_and_continues_on_failure() -> None:
    api = _FakeApi()

    minute_index, daily_map, failed = script.fetch_tq_data(api, "jd", days=8000, daily_days=800)

    assert set(minute_index) == {"jd2612"}
    assert set(daily_map) == {"jd2612"}
    assert ("DCE.jd9999", 60) not in api.requested
    assert failed and failed[0].startswith("jd2701:")
    assert next(iter(minute_index["jd2612"])) == datetime(2026, 11, 20, 9, 0)
    assert next(iter(daily_map["jd2612"])) == DAY
