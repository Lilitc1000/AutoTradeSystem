"""CTP-A：md_gateway CTP bar 源频道 / MD 健康 / 账号隔离 / 重连重置。

不连真实 CTP：tick 与时钟均为替身；断言只发 ``md.bar.ctp.*``、不发
canonical ``md.bar``、健康键内容/TTL、账号隔离与断线重置。
"""

from __future__ import annotations

import json
from datetime import datetime
from decimal import Decimal
from typing import Any

import pytest

from futures_trading.common.types import Price, Quantity
from futures_trading.processes import md_gateway as G
from futures_trading.trading.application.dtos import Tick
from futures_trading.trading.infrastructure.ctp.ctp_bar_aggregation import (
    CtpBarPipeline,
)
from futures_trading.trading.infrastructure.ctp.ctp_session_profile import (
    CtpSessionProfile,
)

_NOW = datetime(2026, 11, 10, 9, 0, 0)
_ACCOUNT = 331
_CONTRACT = "rb2701"


def _at(hour: int, minute: int = 0, second: int = 0) -> datetime:
    return datetime.fromisoformat(
        f"2026-11-10T{hour:02d}:{minute:02d}:{second:02d}"
    )


def _tick(ts: datetime, price: float = 3500, volume: int = 100) -> Tick:
    return Tick(
        symbol="rb",
        ts=ts,
        last_price=Price(Decimal(str(price))),
        volume=Quantity(Decimal(volume)),
        open_interest=Quantity(Decimal("1000")),
    )


class _Publish:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def __call__(self, channel: str, payload: dict[str, Any]) -> None:
        self.calls.append((channel, payload))


class _Redis:
    def __init__(self) -> None:
        self.strings: dict[str, str] = {}
        self.ttls: dict[str, int | None] = {}
        self.hashes: dict[str, dict[str, str]] = {}

    async def set(self, key: str, value: str, ex: int | None = None) -> None:
        self.strings[key] = value
        self.ttls[key] = ex

    async def get(self, key: str) -> str | None:
        return self.strings.get(key)

    async def hgetall(self, key: str) -> dict[str, str]:
        return dict(self.hashes.get(key, {}))

    async def hset(
        self,
        key: str,
        field: str | None = None,
        value: str | None = None,
        mapping: dict[str, str] | None = None,
    ) -> None:
        target = self.hashes.setdefault(key, {})
        if mapping:
            target.update(mapping)
        if field is not None and value is not None:
            target[field] = value

    async def delete(self, key: str) -> None:
        self.hashes.pop(key, None)
        self.strings.pop(key, None)


def _pipeline(
    publish: _Publish,
    *,
    account_id: int = _ACCOUNT,
    redis: _Redis | None = None,
    subscribed: tuple[str, ...] | None = (_CONTRACT,),
    environment: str = "LIVE",
    ctp_profile: str = "STANDARD",
) -> CtpBarPipeline:
    return CtpBarPipeline(
        account_id=account_id,
        publish=publish,
        redis_client=redis,
        prefix="autotrade",
        subscribed_provider=(
            (lambda: subscribed) if subscribed is not None else None
        ),
        epoch_provider=lambda: 1,
        now=lambda: _NOW,
        environment=environment,
        ctp_profile=ctp_profile,
        first_tick_timeout_seconds=5,
        first_tick_grace_seconds=5,
        max_tick_gap_seconds=30,
    )


