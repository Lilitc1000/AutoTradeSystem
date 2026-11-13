"""F80-B 统一行情读取：选源、同源完整性、合约/时效/账号隔离。

覆盖设计 F80-B1~B7：

- B1 LIVE EXECUTION 只选 CTP，即使 TQ 同时有效；
- B2 LIVE 无 CTP → ``quote_unavailable``，绝不回落 TQ；
- B3 SIM TQ 主源，TQ 滞后/缺失时整份快照切 CTP（不做字段级拼接）；
- B4 pre_settlement 同源，缺失为 ``None``（不用另一源补）；
- B5 盘口不跨源补齐；
- B6 合约不匹配 → ``CONTRACT_MISMATCH``；
- B7 过期不可执行、超前非法。

不依赖真实 Redis/CTP：``select_quote`` 是纯函数；Reader 用 FakeRedis 断言 key
维度（TQ=品种级、CTP=账号+合约级）与 Redis 故障的显式降级。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from futures_trading.trading.infrastructure.market_data import (
    QuoteCandidate,
    QuotePurpose,
    QuoteQuality,
    QuoteSnapshotReader,
    QuoteUnavailableReason,
    select_quote,
)

NOW = datetime(2026, 11, 13, 10, 0, 0)
PREFIX = "autotrade"
ACCOUNT = 331
OTHER_ACCOUNT = 332
CONTRACT = "rb2701"


# ---------------------------------------------------------------- payload 构造


def _ts(offset_seconds: float = 0.0) -> str:
    return (NOW + timedelta(seconds=offset_seconds)).isoformat()


def _book(levels: int, base: int) -> tuple[list[list[str]], list[list[str]]]:
    bids = [[str(base - index), str(index + 1)] for index in range(levels)]
    asks = [[str(base + index), str(index + 1)] for index in range(levels)]
    return bids, asks


def _tq_payload(
    *,
    last: str = "3000",
    pre_settlement: str | None = "2900",
    contract: str = "SHFE.rb2701",
    ts: str | None = None,
    levels: int = 5,
) -> dict[str, Any]:
    bids, asks = _book(levels, 3000)
    return {
        "symbol": "rb",
        "contract": contract,
        "source": "tq",
        "ts": ts or _ts(),
        "last": last,
        "pre_settlement": pre_settlement,
        "bids": bids,
        "asks": asks,
    }


def _ctp_payload(
    *,
    last: str = "4000",
    pre_settlement: str | None = "3900",
    contract: str = CONTRACT,
    account_id: int = ACCOUNT,
    ts: str | None = None,
    levels: int = 1,
) -> dict[str, Any]:
    bids, asks = _book(levels, 4000)
    return {
        "symbol": "rb",
        "contract": contract,
        "account_id": account_id,
        "source": "ctp",
        "ts": ts or _ts(),
        "last": last,
        "pre_settlement": pre_settlement,
        "bids": bids,
        "asks": asks,
    }


def _select(
    candidates: list[QuoteCandidate],
    *,
    environment: str = "LIVE",
    purpose: QuotePurpose = QuotePurpose.EXECUTION,
    account_id: int | None = ACCOUNT,
    requested_contract: str | None = CONTRACT,
) -> Any:
    return select_quote(
        candidates,
        environment=environment,
        purpose=purpose,
        symbol="rb",
        requested_contract=requested_contract,
        account_id=account_id,
        now=NOW,
    )


def _tq(payload: dict[str, Any] | None) -> QuoteCandidate:
    return QuoteCandidate(
        "tq",
        payload,
        None if payload is not None else QuoteUnavailableReason.TQ_NO_SNAPSHOT,
    )


def _ctp(payload: dict[str, Any] | None) -> QuoteCandidate:
    return QuoteCandidate(
        "ctp",
        payload,
        None if payload is not None else QuoteUnavailableReason.CTP_NO_TICK,
    )


# ---------------------------------------------------------------- Fake Redis


class _SyncRedis:
    def __init__(
        self,
        values: dict[str, Any] | None = None,
        *,
        error: Exception | None = None,
    ) -> None:
        self.values = dict(values or {})
        self.reads: list[str] = []
        self.error = error

    def get(self, key: str) -> Any:
        self.reads.append(key)
        if self.error is not None:
            raise self.error
        return self.values.get(key)


class _AsyncRedis:
    def __init__(self, values: dict[str, Any] | None = None) -> None:
        self.values = dict(values or {})
        self.reads: list[str] = []

    async def get(self, key: str) -> Any:
        self.reads.append(key)
        return self.values.get(key)


def _dumped(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False)


# ---------------------------------------------------------------- B1/B2 LIVE


def test_live_execution_selects_only_ctp_even_when_tq_is_valid() -> None:
    """F80-B1：LIVE 执行两源均有效时只选 CTP，价格/基准/盘口全 CTP。"""
    snapshot = _select([_tq(_tq_payload()), _ctp(_ctp_payload())])

    assert snapshot.source == "ctp"
    assert snapshot.quality is QuoteQuality.EXECUTABLE
    assert snapshot.last == Decimal("4000")
    assert snapshot.pre_settlement == Decimal("3900")
    assert snapshot.depth_levels == 1
    assert snapshot.bids[0][0] == Decimal("4000")
    payload = snapshot.to_payload()
    assert payload["source"] == "ctp"
    assert payload["last"] == "4000"
    assert payload["change_base_source"] == "ctp"


def test_live_execution_without_ctp_is_unavailable_and_never_uses_tq() -> None:
    """F80-B2：LIVE 无 CTP、TQ 有效 → 不可用且不返回 TQ 价。"""
    snapshot = _select([_tq(_tq_payload()), _ctp(None)])

    assert snapshot.available is False
    assert snapshot.executable is False
    assert snapshot.quality is QuoteQuality.UNAVAILABLE
    assert snapshot.reason is QuoteUnavailableReason.CTP_NO_TICK
    assert snapshot.source == "ctp"
    assert snapshot.last is None
    assert snapshot.pre_settlement is None


def test_live_execution_without_active_account_is_unavailable() -> None:
    """无 active 账号：执行用途直接 quote_unavailable（即便 TQ 有快照）。"""
    snapshot = _select([_tq(_tq_payload())], account_id=None)

    assert snapshot.quality is QuoteQuality.UNAVAILABLE
    assert snapshot.reason is QuoteUnavailableReason.NO_ACTIVE_ACCOUNT
    assert snapshot.last is None


# ---------------------------------------------------------------- B3 SIM


def test_sim_execution_prefers_fresh_tq() -> None:
    """F80-B3a：SIM 下 TQ 新鲜（<=5s）时以 TQ 为主源。"""
    snapshot = _select(
        [_tq(_tq_payload(ts=_ts(-2))), _ctp(_ctp_payload())],
        environment="SIM",
    )

    assert snapshot.source == "tq"
    assert snapshot.quality is QuoteQuality.SIM_EXECUTABLE
    assert snapshot.last == Decimal("3000")
    assert snapshot.depth_levels == 5


def test_sim_execution_switches_whole_snapshot_to_ctp_when_tq_lags() -> None:
    """F80-B3b：TQ 滞后 >5s 时整份快照切 CTP，不把 TQ 字段拼进来。"""
    snapshot = _select(
        [
            _tq(_tq_payload(last="3000", pre_settlement="2900", ts=_ts(-10))),
            _ctp(_ctp_payload(last="4000", pre_settlement="3900")),
        ],
        environment="SIM",
    )

    assert snapshot.source == "ctp"
    assert snapshot.last == Decimal("4000")
    assert snapshot.pre_settlement == Decimal("3900")
    assert snapshot.depth_levels == 1
    assert snapshot.bids == ((Decimal("4000"), Decimal("1")),)


def test_sim_execution_uses_ctp_when_tq_is_missing_or_stale() -> None:
    """F80-B3c：SIM TQ 缺失/过期时由 CTP 整体兜底。"""
    missing = _select([_tq(None), _ctp(_ctp_payload())], environment="SIM")
    assert missing.source == "ctp"
    assert missing.last == 4000

    stale = _select(
        [_tq(_tq_payload(ts=_ts(-130))), _ctp(_ctp_payload())],
        environment="SIM",
    )
    assert stale.source == "ctp"
    assert stale.last == 4000


# ---------------------------------------------------------------- B4/B5 同源


def test_pre_settlement_missing_is_not_backfilled_from_other_source() -> None:
    """F80-B4：CTP pre_settlement 缺失 → None，不取 TQ 的昨结算。"""
    snapshot = _select(
        [_tq(_tq_payload(pre_settlement="9999")), _ctp(_ctp_payload(pre_settlement=None))]
    )

    assert snapshot.source == "ctp"
    assert snapshot.pre_settlement is None
    payload = snapshot.to_payload()
    assert payload["change_base_source"] is None
    assert payload["change_unavailable_reason"] == "PRE_SETTLEMENT_MISSING"


def test_depth_is_not_filled_from_other_source() -> None:
    """F80-B5：CTP 只有 1 档时不得用 TQ 的 5 档补齐。"""
    snapshot = _select(
        [_tq(_tq_payload(levels=5)), _ctp(_ctp_payload(levels=1))]
    )

    assert snapshot.source == "ctp"
    assert snapshot.depth_levels == 1
    assert len(snapshot.bids) == 1
    assert len(snapshot.asks) == 1
    assert snapshot.to_payload()["bids"] == [["4000", "1"]]


# ---------------------------------------------------------------- B6 合约


def test_contract_mismatch_is_unavailable() -> None:
    """F80-B6：请求 rb2605、快照 rb2701 → CONTRACT_MISMATCH，无价格。"""
    snapshot = _select(
        [_ctp(_ctp_payload(contract="rb2701"))],
        requested_contract="rb2605",
    )

    assert snapshot.quality is QuoteQuality.UNAVAILABLE
    assert snapshot.reason is QuoteUnavailableReason.CONTRACT_MISMATCH
    assert snapshot.last is None


def test_contract_mismatch_is_reported_in_sim_before_switching() -> None:
    """SIM 两源都不匹配时同样不可用，不得返回任一源的价格。"""
    snapshot = _select(
        [
            _tq(_tq_payload(contract="SHFE.rb2701")),
            _ctp(_ctp_payload(contract="rb2701")),
        ],
        environment="SIM",
        requested_contract="rb2605",
    )

    assert snapshot.available is False
    assert snapshot.last is None


# ---------------------------------------------------------------- B7 时效


def test_stale_execution_quote_is_unavailable_with_stale_reason() -> None:
    """F80-B7a：LIVE CTP 快照 121s 前 → 不可执行，原因为 CTP_STALE。"""
    snapshot = _select([_ctp(_ctp_payload(ts=_ts(-121)))])

    assert snapshot.available is False
    assert snapshot.executable is False
    assert snapshot.reason is QuoteUnavailableReason.CTP_STALE
    assert snapshot.last is None


def test_stale_tq_in_sim_without_ctp_is_unavailable() -> None:
    """F80-B7a：SIM 只有过期 TQ → 不可执行（TQ_STALE），不按旧价成交。"""
    snapshot = _select(
        [_tq(_tq_payload(ts=_ts(-121))), _ctp(None)],
        environment="SIM",
    )

    assert snapshot.available is False
    assert snapshot.reason is QuoteUnavailableReason.TQ_STALE
    assert snapshot.last is None


def test_future_timestamp_is_invalid() -> None:
    """F80-B7b：行情时间超前 now 6s（超过 5s 容差）→ 非法快照。"""
    snapshot = _select([_ctp(_ctp_payload(ts=_ts(6)))])

    assert snapshot.quality is QuoteQuality.UNAVAILABLE
    assert snapshot.reason is QuoteUnavailableReason.INVALID_PAYLOAD
    assert snapshot.last is None


# ---------------------------------------------------------------- 账号隔离


def test_ctp_snapshot_from_other_account_is_rejected() -> None:
    """INV-80-2：请求 331，payload account_id=332 → 非法，不返回价格。"""
    snapshot = _select([_ctp(_ctp_payload(account_id=OTHER_ACCOUNT))])

    assert snapshot.available is False
    assert snapshot.reason is QuoteUnavailableReason.INVALID_PAYLOAD
    assert snapshot.last is None
    assert snapshot.account_id == ACCOUNT


# ---------------------------------------------------------------- 展示兜底


def test_live_display_without_account_marks_tq_research_only() -> None:
    """LIVE 无 active 账号的展示只用 TQ，质量降为 research_only。"""
    snapshot = _select(
        [_tq(_tq_payload())],
        purpose=QuotePurpose.DISPLAY,
        account_id=None,
    )

    assert snapshot.source == "tq"
    assert snapshot.quality is QuoteQuality.RESEARCH_ONLY
    assert snapshot.available is True
    assert snapshot.last == Decimal("3000")
    assert snapshot.reason is QuoteUnavailableReason.NO_ACTIVE_ACCOUNT


def test_live_display_with_account_uses_ctp() -> None:
    """有 active 账号的展示仍只读该账号 CTP，TQ 不参与。"""
    snapshot = _select(
        [_tq(_tq_payload()), _ctp(_ctp_payload())],
        purpose=QuotePurpose.DISPLAY,
    )

    assert snapshot.source == "ctp"
    assert snapshot.quality is QuoteQuality.DISPLAY_ONLY
    assert snapshot.last == Decimal("4000")


# ---------------------------------------------------------------- Reader key 维度


def test_reader_live_reads_only_account_ctp_key() -> None:
    """Reader LIVE 执行只读本账号 CTP key，不读 TQ 品种 key。"""
    redis = _SyncRedis(
        {
            f"{PREFIX}:md:last:rb": _dumped(_tq_payload()),
            f"{PREFIX}:md:ctp:last:{ACCOUNT}:{CONTRACT}": _dumped(_ctp_payload()),
        }
    )
    reader = QuoteSnapshotReader(prefix=PREFIX, sync_client=redis)

    snapshot = reader.read_sync(
        environment="LIVE",
        account_id=ACCOUNT,
        symbol="rb",
        contract=CONTRACT,
        now=NOW,
    )

    assert snapshot.source == "ctp"
    assert snapshot.last == Decimal("4000")
    assert redis.reads == [f"{PREFIX}:md:ctp:last:{ACCOUNT}:{CONTRACT}"]


def test_reader_does_not_read_other_account_ctp_key() -> None:
    """账号隔离：只有 332 的快照时，331 读取必须不可用。"""
    redis = _SyncRedis(
        {f"{PREFIX}:md:ctp:last:{OTHER_ACCOUNT}:{CONTRACT}": _dumped(_ctp_payload(account_id=OTHER_ACCOUNT))}
    )
    reader = QuoteSnapshotReader(prefix=PREFIX, sync_client=redis)

    snapshot = reader.read_sync(
        environment="LIVE",
        account_id=ACCOUNT,
        symbol="rb",
        contract=CONTRACT,
        now=NOW,
    )

    assert snapshot.available is False
    assert snapshot.reason is QuoteUnavailableReason.CTP_NO_TICK
    assert snapshot.last is None
    assert redis.reads == [f"{PREFIX}:md:ctp:last:{ACCOUNT}:{CONTRACT}"]


def test_reader_sim_reads_tq_symbol_key_and_falls_back_to_ctp() -> None:
    """SIM Reader 先读 TQ 品种 key；TQ 缺失时再读本账号 CTP key。"""
    tq_redis = _SyncRedis({f"{PREFIX}:md:last:rb": _dumped(_tq_payload())})
    reader = QuoteSnapshotReader(prefix=PREFIX, sync_client=tq_redis)
    snapshot = reader.read_sync(
        environment="SIM", account_id=ACCOUNT, symbol="rb", contract=CONTRACT, now=NOW
    )
    assert snapshot.source == "tq"
    assert snapshot.last == Decimal("3000")

    ctp_redis = _SyncRedis(
        {f"{PREFIX}:md:ctp:last:{ACCOUNT}:{CONTRACT}": _dumped(_ctp_payload())}
    )
    reader = QuoteSnapshotReader(prefix=PREFIX, sync_client=ctp_redis)
    fallback = reader.read_sync(
        environment="SIM", account_id=ACCOUNT, symbol="rb", contract=CONTRACT, now=NOW
    )
    assert fallback.source == "ctp"
    assert fallback.last == 4000
    assert ctp_redis.reads == [
        f"{PREFIX}:md:last:rb",
        f"{PREFIX}:md:ctp:last:{ACCOUNT}:{CONTRACT}",
    ]


async def test_reader_async_reads_same_keys_and_sources() -> None:
    """异步 API 与同步执行共用同一选源规则与 key 维度。"""
    redis = _AsyncRedis(
        {
            f"{PREFIX}:md:last:rb": _dumped(_tq_payload()),
            f"{PREFIX}:md:ctp:last:{ACCOUNT}:{CONTRACT}": _dumped(_ctp_payload()),
        }
    )
    reader = QuoteSnapshotReader(prefix=PREFIX, async_client=redis)

    live = await reader.read_async(
        environment="LIVE",
        account_id=ACCOUNT,
        symbol="rb",
        contract=CONTRACT,
        now=NOW,
    )
    assert live.source == "ctp"
    assert live.last == 4000

    sim = await reader.read_async(
        environment="SIM",
        account_id=ACCOUNT,
        symbol="rb",
        contract=CONTRACT,
        now=NOW,
    )
    assert sim.source == "tq"
    assert sim.last == 3000
    assert redis.reads == [
        f"{PREFIX}:md:ctp:last:{ACCOUNT}:{CONTRACT}",
        f"{PREFIX}:md:last:rb",
        f"{PREFIX}:md:ctp:last:{ACCOUNT}:{CONTRACT}",
    ]


def test_reader_redis_failure_is_explicitly_unavailable() -> None:
    """Redis 读取异常 → REDIS_UNAVAILABLE，不静默返回空价格之外的任何源。"""
    redis = _SyncRedis(error=RuntimeError("redis down"))
    reader = QuoteSnapshotReader(prefix=PREFIX, sync_client=redis)

    snapshot = reader.read_sync(
        environment="LIVE",
        account_id=ACCOUNT,
        symbol="rb",
        contract=CONTRACT,
        now=NOW,
    )

    assert snapshot.available is False
    assert snapshot.reason is QuoteUnavailableReason.REDIS_UNAVAILABLE
    assert snapshot.last is None
