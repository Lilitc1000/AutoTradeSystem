"""滚动名单的纯数据类型、原因码与响应/落库结构。

本模块无 IO：resolver 把外部数据装配成 ``CatalogSnapshot`` / ``SymbolBars``
后交给 ``evaluator.evaluate_universe``；结果对象可无损转成 API 响应或 DB 行。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any

# item decision（与表 CHECK 一致）
DECISION_MEMBER = "MEMBER"
DECISION_EXCLUDED = "EXCLUDED"
DECISION_NOT_CANDIDATE = "NOT_CANDIDATE"
DECISIONS: tuple[str, ...] = (DECISION_MEMBER, DECISION_EXCLUDED, DECISION_NOT_CANDIDATE)

# 原因码（设计 §3 流程 3/4）
REASON_MEMBER = "MEMBER"
REASON_GROUP_NOT_SELECTED = "GROUP_NOT_SELECTED"
REASON_GROUP_UNKNOWN = "GROUP_UNKNOWN"
REASON_NO_SOURCE = "NO_SOURCE"
REASON_NO_INSTRUMENT_METADATA = "NO_INSTRUMENT_METADATA"
REASON_NO_DAY_DATA = "NO_DAY_DATA"
REASON_INSUFFICIENT_HISTORY = "INSUFFICIENT_HISTORY"
REASON_MISSING_DAY_BAR = "MISSING_DAY_BAR"
REASON_DUPLICATE_DAY_BAR = "DUPLICATE_DAY_BAR"
REASON_INVALID_DAY_BAR = "INVALID_DAY_BAR"
REASON_THRESHOLD_NOT_MET = "THRESHOLD_NOT_MET"
REASON_DATA_READ_ERROR = "DATA_READ_ERROR"
REASON_UNKNOWN = "UNKNOWN"

REASON_TEXT: dict[str, str] = {
    REASON_MEMBER: "满足所选准入分组、完整窗口与成交额阈值",
    REASON_GROUP_NOT_SELECTED: "准入分组未被选中",
    REASON_GROUP_UNKNOWN: "准入分组未知（映射缺失）",
    REASON_NO_SOURCE: "该品种无行情源",
    REASON_NO_INSTRUMENT_METADATA: "缺少合约元数据（乘数等）",
    REASON_NO_DAY_DATA: "窗口内无日线数据",
    REASON_INSUFFICIENT_HISTORY: "历史交易日不足窗口长度",
    REASON_MISSING_DAY_BAR: "窗口内缺少交易日日线",
    REASON_DUPLICATE_DAY_BAR: "窗口内同一交易日出现多根日线",
    REASON_INVALID_DAY_BAR: "日线数据非法（收盘价/成交量/乘数）",
    REASON_THRESHOLD_NOT_MET: "窗口累计成交额低于阈值",
    REASON_DATA_READ_ERROR: "日线数据读取失败",
}


@dataclass(frozen=True)
class CatalogEntry:
    """一个注册品种的严格目录快照（分组/元数据缺失也保留条目以便审计）。"""

    symbol: str
    name: str
    exchange: str
    group: str
    group_label: str
    multiplier: Decimal | None = None
    tick_size: Decimal | None = None
    margin_rate: Decimal | None = None
    no_source: bool = False
    metadata_missing: bool = False


@dataclass(frozen=True)
class CatalogSnapshot:
    """严格目录快照：entries 按 symbol 升序；digest 覆盖 entries + 资格映射元数据。"""

    entries: Mapping[str, CatalogEntry]
    digest: str
    eligibility_effective_date: date | None = None
    eligibility_metadata: tuple[Mapping[str, Any], ...] = ()

    @property
    def symbols(self) -> tuple[str, ...]:
        return tuple(sorted(self.entries))


@dataclass(frozen=True)
class RawDayRow:
    """resolver 读入的窗口内原始日线行（close/volume 保持原始数值，由 domain 校验）。"""

    trading_day: date
    close: object
    volume: object


@dataclass(frozen=True)
class SymbolBars:
    """单个候选的窗口读取结果；read_error=True 表示文件读取失败（数据错误）。"""

    symbol: str
    rows: tuple[RawDayRow, ...] = ()
    read_error: bool = False
    has_file: bool = False


@dataclass(frozen=True)
class UniverseItem:
    """单品种评估 item（完整观察 + 判定原因；对应 universe_snapshot_items 一行）。"""

    symbol: str
    name: str
    eligibility_group: str
    group_label: str
    decision: str
    reason_code: str
    reason_detail: str
    multiplier: Decimal | None
    observed_days: int
    total_turnover_yuan: Decimal | None
    avg_turnover_yuan: Decimal | None
    threshold_yuan: int
    window_start: date
    window_end: date
    window_bars: tuple[dict[str, str], ...]
    input_digest: str
    missing_days: tuple[date, ...] = ()

    @property
    def evaluated(self) -> bool:
        """是否完成完整窗口评分（达到窗口且数值合法，含低于阈值者）。"""
        return self.reason_code in (REASON_MEMBER, REASON_THRESHOLD_NOT_MET)


@dataclass(frozen=True)
class UniverseResolution:
    """一次严格评估的完整结果；可转 API preview 或幂等写入快照表。"""

    policy: dict[str, Any]
    policy_hash: str
    as_of_trading_day: date
    effective_trading_day: date
    evaluated_at: datetime
    catalog_digest: str
    input_digest: str
    snapshot_hash: str
    members: tuple[dict[str, Any], ...]
    exclusions: tuple[dict[str, Any], ...]
    items: tuple[UniverseItem, ...]
    counts: dict[str, int]
    scores: tuple[dict[str, Any], ...]
    source: str = "computed"

    def to_preview_dict(self, *, source: str | None = None) -> dict[str, Any]:
        """设计 §3 preview 响应字段（日期/金额均为稳定字符串）。"""
        return {
            "policy": dict(self.policy),
            "policy_hash": self.policy_hash,
            "as_of_trading_day": self.as_of_trading_day.isoformat(),
            "effective_trading_day": self.effective_trading_day.isoformat(),
            "evaluated_at": self.evaluated_at.isoformat(),
            "catalog_digest": self.catalog_digest,
            "input_digest": self.input_digest,
            "snapshot_hash": self.snapshot_hash,
            "source": source or self.source,
            "members": [dict(item) for item in self.members],
            "exclusions": [dict(item) for item in self.exclusions],
            "counts": dict(self.counts),
        }


def empty_counts() -> dict[str, int]:
    """counts 固定键（顺序稳定）。"""
    return {
        "registered": 0,
        "in_selected_groups": 0,
        "evaluated": 0,
        "members": 0,
        "excluded": 0,
    }


__all__ = [
    "DECISIONS",
    "DECISION_EXCLUDED",
    "DECISION_MEMBER",
    "DECISION_NOT_CANDIDATE",
    "REASON_DATA_READ_ERROR",
    "REASON_DUPLICATE_DAY_BAR",
    "REASON_GROUP_NOT_SELECTED",
    "REASON_GROUP_UNKNOWN",
    "REASON_INSUFFICIENT_HISTORY",
    "REASON_INVALID_DAY_BAR",
    "REASON_MEMBER",
    "REASON_MISSING_DAY_BAR",
    "REASON_NO_DAY_DATA",
    "REASON_NO_INSTRUMENT_METADATA",
    "REASON_NO_SOURCE",
    "REASON_TEXT",
    "REASON_THRESHOLD_NOT_MET",
    "REASON_UNKNOWN",
    "CatalogEntry",
    "CatalogSnapshot",
    "RawDayRow",
    "SymbolBars",
    "UniverseItem",
    "UniverseResolution",
    "empty_counts",
]