class TestCtpBarPipeline:
    def test_publishes_only_ctp_source_channel_with_full_payload(self) -> None:
        publish = _Publish()
        pipeline = _pipeline(publish)
        pipeline.mark_session("up", now=_NOW)

        pipeline.feed_tick(_tick(_at(9, 0, 0)), _CONTRACT, now=_NOW)
        pipeline.feed_tick(
            _tick(_at(9, 0, 30), price=3505, volume=120), _CONTRACT, now=_NOW
        )
        events = pipeline.feed_tick(
            _tick(_at(9, 1, 0), price=3502, volume=130), _CONTRACT, now=_NOW
        )

        assert events, "跨分钟应发布 1m final"
        channels = {channel for channel, _ in events}
        assert channels == {"md.bar.ctp.rb"}
        assert not any(channel == "md.bar.rb" for channel, _ in events)
        final_payload = next(
            payload
            for channel, payload in events
            if channel == "md.bar.ctp.rb"
            and payload["interval_minutes"] == 1
            and payload["final"] is True
        )
        for key in (
            "symbol",
            "contract",
            "interval",
            "ts",
            "open",
            "high",
            "low",
            "close",
            "volume",
            "oi",
            "open_interest",
            "source",
            "account_id",
            "environment",
            "ctp_profile",
            "simulated",
            "canonical_eligible",
            "final",
            "provisional",
            "partial",
            "bar_source",
        ):
            assert key in final_payload, key
        assert final_payload["symbol"] == "rb"
        assert final_payload["contract"] == _CONTRACT
        assert final_payload["source"] == "ctp"
        assert final_payload["bar_source"] == "ctp"
        assert final_payload["account_id"] == _ACCOUNT
        assert final_payload["environment"] == "LIVE"
        assert final_payload["ctp_profile"] == "STANDARD"
        assert final_payload["simulated"] is False
        assert final_payload["canonical_eligible"] is True
        assert final_payload["partial"] is False
        assert final_payload["provisional"] is False

    def test_sim_account_payload_is_never_canonical_eligible(self) -> None:
        """SIM 账号：源频道照发，但 simulated=true / canonical_eligible=false。"""
        publish = _Publish()
        pipeline = _pipeline(
            publish,
            account_id=331,
            environment="SIM",
            ctp_profile="SIMNOW_7X24",
        )
        pipeline.mark_session("up", now=_NOW)
        events = pipeline.feed_tick(_tick(_at(9, 0, 0)), _CONTRACT, now=_NOW)

        assert events
        payload = events[-1][1]
        assert payload["environment"] == "SIM"
        assert payload["ctp_profile"] == "SIMNOW_7X24"
        assert payload["simulated"] is True
        assert payload["canonical_eligible"] is False
        health = pipeline.health_payload(now=_NOW)
        assert health["environment"] == "SIM"
        assert health["simulated"] is True
        assert health["canonical_eligible"] is False

    def test_live_unsubscribed_contract_is_not_canonical_eligible(self) -> None:
        """LIVE 但合约不在当前引用集合 → 不是 canonical 候选（fail-closed）。"""
        publish = _Publish()
        pipeline = _pipeline(publish, environment="LIVE", subscribed=("rb2601",))
        pipeline.mark_session("up", now=_NOW)
        events = pipeline.feed_tick(_tick(_at(9, 0, 0)), _CONTRACT, now=_NOW)

        payload = events[-1][1]
        assert payload["environment"] == "LIVE"
        assert payload["canonical_eligible"] is False

    def test_unknown_environment_is_not_canonical_eligible(self) -> None:
        """缺省/非法 environment 按 UNKNOWN：绝不成为 canonical。"""
        publish = _Publish()
        pipeline = _pipeline(publish, environment="bogus")
        pipeline.mark_session("up", now=_NOW)
        events = pipeline.feed_tick(_tick(_at(9, 0, 0)), _CONTRACT, now=_NOW)

        payload = events[-1][1]
        assert payload["environment"] == "UNKNOWN"
        assert payload["simulated"] is False
        assert payload["canonical_eligible"] is False

    async def test_accounts_publish_isolated_payloads(self) -> None:
        publish = _Publish()
        first = _pipeline(publish, account_id=331)
        second = _pipeline(publish, account_id=332)
        for pipeline in (first, second):
            pipeline.mark_session("up", now=_NOW)
            await pipeline.on_tick(_CONTRACT, _tick(_at(9, 0, 0)))
            await pipeline.on_tick(
                _CONTRACT, _tick(_at(9, 0, 30), price=3501, volume=110)
            )
            await pipeline.on_tick(
                _CONTRACT, _tick(_at(9, 1, 0), price=3502, volume=120)
            )

        accounts = {payload["account_id"] for _, payload in publish.calls}
        assert accounts == {331, 332}

    def test_health_key_reports_ready_first_tick_timeout_and_gap(self) -> None:
        redis = _Redis()
        pipeline = _pipeline(_Publish(), redis=redis)
        pipeline.mark_session("up", now=_at(10, 0, 0))

        waiting = pipeline.health_payload(now=_at(10, 0, 3))
        assert waiting["md_ready"] is False
        assert waiting["reason"] == "waiting_first_tick"
        assert waiting["first_tick_ok"] is False
        assert waiting["session_up"] is True
        assert waiting["epoch"] == 1
        assert waiting["last_tick_ts"] is None
        assert waiting["canonical_eligible"] is False

        timed_out = pipeline.health_payload(now=_at(10, 0, 6))
        assert timed_out["md_ready"] is False
        assert timed_out["reason"] == "first_tick_timeout"

        pipeline.feed_tick(
            _tick(_at(10, 0, 7)), _CONTRACT, now=_at(10, 0, 7)
        )
        healthy = pipeline.health_payload(now=_at(10, 0, 7))
        assert healthy["md_ready"] is True
        assert healthy["reason"] == "ok"
        assert healthy["first_tick_ok"] is True
        assert healthy["last_tick_ts"] == _at(10, 0, 7).isoformat()
        assert healthy["subscribed"] == [_CONTRACT]
        assert healthy["canonical_eligible"] is True

        # 30s 的 bar 连续性只是 max_gap_ms 观测，不再让 md_ready 变 false
        gapped = pipeline.health_payload(now=_at(10, 0, 38))
        assert gapped["md_ready"] is True
        assert gapped["reason"] == "ok"
        assert gapped["max_gap_ms"] == 31000

        # 设计 §8.1：md_ready 按 120s tick age 判定
        stale = pipeline.health_payload(now=_at(10, 2, 8))
        assert stale["md_ready"] is False
        assert stale["reason"] == "tick_stale"
        assert stale["max_gap_ms"] == 121000

    def test_health_key_is_written_with_ttl(self) -> None:
        import asyncio

        redis = _Redis()
        pipeline = _pipeline(_Publish(), redis=redis)

        asyncio.run(pipeline.write_health(now=_NOW))

        key = "autotrade:md:ctp:health:331"
        assert key in redis.strings
        assert redis.ttls[key] == 30
        payload = json.loads(redis.strings[key])
        assert payload["account_id"] == 331
        assert payload["md_ready"] is False
        assert payload["session_up"] is False
        assert payload["epoch"] == 1
        assert payload["last_tick_ts"] is None
        assert payload["canonical_eligible"] is False
        assert "subscribed" in payload

    def test_health_without_subscription_is_not_ready(self) -> None:
        pipeline = _pipeline(_Publish(), subscribed=())
        pipeline.mark_session("up", now=_NOW)
        payload = pipeline.health_payload(now=_NOW)
        assert payload["md_ready"] is False
        assert payload["reason"] == "no_subscription"

    def test_session_down_resets_unfinished_buckets(self) -> None:
        publish = _Publish()
        pipeline = _pipeline(publish)
        pipeline.mark_session("up", now=_NOW)
        pipeline.feed_tick(_tick(_at(9, 0, 0)), _CONTRACT, now=_NOW)
        assert pipeline.pending_buckets() or pipeline.open_minute_buckets()

        pipeline.mark_session("down", now=_NOW)

        assert pipeline.pending_buckets() == []
        assert pipeline.open_minute_buckets() == []
        health = pipeline.health_payload(now=_NOW)
        assert health["reason"] == "session_down"
        # down 后不得保留上一会话的 tick 时间/可执行候选
        assert health["session_up"] is False
        assert health["last_tick_ts"] is None
        assert health["canonical_eligible"] is False
        assert health["md_ready"] is False
        # 重连后新会话的 tick 不得闭合上一会话遗留的 09:00 桶
        pipeline.mark_session("up", now=_NOW)
        assert pipeline.health_payload(now=_NOW)["reason"] == "waiting_first_tick"
        assert pipeline.health_payload(now=_NOW)["last_tick_ts"] is None
        events = pipeline.feed_tick(
            _tick(_at(9, 1, 0)), _CONTRACT, now=_NOW
        )
        assert not [
            payload
            for _, payload in events
            if payload["interval_minutes"] == 1 and payload["ts"].startswith("2026-11-10T09:00")
        ]
        assert pipeline.health_payload(now=_NOW)["canonical_eligible"] is True

    def test_derived_intervals_isolated_per_contract(self) -> None:
        """rb2601 + rb2701 同分钟 1m final：派生 3m 不得混合约/OHLCV（P0）。"""
        publish = _Publish()
        pipeline = _pipeline(publish)
        pipeline.mark_session("up", now=_at(9, 0, 0))
        contracts = ("rb2601", "rb2701")
        price_base = {"rb2601": 3500, "rb2701": 3600}
        cumulative = {"rb2601": 100, "rb2701": 500}
        events: list[tuple[str, dict[str, Any]]] = []
        # 同一分钟两个合约交替：1m final 同 ts，但派生必须按合约独立
        for minute in range(3):
            for contract in contracts:
                for second in (0, 30):
                    cumulative[contract] += 10
                    price = price_base[contract] + minute * 10 + second // 30
                    ts = _at(9, minute, second)
                    events.extend(
                        pipeline.feed_tick(
                            _tick(ts, price=price, volume=cumulative[contract]),
                            contract,
                            now=ts,
                        )
                    )
        # 09:03 的 tick 关闭 09:02 桶并触发 3m 定稿
        for contract in contracts:
            cumulative[contract] += 10
            ts = _at(9, 3, 0)
            events.extend(
                pipeline.feed_tick(
                    _tick(ts, price=price_base[contract] + 30, volume=cumulative[contract]),
                    contract,
                    now=ts,
                )
            )

        three_min = [
            payload
            for _, payload in events
            if payload["interval_minutes"] == 3 and payload["final"] is True
        ]
        by_contract = {payload["contract"]: payload for payload in three_min}
        assert set(by_contract) == {"rb2601", "rb2701"}
        rb2601 = by_contract["rb2601"]
        assert rb2601["ts"].startswith("2026-11-10T09:00")
        assert Decimal(rb2601["open"]) == Decimal("3500")
        assert Decimal(rb2601["close"]) == Decimal("3521")
        assert Decimal(rb2601["high"]) == Decimal("3521")
        assert Decimal(rb2601["low"]) == Decimal("3500")
        rb2701 = by_contract["rb2701"]
        assert Decimal(rb2701["open"]) == Decimal("3600")
        assert Decimal(rb2701["close"]) == Decimal("3621")
        assert Decimal(rb2701["high"]) == Decimal("3621")
        assert Decimal(rb2701["low"]) == Decimal("3600")
        # volume 也按合约各自求和，不跨合约累计
        assert Decimal(rb2601["volume"]) == Decimal("30")
        assert Decimal(rb2701["volume"]) == Decimal("30")

    def test_invalid_account_id_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="account_id"):
            CtpBarPipeline(account_id=0, publish=_Publish())


