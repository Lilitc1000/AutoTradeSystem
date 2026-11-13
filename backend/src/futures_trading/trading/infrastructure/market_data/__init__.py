"""行情快照读取适配层（F80-B）。

对外导出统一读取入口 ``QuoteSnapshotReader`` 与选源纯函数 ``select_quote``；
应用/进程代码不得直接拼 Redis key 读取行情（INV-80-3）。
"""

from .quote_reader import (
    QuoteCandidate,
    QuotePurpose,
    QuoteQuality,
    QuoteSnapshot,
    QuoteSnapshotReader,
    QuoteUnavailableReason,
    select_quote,
)

__all__ = [
    "QuoteCandidate",
    "QuotePurpose",
    "QuoteQuality",
    "QuoteSnapshot",
    "QuoteSnapshotReader",
    "QuoteUnavailableReason",
    "select_quote",
]
