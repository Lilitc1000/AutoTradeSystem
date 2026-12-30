"""CTP ReqQryInstrument：worker 指令、独立查询队列与适配器快照单测。"""

from __future__ import annotations

from typing import Any

import pytest

from futures_trading.trading.infrastructure.ctp import adapters as A
from futures_trading.trading.infrastructure.ctp import worker as W

from ._ctp_adapters_support import (
    FakeBus,
    _fake_worker,
    _install_fake_mp,
    _reset_fake_worker,
)

pytestmark = pytest.mark.asyncio


async def test_worker_query_instruments_calls_req_qry_instrument() -> None:
    calls: list[tuple[Any, int]] = []

    class _Api:
        def ReqQryInstrument(self, field: Any, request_id: int) -> None:
            calls.append((field, request_id))

    W._CMD_STATE["req_id"] = 0
    field = object()
    W._handle_cmd(
        _Api(),
        {"action": "query_instruments", "values": {"request_id": 88}},
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        field,
    )
    assert calls == [(field, 88)]


async def test_gateway_instrument_snapshot_reads_independent_query_channel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_fake_mp(monkeypatch)
    _reset_fake_worker([{"type": W.READY, "front_id": 1, "session_id": 2}])
    row = {
        "InstrumentID": "rb2705",
        "ExchangeID": "SHFE",
        "ProductID": "rb",
        "ProductClass": "1",
        "ExpireDate": "20261231",
        "InstLifePhase": "1",
        "IsTrading": "1",
        "PriceTick": "1",
        "VolumeMultiple": "10",
    }
    _fake_worker.query_reply_on_cmd = {
        "query_instruments": [
            {"type": W.INSTRUMENT_SNAPSHOT, "data": row},
            {"type": W.INSTRUMENT_SNAPSHOT_DONE},
        ]
    }
    monkeypatch.setattr(A, "run_ctp_worker", _fake_worker)
    gw = A.CtpTradeGateway(A.CtpConfig(), FakeBus())
    await gw.start()
    try:
        rows = gw.instrument_snapshot(timeout=2.0)
    finally:
        await gw.stop()
    assert rows == [row]
