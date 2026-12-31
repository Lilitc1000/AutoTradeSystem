"""TQ 合约主数据同步 CLI 解析/分批/异常单测（合成 row，不触网）。"""

from __future__ import annotations

import sys
import types
from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

from futures_trading.trading.application.execution.contract_master import LIFE_EXPIRED, LIFE_TRADING
from scripts.data import sync_contract_master as script


def _row(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "instrument_id": "rb2705",
        "exchange_id": "SHFE",
        "product_id": "rb",
        "instrument_name": "螺纹钢",
        "expired": False,
        "expire_datetime": datetime(2026, 12, 31, 7, 0, tzinfo=UTC).timestamp(),
        "upper_limit": 3500.0,
        "lower_limit": 3000.0,
        "price_tick": 1.0,
        "volume_multiple": 10.0,
        "max_limit_order_volume": 500.0,
        "min_limit_order_volume": 1.0,
        "open_limit": 10000.0,
        "open_max_limit_order_volume": 1000.0,
        "open_min_limit_order_volume": 2.0,
        "open_max_market_order_volume": 200.0,
        "open_min_market_order_volume": 1.0,
    }
    base.update(overrides)
    return base


def test_tq_expire_date_seconds_ms_us_ns_and_cst_boundary() -> None:
    utc_ts = datetime(2026, 12, 31, 7, 0, tzinfo=UTC).timestamp()  # CST 15:00
    assert script.tq_expire_date(utc_ts) == date(2026, 12, 31)
    assert script.tq_expire_date(utc_ts * 1000) == date(2026, 12, 31)
    assert script.tq_expire_date(utc_ts * 1_000_000) == date(2026, 12, 31)
    assert script.tq_expire_date(utc_ts * 1_000_000_000) == date(2026, 12, 31)
    # UTC 跨日但 CST 已是次日。
    late_utc = datetime(2026, 12, 30, 17, 0, tzinfo=UTC).timestamp()
    assert script.tq_expire_date(late_utc) == date(2026, 12, 31)
    for bad in (None, float("nan"), 0, -1, "not-a-date"):
        assert script.tq_expire_date(bad) is None


def test_parse_tq_strips_exchange_prefix_filters_domestic_and_keeps_symbol() -> None:
    """TQ instrument_id 带 EXCHANGE. 前缀：落库 contract 必须为裸代码。"""
    rows = [
        _row(instrument_id="SHFE.ag2702", exchange_id="SHFE", product_id="ag"),
        _row(instrument_id="CFFEX.IC2701", exchange_id="CFFEX", product_id="IC"),
        _row(instrument_id="CZCE.SF703", exchange_id="CZCE", product_id="SF"),
        _row(instrument_id="INE.sc2705", exchange_id="INE", product_id="sc"),
        _row(instrument_id="GFEX.si2705", exchange_id="GFEX", product_id="si"),
        # exchange_id 缺失时从 instrument_id 前缀取；仍须属于六大交易所。
        _row(instrument_id="SHFE.ag2703", exchange_id="", product_id="ag"),
        # KQD/外盘不写入。
        _row(instrument_id="KQD.ag2702", exchange_id="KQD", product_id="ag"),
        _row(instrument_id="SHFE.ag2704", exchange_id="KQD", product_id="ag"),
    ]
    records = script.parse_tq_symbol_info(rows, today=date(2026, 12, 30))
    assert [record.contract for record in records] == [
        "ag2702",
        "IC2701",
        "SF703",
        "sc2705",
        "si2705",
        "ag2703",
    ]
    assert [record.exchange for record in records] == ["SHFE", "CFFEX", "CZCE", "INE", "GFEX", "SHFE"]
    assert [record.symbol for record in records] == ["ag", "IC", "SF", "sc", "si", "ag"]


