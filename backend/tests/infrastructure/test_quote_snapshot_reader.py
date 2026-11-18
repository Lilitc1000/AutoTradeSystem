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
    now: datetime = NOW,
) -> Any:
    return select_quote(
        candidates,
        environment=environment,
        purpose=purpose,
        symbol="rb",
        requested_contract=requested_contract,
        account_id=account_id,
        now=now,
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


# ---------------------------------------------------------------- 收盘 CLOSED


CLOSED_NOW = datetime(2026, 11, 13, 15, 30, 0)
CLOSE_TS = datetime(2026, 11, 13, 14, 59, 0).isoformat()


def test_live_closed_uses_last_ctp_snapshot_without_stale_or_unavailable() -> None:
    """收盘后：最后 CTP 快照 quality=closed、可展示、不可执行，保留昨结算。"""
    snapshot = _select(
        [_ctp(_ctp_payload(ts=CLOSE_TS))],
        purpose=QuotePurpose.DISPLAY,
        now=CLOSED_NOW,
    )

    assert snapshot.source == "ctp"
    assert snapshot.quality is QuoteQuality.CLOSED
    assert snapshot.available is True
    assert snapshot.executable is False
    assert snapshot.reason is None
    assert snapshot.last == Decimal("4000")
    assert snapshot.pre_settlement == Decimal("3900")
    payload = snapshot.to_payload()
    assert payload["quality"] == "closed"
    assert payload["available"] is True
    assert payload["executable"] is False
    assert payload["live"] is False
    assert payload["change_base_source"] == "ctp"


def test_sim_closed_prefers_the_freshest_last_snapshot() -> None:
    """SIM 收盘后两源都只剩 close 快照：取时间最新的一份，不被 5s 滞后规则误切。"""
    snapshot = _select(
        [
            _tq(_tq_payload(ts=CLOSE_TS)),
            _ctp(_ctp_payload(ts="2026-11-13T14:58:00")),
        ],
        environment="SIM",
        purpose=QuotePurpose.DISPLAY,
        now=CLOSED_NOW,
    )

    assert snapshot.source == "tq"
    assert snapshot.quality is QuoteQuality.CLOSED
    assert snapshot.executable is False
    assert snapshot.last == Decimal("3000")


def test_sim_closed_falls_back_to_fresher_ctp_close_snapshot() -> None:
    """TQ 收盘快照更旧时，SIM 展示较新的 CTP 收盘快照。"""
    snapshot = _select(
        [
            _tq(_tq_payload(ts="2026-11-13T14:57:00")),
            _ctp(_ctp_payload(ts=CLOSE_TS)),
        ],
        environment="SIM",
        purpose=QuotePurpose.DISPLAY,
        now=CLOSED_NOW,
    )

    assert snapshot.source == "ctp"
    assert snapshot.quality is QuoteQuality.CLOSED
    assert snapshot.last == Decimal("4000")


def test_closed_without_pre_settlement_stays_available() -> None:
    """收盘快照缺昨结算：仍可展示 last，但不可计算涨跌幅（不回落其它基准）。"""
    snapshot = _select(
        [_ctp(_ctp_payload(pre_settlement=None, ts=CLOSE_TS))],
        purpose=QuotePurpose.DISPLAY,
        now=CLOSED_NOW,
    )

    assert snapshot.quality is QuoteQuality.CLOSED
    assert snapshot.available is True
    payload = snapshot.to_payload()
    assert payload["pre_settlement"] is None
    assert payload["change_base_source"] is None
    assert payload["change_unavailable_reason"] == "PRE_SETTLEMENT_MISSING"


def test_intraday_timeout_is_still_stale_not_closed() -> None:
    """盘中无新 tick 仍是 stale，不得因收盘规则把停更误判为 closed。"""
    snapshot = _select(
        [_ctp(_ctp_payload(ts=_ts(-61)))],
        purpose=QuotePurpose.DISPLAY,
    )

    assert snapshot.quality is QuoteQuality.STALE
    assert snapshot.quality is not QuoteQuality.CLOSED


def test_live_display_without_account_keeps_closed_quality() -> None:
    """LIVE 无 active 账号的 TQ 收盘快照：保留 closed（不可执行），不退成研究态。"""
    snapshot = _select(
        [_tq(_tq_payload(ts=CLOSE_TS))],
        purpose=QuotePurpose.DISPLAY,
        account_id=None,
        now=CLOSED_NOW,
    )

    assert snapshot.source == "tq"
    assert snapshot.quality is QuoteQuality.CLOSED
    assert snapshot.available is True
    assert snapshot.executable is False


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


def test_reader_sync_returns_closed_from_retained_last_snapshot() -> None:
    """收盘后 md:last 仍保留最后 tick：reader 直接判 closed，不需要第二条 key。"""
    redis = _SyncRedis(
        {f"{PREFIX}:md:last:rb": _dumped(_tq_payload(ts=CLOSE_TS))}
    )
    reader = QuoteSnapshotReader(prefix=PREFIX, sync_client=redis)

    snapshot = reader.read_sync(
        environment="SIM",
        account_id=ACCOUNT,
        symbol="rb",
        contract=CONTRACT,
        purpose=QuotePurpose.DISPLAY,
        now=CLOSED_NOW,
    )

    assert snapshot.quality is QuoteQuality.CLOSED
    assert snapshot.available is True
    assert snapshot.executable is False
    assert snapshot.last == Decimal("3000")
    assert snapshot.pre_settlement == Decimal("2900")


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


# ---------------------------------------------------------------- 无夜盘品种收盘 + 主力合约


NO_NIGHT_NOW = datetime(2026, 11, 16, 22, 0, 0)
NO_NIGHT_CLOSE_TS = datetime(2026, 11, 16, 14, 59, 59, 997000).isoformat()


def _no_night_payload(*, contract: str = "CZCE.CJ701", pre_settlement: str | None = "6455") -> dict[str, Any]:
    return {
        "symbol": "CJ",
        "contract": contract,
        "source": "tq",
        "ts": NO_NIGHT_CLOSE_TS,
        "last": "6175",
        "pre_settlement": pre_settlement,
        "bids": [["6170", "8"]],
        "asks": [["6175", "91"]],
    }


def test_no_night_symbol_closed_keeps_price_and_pre_settlement() -> None:
    """无夜盘品种（CJ）夜盘时段读最后 TQ 快照：quality=closed，保留价格/昨结算。"""
    snapshot = select_quote(
        [QuoteCandidate("tq", _no_night_payload())],
        environment="SIM",
        purpose=QuotePurpose.DISPLAY,
        symbol="CJ",
        requested_contract="CJ701",
        account_id=ACCOUNT,
        now=NO_NIGHT_NOW,
    )

    assert snapshot.source == "tq"
    assert snapshot.contract == "CJ701"
    assert snapshot.quality is QuoteQuality.CLOSED
    assert snapshot.available is True
    assert snapshot.executable is False
    assert snapshot.last == Decimal("6175")
    assert snapshot.pre_settlement == Decimal("6455")


def test_gfex_lc_night_quote_is_closed_not_stale() -> None:
    """广期所碳酸锂无夜盘：21:00 后读到 14:59 最后 TQ 快照 → closed（不可执行）。

    交易所公告（2026-11 核对）只有日盘 09:00-10:15 / 10:30-11:30 / 13:30-15:00，
    因此夜盘 TQ 停更不是缺行情，也不能判成 stale（stale 只用于盘中异常）。
    """
    payload = _no_night_payload(contract="GFEX.lc2701")
    payload["symbol"] = "lc"
    snapshot = select_quote(
        [QuoteCandidate("tq", payload)],
        environment="SIM",
        purpose=QuotePurpose.DISPLAY,
        symbol="lc",
        requested_contract="lc2701",
        account_id=ACCOUNT,
        now=NO_NIGHT_NOW,
    )

    assert snapshot.source == "tq"
    assert snapshot.contract == "lc2701"
    assert snapshot.quality is QuoteQuality.CLOSED
    assert snapshot.available is True
    assert snapshot.executable is False
    assert snapshot.last == Decimal("6175")


def test_closed_requires_contract_match_not_placeholder() -> None:
    """contract 请求错误（CJ9999 占位）→ CONTRACT_MISMATCH，不会误判 closed。"""
    snapshot = select_quote(
        [QuoteCandidate("tq", _no_night_payload())],
        environment="SIM",
        purpose=QuotePurpose.DISPLAY,
        symbol="CJ",
        requested_contract="CJ9999",
        account_id=ACCOUNT,
        now=NO_NIGHT_NOW,
    )

    assert snapshot.available is False
    assert snapshot.reason is QuoteUnavailableReason.CONTRACT_MISMATCH
    assert snapshot.last is None


def test_read_tq_contract_sync_returns_normalized_contract() -> None:
    """主力解析只读 TQ 品种 key，返回去交易所前缀的合约（不受收盘时效影响）。"""
    redis = _SyncRedis({f"{PREFIX}:md:last:CJ": _dumped(_no_night_payload())})
    reader = QuoteSnapshotReader(prefix=PREFIX, sync_client=redis)

    assert reader.read_tq_contract_sync("CJ") == "CJ701"
    assert redis.reads == [f"{PREFIX}:md:last:CJ"]


def test_read_tq_contract_sync_accepts_underlying_symbol_field() -> None:
    """TQ 快照若只带 underlying_symbol 字段，同样可解析。"""
    payload = _no_night_payload()
    payload.pop("contract")
    payload["underlying_symbol"] = "CZCE.CJ701"
    redis = _SyncRedis({f"{PREFIX}:md:last:CJ": _dumped(payload)})
    reader = QuoteSnapshotReader(prefix=PREFIX, sync_client=redis)

    assert reader.read_tq_contract_sync("CJ") == "CJ701"


def test_read_tq_contract_sync_rejects_non_tq_or_missing_contract() -> None:
    ctp_like = _no_night_payload()
    ctp_like["source"] = "ctp"
    no_contract = _no_night_payload()
    no_contract.pop("contract")
    redis = _SyncRedis(
        {
            f"{PREFIX}:md:last:CJ": _dumped(ctp_like),
            f"{PREFIX}:md:last:AP": _dumped(no_contract),
            f"{PREFIX}:md:last:jd": "not-json",
        }
    )
    reader = QuoteSnapshotReader(prefix=PREFIX, sync_client=redis)

    assert reader.read_tq_contract_sync("CJ") is None
    assert reader.read_tq_contract_sync("AP") is None
    assert reader.read_tq_contract_sync("jd") is None


def test_read_tq_contract_sync_propagates_redis_failure() -> None:
    """Redis 故障必须上抛：调用方据此冷却/回退，不能误当作“没有主力合约”。"""
    redis = _SyncRedis(error=RuntimeError("redis down"))
    reader = QuoteSnapshotReader(prefix=PREFIX, sync_client=redis)

    try:
        reader.read_tq_contract_sync("CJ")
    except RuntimeError as exc:
        assert "redis down" in str(exc)
    else:  # pragma: no cover - 断言失败路径
        raise AssertionError("Redis 故障应向上抛出")


def test_night_symbol_after_night_close_is_closed() -> None:
    """有夜盘品种（CF）夜盘收盘后：最后一份夜盘快照 quality=closed。"""
    payload = {
        "symbol": "CF",
        "contract": "CZCE.CF701",
        "source": "tq",
        "ts": datetime(2026, 11, 16, 22, 59, 59).isoformat(),
        "last": "15485",
        "pre_settlement": "15535",
        "bids": [["15485", "225"]],
        "asks": [["15490", "221"]],
    }
    snapshot = select_quote(
        [QuoteCandidate("tq", payload)],
        environment="SIM",
        purpose=QuotePurpose.DISPLAY,
        symbol="CF",
        requested_contract="CF701",
        account_id=ACCOUNT,
        now=datetime(2026, 11, 16, 23, 30, 0),
    )

    assert snapshot.source == "tq"
    assert snapshot.quality is QuoteQuality.CLOSED
    assert snapshot.available is True
    assert snapshot.last == Decimal("15485")
    assert snapshot.pre_settlement == Decimal("15535")
