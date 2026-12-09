"""交易所适当性映射与散户组评级测试（R-20/R-21）。

覆盖：硬编码映射/UNKNOWN、门槛组不参与排名、Top20/21-40 边界、
并列排序稳定、默认集合、旧六档字段兼容、元数据可审计。
"""

from __future__ import annotations

import json
from decimal import Decimal

from futures_trading.common.instrument_eligibility import (
    REASON_NO_MAPPING,
    REASON_NO_SCORE,
    REASON_NOT_ELIGIBLE,
    REASON_RANK_21_40,
    REASON_RANK_BEYOND_40,
    REASON_TOP20,
    RETAIL_GRADE_HIGH,
    RETAIL_GRADE_LOW,
    RETAIL_GRADE_MEDIUM,
    RETAIL_GRADE_UNKNOWN,
    EligibilityGroup,
    LiquidityEntry,
    assess_liquidity,
    classify_exchange_eligibility,
    eligibility_metadata,
)


def _entry(symbol: str, group: EligibilityGroup, score: Decimal | None) -> LiquidityEntry:
    return LiquidityEntry(symbol=symbol, group=group, score=score)


class TestEligibilityMapping:
    """门槛映射是硬编码交易所适当性名单，未注册才算 UNKNOWN。"""

    def test_gate_500k_symbols(self) -> None:
        for symbol in ("IF", "IH", "IC", "IM", "T", "TF", "TS", "TL", "SC"):
            assert classify_exchange_eligibility(symbol) is EligibilityGroup.GATE_500K

    def test_gate_100k_symbols(self) -> None:
        for symbol in (
            "I", "P", "A", "B", "M", "Y", "TA", "OI", "RM", "PK", "PX", "PR",
            "PF", "NI", "NR", "LU", "BC", "EC", "LC",
        ):
            assert classify_exchange_eligibility(symbol) is EligibilityGroup.GATE_100K

    def test_registered_remaining_is_no_gate(self) -> None:
        for symbol in ("rb", "hc", "au", "ag", "cu", "MA", "CF"):
            assert classify_exchange_eligibility(symbol) is EligibilityGroup.NO_GATE

    def test_mapping_is_case_insensitive(self) -> None:
        assert classify_exchange_eligibility("if") is EligibilityGroup.GATE_500K
        assert classify_exchange_eligibility("i") is EligibilityGroup.GATE_100K
        assert classify_exchange_eligibility(" rb ") is EligibilityGroup.NO_GATE

    def test_unregistered_symbol_is_unknown(self) -> None:
        assert classify_exchange_eligibility("zz") is EligibilityGroup.UNKNOWN
        assert classify_exchange_eligibility("") is EligibilityGroup.UNKNOWN
        assert (
            classify_exchange_eligibility("rb", registered=frozenset())
            is EligibilityGroup.UNKNOWN
        )

    def test_gate_mapping_does_not_require_registration(self) -> None:
        """BC/EC 等映射内品种即使当前注册表没有，也必须按映射分组。"""
        assert (
            classify_exchange_eligibility("BC", registered=frozenset())
            is EligibilityGroup.GATE_100K
        )
        assert (
            classify_exchange_eligibility("EC", registered=frozenset())
            is EligibilityGroup.GATE_100K
        )

    def test_metadata_carries_source_url_and_dates(self) -> None:
        meta = eligibility_metadata()
        groups = {row["group"] for row in meta}
        assert groups == {"GATE_500K", "GATE_100K", "RETAIL"}
        for row in meta:
            assert row["source_url"].startswith(("http://", "https://"))
            assert row["effective_date"] == "2026-11-15"
            assert row["last_verified"] == "2026-11-15"

    def test_no_gate_never_appears_in_public_metadata(self) -> None:
        assert "NO_GATE" not in json.dumps(eligibility_metadata())


