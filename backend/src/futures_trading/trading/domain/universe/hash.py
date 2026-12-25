"""Universe 快照/观察值/目录 hash 的纯函数定义。

hash 输入均为规范化 JSON（``strategy_contract.sha256_hex``：键排序、紧凑、
UTF-8），因此重算稳定；快照 hash 不含 evaluated_at，内容相同即同 hash。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date
from decimal import Decimal
from typing import Any

from ..strategy_contract import sha256_hex

SNAPSHOT_HASH_SCHEMA_VERSION = 1


def decimal_str(value: Decimal | int | None) -> str | None:
    """金额/数值 → 十进制字符串：不用科学计数法，去掉无意义尾零。"""
    if value is None:
        return None
    number = Decimal(value)
    if not number.is_finite():
        return str(value)
    if number == 0:
        return "0"
    text = format(number, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def catalog_digest(
    entries: Sequence[Mapping[str, Any]],
    eligibility_metadata: Sequence[Mapping[str, Any]] = (),
) -> str:
    """目录摘要：注册品种 + 资格分组 + 乘数 + 资格映射元数据（含生效日）。"""
    payload = {
        "schema_version": 1,
        "eligibility": [dict(item) for item in eligibility_metadata],
        "entries": [
            {
                "symbol": str(entry["symbol"]),
                "name": entry.get("name"),
                "exchange": entry.get("exchange"),
                "group": entry.get("group"),
                "no_source": bool(entry.get("no_source", False)),
                "metadata_missing": bool(entry.get("metadata_missing", False)),
                "multiplier": (decimal_str(entry["multiplier"]) if entry.get("multiplier") is not None else None),
            }
            for entry in sorted(entries, key=lambda item: str(item["symbol"]))
        ],
    }
    return sha256_hex(payload)


def item_input_digest(
    *,
    catalog_digest_value: str,
    symbol: str,
    window_start: date,
    window_end: date,
    multiplier: Decimal | None,
    window_bars: Sequence[Mapping[str, str]],
) -> str:
    """单品种 item 输入摘要：覆盖 catalog + 窗口原始观察（close/volume/交易日）。"""
    payload = {
        "schema_version": 1,
        "catalog_digest": catalog_digest_value,
        "symbol": symbol,
        "window_start": window_start.isoformat(),
        "window_end": window_end.isoformat(),
        "multiplier": decimal_str(multiplier) if multiplier is not None else None,
        "window_bars": [dict(item) for item in window_bars],
    }
    return sha256_hex(payload)


def snapshot_input_digest(*, catalog_digest_value: str, items: Sequence[Mapping[str, Any]]) -> str:
    """快照级 input_digest：catalog + 每个 item 的 input_digest（覆盖全部观察）。"""
    payload = {
        "schema_version": 1,
        "catalog_digest": catalog_digest_value,
        "items": [
            {"symbol": str(item["symbol"]), "input_digest": str(item["input_digest"])}
            for item in sorted(items, key=lambda item: str(item["symbol"]))
        ],
    }
    return sha256_hex(payload)


def compute_snapshot_hash(
    *,
    policy_hash: str,
    as_of: date,
    effective: date,
    catalog_digest_value: str,
    input_digest: str,
    members: Sequence[Mapping[str, Any]],
    exclusions: Sequence[Mapping[str, Any]],
    scores: Sequence[Mapping[str, Any]],
) -> str:
    """设计 §4 的 snapshot_hash 规范化输入。

    - ``members`` = 成员摘要对象列表（按分数降序，同分 symbol 升序）；
    - ``exclusions`` = ``[{"symbol","code"}]``（按 symbol 升序）；
    - ``scores`` = ``[{"symbol","total_turnover_yuan","observed_days"}]``（按 symbol 升序）。
    """
    payload = {
        "schema_version": SNAPSHOT_HASH_SCHEMA_VERSION,
        "policy_hash": policy_hash,
        "as_of": as_of.isoformat() if isinstance(as_of, date) else str(as_of),
        "effective": effective.isoformat() if isinstance(effective, date) else str(effective),
        "catalog_digest": catalog_digest_value,
        "input_digest": input_digest,
        "members": [dict(item) for item in members],
        "exclusions": [{"symbol": str(item["symbol"]), "code": str(item["code"])} for item in exclusions],
        "scores": [
            {
                "symbol": str(item["symbol"]),
                "total_turnover_yuan": str(item["total_turnover_yuan"]),
                "observed_days": int(item["observed_days"]),
            }
            for item in scores
        ],
    }
    return sha256_hex(payload)


__all__ = [
    "SNAPSHOT_HASH_SCHEMA_VERSION",
    "catalog_digest",
    "compute_snapshot_hash",
    "decimal_str",
    "item_input_digest",
    "snapshot_input_digest",
]
