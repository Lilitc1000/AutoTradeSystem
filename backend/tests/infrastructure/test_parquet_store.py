"""parquet_store.append_bars：skip_existing 不得覆盖磁盘已有官方 K。

实时通道（tq_stream）重放的历史 1m / 聚合桶与 backfill/build 的官方 K
同 ts 时，官方值优先；同一批内 TQ 定稿仍可覆盖 tick 末根（批内后值生效）。
"""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pandas as pd
import pytest

from futures_trading.common.market_data_dto import Bar
from futures_trading.common.types import Price, Quantity
from futures_trading.trading.infrastructure.market_data import parquet_store


def _bar(ts: str, close: float) -> Bar:
    value = Decimal(str(close))
    return Bar(
        symbol="rb",
        interval_minutes=5,
        ts=datetime.fromisoformat(ts),
        open=Price(value),
        high=Price(value),
        low=Price(value),
        close=Price(value),
        volume=Quantity(Decimal("10")),
        open_interest=Quantity(Decimal("1000")),
        contract="rb2701",
        final=True,
    )


def _read(tmp_path: Path) -> pd.DataFrame:
    return pd.read_parquet(tmp_path / "bars" / "5m" / "rb.parquet")


def test_skip_existing_keeps_official_rows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """磁盘已有 ts 保留原值，只追加新 ts。"""
    monkeypatch.setattr(parquet_store, "DATA_ROOT", tmp_path)
    official = _bar("2026-11-10T09:00:00", 3500)
    assert parquet_store.append_bars([official], "rb", "5m") == 1

    added = parquet_store.append_bars(
        [
            _bar("2026-11-10T09:00:00", 9999),  # 与官方同 ts：不得覆盖
            _bar("2026-11-10T09:05:00", 3505),
        ],
        "rb",
        "5m",
        skip_existing=True,
    )
    assert added == 1
    rows = _read(tmp_path)
    assert rows["close"].tolist() == [3500.0, 3505.0]


def test_skip_existing_all_duplicates_is_noop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(parquet_store, "DATA_ROOT", tmp_path)
    bar = _bar("2026-11-10T09:00:00", 3500)
    parquet_store.append_bars([bar], "rb", "5m")

    assert parquet_store.append_bars([_bar("2026-11-10T09:00:00", 9999)], "rb", "5m", skip_existing=True) == 0
    assert _read(tmp_path)["close"].tolist() == [3500.0]


