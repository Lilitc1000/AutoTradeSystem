"""风险事件严重度（``risk_events.severity`` / 回测风险事件报告）。

值直接落库并出现在 API 响应中；禁止再使用 ``P0``/``P1``/``P2`` 旧码。
"""

from enum import StrEnum


class RiskSeverity(StrEnum):
    """风险事件严重度（由高到低）。"""

    CRITICAL = "CRITICAL"
    HIGH = "HIGH"
    MEDIUM = "MEDIUM"
    LOW = "LOW"
    INFO = "INFO"
