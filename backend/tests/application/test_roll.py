"""换月事件集中入口（B-5）：roll_adjust 合法值集合与事件文件路径优先级。

覆盖 ``application.roll`` 的唯一来源：
- ``ROLL_ADJUST_MODES`` / ``validate_roll_adjust``（router/scan/spec/builtin/
  ``adjust_bars`` 共用）；
- ``resolve_roll_events_path`` / ``RollBook.load_default``（validated 优先，
  缺失回落原文件）；
- 文件缺失返回 ``source_present=False`` 的空 book，而不是伪装成损坏。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from futures_trading.common.errors import ValidationError
from futures_trading.trading.application.roll import (
    DEFAULT_ROLL_ADJUST,
    ROLL_ADJUST_MODES,
    ROLL_EVENTS_FILENAME,
    ROLL_EVENTS_VALIDATED_FILENAME,
    RollBook,
    resolve_roll_events_path,
    validate_roll_adjust,
)


def _event() -> dict[str, object]:
    return {
        "ts": "2026-01-05T09:00:00+08:00",
        "old_contract": "rb2510",
        "new_contract": "rb2605",
        "old_price": "3500",
        "new_price": "3600",
    }


def _write(path: Path, payload: dict[str, object]) -> None:
    path.write_text(json.dumps(payload), encoding="utf-8")


class TestValidateRollAdjust:
    @pytest.mark.parametrize("mode", ROLL_ADJUST_MODES)
    def test_accepts_each_mode(self, mode: str) -> None:
        assert validate_roll_adjust(mode) == mode

    def test_default_is_member(self) -> None:
        assert DEFAULT_ROLL_ADJUST in ROLL_ADJUST_MODES

    def test_rejects_unknown_mode(self) -> None:
        with pytest.raises(ValidationError, match="roll_adjust"):
            validate_roll_adjust("backward")

    def test_adjust_bars_uses_same_validation(self) -> None:
        with pytest.raises(ValidationError, match="roll_adjust"):
            RollBook({}).adjust_bars([], mode="backward")


class TestResolveRollEventsPath:
    def test_uses_validated_when_both_exist(self, tmp_path: Path) -> None:
        validated = tmp_path / ROLL_EVENTS_VALIDATED_FILENAME
        _write(validated, {})
        _write(tmp_path / ROLL_EVENTS_FILENAME, {})
        assert resolve_roll_events_path(tmp_path) == validated

    def test_missing_validated_does_not_fall_back_to_legacy(self, tmp_path: Path) -> None:
        _write(tmp_path / ROLL_EVENTS_FILENAME, {})
        assert resolve_roll_events_path(tmp_path) == tmp_path / ROLL_EVENTS_VALIDATED_FILENAME

    def test_returns_validated_path_when_none_exist(self, tmp_path: Path) -> None:
        assert resolve_roll_events_path(tmp_path) == tmp_path / ROLL_EVENTS_VALIDATED_FILENAME


class TestRollBookLoadDefault:
    def test_loads_only_validated_and_ignores_legacy(self, tmp_path: Path) -> None:
        _write(tmp_path / ROLL_EVENTS_VALIDATED_FILENAME, {"rb": [_event()]})
        _write(tmp_path / ROLL_EVENTS_FILENAME, {"hc": [_event()]})

        book = RollBook.load_default(tmp_path)

        assert book.source_present is True
        assert book.has_symbol("rb")
        assert not book.has_symbol("hc")

    def test_missing_validated_does_not_read_legacy(self, tmp_path: Path) -> None:
        _write(tmp_path / ROLL_EVENTS_FILENAME, {"hc": [_event()]})

        book = RollBook.load_default(tmp_path)

        assert book.source_present is False
        assert not book.has_symbol("hc")

    def test_missing_files_is_empty_not_invalid(self, tmp_path: Path) -> None:
        book = RollBook.load_default(tmp_path)

        assert book.source_present is False
        assert book.has_symbol("rb") is False
        assert book.events("rb") == []
