"""enrich_day_contract_oi 单元测试：TQ 价格匹配、L 系列合约解析与缺失 OI 补齐。"""

from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts" / "data"))

import enrich_day_contract_oi as enrich


def _frame(rows: list[dict[str, object]]) -> pd.DataFrame:
    out = pd.DataFrame(rows)
    out["_d"] = pd.to_datetime(out["ts"]).dt.date
    return out


def _row(day: str, contract: str, *, close: float = 100.0, oi: float | None = None) -> dict[str, object]:
    return {
        "ts": pd.Timestamp(f"{day} 00:00:00"),
        "open": 99.0,
        "high": 102.0,
        "low": 98.0,
        "close": close,
        "volume": 1000.0,
        "open_interest": oi,
        "series": "apl8",
        "contract": contract,
        "source": "legacy",
    }


def _tq_bar(*, close: float = 100.0, oi: float = 1234.0) -> dict[str, float]:
    return {
        "open": 99.0,
        "high": 102.0,
        "low": 98.0,
        "close": close,
        "volume": 1000.0,
        "close_oi": oi,
        "open_oi": 1200.0,
    }


ROLL = {
    "AP": [
        {
            "roll_date": "2022-09-08",
            "ts": "2022-09-08T09:00:00",
            "old_contract": "AP210",
            "new_contract": "AP301",
        }
    ]
}
CANDIDATES = {"ap210", "ap301"}


def test_tq_contract_symbol_formats_exchange_product() -> None:
    assert enrich._tq_contract_symbol("AP", "ap701") == "CZCE.AP701"
    assert enrich._tq_contract_symbol("rb", "rb2405") == "SHFE.rb2405"
    assert enrich._tq_contract_symbol("IF", "if2703") == "CFFEX.IF2703"


def test_calendar_candidates_respect_exchange_and_delivery_months() -> None:
    # y 只在 1/5/9 月交割；2022-06 之后候选应含 y2209/y2301，不生成 y2207 等无效月份。
    y_candidates = enrich._calendar_contract_candidates("y", ["2022-06-10"], {1, 5, 9})
    assert "y2209" in y_candidates
    assert "y2301" in y_candidates
    assert "y2207" not in y_candidates
    # CZCE 用 3 位 YMM：AP 在 2022-06 之后应含 ap210/ap301。
    ap_candidates = enrich._calendar_contract_candidates("AP", ["2022-06-10"], {1, 5, 10})
    assert "ap210" in ap_candidates
    assert "ap301" in ap_candidates


def test_price_match_requires_hlc_and_volume() -> None:
    local = {"open": 99.0, "high": 102.0, "low": 98.0, "close": 100.0, "volume": 1000.0}
    assert enrich._price_match(local, _tq_bar())
    assert not enrich._price_match({**local, "close": 100.5}, _tq_bar())
    assert not enrich._price_match({**local, "high": 103.0}, _tq_bar())
    assert not enrich._price_match({**local, "volume": 998.0}, _tq_bar())


def test_l_series_resolves_contract_and_fills_oi() -> None:
    frame = _frame([_row("2022-06-10", "apl8")])
    cache = {
        "AP|ap210": {"2022-06-10": _tq_bar()},
        "AP|ap301": {"2022-06-10": _tq_bar(close=200.0)},
    }
    new_frame, stats, changed = enrich._plan_symbol("AP", frame, ROLL, CANDIDATES, cache, None, fetch=False)
    assert changed
    assert new_frame.loc[0, "contract"] == "ap210"
    assert new_frame.loc[0, "series"] == "apl8"
    assert new_frame.loc[0, "open_interest"] == 1234.0
    assert stats["contract_corrected"] == 1
    assert stats["oi_filled"] == 1


def test_l_series_unresolved_keeps_original() -> None:
    frame = _frame([_row("2022-06-10", "apl8")])
    cache = {"AP|ap210": {"2022-06-10": _tq_bar(close=999.0)}}
    new_frame, stats, changed = enrich._plan_symbol("AP", frame, ROLL, CANDIDATES, cache, None, fetch=False)
    assert not changed
    assert new_frame.loc[0, "contract"] == "apl8"
    assert pd.isna(new_frame.loc[0, "open_interest"])
    assert stats["unresolved_l"] == 1


def test_existing_specific_contract_fills_only_when_prices_match() -> None:
    frame = _frame(
        [
            _row("2022-09-08", "ap301", close=100.0),
            _row("2022-09-09", "ap301", close=300.0),
        ]
    )
    cache = {
        "AP|ap301": {
            "2022-09-08": _tq_bar(oi=1500.0),
            "2022-09-09": _tq_bar(oi=1600.0),
        }
    }
    new_frame, stats, _ = enrich._plan_symbol("AP", frame, ROLL, CANDIDATES, cache, None, fetch=False)
    assert new_frame.loc[0, "open_interest"] == 1500.0
    assert pd.isna(new_frame.loc[1, "open_interest"])
    assert stats["oi_filled"] == 1
    assert stats["price_mismatch"] == 1


def test_existing_oi_is_not_overwritten() -> None:
    frame = _frame([_row("2022-09-08", "ap301", oi=777.0)])
    cache = {"AP|ap301": {"2022-09-08": _tq_bar(oi=1500.0)}}
    new_frame, stats, _ = enrich._plan_symbol("AP", frame, ROLL, CANDIDATES, cache, None, fetch=False)
    assert new_frame.loc[0, "open_interest"] == 777.0
    assert stats["oi_filled"] == 0
    assert stats["existing_oi_mismatch"] == 1
