"""Batch A 验收 W-RU-02/03：严格窗口评估 + resolver 目录/日历/数据读取 + hash。

重点：
- 严格 N 日交易日窗口（resolver 用真实测试交易日历；domain evaluator 纯函数单测）；
- as_of 不带未来、窗口外/非交易日行忽略；
- 缺失/重复/坏值/乘数/读取失败 → 符号级原因；volume=0 合法；
- 精确 Decimal：total == threshold×N 通过、少 1 分/1 元不通过；
- 所选组、RETAIL 默认、GATE_100K/500K 可选、UNKNOWN 永不入选、NO_SOURCE；
- evaluated_count==0 全局 503（不落零成员）；合法零成员；
- members 排序、snapshot_hash 重算稳定、catalog 变化不掩盖旧输入。
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pandas as pd
import pytest

from futures_trading.common.instrument_registry import InstrumentCatalogUnavailable
from futures_trading.common.trading_calendar import TradingCalendarError
from futures_trading.trading.application.strategy.universe import resolver
from futures_trading.trading.domain.strategy_contract import sha256_hex
from futures_trading.trading.domain.universe import (
    DECISION_EXCLUDED,
    DECISION_MEMBER,
    DECISION_NOT_CANDIDATE,
    REASON_DATA_READ_ERROR,
    REASON_DUPLICATE_DAY_BAR,
    REASON_GROUP_NOT_SELECTED,
    REASON_GROUP_UNKNOWN,
    REASON_INSUFFICIENT_HISTORY,
    REASON_INVALID_DAY_BAR,
    REASON_MEMBER,
    REASON_MISSING_DAY_BAR,
    REASON_NO_DAY_DATA,
    REASON_NO_INSTRUMENT_METADATA,
    REASON_NO_SOURCE,
    REASON_THRESHOLD_NOT_MET,
    CatalogEntry,
    CatalogSnapshot,
    RawDayRow,
    SymbolBars,
    UniverseError,
    UniverseResolution,
    compute_snapshot_hash,
    evaluate_universe,
    normalize_auto_universe,
    universe_policy_hash,
)

AS_OF = date(2026, 1, 7)
WINDOW = [date(2026, 1, 5), date(2026, 1, 6), date(2026, 1, 7)]
EFFECTIVE = date(2026, 1, 8)
NOW = datetime(2026, 1, 7, 16, 35, tzinfo=UTC)


def _ru_policy(**overrides: Any) -> dict[str, Any]:
    policy = normalize_auto_universe(
        {
            "mode": "auto_turnover",
            "window_trading_days": 3,
            "min_avg_turnover_yuan": 100,
        }
    )
    policy.update(overrides)
    return policy


def _ru_entry(
    symbol: str,
    *,
    group: str = "RETAIL",
    multiplier: Decimal | None = Decimal("10"),
    no_source: bool = False,
    metadata_missing: bool = False,
    name: str | None = None,
) -> CatalogEntry:
    return CatalogEntry(
        symbol=symbol,
        name=name or symbol.upper(),
        exchange="SHFE",
        group=group,
        group_label="散户可做" if group == "RETAIL" else group,
        multiplier=multiplier,
        tick_size=Decimal("1"),
        margin_rate=Decimal("0.12"),
        no_source=no_source,
        metadata_missing=metadata_missing,
    )


def _ru_catalog(*entries: CatalogEntry, digest: str = "a" * 64) -> CatalogSnapshot:
    return CatalogSnapshot(entries={entry.symbol: entry for entry in entries}, digest=digest)


def _ru_bars(
    symbol: str,
    *,
    closes: list[Any] | None = None,
    volumes: list[Any] | None = None,
    days: list[date] | None = None,
    read_error: bool = False,
) -> SymbolBars:
    days = days or WINDOW
    closes = closes if closes is not None else [Decimal("10"), Decimal("10"), Decimal("10")]
    volumes = volumes if volumes is not None else [Decimal("1"), Decimal("1"), Decimal("1")]
    rows = tuple(
        RawDayRow(trading_day=day, close=close, volume=volume)
        for day, close, volume in zip(days, closes, volumes, strict=True)
    )
    return SymbolBars(symbol=symbol, rows=rows, read_error=read_error, has_file=True)


def _ru_evaluate(
    *,
    catalog: CatalogSnapshot,
    bars: dict[str, SymbolBars],
    policy: dict[str, Any] | None = None,
) -> UniverseResolution:
    return evaluate_universe(
        policy or _ru_policy(),
        as_of=AS_OF,
        effective_trading_day=EFFECTIVE,
        window_days=WINDOW,
        catalog=catalog,
        symbol_bars=bars,
        evaluated_at=NOW,
    )


# ---------------------------------------------------------------- 核心边界
def test_exact_threshold_boundary_total_equals_threshold_times_n() -> None:
    # 每日 10*1*10 = 100；N=3，threshold=100 → 300 恰好通过。
    catalog = _ru_catalog(_ru_entry("rb"), _ru_entry("ap"))
    bars = {
        "rb": _ru_bars("rb"),
        "ap": _ru_bars("ap", closes=[Decimal("10"), Decimal("10"), Decimal("9.99")]),  # 299.9 < 300
    }
    result = _ru_evaluate(catalog=catalog, bars=bars)
    by_symbol = {item.symbol: item for item in result.items}
    assert by_symbol["rb"].decision == DECISION_MEMBER
    assert by_symbol["rb"].total_turnover_yuan == Decimal("300")
    assert by_symbol["rb"].threshold_yuan == 300
    assert by_symbol["ap"].reason_code == REASON_THRESHOLD_NOT_MET
    assert by_symbol["ap"].decision == DECISION_EXCLUDED
    assert by_symbol["ap"].total_turnover_yuan == Decimal("299.9")
    assert [member["symbol"] for member in result.members] == ["rb"]
    assert result.counts == {
        "registered": 2,
        "in_selected_groups": 2,
        "evaluated": 2,
        "members": 1,
        "excluded": 1,
    }
    member = result.members[0]
    assert member["total_turnover_yuan"] == "300"
    assert member["avg_turnover_yuan"] == "100"
    assert member["group"] == "RETAIL"
    assert member["group_label"] == "散户可做"
    assert member["observed_days"] == 3
    assert member["window_start_day"] == "2026-01-05"
    assert member["window_end_day"] == "2026-01-07"
    assert result.exclusions[0]["reason_code"] == REASON_THRESHOLD_NOT_MET
    assert result.exclusions[0]["missing_days"] == []


def test_volume_zero_is_legal_and_evaluated_not_invalid() -> None:
    catalog = _ru_catalog(_ru_entry("rb"))
    bars = {"rb": _ru_bars("rb", volumes=[Decimal("0"), Decimal("0"), Decimal("0")])}
    result = _ru_evaluate(catalog=catalog, bars=bars)
    item = result.items[0]
    assert item.reason_code == REASON_THRESHOLD_NOT_MET
    assert item.decision == DECISION_EXCLUDED
    assert item.total_turnover_yuan == Decimal("0")
    assert result.counts["evaluated"] == 1
    assert result.counts["members"] == 0  # 合法零成员
    assert result.members == ()


def test_members_sorted_by_total_desc_then_symbol_asc() -> None:
    catalog = _ru_catalog(_ru_entry("rb"), _ru_entry("ap"), _ru_entry("cu"))
    bars = {
        "rb": _ru_bars("rb"),  # 300
        "ap": _ru_bars("ap", volumes=[Decimal("2"), Decimal("2"), Decimal("2")]),  # 600
        "cu": _ru_bars("cu", closes=[Decimal("11"), Decimal("11"), Decimal("11")]),  # 330
    }
    result = _ru_evaluate(catalog=catalog, bars=bars)
    assert [m["symbol"] for m in result.members] == ["ap", "cu", "rb"]
    assert [score["symbol"] for score in result.scores] == ["ap", "cu", "rb"]  # scores 按 symbol
    # 同分按 symbol 升序
    catalog2 = _ru_catalog(_ru_entry("rb"), _ru_entry("ap"))
    bars2 = {"rb": _ru_bars("rb"), "ap": _ru_bars("ap")}
    result2 = _ru_evaluate(catalog=catalog2, bars=bars2)
    assert [m["symbol"] for m in result2.members] == ["ap", "rb"]


def test_legal_zero_members_requires_at_least_one_evaluated_candidate() -> None:
    catalog = _ru_catalog(_ru_entry("rb"), _ru_entry("ap"))
    bars = {
        "rb": _ru_bars("rb", closes=[Decimal("1"), Decimal("1"), Decimal("1")]),  # 30
        "ap": _ru_bars("ap", volumes=[Decimal("0"), Decimal("0"), Decimal("0")]),  # 0
    }
    result = _ru_evaluate(catalog=catalog, bars=bars)
    assert result.members == ()
    assert result.counts["members"] == 0
    assert result.counts["evaluated"] == 2
    assert result.counts["excluded"] == 2
    assert {e["reason_code"] for e in result.exclusions} == {REASON_THRESHOLD_NOT_MET}


def test_evaluated_count_zero_is_global_failure_not_zero_members() -> None:
    catalog = _ru_catalog(_ru_entry("rb"), _ru_entry("ap"))
    bars = {"rb": _ru_bars("rb", volumes=[Decimal("0")] * 3), "ap": _ru_bars("ap", closes=[Decimal("1")] * 3)}
    # 把阈值调高到没人能过 → 仍有 evaluated（不是全局失败）；先证明这一点。
    high = _ru_policy(min_avg_turnover_yuan=10**12)
    legal_empty = _ru_evaluate(catalog=catalog, bars=bars, policy=high)
    assert legal_empty.counts["evaluated"] == 2 and legal_empty.members == ()
    # 全部无完整/合法窗口 → evaluated_count=0 → 503，不是空成员快照。
    invalid_bars = {
        "rb": SymbolBars(symbol="rb", rows=(), read_error=False),
        "ap": _ru_bars("ap", closes=[Decimal("1"), Decimal("0"), Decimal("1")]),
    }
    with pytest.raises(UniverseError) as excinfo:
        _ru_evaluate(catalog=catalog, bars=invalid_bars)
    exc = excinfo.value
    assert exc.code == "UNIVERSE_DATA_UNAVAILABLE"
    assert exc.status_code == 503
    assert exc.context["counts"]["evaluated"] == 0
    assert exc.context["counts"]["members"] == 0


# ---------------------------------------------------------------- 原因码矩阵
def test_missing_prefix_days_is_insufficient_history() -> None:
    catalog = _ru_catalog(_ru_entry("rb"), _ru_entry("cu"))
    # rb 只有 D-1、D（缺窗口开头）→ 历史不足；cu 完整 → 成员（保证非全局失败）。
    bars = {
        "rb": _ru_bars(
            "rb",
            days=WINDOW[1:],
            closes=[Decimal("10"), Decimal("10")],
            volumes=[Decimal("1"), Decimal("1")],
        ),
        "cu": _ru_bars("cu", closes=[Decimal("20"), Decimal("20"), Decimal("20")]),
    }
    result = _ru_evaluate(catalog=catalog, bars=bars)
    item = next(i for i in result.items if i.symbol == "rb")
    assert item.reason_code == REASON_INSUFFICIENT_HISTORY
    assert item.decision == DECISION_EXCLUDED
    assert item.observed_days == 2
    assert item.missing_days == (WINDOW[0],)
    assert item.total_turnover_yuan is None
    exc = result.exclusions[0]
    assert exc["symbol"] == "rb"
    assert exc["reason_code"] == REASON_INSUFFICIENT_HISTORY
    assert exc["missing_days"] == ["2026-01-05"]
    assert result.counts["evaluated"] == 1


def test_missing_middle_or_trailing_day_is_missing_day_bar() -> None:
    catalog = _ru_catalog(_ru_entry("rb"), _ru_entry("cu"), _ru_entry("au"))
    # rb: 缺中间 D-1；cu: 缺 D（as_of 当日无日线）；au 完整（保证非全局失败）。
    bars = {
        "rb": _ru_bars(
            "rb",
            days=[WINDOW[0], WINDOW[2]],
            closes=[Decimal("10"), Decimal("10")],
            volumes=[Decimal("1"), Decimal("1")],
        ),
        "cu": _ru_bars(
            "cu",
            days=WINDOW[:2],
            closes=[Decimal("20"), Decimal("20")],
            volumes=[Decimal("1"), Decimal("1")],
        ),
        "au": _ru_bars("au", closes=[Decimal("20"), Decimal("20"), Decimal("20")]),
    }
    result = _ru_evaluate(catalog=catalog, bars=bars)
    reasons = {item.symbol: item.reason_code for item in result.items}
    assert reasons == {
        "rb": REASON_MISSING_DAY_BAR,
        "cu": REASON_MISSING_DAY_BAR,
        "au": REASON_MEMBER,
    }
    assert result.counts["evaluated"] == 1
    assert [m["symbol"] for m in result.members] == ["au"]


def test_duplicate_day_bar_is_excluded_and_not_evaluated() -> None:
    catalog = _ru_catalog(_ru_entry("rb"), _ru_entry("cu"))
    rows = (
        RawDayRow(WINDOW[0], Decimal("10"), Decimal("1")),
        RawDayRow(WINDOW[1], Decimal("10"), Decimal("1")),
        RawDayRow(WINDOW[1], Decimal("10"), Decimal("1")),
        RawDayRow(WINDOW[2], Decimal("10"), Decimal("1")),
    )
    bars = {
        "rb": SymbolBars(symbol="rb", rows=rows, has_file=True),
        "cu": _ru_bars("cu"),
    }
    result = _ru_evaluate(catalog=catalog, bars=bars)
    item = next(i for i in result.items if i.symbol == "rb")
    assert item.reason_code == REASON_DUPLICATE_DAY_BAR
    assert item.decision == DECISION_EXCLUDED
    assert item.observed_days == 3  # 3 个 distinct valid days，但重复桶使评估失败
    assert item.total_turnover_yuan is None
    assert result.counts["evaluated"] == 1


@pytest.mark.parametrize(
    ("closes", "volumes", "multiplier"),
    [
        ([Decimal("0"), Decimal("10"), Decimal("10")], [Decimal("1")] * 3, Decimal("10")),
        ([Decimal("-1"), Decimal("10"), Decimal("10")], [Decimal("1")] * 3, Decimal("10")),
        ([float("nan"), Decimal("10"), Decimal("10")], [Decimal("1")] * 3, Decimal("10")),
        ([Decimal("10")] * 3, [Decimal("-1"), Decimal("1"), Decimal("1")], Decimal("10")),
        ([Decimal("10")] * 3, [float("inf"), Decimal("1"), Decimal("1")], Decimal("10")),
        ([Decimal("10")] * 3, [Decimal("1")] * 3, Decimal("0")),
        ([Decimal("10")] * 3, [Decimal("1")] * 3, Decimal("-5")),
    ],
)
def test_invalid_day_bar_values(closes: list[Any], volumes: list[Any], multiplier: Decimal) -> None:
    catalog = _ru_catalog(_ru_entry("rb", multiplier=multiplier), _ru_entry("cu"))
    bars = {"rb": _ru_bars("rb", closes=closes, volumes=volumes), "cu": _ru_bars("cu")}
    result = _ru_evaluate(catalog=catalog, bars=bars)
    item = next(i for i in result.items if i.symbol == "rb")
    assert item.reason_code == REASON_INVALID_DAY_BAR
    assert item.total_turnover_yuan is None
    assert result.counts["evaluated"] == 1  # cu 仍被评分


def test_group_selection_no_source_unknown_and_metadata_missing() -> None:
    catalog = _ru_catalog(
        _ru_entry("rb"),  # RETAIL 候选 → 成员
        _ru_entry("i", group="GATE_100K"),  # 未选组
        _ru_entry("jr", no_source=True),  # 无行情源
        _ru_entry("unk", group="UNKNOWN"),  # 未知组
        _ru_entry("ap", metadata_missing=True, multiplier=None),  # 元数据缺
    )
    bars = {"rb": _ru_bars("rb"), "i": _ru_bars("i"), "ap": _ru_bars("ap")}
    result = _ru_evaluate(catalog=catalog, bars=bars)
    items = {item.symbol: item for item in result.items}
    assert items["rb"].decision == DECISION_MEMBER
    assert items["i"].decision == DECISION_NOT_CANDIDATE
    assert items["i"].reason_code == REASON_GROUP_NOT_SELECTED
    assert items["jr"].decision == DECISION_NOT_CANDIDATE and items["jr"].reason_code == REASON_NO_SOURCE
    assert items["unk"].decision == DECISION_NOT_CANDIDATE and items["unk"].reason_code == REASON_GROUP_UNKNOWN
    assert items["ap"].decision == DECISION_EXCLUDED and items["ap"].reason_code == REASON_NO_INSTRUMENT_METADATA
    assert result.counts == {
        "registered": 5,
        "in_selected_groups": 2,  # rb + ap（RETAIL 且非 no-source）
        "evaluated": 1,
        "members": 1,
        "excluded": 1,
    }
    # exclusions 只含候选被排除者（不含未选组/未知/无行情源）。
    assert [e["symbol"] for e in result.exclusions] == ["ap"]


def test_selected_gate_groups_are_allowed_and_normalized_order() -> None:
    catalog = _ru_catalog(
        _ru_entry("rb"),
        _ru_entry("i", group="GATE_100K"),
        _ru_entry("IF", group="GATE_500K"),
        _ru_entry("TA", group="GATE_100K"),
    )
    policy = _ru_policy(eligibility_groups=["GATE_500K", "GATE_100K"])
    bars = {
        "rb": _ru_bars("rb"),
        "i": _ru_bars("i", volumes=[Decimal("2")] * 3),  # 600
        "IF": _ru_bars("IF", volumes=[Decimal("3")] * 3),  # 900
        "TA": _ru_bars("TA", closes=[Decimal("9")] * 3),  # 270 < 300
    }
    result = _ru_evaluate(catalog=catalog, policy=policy, bars=bars)
    items = {item.symbol: item for item in result.items}
    assert items["rb"].reason_code == REASON_GROUP_NOT_SELECTED
    assert items["i"].decision == DECISION_MEMBER
    assert items["IF"].decision == DECISION_MEMBER
    assert items["TA"].reason_code == REASON_THRESHOLD_NOT_MET
    assert [m["symbol"] for m in result.members] == ["IF", "i"]
    assert result.counts["in_selected_groups"] == 3


def test_no_day_data_and_read_error_and_ignored_outside_rows() -> None:
    catalog = _ru_catalog(_ru_entry("rb"), _ru_entry("ap"), _ru_entry("cu"))
    rows = (
        RawDayRow(date(2026, 1, 1), Decimal("999"), Decimal("999")),  # 窗口外（不看过去窗口）
        RawDayRow(WINDOW[0], Decimal("10"), Decimal("1")),
        RawDayRow(WINDOW[1], Decimal("10"), Decimal("1")),
        RawDayRow(WINDOW[2], Decimal("10"), Decimal("1")),
        RawDayRow(date(2026, 1, 8), Decimal("999"), Decimal("999")),  # 未来行，必须忽略
    )
    bars = {
        "rb": SymbolBars(symbol="rb", rows=rows, has_file=True),
        "ap": SymbolBars(symbol="ap", rows=(), read_error=False, has_file=False),
        "cu": SymbolBars(symbol="cu", rows=(), read_error=True, has_file=True),
    }
    result = _ru_evaluate(catalog=catalog, bars=bars)
    items = {item.symbol: item for item in result.items}
    assert items["rb"].decision == DECISION_MEMBER
    assert items["rb"].observed_days == 3
    assert [row["trading_day"] for row in items["rb"].window_bars] == [
        "2026-01-05",
        "2026-01-06",
        "2026-01-07",
    ]
    assert items["rb"].total_turnover_yuan == Decimal("300")  # 未来/窗口外未计入
    assert items["ap"].reason_code == REASON_NO_DAY_DATA
    assert items["cu"].reason_code == REASON_DATA_READ_ERROR
    assert items["ap"].missing_days == tuple(WINDOW)
    assert items["cu"].missing_days == tuple(WINDOW)
    assert result.counts["evaluated"] == 1


def test_non_trading_day_rows_in_window_set_are_not_bucketed() -> None:
    """窗口本身来自交易日历；即便 loader 掺入非窗口日行也不会被计入窗口。"""
    catalog = _ru_catalog(_ru_entry("rb"))
    rows = (
        RawDayRow(WINDOW[0], Decimal("10"), Decimal("1")),
        RawDayRow(WINDOW[1], Decimal("10"), Decimal("1")),
        RawDayRow(WINDOW[2], Decimal("10"), Decimal("1")),
        RawDayRow(date(2026, 1, 3), Decimal("999"), Decimal("999")),  # 周六，窗口外
    )
    result = _ru_evaluate(catalog=catalog, bars={"rb": SymbolBars(symbol="rb", rows=rows, has_file=True)})
    assert result.members[0]["total_turnover_yuan"] == "300"


# ---------------------------------------------------------------- hash / digest
def _recompute_snapshot_hash(resolution: UniverseResolution) -> str:
    return compute_snapshot_hash(
        policy_hash=resolution.policy_hash,
        as_of=resolution.as_of_trading_day,
        effective=resolution.effective_trading_day,
        catalog_digest_value=resolution.catalog_digest,
        input_digest=resolution.input_digest,
        members=resolution.members,
        exclusions=[{"symbol": item["symbol"], "code": item["reason_code"]} for item in resolution.exclusions],
        scores=resolution.scores,
    )


def test_snapshot_hash_recompute_matches_and_is_deterministic() -> None:
    catalog = _ru_catalog(_ru_entry("rb"), _ru_entry("ap"), _ru_entry("i", group="GATE_100K"))
    bars = {"rb": _ru_bars("rb"), "ap": _ru_bars("ap", closes=[Decimal("10"), Decimal("10"), Decimal("9.99")])}
    first = _ru_evaluate(catalog=catalog, bars=bars)
    second = _ru_evaluate(catalog=catalog, bars=bars)
    assert first.snapshot_hash == second.snapshot_hash == _recompute_snapshot_hash(first)
    assert len(first.snapshot_hash) == 64
    assert len(first.catalog_digest) == 64
    assert len(first.input_digest) == 64
    assert first.policy_hash == universe_policy_hash(first.policy)

    # 设计 §4 公式直接手工重算（键序无关的 canonical JSON）。
    payload = {
        "schema_version": 1,
        "policy_hash": first.policy_hash,
        "as_of": "2026-01-07",
        "effective": "2026-01-08",
        "catalog_digest": first.catalog_digest,
        "input_digest": first.input_digest,
        "members": list(first.members),
        "exclusions": [{"symbol": item["symbol"], "code": item["reason_code"]} for item in first.exclusions],
        "scores": list(first.scores),
    }
    assert first.snapshot_hash == sha256_hex(payload)


def test_snapshot_hash_changes_with_observations_or_catalog_but_not_evaluated_at() -> None:
    catalog = _ru_catalog(_ru_entry("rb"))
    base = _ru_evaluate(catalog=catalog, bars={"rb": _ru_bars("rb")})
    # 同输入、不同评估时刻 → 内容 hash 不变。
    again = evaluate_universe(
        _ru_policy(),
        as_of=AS_OF,
        effective_trading_day=EFFECTIVE,
        window_days=WINDOW,
        catalog=catalog,
        symbol_bars={"rb": _ru_bars("rb")},
        evaluated_at=datetime(2026, 1, 8, 0, 0, tzinfo=UTC),
    )
    assert base.snapshot_hash == again.snapshot_hash
    # 观察值变化 → input/snapshot hash 变。
    changed_obs = _ru_evaluate(catalog=catalog, bars={"rb": _ru_bars("rb", volumes=[Decimal("2")] * 3)})
    assert changed_obs.snapshot_hash != base.snapshot_hash
    assert changed_obs.input_digest != base.input_digest
    # catalog 变化（乘数）→ catalog/input/snapshot hash 全部变。
    changed_catalog = _ru_evaluate(
        catalog=_ru_catalog(_ru_entry("rb", multiplier=Decimal("20")), digest="b" * 64),
        bars={"rb": _ru_bars("rb")},
    )
    assert changed_catalog.catalog_digest != base.catalog_digest
    assert changed_catalog.input_digest != base.input_digest
    assert changed_catalog.snapshot_hash != base.snapshot_hash


def test_policy_window_length_mismatch_is_rejected_by_evaluator() -> None:
    catalog = _ru_catalog(_ru_entry("rb"))
    with pytest.raises(ValueError):
        evaluate_universe(
            _ru_policy(window_trading_days=4),
            as_of=AS_OF,
            effective_trading_day=EFFECTIVE,
            window_days=WINDOW,
            catalog=catalog,
            symbol_bars={"rb": _ru_bars("rb")},
            evaluated_at=NOW,
        )


# ---------------------------------------------------------------- resolver：目录/日历/文件读取
def _ru_patch_registry(monkeypatch: pytest.MonkeyPatch, *, metadata_missing: set[str] | None = None) -> None:
    from futures_trading.common import instrument_eligibility, instrument_registry

    metadata_missing = metadata_missing or set()
    groups = {"rb": "RETAIL", "ap": "RETAIL", "i": "GATE_100K", "TA": "GATE_100K", "JR": "RETAIL"}
    monkeypatch.setattr(instrument_registry, "known_symbols", lambda: ["rb", "ap", "i", "TA", "JR"])
    monkeypatch.setattr(instrument_registry, "NO_SOURCE_SYMBOLS", frozenset({"JR"}))
    monkeypatch.setattr(instrument_registry, "load_strict_catalog", lambda: {"rb": {"name": "螺纹钢"}})
    monkeypatch.setattr(
        instrument_eligibility,
        "classify_exchange_eligibility",
        lambda symbol: groups.get(symbol, "UNKNOWN"),
    )
    monkeypatch.setattr(instrument_eligibility, "public_eligibility_group", lambda group: group)
    monkeypatch.setattr(
        instrument_eligibility, "eligibility_group_label", lambda group: {"RETAIL": "散户可做"}.get(group, group)
    )
    monkeypatch.setattr(
        instrument_eligibility,
        "eligibility_metadata",
        lambda: [
            {
                "group": "RETAIL",
                "exchange": "*",
                "source_url": "https://www.cfachina.org/",
                "effective_date": "2026-11-15",
                "last_verified": "2026-11-15",
            }
        ],
    )

    def fake_get_instrument(symbol: str, _contract: str | None = None) -> Any:
        if symbol in metadata_missing:
            raise KeyError(symbol)
        return SimpleNamespace(
            symbol=symbol,
            name=f"{symbol}-name",
            exchange=SimpleNamespace(value="SHFE"),
            multiplier=Decimal("10"),
            tick_size=Decimal("1"),
            margin_rate=Decimal("0.12"),
        )

    monkeypatch.setattr(instrument_registry, "get_instrument", fake_get_instrument)


def _ru_frame(rows: list[tuple[datetime, float, float]]) -> pd.DataFrame:
    return pd.DataFrame(
        {"ts": [row[0] for row in rows], "close": [row[1] for row in rows], "volume": [row[2] for row in rows]}
    )


def _ru_resolver_bars() -> dict[str, pd.DataFrame]:
    return {
        "rb": _ru_frame(
            [
                (datetime(2026, 1, 7, 0, 0), 10.0, 1.0),
                (datetime(2026, 1, 8, 0, 0), 10.0, 1.0),
                (datetime(2026, 1, 9, 0, 0), 10.0, 1.0),
                (datetime(2026, 1, 12, 0, 0), 999.0, 999.0),  # 未来，必须忽略
            ]
        ),
        "ap": _ru_frame(
            [
                (datetime(2026, 1, 7, 0, 0), 10.0, 1.0),
                (datetime(2026, 1, 9, 0, 0), 10.0, 1.0),
            ]
        ),
    }


def test_resolver_strict_window_effective_and_boundaries(monkeypatch: pytest.MonkeyPatch) -> None:
    _ru_patch_registry(monkeypatch)
    calls: list[tuple[str, str, datetime, datetime]] = []
    frames = _ru_resolver_bars()

    def loader(symbol: str, interval: str, start: datetime, end: datetime) -> pd.DataFrame | None:
        calls.append((symbol, interval, start, end))
        return frames.get(symbol)

    result = resolver.resolve_universe(
        _ru_policy(),
        date(2026, 1, 9),
        bars_loader=loader,
        now=NOW,
    )
    # 日历：as_of=2026-01-09(周五)，N=3 → 1/7,1/8,1/9；effective=下一交易日 1/12。
    assert result.as_of_trading_day == date(2026, 1, 9)
    assert result.effective_trading_day == date(2026, 1, 12)
    assert result.evaluated_at == NOW
    assert [row["trading_day"] for row in next(i for i in result.items if i.symbol == "rb").window_bars] == [
        "2026-01-07",
        "2026-01-08",
        "2026-01-09",
    ]
    # 只对候选读取（RETAIL 非 no-source：rb/ap），不读 GATE 未选组、不读 no-source。
    assert sorted(call[0] for call in calls) == ["ap", "rb"]
    for _symbol, interval, start, end in calls:
        assert interval == "day"
        assert start == datetime(2026, 1, 7, 0, 0)
        assert end == datetime(2026, 1, 10, 0, 0)  # [D+1 00:00) 不含未来
    items = {item.symbol: item for item in result.items}
    assert items["rb"].decision == DECISION_MEMBER
    assert items["rb"].total_turnover_yuan == Decimal("300")
    assert items["ap"].reason_code == REASON_MISSING_DAY_BAR
    assert items["i"].reason_code == REASON_GROUP_NOT_SELECTED
    assert items["JR"].reason_code == REASON_NO_SOURCE
    assert result.counts == {
        "registered": 5,
        "in_selected_groups": 2,
        "evaluated": 1,
        "members": 1,
        "excluded": 1,
    }
    assert result.catalog_digest and result.input_digest and result.snapshot_hash
    assert result.source == "computed"


def test_resolver_catalog_strict_missing_is_global_catalog_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom() -> dict[str, Any]:
        raise InstrumentCatalogUnavailable("catalog missing")

    monkeypatch.setattr(resolver, "load_strict_catalog", boom)
    with pytest.raises(UniverseError) as excinfo:
        resolver.resolve_universe(_ru_policy(), AS_OF, bars_loader=lambda *_: None)
    assert excinfo.value.code == "UNIVERSE_CATALOG_UNAVAILABLE"
    assert excinfo.value.status_code == 503


def test_resolver_metadata_missing_is_symbol_level_not_global(monkeypatch: pytest.MonkeyPatch) -> None:
    _ru_patch_registry(monkeypatch, metadata_missing={"ap"})
    frames = _ru_resolver_bars()
    result = resolver.resolve_universe(
        _ru_policy(),
        date(2026, 1, 9),
        bars_loader=lambda symbol, *_: frames.get(symbol),
    )
    items = {item.symbol: item for item in result.items}
    assert items["ap"].reason_code == REASON_NO_INSTRUMENT_METADATA
    assert items["ap"].decision == DECISION_EXCLUDED
    assert items["rb"].decision == DECISION_MEMBER
    assert result.counts["evaluated"] == 1
    assert result.counts["excluded"] == 1


def test_resolver_data_root_unavailable_is_503(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    _ru_patch_registry(monkeypatch)
    with pytest.raises(UniverseError) as excinfo:
        resolver.resolve_universe(_ru_policy(), AS_OF, data_root=tmp_path / "missing-root")
    assert excinfo.value.code == "UNIVERSE_DATA_UNAVAILABLE"
    assert excinfo.value.status_code == 503


def test_resolver_non_trading_as_of_is_422(monkeypatch: pytest.MonkeyPatch) -> None:
    _ru_patch_registry(monkeypatch)
    # 2026-01-10 周六（测试日历 fixture 为 2026 提供覆盖）。
    with pytest.raises(UniverseError) as excinfo:
        resolver.resolve_universe(_ru_policy(), date(2026, 1, 10), bars_loader=lambda *_: None)
    assert excinfo.value.code == "UNIVERSE_AS_OF_INVALID"
    assert excinfo.value.status_code == 422


def test_resolver_calendar_unavailable_is_503(monkeypatch: pytest.MonkeyPatch) -> None:
    _ru_patch_registry(monkeypatch)
    from futures_trading.common import trading_calendar

    def boom(*_args: Any, **_kwargs: Any) -> Any:
        raise TradingCalendarError("no calendar")

    monkeypatch.setattr(trading_calendar, "is_trading_day", boom)
    with pytest.raises(UniverseError) as excinfo:
        resolver.resolve_universe(_ru_policy(), date(2026, 1, 9), bars_loader=lambda *_: None)
    assert excinfo.value.code == "UNIVERSE_DATA_UNAVAILABLE"
    assert excinfo.value.status_code == 503


def test_resolver_read_failure_is_symbol_level_when_other_candidate_evaluates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ru_patch_registry(monkeypatch)
    frames = _ru_resolver_bars()
    full_ap = _ru_frame(
        [
            (datetime(2026, 1, 7, 0, 0), 10.0, 1.0),
            (datetime(2026, 1, 8, 0, 0), 10.0, 1.0),
            (datetime(2026, 1, 9, 0, 0), 10.0, 1.0),
        ]
    )

    def loader(symbol: str, *_args: Any) -> pd.DataFrame | None:
        if symbol == "rb":
            raise OSError("disk read failed")
        return full_ap if symbol == "ap" else frames.get(symbol)

    result = resolver.resolve_universe(_ru_policy(), date(2026, 1, 9), bars_loader=loader)
    items = {item.symbol: item for item in result.items}
    assert items["rb"].reason_code == REASON_DATA_READ_ERROR
    assert items["rb"].decision == DECISION_EXCLUDED
    assert items["ap"].decision == DECISION_MEMBER
    assert result.counts["evaluated"] == 1
    assert result.counts["excluded"] == 1


def test_resolver_all_candidates_fail_window_is_503(monkeypatch: pytest.MonkeyPatch) -> None:
    _ru_patch_registry(monkeypatch)
    frames = _ru_resolver_bars()

    def loader(symbol: str, *_args: Any) -> pd.DataFrame | None:
        if symbol == "rb":
            raise OSError("disk read failed")
        return frames.get(symbol)  # ap 缺一天

    with pytest.raises(UniverseError) as excinfo:
        resolver.resolve_universe(_ru_policy(), date(2026, 1, 9), bars_loader=loader)
    exc = excinfo.value
    assert exc.code == "UNIVERSE_DATA_UNAVAILABLE"
    assert exc.status_code == 503
    assert exc.context["counts"]["evaluated"] == 0


def test_resolver_catalog_digest_includes_eligibility_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    _ru_patch_registry(monkeypatch)
    snapshot = resolver.build_catalog_snapshot()
    assert snapshot.eligibility_effective_date == date(2026, 11, 15)
    assert snapshot.entries["rb"].group == "RETAIL"
    assert snapshot.entries["i"].group == "GATE_100K"
    assert snapshot.entries["JR"].no_source is True
    assert len(snapshot.digest) == 64
