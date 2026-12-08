"""账号环境：枚举与纯归一化（kernel，G-08-B0）。

``environment`` 是账号上显式声明的三态值（LIVE/SIM/UNKNOWN），由用户通过
账号 API 选择，服务端归一化后落库。本模块只放无 I/O、无业务判定的枚举与
归一化；``effective_environment``/``environment_warning`` 等 fail-closed 业务
判定留在 account 域（``trading.application.account_environment``）。

禁止用 ``md_front``/``trade_front``/账号名称推断环境；前置只用于连接与展示。
"""

from __future__ import annotations

ENVIRONMENT_LIVE = "LIVE"
ENVIRONMENT_SIM = "SIM"
ENVIRONMENT_UNKNOWN = "UNKNOWN"
VALID_ENVIRONMENTS = frozenset({ENVIRONMENT_LIVE, ENVIRONMENT_SIM, ENVIRONMENT_UNKNOWN})


def normalize_environment(raw: object) -> str:
    """原始值 → 合法存储/展示值：大写去空格，空/非法一律 UNKNOWN。"""
    value = str(raw or "").strip().upper()
    return value if value in VALID_ENVIRONMENTS else ENVIRONMENT_UNKNOWN


__all__ = [
    "ENVIRONMENT_LIVE",
    "ENVIRONMENT_SIM",
    "ENVIRONMENT_UNKNOWN",
    "VALID_ENVIRONMENTS",
    "normalize_environment",
]
