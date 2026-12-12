"""CTP 适配器测试（Fake openctp 模块，验证回调链与聚合链路，不需真连）。

覆盖：
- 行情：订阅（bytes list）、tick → 总线/账号级快照；**绝不发布 md.bar**（
  bar 唯一源 tq_stream，CTP/TQ 不混源）
- 报单：认证→登录链、submit → ReqOrderInsert、OnRtnTrade → 成交 + fill 发布
- 账户：CtpAccount 代理 gateway 的资金/持仓快照
"""

from __future__ import annotations

import logging

import pytest

from futures_trading.trading.infrastructure.ctp import adapters as A
from futures_trading.trading.infrastructure.ctp import ctp_market_data as MD
from futures_trading.trading.infrastructure.ctp import worker as W

from ._ctp_adapters_support import (
    FakeBus,
    _depth_dict,
    _fake_worker,
    _install_fake_mp,
    _instrument,
    _reset_fake_worker,
)
from ._ctp_adapters_support import (
    _fake_ctp as _fake_ctp,
)

# ---- Fake CTP 模块 ----



class TestCtpMarketData:
    async def test_unsubscribe_result_error_id_zero_is_success(self) -> None:
        """C5 回归：退订回执 error_id=0（CTP:No Error）必须判成功。

        旧实现把 ``ok`` 写死为 ``kind == SUBSCRIBE_RESULT``，成功退订被判失败 →
        mark_unsubscribe_failed → 每轮重试并把已清理合约写回 subscribed。
        """
        md = A.CtpMarketData(A.CtpConfig(account_id=331), FakeBus(), {})
        seen: list[tuple[str, str, bool, int, str]] = []

        async def listener(contract: str, action: str, ok: bool, error_id: int, error_msg: str) -> None:
            seen.append((contract, action, ok, error_id, error_msg))

        md.set_listeners(subscription=listener)
        await md._on_subscription_result(
            W.UNSUBSCRIBE_RESULT,
            {"contract": "ag2702", "error_id": 0, "error_msg": "CTP:No Error"},
        )
        await md._on_subscription_result(
            W.UNSUBSCRIBE_RESULT,
            {"contract": "ag2702", "error_id": 31, "error_msg": "not subscribed"},
        )

        assert seen == [
            ("ag2702", "unsubscribe", True, 0, "CTP:No Error"),
            ("ag2702", "unsubscribe", False, 31, "not subscribed"),
        ]

    async def test_subscribe_result_error_id_zero_is_dispatched_and_logged(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """F-80-C：成功订阅回执必须分发为 ok=True，并留 INFO 可观测日志。"""
        md = A.CtpMarketData(A.CtpConfig(account_id=331), FakeBus(), {})
        seen: list[tuple[str, str, bool, int, str]] = []

        async def listener(contract: str, action: str, ok: bool, error_id: int, error_msg: str) -> None:
            seen.append((contract, action, ok, error_id, error_msg))

        md.set_listeners(subscription=listener)
        with caplog.at_level(logging.INFO, logger=A.logger.name):
            await md._on_subscription_result(
                W.SUBSCRIBE_RESULT,
                {"contract": "ag2702", "error_id": 0, "error_msg": "CTP:No Error"},
            )

        assert seen == [("ag2702", "subscribe", True, 0, "CTP:No Error")]
        assert any(
            record.levelno == logging.INFO
            and "subscribe" in record.getMessage()
            and "ag2702" in record.getMessage()
            and "error_id=0" in record.getMessage()
            for record in caplog.records
        )

    async def test_subscribe_before_start_only_records(self) -> None:
        md = A.CtpMarketData(A.CtpConfig(), FakeBus(), {"rb": _instrument()})
        md.subscribe(["rb"])
        assert md._subscribed == ["rb"]

    async def test_start_spawns_worker_with_contracts(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """父侧契约：启动 worker 子进程并传入订阅合约列表。"""
        _install_fake_mp(monkeypatch)
        _fake_worker.calls.clear()
        _fake_worker.queue_put = [{"type": W.READY, "trading_day": "20260101"}]
        monkeypatch.setattr(MD, "run_ctp_worker", _fake_worker)
        md = A.CtpMarketData(A.CtpConfig(), FakeBus(), {"rb": _instrument()})
        md.subscribe(["rb"])
        await md.start()
        assert _fake_worker.calls, "应启动 CTP worker"
        contracts, _lifetime, _mode, _has_query = _fake_worker.calls[0]
        assert contracts == ["rb"]
        assert _mode == "md"
        assert md._ready.is_set()  # READY 消息后置位
        await md.stop()

    async def test_worker_exit_triggers_restart(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """崩溃隔离核心：worker 退出 → 父进程自动重启（计数递增）。"""
        _install_fake_mp(monkeypatch)
        _fake_worker.calls.clear()
        _fake_worker.queue_put = [{"type": W.READY, "trading_day": "20260101"}]
        _fake_worker.exit_immediately = True  # 模拟崩溃
        monkeypatch.setattr(MD, "run_ctp_worker", _fake_worker)
        md = A.CtpMarketData(A.CtpConfig(), FakeBus(), {"rb": _instrument()})
        md.subscribe(["rb"])
        await md.start()
        # 监督协程每 2 秒巡检一次，等它发现 worker 退出并重启
        import asyncio

        for _ in range(40):
            if md._restart_count >= 1:
                break
            await asyncio.sleep(0.1)
        assert md._restart_count >= 1  # 监督协程已重启过
        _fake_worker.exit_immediately = False
        await md.stop()

    async def test_tick_from_worker_publishes_quote_but_no_bar(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """worker tick 只发 tick/快照，绝不发 md.bar（bar 唯一源 tq_stream）。"""
        import asyncio as _asyncio

        _install_fake_mp(monkeypatch)
        _fake_worker.calls.clear()
        _fake_worker.exit_immediately = False
        _fake_worker.queue_put = [
            {"type": W.READY, "trading_day": "20260101"},
            {"type": W.TICK, "data": _depth_dict("rb", "09:00:10", "3450")},
            {"type": W.TICK, "data": _depth_dict("rb", "09:00:30", "3455")},
            {"type": W.TICK, "data": _depth_dict("rb", "09:01:05", "3460")},
        ]
        monkeypatch.setattr(MD, "run_ctp_worker", _fake_worker)
        bus = FakeBus()
        md = A.CtpMarketData(A.CtpConfig(account_id=331), bus, {"rb": _instrument()}, interval_minutes=1)
        md.subscribe(["rb"])
        await md.start()
        for _ in range(80):
            if len(bus.ctp_snapshots) >= 3:
                break
            await _asyncio.sleep(0.02)
        # CTP 不发布 bar，避免与 TQ 的 md.bar 同 channel 混源
        assert bus.bars == []
        # P1：tick 同时上总线 + 写 Redis 快照（行情中心实时数据源）
        assert len(bus.ticks) == 3
        assert bus.ticks[-1]["symbol"] == "rb"
        # CTP 快照按账号 + 合约写 md:ctp:last，绝不写 TQ 的 md:last
        assert bus.snapshots == []
        assert len(bus.ctp_snapshots) == 3
        assert bus.ctp_snapshots[-1][0] == 331
        assert bus.ctp_snapshots[-1][1] == "rb"
        assert bus.ctp_snapshots[-1][2]["source"] == "ctp"
        assert bus.ctp_snapshots[-1][2]["account_id"] == 331
        # latest_bar 端口读法仍可用（内存聚合，未发布总线）
        assert md.latest_bar("rb", 1) is not None
        await md.stop()

    async def test_pause_then_resume_resubscribes_current_contracts(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """窗口外 pause 停 worker；恢复后按当前订阅集合重新订阅。"""
        _install_fake_mp(monkeypatch)
        _reset_fake_worker([{"type": W.READY, "trading_day": "20260101"}])
        monkeypatch.setattr(MD, "run_ctp_worker", _fake_worker)
        md = A.CtpMarketData(
            A.CtpConfig(),
            FakeBus(),
            {"rb": _instrument("rb"), "cu": _instrument("cu")},
        )
        md.subscribe(["rb"])
        await md.start()
        assert _fake_worker.calls[0][0] == ["rb"]

        assert await md.pause() is True
        assert md._worker is None

        # 窗口外控制通道仍可追加需求，恢复时必须一并重订
        md.subscribe_contracts(["cu2601"])
        assert await md.resume() is True
        assert _fake_worker.calls[-1][0] == ["rb", "cu2601"]
        await md.stop()

class TestCtpAccount:
    async def test_account_balance_requires_balance_not_available(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Balance 缺失时不得回落 Available；权益查询 fail-closed。"""
        _install_fake_mp(monkeypatch)
        # worker 收到查询指令后把响应写独立查询队列
        _reset_fake_worker([{"type": W.READY, "front_id": 1, "session_id": 2}])
        _fake_worker.query_reply_on_cmd = {
            "query_account": [
                {"type": W.ACCOUNT, "data": {"Available": "123456.78"}},
                {"type": W.ACCOUNT_DONE},
            ],
            "query_position": [{"type": W.POSITION_DONE}],
        }
        monkeypatch.setattr(A, "run_ctp_worker", _fake_worker)
        gw = A.CtpTradeGateway(A.CtpConfig(), FakeBus())
        await gw.start()
        account = A.CtpAccount(gw)
        with pytest.raises(RuntimeError, match="Balance"):
            account.balance()
        # 原始资金快照保留 Availability，但绝不冒充 Balance
        assert "Balance" not in gw.account_snapshot()
        assert account.positions() == []
        await gw.stop()

    async def test_account_requires_ready_session(self) -> None:
        gw = A.CtpTradeGateway(A.CtpConfig(), FakeBus())
        account = A.CtpAccount(gw)
        with pytest.raises(RuntimeError):
            account.balance()