def test_append_bars_heals_string_timestamp_column(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """历史修复脚本把 ts 写成字符串时，append_bars 仍应归一 datetime 后追加。"""
    monkeypatch.setattr(parquet_store, "DATA_ROOT", tmp_path)
    path = tmp_path / "bars" / "5m" / "rb.parquet"
    path.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(
        [
            {
                "symbol": "rb",
                "interval_minutes": 5,
                "ts": "2026-11-10 09:00:00",
                "open": 3500.0,
                "high": 3500.0,
                "low": 3500.0,
                "close": 3500.0,
                "volume": 10.0,
                "open_interest": 1000.0,
                "series": "rb2701",
                "contract": "rb2701",
                "source": "tq",
            }
        ]
    ).to_parquet(path, index=False)

    added = parquet_store.append_bars([_bar("2026-11-10T09:05:00", 3505)], "rb", "5m", source="tq")

    assert added == 1
    rows = _read(tmp_path)
    assert rows["close"].tolist() == [3500.0, 3505.0]
    assert pd.api.types.is_datetime64_any_dtype(rows["ts"])


def test_last_wins_within_same_batch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """TQ 定稿覆盖 tick 末根：同一批同 ts 仍取后值。"""
    monkeypatch.setattr(parquet_store, "DATA_ROOT", tmp_path)
    parquet_store.append_bars(
        [_bar("2026-11-10T09:00:00", 3500), _bar("2026-11-10T09:00:00", 3501)],
        "rb",
        "5m",
        skip_existing=True,
    )
    assert _read(tmp_path)["close"].tolist() == [3501.0]


def test_load_bars_range_filters_window(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """区间读取只返回 [start, end) 的 bar（启动 day seed 不得整份反序列化）。"""
    monkeypatch.setattr(parquet_store, "DATA_ROOT", tmp_path)
    parquet_store.append_bars(
        [
            _bar("2026-11-10T08:55:00", 3400),
            _bar("2026-11-10T09:00:00", 3500),
            _bar("2026-11-10T09:05:00", 3505),
            _bar("2026-11-10T15:00:00", 3600),
        ],
        "rb",
        "5m",
    )
    frame = parquet_store.load_bars_range(
        "rb",
        "5m",
        datetime(2026, 11, 10, 9, 0),
        datetime(2026, 11, 10, 15, 0),
    )
    assert frame is not None
    assert [pd.Timestamp(ts).isoformat() for ts in frame["ts"]] == [
        "2026-11-10T09:00:00",
        "2026-11-10T09:05:00",
    ]
    # 文件缺失按无历史返回 None，不抛异常
    assert parquet_store.load_bars_range("ag", "5m", datetime(2026, 11, 10), datetime(2026, 11, 11)) is None


class TestBarSource:
    """CTP-B：source 列（ctp|tq|tdx，旧文件按 legacy 读）。"""

    def test_new_rows_carry_source(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(parquet_store, "DATA_ROOT", tmp_path)
        parquet_store.append_bars([_bar("2026-11-10T09:00:00", 3500)], "rb", "5m", source="ctp")
        parquet_store.append_bars([_bar("2026-11-10T09:05:00", 3505)], "rb", "5m", source="tq")
        assert _read(tmp_path)["source"].tolist() == ["ctp", "tq"]

    def test_skip_existing_keeps_original_source(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(parquet_store, "DATA_ROOT", tmp_path)
        parquet_store.append_bars([_bar("2026-11-10T09:00:00", 3500)], "rb", "5m", source="tdx")
        skipped: list[datetime] = []
        added = parquet_store.append_bars(
            [_bar("2026-11-10T09:00:00", 9999)],
            "rb",
            "5m",
            skip_existing=True,
            source="ctp",
            on_skipped=skipped.extend,
        )
        assert added == 0
        assert skipped == [datetime(2026, 11, 10, 9, 0)]
        rows = _read(tmp_path)
        assert rows["close"].tolist() == [3500.0]
        assert rows["source"].tolist() == ["tdx"]

    def test_legacy_file_without_source_column_is_readable(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """旧 Parquet 无 source 列：可读、append 后旧行保持 legacy、不覆盖值。"""
        monkeypatch.setattr(parquet_store, "DATA_ROOT", tmp_path)
        path = tmp_path / "bars" / "5m" / "rb.parquet"
        path.parent.mkdir(parents=True)
        legacy = pd.DataFrame(
            [
                {
                    "symbol": "rb",
                    "interval_minutes": 5,
                    "ts": pd.Timestamp("2026-11-10T09:00:00"),
                    "open": 3500.0,
                    "high": 3510.0,
                    "low": 3490.0,
                    "close": 3505.0,
                    "volume": 10.0,
                    "open_interest": 1000.0,
                    "contract": "rb2701",
                }
            ]
        )
        legacy.to_parquet(path, index=False)

        bars = parquet_store.load_bars("rb", "5m")
        assert bars is not None and len(bars) == 1
        added = parquet_store.append_bars(
            [_bar("2026-11-10T09:05:00", 3510)],
            "rb",
            "5m",
            skip_existing=True,
            source="ctp",
        )
        assert added == 1
        rows = parquet_store.load_bars_df("rb", "5m")
        assert rows is not None
        assert parquet_store.normalize_bar_source(rows["source"].iloc[0]) == "legacy"
        assert rows["source"].iloc[1] == "ctp"
        assert rows["close"].tolist() == [3505.0, 3510.0]

    def test_invalid_source_is_rejected(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(parquet_store, "DATA_ROOT", tmp_path)
        with pytest.raises(ValueError, match="source"):
            parquet_store.append_bars([_bar("2026-11-10T09:00:00", 3500)], "rb", "5m", source="mixed")
        assert not (tmp_path / "bars" / "5m" / "rb.parquet").exists()

    def test_normalize_source_falls_back_to_legacy(self) -> None:
        assert parquet_store.normalize_bar_source("CTP") == "ctp"
        assert parquet_store.normalize_bar_source(None) == "legacy"
        assert parquet_store.normalize_bar_source(float("nan")) == "legacy"
        assert parquet_store.normalize_bar_source("mixed") == "legacy"


def test_save_bars_rejects_invalid_source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """build/修复脚本写入口同样受控：不允许落任意 source 值。"""
    monkeypatch.setattr(parquet_store, "DATA_ROOT", tmp_path)
    frame = parquet_store.bars_to_df([_bar("2026-11-10T09:00:00", 3500)], source="ctp")
    frame["source"] = "mixed"
    with pytest.raises(ValueError, match="source"):
        parquet_store.save_bars(frame, "rb", "5m")


def test_append_bars_writes_lowercase_contract_without_mutating_domain_bar(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Parquet 落盘统一小写；领域 Bar 本身仍可保留 registry 形式。"""
    monkeypatch.setattr(parquet_store, "DATA_ROOT", tmp_path)
    bar = replace(_bar("2026-11-10T09:00:00", 3500), contract="RB2701")

    assert parquet_store.append_bars([bar], "rb", "5m") == 1

    rows = _read(tmp_path)
    assert rows["contract"].tolist() == ["rb2701"]
    assert bar.contract == "RB2701"


def test_save_bars_normalizes_contract_but_keeps_null(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(parquet_store, "DATA_ROOT", tmp_path)
    frame = pd.DataFrame(
        {
            "ts": pd.to_datetime(["2026-11-10 09:00", "2026-11-10 09:05"]),
            "contract": ["AP701", None],
        }
    )

    parquet_store.save_bars(frame, "AP", "1m")

    rows = pd.read_parquet(tmp_path / "bars" / "1m" / "AP.parquet")
    assert rows["contract"].iloc[0] == "ap701"
    assert pd.isna(rows["contract"].iloc[1])


class TestBarSeries:
    """series/contract 双字段：series=实际价格来源序列，contract=真实身份。"""

    def test_bars_to_df_sets_series_to_contract(self) -> None:
        """Bar 没有 series 字段：新生成的 DataFrame 按 contract 填 series。"""
        bar = replace(_bar("2026-11-10 09:00:00", 3500), contract="RB2701")
        frame = parquet_store.bars_to_df([bar])
        assert frame["series"].tolist() == ["rb2701"]
        assert frame["contract"].tolist() == ["rb2701"]
        # 领域 Bar 保持原值，不被改成小写
        assert bar.contract == "RB2701"

    def test_save_bars_keeps_series_and_does_not_fabricate(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """save_bars 保留显式 series；缺 series 时留空，且不改变 OHLCV/source。"""
        monkeypatch.setattr(parquet_store, "DATA_ROOT", tmp_path)
        with_series = pd.DataFrame(
            {
                "ts": pd.to_datetime(["2026-11-10 09:00"]),
                "open": [3500.0],
                "high": [3510.0],
                "low": [3490.0],
                "close": [3505.0],
                "volume": [10.0],
                "open_interest": [1000.0],
                "series": ["RB888"],
                "contract": ["rb2701"],
                "source": ["tq"],
            }
        )
        parquet_store.save_bars(with_series, "rb", "5m")
        rows = _read(tmp_path)
        assert rows["series"].tolist() == ["rb888"]
        assert rows["contract"].tolist() == ["rb2701"]
        assert rows["source"].tolist() == ["tq"]

        without_series = with_series.drop(columns=["series"])
        parquet_store.save_bars(without_series, "rb", "5m")
        rows = _read(tmp_path)
        assert pd.isna(rows["series"].iloc[0])
        # 不伪造：series 不等于 contract
        assert rows["contract"].tolist() == ["rb2701"]
        assert rows["open"].tolist() == [3500.0]
        assert rows["source"].tolist() == ["tq"]

    def test_append_bars_keeps_series_across_writes(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """append/save 不丢 series：第二次追加后第一次的 series 仍在。"""
        monkeypatch.setattr(parquet_store, "DATA_ROOT", tmp_path)
        parquet_store.append_bars([_bar("2026-11-10 09:00:00", 3500)], "rb", "5m")
        parquet_store.append_bars([_bar("2026-11-10 09:05:00", 3505)], "rb", "5m")

        rows = _read(tmp_path)
        assert rows["series"].tolist() == ["rb2701", "rb2701"]

    def test_append_into_legacy_file_leaves_old_rows_series_empty(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """旧文件无 series：append 后旧行 series 为空，新行按 contract 填。"""
        monkeypatch.setattr(parquet_store, "DATA_ROOT", tmp_path)
        path = tmp_path / "bars" / "5m" / "rb.parquet"
        path.parent.mkdir(parents=True)
        pd.DataFrame(
            {
                "symbol": ["rb"],
                "interval_minutes": [5],
                "ts": pd.to_datetime(["2026-11-10 09:00"]),
                "open": [3500.0],
                "high": [3510.0],
                "low": [3490.0],
                "close": [3505.0],
                "volume": [10.0],
                "open_interest": [1000.0],
                "contract": ["rb2610"],
                "source": ["tq"],
            }
        ).to_parquet(path, index=False)

        parquet_store.append_bars([_bar("2026-11-10 09:05:00", 3510)], "rb", "5m")

        rows = _read(tmp_path)
        assert pd.isna(rows["series"].iloc[0])
        assert rows["series"].iloc[1] == "rb2701"
        assert rows["contract"].tolist() == ["rb2610", "rb2701"]


class TestPayloadToBar:
    """CTP-B：payload OHLCV 缺失必须 fail-closed，不得用 ZERO 冒充 0。"""

    @staticmethod
    def _payload(**overrides: object) -> dict[str, object]:
        payload: dict[str, object] = {
            "symbol": "rb",
            "interval_minutes": 1,
            "ts": "2026-11-10T09:01:00",
            "open": "3498",
            "high": "3502",
            "low": "3495",
            "close": "3500",
            "volume": "10",
            "open_interest": "500",
        }
        payload.update(overrides)
        return payload

    @pytest.mark.parametrize("field", ["open", "high", "low", "close", "volume"])
    def test_missing_ohlcv_is_rejected(self, field: str) -> None:
        payload = self._payload()
        payload.pop(field)
        assert parquet_store.payload_to_bar(payload) is None

    @pytest.mark.parametrize("field", ["open", "high", "low", "close", "volume"])
    def test_nan_ohlcv_is_rejected(self, field: str) -> None:
        assert parquet_store.payload_to_bar(self._payload(**{field: None})) is None
        assert parquet_store.payload_to_bar(self._payload(**{field: float("nan")})) is None

    def test_explicit_zero_ohlcv_is_accepted(self) -> None:
        """显式 0 是合法值（如停牌/无成交），只有缺失/NaN 才拒绝。"""
        bar = parquet_store.payload_to_bar(self._payload(open="0", volume="0"))
        assert bar is not None
        assert bar.open == Decimal("0")
        assert bar.volume == Decimal("0")

    def test_missing_open_interest_still_defaults_zero(self) -> None:
        """OI 不在 OHLCV 必填集内：缺失按 0 读，历史 payload 仍可解析。"""
        payload = self._payload()
        payload.pop("open_interest")
        bar = parquet_store.payload_to_bar(payload)
        assert bar is not None
        assert bar.open_interest == Decimal("0")


def test_concurrent_appends_keep_all_rows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """per-file flock：并发读-改-写不得丢行（末根补拉 + tq_stream）。"""
    monkeypatch.setattr(parquet_store, "DATA_ROOT", tmp_path)
    barrier = threading.Barrier(4)

    def writer(worker: int) -> None:
        barrier.wait()
        for index in range(40):
            ts = datetime(2026, 11, 10, 9, 0) + timedelta(minutes=worker * 40 + index)
            parquet_store.append_bars([_bar(ts.isoformat(), 3500 + index)], "rb", "5m")

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(writer, range(4)))

    rows = _read(tmp_path)
    assert len(rows) == 160
    assert rows["ts"].is_unique


def test_bar_source_at_reads_only_target_row(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(parquet_store, "DATA_ROOT", tmp_path)
    target = datetime(2026, 11, 10, 9, 0)
    parquet_store.append_bars([_bar(target.isoformat(), 3500)], "rb", "5m", source="tick")
    assert parquet_store.bar_source_at("rb", "5m", target) == "tick"
    assert parquet_store.bar_source_at("rb", "5m", target + timedelta(minutes=5)) is None


def test_nested_file_lock_fails_fast(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """flock 对同进程不同 fd 仍互斥：同一线程重入直接报错，避免自死锁。"""
    monkeypatch.setattr(parquet_store, "DATA_ROOT", tmp_path)
    path = tmp_path / "bars" / "5m" / "rb.parquet"
    with (
        parquet_store._file_lock(path),
        pytest.raises(RuntimeError, match="重复获取"),
        parquet_store._file_lock(path),
    ):
        pass