def test_parse_tq_symbol_info_maps_fields_and_handles_missing() -> None:
    rows = [
        _row(),
        _row(
            instrument_id="m2705",
            exchange_id="DCE",
            product_id="m",
            instrument_name="豆粕",
            expired=True,
            expire_datetime=float("nan"),
            upper_limit=float("nan"),
            lower_limit=float("nan"),
            price_tick=float("nan"),
            volume_multiple=float("nan"),
            max_limit_order_volume=float("nan"),
            open_limit=float("nan"),
            open_max_limit_order_volume="",
            open_min_limit_order_volume=0.0,
            open_max_market_order_volume=float("nan"),
            open_min_market_order_volume=-1.0,
        ),
        _row(
            instrument_id="ag2706",
            exchange_id="SHFE",
            product_id="ag",
            expired=None,
            expire_datetime=datetime(2026, 12, 29, 7, 0, tzinfo=UTC).timestamp(),
            upper_limit=0.0,
            lower_limit=-5.0,
            price_tick=0.0,
            volume_multiple=-1.0,
        ),
        _row(instrument_id="", exchange_id="SHFE", product_id="rb"),
        _row(instrument_id="cu2707", exchange_id="", product_id="cu"),
    ]
    records = script.parse_tq_symbol_info(rows, today=date(2026, 12, 30))
    assert [record.contract for record in records] == ["rb2705", "m2705", "ag2706"]

    first = records[0]
    assert (first.symbol, first.exchange, first.name) == ("rb", "SHFE", "螺纹钢")
    assert first.expire_date == date(2026, 12, 31)
    assert first.is_trading is True and first.life_phase == LIFE_TRADING
    assert first.tick_size == Decimal("1.0") and first.multiplier == Decimal("10.0")
    assert first.upper_limit == Decimal("3500.0") and first.lower_limit == Decimal("3000.0")
    assert first.max_limit_order_volume == 500 and first.min_limit_order_volume == 1
    assert first.open_limit == Decimal("10000.0")
    assert first.open_max_limit_order_volume == Decimal("1000.0")
    assert first.open_min_limit_order_volume == Decimal("2.0")
    assert first.open_max_market_order_volume == Decimal("200.0")
    assert first.open_min_market_order_volume == Decimal("1.0")
    assert first.raw and first.raw["instrument_id"] == "rb2705"

    second = records[1]
    assert second.expire_date is None
    assert second.is_trading is False and second.life_phase == LIFE_EXPIRED
    assert second.upper_limit is None and second.lower_limit is None
    assert second.tick_size is None and second.multiplier is None
    assert second.open_limit is None and second.open_max_limit_order_volume is None
    assert second.open_min_limit_order_volume is None and second.open_max_market_order_volume is None
    assert second.open_min_market_order_volume is None

    third = records[2]
    assert third.expire_date == date(2026, 12, 29)
    # expired 缺失时按 Asia/Shanghai 今日与到期日推导为已到期。
    assert third.is_trading is False and third.life_phase == LIFE_EXPIRED
    # 0/负值/NaN 一律视为缺失，不写入涨跌停/tick/乘数。
    assert third.upper_limit is None and third.lower_limit is None
    assert third.tick_size is None and third.multiplier is None


class _FakeTqApi:
    def __init__(self, symbols: list[str], *, fail_batch_contains: str | None = None) -> None:
        self.symbols = symbols
        self.fail_batch_contains = fail_batch_contains
        self.quote_calls: list[dict[str, Any]] = []
        self.info_batches: list[list[str]] = []

    def query_quotes(self, **kwargs: Any) -> list[str]:
        self.quote_calls.append(kwargs)
        return list(self.symbols)

    def query_symbol_info(self, symbols: list[str]) -> list[dict[str, Any]]:
        self.info_batches.append(list(symbols))
        if self.fail_batch_contains and self.fail_batch_contains in symbols:
            raise RuntimeError("模拟单批 TQ 查询失败")
        rows: list[dict[str, Any]] = []
        for symbol in symbols:
            exchange, code = symbol.split(".", 1)
            letters = "".join(ch for ch in code if ch.isalpha())
            # 模拟真实 TQ：query_symbol_info 返回带交易所前缀的 instrument_id。
            rows.append(_row(instrument_id=symbol, exchange_id=exchange, product_id=letters))
        return rows


def test_collect_tq_contracts_batches_limits_and_skips_failed_batch(
    capsys: pytest.CaptureFixture[str],
) -> None:
    api = _FakeTqApi(
        ["SHFE.rb2705", "DCE.m2705", "CZCE.TA605", "SHFE.rb2705"],
        fail_batch_contains="SHFE.rb2705",
    )
    records = script.collect_tq_contracts(api, batch_size=2)
    assert api.quote_calls == [{"ins_class": "FUTURE", "expired": False}]
    # 去重排序后两批：[CZCE.TA605, DCE.m2705] 成功，[SHFE.rb2705] 失败被跳过。
    assert api.info_batches == [["CZCE.TA605", "DCE.m2705"], ["SHFE.rb2705"]]
    assert [record.contract for record in records] == ["TA605", "m2705"]
    assert "批次失败" in capsys.readouterr().err

    ok_api = _FakeTqApi(["SHFE.rb2705", "DCE.m2705", "CZCE.TA605"])
    limited = script.collect_tq_contracts(ok_api, limit=2, batch_size=10)
    assert ok_api.info_batches == [["CZCE.TA605", "DCE.m2705"]]
    assert [record.contract for record in limited] == ["TA605", "m2705"]


