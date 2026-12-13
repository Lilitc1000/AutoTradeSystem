"""行情路由：快照报价与选源回退用例。"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from futures_trading.trading.infrastructure.market_data import (
    QuoteQuality,
    QuoteSnapshot,
    parquet_store,
    quote_reader,
)
from futures_trading.trading.router import market as market_module

from ._market_router_support import (
    _day_df,
    _FrozenDatetime,
)
from ._market_router_support import (
    fake_store as fake_store,
)
from ._market_router_support import (
    manual_view_env as manual_view_env,
)
from ._market_router_support import (
    monday_now as monday_now,
)

# 固定“盘中”时钟：行情质量依赖真实时间，非交易时段会被判成 closed，
# 使选源/回落用例随运行时刻漂移。统一把 payload ts 与 reader 的 now 钉在
# 2026-11-16（周一）10:00 的 rb 日盘时段。
_FIXED_QUOTE_NOW = datetime(2026, 11, 16, 10, 0)


class TestQuote:
    async def test_quote_fallback_to_day_bars(self, fake_store: None, tmp_path, monkeypatch) -> None:
        parquet_store.save_bars(_day_df(), "rb", "day")

        class _FakeBus:
            client = None  # 不注入 capability；reader 走默认原因

            async def get_quote_snapshot(self, symbol: str):
                return None

            async def close(self) -> None:
                return None

        monkeypatch.setattr(market_module, "MessageBus", _FakeBus)
        result = await market_module.get_quote(user=None, symbol="rb")
        assert result["live"] is False
        assert result["last"] == 2950.0
        assert result["prev_close"] == 2940.0
        # INV-80-7：日线只有收盘价，无同源昨结算 → 不得产生涨跌幅。
        assert result["change"] is None
        assert result["change_pct"] is None
        assert result["change_base_source"] is None
        assert result["change_unavailable_reason"] == "PRE_SETTLEMENT_MISSING"
        assert result["source"] == "parquet-day"
        assert result["quality"] == "stale"
        assert result["bids"] == []

    async def test_quote_no_active_account_returns_tq_research(self, fake_store: None, tmp_path, monkeypatch) -> None:
        """无 active 账号：TQ 快照只作 research_only 展示，涨跌幅只用 pre_settlement。"""
        monkeypatch.setattr(quote_reader, "datetime", _FrozenDatetime)
        # 主连随时间漂移；固定到 payload 的 rb2701，避免合约不匹配导致 404。
        monkeypatch.setattr(market_module, "resolve_main_contract", lambda _symbol: "rb2701")
        snapshot = {
            "symbol": "rb",
            "contract": "SHFE.rb2701",
            "source": "tq",
            "ts": _FIXED_QUOTE_NOW.isoformat(),
            "last": "3079",
            "pre_settlement": "3067",
            "pre_close": "3000",
            "bids": [["3078", "50"], ["3077", "30"]],
            "asks": [["3080", "20"]],
        }

        class _FakeBus:
            client = None  # 不注入 capability；reader 走默认原因

            async def get_quote_snapshot(self, symbol: str):
                return snapshot

            async def close(self) -> None:
                return None

        monkeypatch.setattr(market_module, "MessageBus", _FakeBus)
        result = await market_module.get_quote(user=None, symbol="rb")
        assert result["source"] == "tq"
        assert result["quality"] == "research_only"
        assert result["live"] is False
        assert result["last"] == "3079"
        assert result["change_base_source"] == "tq"
        assert result["change_pct"] == round((3079 - 3067) / 3067 * 100, 2)

    async def test_quote_no_data_404(self, fake_store: None, tmp_path, monkeypatch) -> None:
        from fastapi import HTTPException

        class _FakeBus:
            client = None  # 不注入 capability；reader 走默认原因

            async def get_quote_snapshot(self, symbol: str):
                return None

            async def close(self) -> None:
                return None

        monkeypatch.setattr(market_module, "MessageBus", _FakeBus)
        with pytest.raises(HTTPException, match="暂无任何行情数据"):
            await market_module.get_quote(user=None, symbol="rb")

    @staticmethod
    def _closed_snapshot(*, pre_settlement: str | None = "2900") -> QuoteSnapshot:
        """收盘后 reader 返回的最后 TQ 快照（14:59 收盘，15:30 读取）。"""
        return QuoteSnapshot(
            account_id=None,
            environment="SIM",
            symbol="rb",
            contract="rb2701",
            ts=datetime(2026, 11, 13, 14, 59, 0),
            last=Decimal("3000"),
            pre_settlement=Decimal(pre_settlement) if pre_settlement is not None else None,
            source="tq",
            quality=QuoteQuality.CLOSED,
            age_seconds=1860.0,
        )

    @staticmethod
    def _patch_closed_reader(monkeypatch, snapshot: QuoteSnapshot) -> None:
        class _FakeBus:
            client = None

            async def close(self) -> None:
                return None

        async def _read(_reader, **_kwargs):
            return snapshot

        monkeypatch.setattr(market_module, "MessageBus", _FakeBus)
        monkeypatch.setattr(market_module.QuoteSnapshotReader, "read_async", _read)

    async def test_quote_closed_does_not_fall_back_to_day_bars(self, fake_store: None, tmp_path, monkeypatch) -> None:
        """收盘后：/api/market/quote 返回 closed 快照，不回落无昨结算的日线。"""
        parquet_store.save_bars(_day_df(), "rb", "day")
        self._patch_closed_reader(monkeypatch, self._closed_snapshot())

        result = await market_module.get_quote(user=None, symbol="rb")

        assert result["quality"] == "closed"
        assert result["source"] == "tq"
        assert result["last"] == "3000"
        assert result["available"] is True
        assert result["executable"] is False
        assert result["change_base_source"] == "tq"
        assert result["change_pct"] == round((3000 - 2900) / 2900 * 100, 2)
        assert result["source"] != "parquet-day"

    async def test_batch_and_single_closed_semantics_are_identical(
        self, fake_store: None, tmp_path, monkeypatch
    ) -> None:
        """/api/market/quotes 与 /api/market/quote 对 closed 快照同语义。"""
        parquet_store.save_bars(_day_df(), "rb", "day")
        self._patch_closed_reader(monkeypatch, self._closed_snapshot())

        single = await market_module.get_quote(user=None, symbol="rb")
        batch = await market_module.batch_quotes(user=None, symbols="rb", contract=None, account_id=None)

        assert batch["quotes"]["rb"] == single
        assert single["quality"] == "closed"
        assert single["change_pct"] is not None

    async def test_closed_without_pre_settlement_does_not_use_day_fallback(
        self, fake_store: None, tmp_path, monkeypatch
    ) -> None:
        """closed 缺昨结算：涨跌幅置空并带原因，也不回落日线 prev_close。"""
        parquet_store.save_bars(_day_df(), "rb", "day")
        self._patch_closed_reader(monkeypatch, self._closed_snapshot(pre_settlement=None))

        result = await market_module.get_quote(user=None, symbol="rb")

        assert result["quality"] == "closed"
        assert result["source"] == "tq"
        assert result["change"] is None
        assert result["change_pct"] is None
        assert result["change_base_source"] is None
        assert result["change_unavailable_reason"] == "PRE_SETTLEMENT_MISSING"
        assert result["source"] != "parquet-day"

    async def test_no_night_symbols_closed_with_dynamic_contract(self, fake_store: None, tmp_path, monkeypatch) -> None:
        """无夜盘品种夜盘时段：动态主力合约匹配 TQ 快照 → closed 保留价格/涨跌幅。

        2026-11-16 夜盘验收 FAIL 的直接回归：main_contracts 只有 5 个品种时
        CJ/AP/jd/lh 兜底 9999 → CONTRACT_MISMATCH → 日线 stale。本用例让
        ``resolve_main_contract`` 返回 TQ 快照里的真实合约（动态解析结果），
        验证 batch/single 都能拿到 closed 快照与同源昨结算。
        """
        quotes = {
            "CJ": ("CZCE.CJ701", "CJ701", "6175", "6455"),
            "AP": ("CZCE.AP701", "AP701", "6179", "6240"),
            "jd": ("DCE.jd2612", "jd2612", "3589", "3636"),
            "lh": ("DCE.lh2701", "lh2701", "9930", "9865"),
        }
        closed_ts = "2026-11-16T14:59:59.997000"

        class _FakeBus:
            client = None

            async def get_quote_snapshot(self, symbol: str):
                raw_contract, contract, last, pre_settlement = quotes[symbol]
                return {
                    "symbol": symbol,
                    "contract": raw_contract,
                    "source": "tq",
                    "ts": closed_ts,
                    "last": last,
                    "pre_settlement": pre_settlement,
                    "bids": [[last, "1"]],
                    "asks": [[last, "1"]],
                }

            async def close(self) -> None:
                return None

        monkeypatch.setattr(market_module, "MessageBus", _FakeBus)
        # 动态解析结果 = TQ 快照 contract（去交易所前缀）
        monkeypatch.setattr(market_module, "resolve_main_contract", lambda symbol: quotes[symbol][1])
        # 固定“读取时刻”为夜盘（无夜盘品种此时只需最近已结束日盘快照即 closed）
        real_read = market_module.QuoteSnapshotReader.read_async

        async def _read_at_2200(reader_self, **kwargs):
            kwargs["now"] = datetime(2026, 11, 16, 22, 0)
            return await real_read(reader_self, **kwargs)

        monkeypatch.setattr(market_module.QuoteSnapshotReader, "read_async", _read_at_2200)

        batch = await market_module.batch_quotes(user=None, symbols="CJ,AP,jd,lh", contract=None, account_id=None)
        for symbol, (_raw_contract, contract, last, pre_settlement) in quotes.items():
            item = batch["quotes"][symbol]
            assert item["quality"] == "closed", symbol
            assert item["source"] == "tq"
            assert item["available"] is True
            assert item["executable"] is False
            assert item["contract"] == contract
            assert item["last"] == last
            assert item["pre_settlement"] == pre_settlement
            assert item["change_base_source"] == "tq"
            expected = round((float(last) - float(pre_settlement)) / float(pre_settlement) * 100, 2)
            assert item["change_pct"] == expected

        single = await market_module.get_quote(user=None, symbol="CJ")
        assert single == batch["quotes"]["CJ"]


class TestQuoteSourceSelection:
    """LIVE 只读 CTP、不回落 TQ；SIM 读 TQ（整体选源，不拼接字段）。"""

    @pytest.fixture(autouse=True)
    def _frozen_quote_now(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """固定盘中时钟与主连，避免真实时间/合约漂移改变行情选源结果。"""
        monkeypatch.setattr(quote_reader, "datetime", _FrozenDatetime)
        monkeypatch.setattr(market_module, "resolve_main_contract", lambda _symbol: "rb2701")

    @staticmethod
    def _tq_payload(*, last: str = "3000", contract: str = "SHFE.rb2701") -> dict:
        return {
            "symbol": "rb",
            "contract": contract,
            "source": "tq",
            "ts": _FIXED_QUOTE_NOW.isoformat(),
            "last": last,
            "pre_settlement": "2900",
            "bids": [["2999", "1"], ["2998", "2"], ["2997", "3"], ["2996", "4"], ["2995", "5"]],
            "asks": [["3001", "1"], ["3002", "2"], ["3003", "3"], ["3004", "4"], ["3005", "5"]],
        }

    @staticmethod
    def _ctp_payload(*, last: str = "4000") -> dict:
        return {
            "symbol": "rb",
            "contract": "rb2701",
            "account_id": 331,
            "source": "ctp",
            "ts": _FIXED_QUOTE_NOW.isoformat(),
            "last": last,
            "pre_settlement": "3900",
            "bids": [["3999", "7"]],
            "asks": [["4001", "8"]],
        }

    class _Bus:
        def __init__(self, tq: dict | None, ctp: dict | None) -> None:
            self.tq = tq
            self.ctp = ctp
            self.client = None  # 不注入 capability（选源断言）

        async def get_quote_snapshot(self, _symbol: str):
            return self.tq

        async def get_ctp_quote_snapshot(self, _account_id: int, _contract: str):
            return self.ctp

        async def close(self) -> None:
            return None

    async def test_live_prefers_ctp_and_ignores_tq(self, fake_store: None, tmp_path, monkeypatch) -> None:
        async def _ctx(_user, _account_id):
            return 331, "LIVE"

        monkeypatch.setattr(market_module, "_resolve_quote_context", _ctx)
        monkeypatch.setattr(market_module, "MessageBus", lambda: self._Bus(self._tq_payload(), self._ctp_payload()))
        result = await market_module.get_quote(user=None, symbol="rb")
        assert result["source"] == "ctp"
        assert result["environment"] == "LIVE"
        assert result["account_id"] == 331
        assert result["last"] == "4000"
        assert result["pre_settlement"] == "3900"
        assert result["depth_levels"] == 1
        assert result["bids"] == [["3999", "7"]]
        assert result["change_base_source"] == "ctp"

    async def test_live_without_ctp_is_unavailable_without_tq_fallback(
        self, fake_store: None, tmp_path, monkeypatch
    ) -> None:
        async def _ctx(_user, _account_id):
            return 331, "LIVE"

        monkeypatch.setattr(market_module, "_resolve_quote_context", _ctx)
        monkeypatch.setattr(market_module, "MessageBus", lambda: self._Bus(self._tq_payload(), None))
        result = await market_module.get_quote(user=None, symbol="rb")
        assert result["quality"] == "unavailable"
        assert result["last"] is None
        assert result["quote_unavailable_reason"] == "CTP_NO_TICK"
        assert result["change_pct"] is None

    async def test_sim_reads_tq(self, fake_store: None, tmp_path, monkeypatch) -> None:
        async def _ctx(_user, _account_id):
            return 331, "SIM"

        monkeypatch.setattr(market_module, "_resolve_quote_context", _ctx)
        monkeypatch.setattr(market_module, "MessageBus", lambda: self._Bus(self._tq_payload(), None))
        result = await market_module.get_quote(user=None, symbol="rb")
        assert result["source"] == "tq"
        assert result["environment"] == "SIM"
        assert result["last"] == "3000"
        assert result["depth_levels"] == 5

    @staticmethod
    def _stale_tq_payload(*, contract: str = "SHFE.rb2701") -> dict:
        payload = TestQuoteSourceSelection._tq_payload(contract=contract)
        payload["ts"] = (_FIXED_QUOTE_NOW - timedelta(minutes=15)).isoformat()
        return payload

    @staticmethod
    def _direct_ctx(environment: str):
        """固定 _resolve_quote_context 返回 (331, environment) 的替身。"""

        async def _ctx(_user, _account_id):
            return 331, environment

        return _ctx

    async def test_sim_tq_stale_batch_falls_back_to_day(self, fake_store: None, tmp_path, monkeypatch) -> None:
        """SIM 且 TQ 快照过期：batch 逐品种回落日线静态快照（与 single 同源）。"""
        parquet_store.save_bars(_day_df(), "rb", "day")
        monkeypatch.setattr(market_module, "_resolve_quote_context", self._direct_ctx("SIM"))
        monkeypatch.setattr(
            market_module,
            "MessageBus",
            lambda: self._Bus(self._stale_tq_payload(), None),
        )

        result = await market_module.batch_quotes(user=None, symbols="rb", contract="rb2701", account_id=None)

        item = result["quotes"]["rb"]
        assert item["symbol"] == "rb"
        assert item["source"] == "parquet-day"
        assert item["quality"] == "stale"
        assert item["live"] is False
        assert item["last"] == 2950.0
        assert item["prev_close"] == 2940.0
        assert item["change_pct"] is None

    async def test_sim_contract_mismatch_batch_falls_back_to_day(self, fake_store: None, tmp_path, monkeypatch) -> None:
        """TQ 快照合约不匹配（CONTRACT_MISMATCH）：batch 同样回落日线。"""
        parquet_store.save_bars(_day_df(), "rb", "day")
        monkeypatch.setattr(market_module, "_resolve_quote_context", self._direct_ctx("SIM"))
        monkeypatch.setattr(
            market_module,
            "MessageBus",
            lambda: self._Bus(self._tq_payload(contract="SHFE.rb2701"), None),
        )

        result = await market_module.batch_quotes(user=None, symbols="rb", contract="rb2705", account_id=None)

        item = result["quotes"]["rb"]
        assert item["source"] == "parquet-day"
        assert item["quality"] == "stale"
        assert item["last"] == 2950.0

    async def test_live_with_active_account_never_falls_back_to_day(
        self, fake_store: None, tmp_path, monkeypatch
    ) -> None:
        """LIVE 有 active 账号时即使有日线也不回落：保持 unavailable。"""
        parquet_store.save_bars(_day_df(), "rb", "day")
        monkeypatch.setattr(market_module, "_resolve_quote_context", self._direct_ctx("LIVE"))
        monkeypatch.setattr(market_module, "MessageBus", lambda: self._Bus(self._tq_payload(), None))

        result = await market_module.batch_quotes(user=None, symbols="rb", contract="rb2701", account_id=None)

        item = result["quotes"]["rb"]
        assert item["source"] == "ctp"
        assert item["quality"] == "unavailable"
        assert item["available"] is False
        assert item["quote_unavailable_reason"] == "CTP_NO_TICK"
        assert item["last"] is None

    async def test_batch_and_single_day_fallback_are_identical(self, fake_store: None, tmp_path, monkeypatch) -> None:
        """同一不可用快照下，batch 项与 single 响应逐字段完全一致。"""
        parquet_store.save_bars(_day_df(), "rb", "day")
        monkeypatch.setattr(market_module, "_resolve_quote_context", self._direct_ctx("SIM"))
        monkeypatch.setattr(
            market_module,
            "MessageBus",
            lambda: self._Bus(self._stale_tq_payload(), None),
        )

        batch = await market_module.batch_quotes(user=None, symbols="rb", contract="rb2701", account_id=None)
        single = await market_module.get_quote(user=None, symbol="rb", contract="rb2701")

        assert batch["quotes"]["rb"] == single

    async def test_batch_without_day_data_keeps_unavailable_item(self, fake_store: None, tmp_path, monkeypatch) -> None:
        """无日线可回落：batch 保留原 unavailable 项（不丢品种、不 500）。"""
        monkeypatch.setattr(market_module, "_resolve_quote_context", self._direct_ctx("SIM"))
        monkeypatch.setattr(
            market_module,
            "MessageBus",
            lambda: self._Bus(self._stale_tq_payload(), None),
        )

        result = await market_module.batch_quotes(user=None, symbols="rb", contract="rb2701", account_id=None)

        item = result["quotes"]["rb"]
        assert item["symbol"] == "rb"
        assert item["quality"] == "unavailable"
        assert item["available"] is False
        assert item["quote_unavailable_reason"] == "TQ_STALE"

    async def test_batch_quotes_keeps_unavailable_items_with_source_quality(
        self, fake_store: None, tmp_path, monkeypatch
    ) -> None:
        """§9.1：批量接口每项独立 source/quality，不可用也不能静默丢项。"""

        class _BatchBus:
            client = None

            async def get_quote_snapshot(self, _symbol: str):
                return None

            async def get_ctp_quote_snapshot(self, _account_id: int, _contract: str):
                return None

            async def close(self) -> None:
                return None

        async def _ctx(_user, _account_id):
            return 331, "LIVE"

        monkeypatch.setattr(market_module, "_resolve_quote_context", _ctx)
        monkeypatch.setattr(market_module, "MessageBus", _BatchBus)

        result = await market_module.batch_quotes(user=None, symbols="rb,cu", contract="rb2701", account_id=None)

        assert set(result["quotes"]) == {"rb", "cu"}
        for symbol, item in result["quotes"].items():
            assert item["symbol"] == symbol
            assert item["source"] == "ctp"
            assert item["quality"] == "unavailable"
            assert item["available"] is False
            assert item["last"] is None
            assert item["quote_unavailable_reason"] == "CTP_NO_TICK"
            assert item["change_pct"] is None
