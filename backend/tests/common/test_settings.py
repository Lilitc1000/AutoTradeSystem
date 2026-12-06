"""Settings 启动期校验：outbox 运行参数下限（O1-P1）。

配置错误必须在进程启动时 fail-closed，而不是运行期静默退化。
``_env_file=None`` 隔离仓库 .env；测试环境未设置 outbox 变量时只验证显式覆盖。
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from futures_trading.common.settings import Settings


def _settings(**overrides: object) -> Settings:
    return Settings(_env_file=None, **overrides)


def test_outbox_defaults_are_valid() -> None:
    settings = _settings()
    assert settings.outbox_batch_size >= 1
    assert settings.outbox_cancel_max_age_seconds <= settings.outbox_cancel_ttl_seconds


@pytest.mark.parametrize(
    "field",
    [
        "outbox_batch_size",
        "outbox_lease_seconds",
        "outbox_ack_timeout_seconds",
        "outbox_max_attempts",
        "outbox_max_age_seconds",
        "outbox_retention_days",
        "outbox_manual_ttl_seconds",
        "outbox_strategy_ttl_seconds",
        "outbox_cancel_ttl_seconds",
        "outbox_cancel_max_age_seconds",
    ],
)
def test_outbox_positive_int_fields_reject_zero(field: str) -> None:
    with pytest.raises(ValidationError, match=field):
        _settings(**{field: 0})


def test_outbox_poll_seconds_must_be_positive() -> None:
    with pytest.raises(ValidationError, match="outbox_poll_seconds"):
        _settings(outbox_poll_seconds=0)


def test_outbox_cancel_max_age_cannot_exceed_ttl() -> None:
    with pytest.raises(ValidationError, match="outbox_cancel_max_age_seconds"):
        _settings(
            outbox_cancel_ttl_seconds=60,
            outbox_cancel_max_age_seconds=61,
        )
