"""canonical bar 仲裁（CTP-B）：单源、宽限、优先级、迟到、账号/合约门禁。

覆盖永久口径 ``docs/features/system-trading.md``「CTP bar / 策略选源 / 保护单回退」的验收点
（真实环境待办见 ``docs/backlog.md`` §1.4.1）：
- 宽限内 CTP final 优先（TQ 候选不提前发布）；
- CTP 未到 → 宽限到期回退 TQ final；
- 同 ts 已 canonical 后迟到源不回改，发 BAR_LATE_SOURCE_DROPPED；
- partial/provisional/final!=true 不参与仲裁（只留源频道）；
- 非引用/非主力合约、非法 account_id 拒绝（fail-closed）；
- 多账号同 ts 首到者胜，不跨账号拼接。
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

import pytest

from futures_trading.common.market_data_dto import Bar
from futures_trading.trading.infrastructure.market_data.bar_canonical_arbiter import (
    BAR_CANONICAL_REJECTED,
    BAR_FINAL_CONFLICT,
    BAR_LATE_SOURCE_DROPPED,
    CanonicalBarArbiter,
)

# 2026-11-10（周二）rb 日盘；1m 桶 09:01 的真实收盘是 09:02。
TS = "2026-11-10T09:01:00"
CLOSE_AT = datetime(2026, 11, 10, 9, 2, 0)
DEADLINE = CLOSE_AT + timedelta(seconds=5)


def _payload(
    *,
    source: str = "tq",
    account_id: Any = None,
    contract: str = "rb2701",
    ts: str = TS,
    close: str = "3500",
    interval_minutes: int = 1,
    final: Any = True,
    partial: bool = False,
    provisional: bool = False,
    canonical_eligible: bool | None = True,
    environment: str | None = "LIVE",
    simulated: bool = False,
    ctp_profile: str = "STANDARD",
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "symbol": "rb",
        "contract": contract,
        "interval_minutes": interval_minutes,
        "ts": ts,
        "open": "3498",
        "high": "3502",
        "low": "3495",
        "close": close,
        "volume": "10",
        "open_interest": "500",
        "source": source,
        "final": final,
        "provisional": provisional,
        "partial": partial,
        "simulated": simulated,
        "ctp_profile": ctp_profile,
    }
    if account_id is not None:
        payload["account_id"] = account_id
    if canonical_eligible is not None:
        payload["canonical_eligible"] = canonical_eligible
    if environment is not None:
        payload["environment"] = environment
    return payload


def _arbiter(
    *,
    grace_seconds: float = 5.0,
    eligible: Callable[[str, str, int], bool] | None = None,
) -> tuple[CanonicalBarArbiter, list[tuple[str, dict[str, Any]]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    arbiter = CanonicalBarArbiter(
        grace_seconds=grace_seconds,
        eligible=eligible,
        emit=lambda channel, payload: events.append((channel, payload)),
    )
    return arbiter, events


class TestCanonicalPriority:
    def test_ctp_final_wins_immediately(self) -> None:
        """CTP final 到达即决策，不等待 TQ（CTP 优先）。"""
        arbiter, _events = _arbiter()
        out = arbiter.on_ctp_bar(_payload(source="ctp", account_id=7), now=CLOSE_AT)
        assert [item.source for item in out] == ["ctp"]
        assert out[0].account_id == 7
        assert out[0].bar.symbol == "rb"
        assert out[0].payload["source"] == "ctp"
        assert arbiter.finalized_count() == 1

    def test_tq_waits_for_grace_then_falls_back(self) -> None:
        """TQ final 先到不立即发布；宽限到期无 CTP 才回退 TQ。"""
        arbiter, _events = _arbiter()
        payload = _payload(source="tq")
        assert arbiter.on_tq_final(payload, now=CLOSE_AT) == []
        assert arbiter.flush_due(now=DEADLINE - timedelta(seconds=1)) == []

        out = arbiter.flush_due(now=DEADLINE)
        assert [item.source for item in out] == ["tq"]
        assert out[0].account_id is None

    def test_ctp_within_grace_beats_pending_tq(self) -> None:
        """宽限内 CTP 到达 → 选 CTP；值不同记 final_conflict（保留首个）。"""
        arbiter, events = _arbiter()
        assert arbiter.on_tq_final(_payload(source="tq", close="3500"), now=CLOSE_AT) == []
        out = arbiter.on_ctp_bar(
            _payload(source="ctp", account_id=3, close="3501"),
            now=CLOSE_AT + timedelta(seconds=2),
        )
        assert [item.source for item in out] == ["ctp"]
        assert any(channel == BAR_FINAL_CONFLICT for channel, _ in events)
        # 已决出的 TQ 候选被清除，过期 flush 不再发 TQ
        assert arbiter.flush_due(now=DEADLINE + timedelta(seconds=30)) == []

    def test_late_tq_after_ctp_is_dropped(self) -> None:
        """CTP 已 canonical，TQ final 迟到：不回改、不双发，只记迟到事件。"""
        arbiter, events = _arbiter()
        assert arbiter.on_ctp_bar(_payload(source="ctp", account_id=3), now=CLOSE_AT)
        out = arbiter.on_tq_final(
            _payload(source="tq", close="3599"), now=DEADLINE + timedelta(seconds=1)
        )
        assert out == []
        assert events[0][0] == BAR_LATE_SOURCE_DROPPED
        assert events[0][1]["kept_source"] == "ctp"
        assert events[0][1]["late_source"] == "tq"
        assert arbiter.finalized_count() == 1

    def test_late_ctp_after_tq_is_dropped(self) -> None:
        """TQ 已在宽限后发布，CTP 迟到：保持 TQ 单源，不发第二次 canonical。"""
        arbiter, events = _arbiter()
        arbiter.on_tq_final(_payload(source="tq"), now=CLOSE_AT)
        assert [item.source for item in arbiter.flush_due(now=DEADLINE)] == ["tq"]
        out = arbiter.on_ctp_bar(
            _payload(source="ctp", account_id=9), now=DEADLINE + timedelta(seconds=2)
        )
        assert out == []
        assert any(channel == BAR_LATE_SOURCE_DROPPED for channel, _ in events)

    def test_same_final_is_not_published_twice(self) -> None:
        """同 ts 同源同值重复到达（重放/override）：静默，不双发、不刷事件。"""
        arbiter, events = _arbiter()
        assert arbiter.on_ctp_bar(_payload(source="ctp", account_id=1), now=CLOSE_AT)
        before = len(events)
        assert (
            arbiter.on_ctp_bar(
                _payload(source="ctp", account_id=1), now=CLOSE_AT + timedelta(seconds=1)
            )
            == []
        )
        assert len(events) == before


class TestNonFinal:
    def test_partial_or_provisional_ctp_never_enters_canonical(self) -> None:
        arbiter, _events = _arbiter()
        for payload in (
            _payload(source="ctp", account_id=1, partial=True, final=False),
            _payload(source="ctp", account_id=1, provisional=True),
            _payload(source="ctp", account_id=1, final=None),
        ):
            assert arbiter.on_ctp_bar(payload, now=CLOSE_AT) == []
        assert arbiter.finalized_count() == 0
        assert arbiter.pending_count() == 0

    def test_partial_ctp_does_not_block_tq_fallback(self) -> None:
        """CTP 只有 partial 时，TQ final 仍按宽限回退（partial 不算候选）。"""
        arbiter, _events = _arbiter()
        arbiter.on_ctp_bar(
            _payload(source="ctp", account_id=1, partial=True, final=False), now=CLOSE_AT
        )
        arbiter.on_tq_final(_payload(source="tq"), now=CLOSE_AT)
        out = arbiter.flush_due(now=DEADLINE)
        assert [item.source for item in out] == ["tq"]


class TestEligibility:
    def test_non_referenced_contract_is_rejected(self) -> None:
        """非主力/非引用合约 → canonical_eligible=false 拒绝并记事件。"""
        arbiter, events = _arbiter(eligible=lambda _symbol, _contract, _account: False)
        out = arbiter.on_ctp_bar(
            _payload(source="ctp", account_id=1, contract="rb2601"), now=CLOSE_AT
        )
        assert out == []
        assert events[-1][0] == BAR_CANONICAL_REJECTED
        assert events[-1][1]["reason"] == "contract_not_referenced"

    def test_payload_canonical_eligible_false_is_rejected(self) -> None:
        arbiter, events = _arbiter()
        out = arbiter.on_ctp_bar(
            _payload(source="ctp", account_id=1, canonical_eligible=False), now=CLOSE_AT
        )
        assert out == []
        assert events[-1][1]["reason"] == "canonical_eligible_false"

    def test_missing_canonical_eligible_is_rejected(self) -> None:
        """缺字段不再按旧行为放行（fail-closed，防旧版/伪造 payload）。"""
        arbiter, events = _arbiter()
        out = arbiter.on_ctp_bar(
            _payload(source="ctp", account_id=1, canonical_eligible=None), now=CLOSE_AT
        )
        assert out == []
        assert events[-1][1]["reason"] == "canonical_eligible_invalid"

    @pytest.mark.parametrize(("environment", "simulated"), [("SIM", True), ("UNKNOWN", False), (None, False)])
    def test_non_live_ctp_is_rejected(
        self, environment: str | None, simulated: bool
    ) -> None:
        """SIM/UNKNOWN/缺失环境一律不能成为生产 canonical。"""
        arbiter, events = _arbiter()
        out = arbiter.on_ctp_bar(
            _payload(
                source="ctp",
                account_id=331,
                environment=environment,
                simulated=simulated,
            ),
            now=CLOSE_AT,
        )
        assert out == []
        assert arbiter.finalized_count() == 0
        expected = "simulated_not_canonical" if simulated else "environment_not_live"
        assert events[-1][0] == BAR_CANONICAL_REJECTED
        assert events[-1][1]["reason"] == expected

    def test_sim_cannot_bypass_gate_by_self_reporting_eligible(self) -> None:
        """自报 canonical_eligible=true 也必须以 simulated/environment 为准。"""
        arbiter, events = _arbiter()
        out = arbiter.on_ctp_bar(
            _payload(
                source="ctp",
                account_id=331,
                environment="SIM",
                simulated=True,
                canonical_eligible=True,
                ctp_profile="SIMNOW_7X24",
            ),
            now=CLOSE_AT,
        )
        assert out == []
        assert events[-1][1]["reason"] == "simulated_not_canonical"

    def test_sim_rejection_does_not_block_tq_fallback(self) -> None:
        """SIM CTP 被拒不会清掉 TQ 宽限：TQ final 仍按时回退并成为 canonical。"""
        arbiter, events = _arbiter()
        assert (
            arbiter.on_ctp_bar(
                _payload(
                    source="ctp",
                    account_id=331,
                    environment="SIM",
                    simulated=True,
                    canonical_eligible=False,
                ),
                now=CLOSE_AT,
            )
            == []
        )
        assert arbiter.on_tq_final(_payload(source="tq"), now=CLOSE_AT) == []
        out = arbiter.flush_due(now=DEADLINE)
        assert [item.source for item in out] == ["tq"]
        assert [item.account_id for item in out] == [None]
        assert any(channel == BAR_CANONICAL_REJECTED for channel, _ in events)

    def test_sim_account_cannot_win_canonical_against_live(self) -> None:
        """同 ts 先到 SIM 被拒，LIVE 账号随后仍可成为 canonical（账号隔离）。"""
        arbiter, events = _arbiter()
        sim = arbiter.on_ctp_bar(
            _payload(source="ctp", account_id=331, simulated=True, canonical_eligible=False),
            now=CLOSE_AT,
        )
        live = arbiter.on_ctp_bar(
            _payload(source="ctp", account_id=318, environment="LIVE"), now=CLOSE_AT
        )
        assert sim == []
        assert [item.account_id for item in live] == [318]
        assert any(channel == BAR_CANONICAL_REJECTED for channel, _ in events)

    def test_live_payload_keeps_profile_and_environment(self) -> None:
        """LIVE 通过时 profile/environment/simulated 原样透传给下游/落盘。"""
        arbiter, _events = _arbiter()
        out = arbiter.on_ctp_bar(
            _payload(
                source="ctp",
                account_id=318,
                environment="LIVE",
                simulated=False,
                ctp_profile="SIMNOW_7X24",
            ),
            now=CLOSE_AT,
        )
        assert [item.source for item in out] == ["ctp"]
        payload = out[0].payload
        assert payload["environment"] == "LIVE"
        assert payload["simulated"] is False
        assert payload["ctp_profile"] == "SIMNOW_7X24"

    def test_invalid_account_id_is_rejected(self) -> None:
        arbiter, events = _arbiter()
        for account in (None, 0, -1, "7"):
            out = arbiter.on_ctp_bar(_payload(source="ctp", account_id=account), now=CLOSE_AT)
            assert out == []
        assert all(channel == BAR_CANONICAL_REJECTED for channel, _ in events)
        assert {payload["reason"] for _, payload in events} == {"account_id_invalid"}

    def test_multiple_accounts_first_wins_without_mixing(self) -> None:
        """多账号同 ts：首到账号成为 canonical，第二个只记迟到事件。"""
        arbiter, events = _arbiter()
        first = arbiter.on_ctp_bar(_payload(source="ctp", account_id=1), now=CLOSE_AT)
        second = arbiter.on_ctp_bar(
            _payload(source="ctp", account_id=2, close="3600"),
            now=CLOSE_AT + timedelta(seconds=1),
        )
        assert [item.account_id for item in first] == [1]
        assert second == []
        assert events[0][1]["kept_account_id"] == 1
        assert events[0][1]["late_account_id"] == 2


class TestPayload:
    def test_canonical_bar_keeps_source_contract_and_final(self) -> None:
        arbiter, _events = _arbiter()
        out = arbiter.on_ctp_bar(
            _payload(source="ctp", account_id=5, contract="rb2701"), now=CLOSE_AT
        )
        bar = out[0].bar
        assert isinstance(bar, Bar)
        assert bar.contract == "rb2701"
        assert bar.final is True
        assert bar.partial is False
        assert bar.ts == datetime(2026, 11, 10, 9, 1)

    def test_bad_payload_is_ignored(self) -> None:
        arbiter, _events = _arbiter()
        assert arbiter.on_tq_final({"symbol": "rb"}, now=CLOSE_AT) == []
        assert arbiter.on_ctp_bar({"source": "ctp"}, now=CLOSE_AT) == []


class TestTimezone:
    """CTP-B：统一 naive 北京时间；带偏移 ts fail-closed 且只发一次事件。"""

    @pytest.mark.parametrize(
        "ts", ["2026-11-10T09:01:00+08:00", "2026-11-10T01:01:00Z"]
    )
    def test_tz_aware_tq_is_rejected_once(self, ts: str) -> None:
        arbiter, events = _arbiter()
        out = arbiter.on_tq_final(_payload(source="tq", ts=ts), now=CLOSE_AT)
        assert out == []
        assert arbiter.pending_count() == 0
        assert arbiter.finalized_count() == 0
        assert len(events) == 1
        assert events[0][0] == BAR_CANONICAL_REJECTED
        assert events[0][1]["reason"] == "tz_aware_ts"
        assert events[0][1]["source"] == "tq"

    def test_tz_aware_ctp_is_rejected_once(self) -> None:
        arbiter, events = _arbiter()
        out = arbiter.on_ctp_bar(
            _payload(
                source="ctp",
                account_id=7,
                ts="2026-11-10T09:01:00+08:00",
            ),
            now=CLOSE_AT,
        )
        assert out == []
        assert arbiter.pending_count() == 0
        assert len(events) == 1
        assert events[0][0] == BAR_CANONICAL_REJECTED
        assert events[0][1]["reason"] == "tz_aware_ts"

    def test_naive_beijing_ts_still_publishes(self) -> None:
        arbiter, _events = _arbiter()
        out = arbiter.on_ctp_bar(_payload(source="ctp", account_id=1), now=CLOSE_AT)
        assert [item.source for item in out] == ["ctp"]
        assert out[0].bar.ts.tzinfo is None


@pytest.mark.parametrize(
    ("interval_minutes", "ts", "close_at"),
    [
        (5, "2026-11-10T09:00:00", datetime(2026, 11, 10, 9, 5)),
        (60, "2026-11-10T10:00:00", datetime(2026, 11, 10, 11, 0)),
    ],
)
def test_grace_starts_from_real_session_close(
    interval_minutes: int, ts: str, close_at: datetime
) -> None:
    """宽限从桶的真实收盘起算（含小节休息），不是 ts+周期。"""
    arbiter, _events = _arbiter()
    payload = _payload(source="tq", ts=ts, interval_minutes=interval_minutes)
    assert arbiter.on_tq_final(payload, now=close_at) == []
    assert arbiter.flush_due(now=close_at + timedelta(seconds=4)) == []
    out = arbiter.flush_due(now=close_at + timedelta(seconds=5))
    assert [item.source for item in out] == ["tq"]


def test_sim_output_is_empty_so_canonical_never_reaches_parquet(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SIM 候选被拒 → 仲裁无 canonical 输出 → tq_stream 不排队/不落盘。"""
    from futures_trading.trading.infrastructure.market_data import parquet_store

    monkeypatch.setattr(parquet_store, "DATA_ROOT", tmp_path)
    arbiter, _events = _arbiter()

    sim_items = arbiter.on_ctp_bar(
        _payload(
            source="ctp",
            account_id=331,
            environment="SIM",
            simulated=True,
            canonical_eligible=False,
        ),
        now=CLOSE_AT,
    )
    assert sim_items == []
    for item in sim_items:  # 与 tq_stream._emit_canonical 的落盘条件一致
        parquet_store.append_bars(
            [item.bar], item.bar.symbol, item.interval, source=item.source
        )
    assert not list(tmp_path.rglob("*.parquet"))

    live_items = arbiter.on_ctp_bar(
        _payload(source="ctp", account_id=318, ts="2026-11-10T09:02:00"),
        now=CLOSE_AT + timedelta(minutes=1),
    )
    assert [item.source for item in live_items] == ["ctp"]
    for item in live_items:
        parquet_store.append_bars(
            [item.bar], item.bar.symbol, item.interval, source=item.source
        )
    written = tmp_path / "bars" / "1m" / "rb.parquet"
    assert written.exists()
