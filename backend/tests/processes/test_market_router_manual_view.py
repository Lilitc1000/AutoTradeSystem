"""行情路由：CTP 手动查看租约与换月事件用例。"""

from __future__ import annotations

import json
from datetime import datetime
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from futures_trading.trading.router import market as market_module

from ._market_router_support import (
    _manual_view_user,
    _ManualViewAccounts,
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



class TestCtpManualView:
    async def test_symbol_resolves_main_contract_and_publishes_subscribe(
        self, manual_view_env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(market_module, "resolve_main_contract", lambda _s: "cu2701")

        result = await market_module.request_ctp_manual_view(
            market_module.ManualViewIn(symbol="cu"), _manual_view_user()
        )

        assert result["ok"] is True
        assert result["account_id"] == 1
        assert result["contract"] == "cu2701"
        assert result["source"] == "MANUAL_VIEW"
        assert result["ttl_seconds"] == 60
        assert result["to_subscribe"] == ["cu2701"]
        assert result["wanted"] == ["cu2701"]

        want = manual_view_env.redis.hashes["autotrade:md:ctp:want:1"]
        record = json.loads(want["cu2701"])
        assert record["sources"] == ["MANUAL_VIEW"]
        assert record["manual_view_until"] is not None
        assert manual_view_env.redis.published == [
            (
                "autotrade:md.ctp.subscribe",
                {"account_id": 1, "contracts": ["cu2701"], "reason": "MANUAL_VIEW"},
            )
        ]

    async def test_repeat_request_renews_without_duplicate_subscribe(
        self, manual_view_env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(market_module, "resolve_main_contract", lambda _s: "cu2701")

        first = await market_module.request_ctp_manual_view(
            market_module.ManualViewIn(symbol="cu", ttl=30), _manual_view_user()
        )
        second = await market_module.request_ctp_manual_view(
            market_module.ManualViewIn(symbol="cu", ttl=30), _manual_view_user()
        )

        assert first["to_subscribe"] == ["cu2701"]
        assert second["to_subscribe"] == []
        assert second["ttl_seconds"] == 30
        assert second["expires_at"] >= first["expires_at"]
        assert len(manual_view_env.redis.published) == 1
        record = json.loads(manual_view_env.redis.hashes["autotrade:md:ctp:want:1"]["cu2701"])
        assert record["sources"] == ["MANUAL_VIEW"]

    async def test_explicit_contract_normalizes_exchange_prefix(self, manual_view_env: SimpleNamespace) -> None:
        result = await market_module.request_ctp_manual_view(
            market_module.ManualViewIn(contract="SHFE.cu2701"),
            _manual_view_user(),
        )

        assert result["symbol"] == "cu"
        assert result["contract"] == "cu2701"

    async def test_other_users_account_is_403(
        self, manual_view_env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(market_module, "resolve_main_contract", lambda _s: "cu2701")

        with pytest.raises(HTTPException) as exc:
            await market_module.request_ctp_manual_view(
                market_module.ManualViewIn(symbol="cu", account_id=7),
                _manual_view_user(),
            )

        assert exc.value.status_code == 403

    async def test_admin_can_target_other_users_account(
        self, manual_view_env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(market_module, "resolve_main_contract", lambda _s: "cu2701")

        result = await market_module.request_ctp_manual_view(
            market_module.ManualViewIn(symbol="cu", account_id=7),
            _manual_view_user(role="admin"),
        )

        assert result["account_id"] == 7
        assert "autotrade:md:ctp:want:7" in manual_view_env.redis.hashes

    async def test_missing_active_account_is_409(
        self, manual_view_env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(market_module, "AccountService", lambda *_a, **_k: _ManualViewAccounts(None))

        with pytest.raises(HTTPException) as exc:
            await market_module.request_ctp_manual_view(market_module.ManualViewIn(symbol="cu"), _manual_view_user())

        assert exc.value.status_code == 409

    async def test_unresolved_main_contract_is_409(
        self, manual_view_env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(market_module, "resolve_main_contract", lambda _s: "cu9999")

        with pytest.raises(HTTPException) as exc:
            await market_module.request_ctp_manual_view(market_module.ManualViewIn(symbol="cu"), _manual_view_user())

        assert exc.value.status_code == 409

    async def test_redis_failure_is_503(
        self, manual_view_env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(market_module, "resolve_main_contract", lambda _s: "cu2701")
        manual_view_env.redis.fail = True

        with pytest.raises(HTTPException) as exc:
            await market_module.request_ctp_manual_view(market_module.ManualViewIn(symbol="cu"), _manual_view_user())

        assert exc.value.status_code == 503

class TestRollEvents:
    """B-5：换月事件查询（只读，RollBook + validated 文件，大小写兜底）。"""

    def _write(self, tmp_path, payload: dict, name: str = "roll_events_validated.json"):
        path = tmp_path / name
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def _event(self) -> dict[str, object]:
        return {
            "ts": "2026-01-05T09:00:00+08:00",
            "old_contract": "rb2510",
            "new_contract": "rb2605",
            "old_price": "3500",
            "new_price": "3600",
            "source": "tq_daily",
            "verified": True,
        }

    @pytest.mark.asyncio
    async def test_returns_validated_events(self, tmp_path, monkeypatch) -> None:
        self._write(tmp_path, {"rb": [self._event()]})
        monkeypatch.setattr(market_module, "DATA_ROOT", tmp_path)

        result = await market_module.list_roll_events(_manual_view_user(), symbol="rb")

        assert result["symbol"] == "rb"
        assert result["source"] == "roll_events_validated.json"
        assert result["available"] is True
        assert result["status"] == "OK"
        assert result["events"] == [
            {
                "ts": "2026-01-05T09:00:00+08:00",
                "old_contract": "rb2510",
                "new_contract": "rb2605",
                "old_price": 3500.0,
                "new_price": 3600.0,
                "source": "tq_daily",
                "verified": True,
            }
        ]

    @pytest.mark.asyncio
    async def test_uppercase_event_key_matches_lowercase_symbol(self, tmp_path, monkeypatch) -> None:
        self._write(tmp_path, {"RB": [self._event()]})
        monkeypatch.setattr(market_module, "DATA_ROOT", tmp_path)

        result = await market_module.list_roll_events(_manual_view_user(), symbol="rb")

        assert result["status"] == "OK"
        assert len(result["events"]) == 1
        assert result["events"][0]["old_contract"] == "rb2510"

    @pytest.mark.asyncio
    async def test_symbol_without_events_is_explicit_empty(self, tmp_path, monkeypatch) -> None:
        self._write(tmp_path, {"hc": [self._event()]})
        monkeypatch.setattr(market_module, "DATA_ROOT", tmp_path)

        result = await market_module.list_roll_events(_manual_view_user(), symbol="rb")

        assert result["available"] is True
        assert result["status"] == "NO_EVENT_DATA"
        assert result["events"] == []

    @pytest.mark.asyncio
    async def test_key_with_empty_events_is_not_ok(self, tmp_path, monkeypatch) -> None:
        """有 symbol key 但 0 条事件：必须 NO_EVENT_IN_RANGE，不得称为 OK。"""
        self._write(tmp_path, {"rb": []})
        monkeypatch.setattr(market_module, "DATA_ROOT", tmp_path)

        result = await market_module.list_roll_events(_manual_view_user(), symbol="rb")

        assert result["available"] is True
        assert result["status"] == "NO_EVENT_IN_RANGE"
        assert result["events"] == []

    @pytest.mark.asyncio
    async def test_invalid_file_returns_roll_data_invalid(self, tmp_path, monkeypatch) -> None:
        path = tmp_path / "roll_events_validated.json"
        path.write_text("{not valid json", encoding="utf-8")
        monkeypatch.setattr(market_module, "DATA_ROOT", tmp_path)

        result = await market_module.list_roll_events(_manual_view_user(), symbol="rb")

        assert result["source"] == "roll_events_validated.json"
        assert result["available"] is False
        assert result["status"] == "ROLL_DATA_INVALID"
        assert result["events"] == []
        assert result["message"]

    @pytest.mark.asyncio
    async def test_invalid_validated_does_not_fallback_to_raw(self, tmp_path, monkeypatch) -> None:
        """validated 存在但损坏时 fail-closed，不能静默改用原始事件文件。"""
        (tmp_path / "roll_events_validated.json").write_text("{not valid json", encoding="utf-8")
        self._write(tmp_path, {"rb": [self._event()]}, name="roll_events.json")
        monkeypatch.setattr(market_module, "DATA_ROOT", tmp_path)

        result = await market_module.list_roll_events(_manual_view_user(), symbol="rb")

        assert result["source"] == "roll_events_validated.json"
        assert result["status"] == "ROLL_DATA_INVALID"
        assert result["events"] == []

    @pytest.mark.asyncio
    async def test_missing_file_returns_no_roll_data(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setattr(market_module, "DATA_ROOT", tmp_path)

        result = await market_module.list_roll_events(_manual_view_user(), symbol="rb")

        assert result["source"] is None
        assert result["available"] is False
        assert result["status"] == "NO_ROLL_DATA"
        assert result["events"] == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("symbol", ["", "   ", "x" * 33])
    async def test_invalid_symbol_is_422(self, symbol: str, tmp_path, monkeypatch) -> None:
        monkeypatch.setattr(market_module, "DATA_ROOT", tmp_path)
        with pytest.raises(HTTPException) as exc:
            await market_module.list_roll_events(_manual_view_user(), symbol=symbol)
        assert exc.value.status_code == 422