class _BarBus:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.client = _Redis()

    async def publish(self, channel: str, payload: dict[str, Any]) -> None:
        self.calls.append((channel, payload))

    async def subscribe(self, *_channels: str) -> Any:
        if False:  # pragma: no cover - 只为让函数成为 async generator
            yield


class _BarMd:
    """CtpMarketData 替身：只暴露 _build_coordinator 需要的接口。"""

    def __init__(self) -> None:
        self.bus = _BarBus()
        self.snapshot_account_id = _ACCOUNT
        self.subscribed_contracts = (_CONTRACT,)
        self.session_epoch = 1
        self.listeners: dict[str, Any] = {}
        self.observer: Any = None

    def set_listeners(
        self,
        *,
        tick: Any = None,
        subscription: Any = None,
        session: Any = None,
    ) -> None:
        self.listeners = {"tick": tick, "subscription": subscription, "session": session}

    def set_tick_observer(self, observer: Any) -> None:
        self.observer = observer


async def test_build_coordinator_wires_bar_pipeline_and_session_reset() -> None:
    md = _BarMd()
    coordinator = await G._build_coordinator(  # noqa: SLF001 - 被测装配函数
        md,
        bootstrap_contracts=(_CONTRACT,),
        profile=CtpSessionProfile.STANDARD,
        environment="LIVE",
    )

    assert coordinator is not None
    pipeline = coordinator.bar_pipeline
    assert isinstance(pipeline, CtpBarPipeline)
    assert md.observer is not None

    pipeline.mark_session("up", now=_NOW)
    await md.observer(_CONTRACT, _tick(_at(9, 0, 0)))
    bar_calls = [
        payload for channel, payload in md.bus.calls if channel.startswith("md.bar")
    ]
    assert {
        channel for channel, _ in md.bus.calls if channel.startswith("md.bar")
    } == {"md.bar.ctp.rb"}
    assert bar_calls[-1]["environment"] == "LIVE"
    assert bar_calls[-1]["ctp_profile"] == "STANDARD"
    assert bar_calls[-1]["simulated"] is False
    assert bar_calls[-1]["canonical_eligible"] is True

    # 断线回调必须先重置聚合，再改 capability（健康 reason=session_down）
    await md.listeners["session"]("down")
    assert pipeline.pending_buckets() == []
    assert pipeline.health_payload(now=_NOW)["reason"] == "session_down"
    assert (
        json.loads(md.bus.client.strings["autotrade:md:ctp:health:331"])["reason"]
        == "session_down"
    )