def test_cli_parser_accepts_dry_run_limit() -> None:
    args = script._build_parser().parse_args(["--dry-run", "--limit", "5"])
    assert args.dry_run is True and args.limit == 5


def test_parse_tq_open_limits_numeric_strings_and_missing_keys() -> None:
    """TQ open_* 解析：数字/字符串保留，NaN/空/非正数/缺失均转 None，不退化为旧字段。"""
    row_with_values = _row(
        instrument_id="CZCE.CF701",
        exchange_id="CZCE",
        product_id="CF",
        open_limit="10000.0",
        open_max_limit_order_volume=1000.0,
        open_min_limit_order_volume="1.0",
        open_max_market_order_volume=200.0,
        open_min_market_order_volume=1.0,
    )
    row_with_bad = _row(
        instrument_id="CZCE.AP701",
        exchange_id="CZCE",
        product_id="AP",
        open_limit="",
        open_max_limit_order_volume=float("nan"),
        open_min_limit_order_volume=0.0,
        open_max_market_order_volume=-1.0,
        open_min_market_order_volume="not-a-number",
    )
    row_without_keys = {
        key: value
        for key, value in _row(
            instrument_id="CZCE.CJ701",
            exchange_id="CZCE",
            product_id="CJ",
        ).items()
        if not key.startswith("open_")
    }
    records = script.parse_tq_symbol_info([row_with_values, row_with_bad, row_without_keys], today=date(2026, 12, 30))
    assert [record.contract for record in records] == ["CF701", "AP701", "CJ701"]

    good = records[0]
    assert good.open_limit == Decimal("10000.0")
    assert good.open_max_limit_order_volume == Decimal("1000.0")
    assert good.open_min_limit_order_volume == Decimal("1.0")
    assert good.open_max_market_order_volume == Decimal("200.0")
    assert good.open_min_market_order_volume == Decimal("1.0")
    # 既有 max/min_limit_order_volume（旧语义）独立于 open_*，仍按原字段解析。
    assert good.max_limit_order_volume == 500 and good.min_limit_order_volume == 1

    for record in records[1:]:
        assert record.open_limit is None
        assert record.open_max_limit_order_volume is None
        assert record.open_min_limit_order_volume is None
        assert record.open_max_market_order_volume is None
        assert record.open_min_market_order_volume is None


def test_collect_tq_contracts_reports_errors_for_incomplete_sync(
    capsys: pytest.CaptureFixture[str],
) -> None:
    errors: list[str] = []
    api = _FakeTqApi(["SHFE.rb2705", "DCE.m2705"], fail_batch_contains="SHFE.rb2705")
    records = script.collect_tq_contracts(api, batch_size=1, errors=errors)
    assert [record.contract for record in records] == ["m2705"]
    assert len(errors) == 1 and "批次失败" in errors[0]
    assert "批次失败" in capsys.readouterr().err

    ok_errors: list[str] = []
    ok_api = _FakeTqApi(["SHFE.rb2705"])
    assert [record.contract for record in script.collect_tq_contracts(ok_api, errors=ok_errors)] == ["rb2705"]
    assert ok_errors == []


def test_main_gates_absence_advancement_by_complete_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    """单次查询失败/空结果不写库；--limit 部分快照写可见字段但不推进缺席；全量才推进。"""
    calls: list[tuple[list[Any], bool]] = []

    async def fake_upsert(records: Any, *, full_snapshot: bool = True) -> int:
        calls.append((list(records), full_snapshot))
        return len(records)

    fake_api = SimpleNamespace(close=lambda: None)
    fake_tq = types.ModuleType("tqsdk")
    fake_tq.TqApi = lambda **_kwargs: fake_api
    fake_tq.TqAuth = lambda *_args, **_kwargs: object()
    monkeypatch.setitem(sys.modules, "tqsdk", fake_tq)
    monkeypatch.setattr(script, "_load_credentials", lambda: ("user", "pwd"))
    monkeypatch.setattr(script, "_upsert", fake_upsert)
    record = script.parse_tq_symbol_info([_row()], today=date(2026, 12, 30))[0]

    def collect_with_error(_api: Any, **kwargs: Any) -> list[Any]:
        kwargs["errors"].append("批次失败")
        return [record]

    monkeypatch.setattr(script, "collect_tq_contracts", collect_with_error)
    assert script.main([]) == 1
    assert calls == []

    monkeypatch.setattr(script, "collect_tq_contracts", lambda _api, **_kwargs: [])
    assert script.main([]) == 1
    assert calls == []

    monkeypatch.setattr(script, "collect_tq_contracts", lambda _api, **_kwargs: [record])
    assert script.main(["--limit", "1"]) == 0
    assert calls == [([record], False)]

    assert script.main([]) == 0
    assert calls[-1] == ([record], True)