class TestRetailRanking:
    """仅散户组按评分排名；Top20 高、21-40 中、其余低。"""

    @staticmethod
    def _retail_fixture() -> list[LiquidityEntry]:
        # 45 个散户品种，分数 1..45，最高分为 rank 44。
        entries = [
            _entry(f"R{index:02d}", EligibilityGroup.NO_GATE, Decimal(index + 1))
            for index in range(45)
        ]
        # 10/50 万门槛组给更高分，验证不参与排名。
        entries.append(_entry("G500", EligibilityGroup.GATE_500K, Decimal("999")))
        entries.append(_entry("G100", EligibilityGroup.GATE_100K, Decimal("998")))
        return entries

    def test_group_boundaries_top20_21_40_and_rest(self) -> None:
        result = assess_liquidity(self._retail_fixture())

        assert (result["R44"].retail_rank, result["R44"].retail_grade) == (1, RETAIL_GRADE_HIGH)
        assert result["R44"].retail_reason == REASON_TOP20
        # rank 20 = score 25；rank 21 = score 24
        assert (result["R25"].retail_rank, result["R25"].retail_grade) == (20, RETAIL_GRADE_HIGH)
        assert (result["R24"].retail_rank, result["R24"].retail_grade) == (21, RETAIL_GRADE_MEDIUM)
        assert result["R24"].retail_reason == REASON_RANK_21_40
        # rank 40 = score 5；rank 41 = score 4
        assert (result["R05"].retail_rank, result["R05"].retail_grade) == (40, RETAIL_GRADE_MEDIUM)
        assert (result["R04"].retail_rank, result["R04"].retail_grade) == (41, RETAIL_GRADE_LOW)
        assert result["R04"].retail_reason == REASON_RANK_BEYOND_40

        grades = [result[f"R{index:02d}"].retail_grade for index in range(45)]
        assert grades.count(RETAIL_GRADE_HIGH) == 20
        assert grades.count(RETAIL_GRADE_MEDIUM) == 20
        assert grades.count(RETAIL_GRADE_LOW) == 5

    def test_gate_groups_never_rank_even_with_higher_score(self) -> None:
        result = assess_liquidity(self._retail_fixture())

        for symbol, legacy in (("G500", "TIER_500K"), ("G100", "TIER_100K")):
            item = result[symbol]
            assert item.retail_rank is None
            assert item.retail_grade is None
            assert item.retail_grade_label is None
            assert item.retail_reason == REASON_NOT_ELIGIBLE
            assert item.default_selected is False
            assert item.public_group != "RETAIL"
            assert item.legacy_tier == legacy

    def test_default_selection_is_retail_high_plus_medium_only(self) -> None:
        result = assess_liquidity(self._retail_fixture())
        selected = {symbol for symbol, item in result.items() if item.default_selected}

        assert len(selected) == 40
        assert selected == {f"R{index:02d}" for index in range(5, 45)}
        assert "G500" not in selected and "G100" not in selected

    def test_ties_use_symbol_ascending_without_shared_ranks(self) -> None:
        entries = [
            _entry("b", EligibilityGroup.NO_GATE, Decimal("10")),
            _entry("a", EligibilityGroup.NO_GATE, Decimal("10")),
            _entry("c", EligibilityGroup.NO_GATE, Decimal("10")),
            _entry("z", EligibilityGroup.NO_GATE, Decimal("20")),
        ]
        result = assess_liquidity(entries)

        assert result["z"].retail_rank == 1
        assert result["a"].retail_rank == 2
        assert result["b"].retail_rank == 3
        assert result["c"].retail_rank == 4
        assert len({result[s].retail_rank for s in ("z", "a", "b", "c")}) == 4

    def test_ranking_is_repeatable(self) -> None:
        entries = self._retail_fixture()
        assert assess_liquidity(entries) == assess_liquidity(entries)

    def test_retail_without_valid_score_is_unknown_and_not_default(self) -> None:
        entries = [
            _entry("NONE", EligibilityGroup.NO_GATE, None),
            _entry("ZERO", EligibilityGroup.NO_GATE, Decimal("0")),
            _entry("NAN", EligibilityGroup.NO_GATE, Decimal("NaN")),
            _entry("OK", EligibilityGroup.NO_GATE, Decimal("1")),
        ]
        result = assess_liquidity(entries)

        for symbol in ("NONE", "ZERO", "NAN"):
            assert result[symbol].retail_rank is None
            assert result[symbol].retail_grade == RETAIL_GRADE_UNKNOWN
            assert result[symbol].retail_reason == REASON_NO_SCORE
            assert result[symbol].default_selected is False
            assert result[symbol].legacy_tier == "UNKNOWN"
        assert result["OK"].retail_rank == 1
        assert result["OK"].default_selected is True

    def test_unknown_group_is_not_default_and_has_no_ranking(self) -> None:
        result = assess_liquidity(
            [_entry("ZZ", EligibilityGroup.UNKNOWN, Decimal("999"))]
        )
        item = result["ZZ"]
        assert item.public_group == "UNKNOWN"
        assert item.group_label == "数据不足"
        assert item.retail_rank is None
        assert item.retail_grade is None
        assert item.retail_reason == REASON_NO_MAPPING
        assert item.default_selected is False
        assert item.legacy_tier == "UNKNOWN"

    def test_legacy_tier_keeps_six_value_contract(self) -> None:
        result = assess_liquidity(self._retail_fixture())
        assert result["R44"].legacy_tier == "HIGH"
        assert result["R24"].legacy_tier == "MEDIUM"
        assert result["R04"].legacy_tier == "LOW"
        assert result["G500"].legacy_tier == "TIER_500K"
        assert result["G100"].legacy_tier == "TIER_100K"
