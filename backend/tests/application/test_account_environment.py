"""B-014 账号环境判定与入口校验（唯一实现 + API 入参归一化）。

纯函数测试不连库；API 入参用 Pydantic 模型直接校验（router 只做透传）。
"""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from futures_trading.common.account_environment import normalize_environment
from futures_trading.trading.application.account_environment import (
    BROKER_NOT_IN_SIM_HINTS,
    effective_environment,
    environment_warning,
)
from futures_trading.trading.router.accounts import AccountIn, AccountPatch


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("SIM", "SIM"),
        ("sim", "SIM"),
        (" sim ", "SIM"),
        ("LIVE", "LIVE"),
        ("live", "LIVE"),
        ("UNKNOWN", "LIVE"),
        ("unknown", "LIVE"),
        ("", "LIVE"),
        ("   ", "LIVE"),
        ("PAPER", "LIVE"),
        (None, "LIVE"),
        (123, "LIVE"),
    ],
)
def test_effective_environment_only_explicit_sim_is_sim(
    raw: object, expected: str
) -> None:
    """INV-87-11/18：只有显式 SIM 才按 SIM；其余（含非法/空/缺失）一律 LIVE。"""
    assert effective_environment(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("sim", "SIM"),
        (" LIVE ", "LIVE"),
        ("unknown", "UNKNOWN"),
        ("PAPER", "UNKNOWN"),
        ("", "UNKNOWN"),
        (None, "UNKNOWN"),
    ],
)
def test_normalize_environment_collapses_invalid_to_unknown(
    raw: object, expected: str
) -> None:
    assert normalize_environment(raw) == expected


@pytest.mark.parametrize(
    ("raw", "broker_id", "expected"),
    [
        ("SIM", "9999", None),
        ("sim", " 9999 ", None),
        ("SIM", "8888", BROKER_NOT_IN_SIM_HINTS),
        ("LIVE", "8888", None),
        ("UNKNOWN", "9999", None),
        (None, None, None),
    ],
)
def test_environment_warning_is_hint_only(
    raw: object, broker_id: object, expected: str | None
) -> None:
    """INV-87-18：声明 SIM 但 broker 非提示集合 → 仅提示码。"""
    assert environment_warning(raw, broker_id) == expected


def _account_in_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "name": "SimNow 主账号",
        "broker_id": "9999",
        "user_id": "123456",
        "password": "s3cr3t",
        "auth_code": "0000000000000000",
        "md_front": "tcp://182.254.243.31:30011",
        "trade_front": "tcp://182.254.243.31:30001",
    }
    payload.update(overrides)
    return payload


def test_account_in_normalizes_environment_case() -> None:
    assert AccountIn(**_account_in_payload(environment="sim")).environment == "SIM"
    assert AccountIn(**_account_in_payload(environment=" live ")).environment == "LIVE"
    assert AccountIn(**_account_in_payload()).environment is None


@pytest.mark.parametrize("value", ["UNKNOWN", "PAPER", "SIMULATED"])
def test_account_in_rejects_invalid_environment(value: str) -> None:
    """入口只允许显式选择 LIVE/SIM；省略即 UNKNOWN，不允许客户端直接提交 UNKNOWN。"""
    with pytest.raises(ValidationError):
        AccountIn(**_account_in_payload(environment=value))


def test_account_patch_normalizes_and_omits_unset() -> None:
    assert AccountPatch(environment="sim").environment == "SIM"
    assert AccountPatch().model_dump(exclude_unset=True) == {}


# ---------------------------------------------------------------- F80-D 行情窗口 profile


def test_account_in_ctp_session_profile_defaults_standard() -> None:
    assert AccountIn(**_account_in_payload()).ctp_session_profile == "STANDARD"


def test_account_in_normalizes_ctp_session_profile_case() -> None:
    assert (
        AccountIn(**_account_in_payload(ctp_session_profile=" simnow_7x24 ")).ctp_session_profile
        == "SIMNOW_7X24"
    )
    assert (
        AccountIn(**_account_in_payload(ctp_session_profile=" day_only ")).ctp_session_profile
        == "DAY_ONLY"
    )


@pytest.mark.parametrize("value", ["GUESSED", "7X24", "", "   "])
def test_account_in_rejects_invalid_ctp_session_profile(value: str) -> None:
    with pytest.raises(ValidationError):
        AccountIn(**_account_in_payload(ctp_session_profile=value))


def test_account_patch_accepts_ctp_session_profile_and_keeps_others_unset() -> None:
    patch = AccountPatch(ctp_session_profile="simnow_7x24")
    assert patch.ctp_session_profile == "SIMNOW_7X24"
    assert patch.model_dump(exclude_unset=True) == {"ctp_session_profile": "SIMNOW_7X24"}
    day_only = AccountPatch(ctp_session_profile="day_only")
    assert day_only.ctp_session_profile == "DAY_ONLY"
    assert day_only.model_dump(exclude_unset=True) == {"ctp_session_profile": "DAY_ONLY"}


def test_account_patch_rejects_invalid_ctp_session_profile() -> None:
    with pytest.raises(ValidationError):
        AccountPatch(ctp_session_profile="GUESSED")
