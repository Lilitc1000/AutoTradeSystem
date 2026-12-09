"""A2b 去重门：六域 before/after 回放 harness（测试用）。

设计页 §D0b.3 / §9.3：A2b 每个重构步骤后都用同一 harness 回放
``tests/support`` 里的固定样本与真实 rb，比较 D1-D6 六域输出；
Decimal 已序列化成字符串，逐位相等，不设容差。

本模块只做采集/落盘/比较，不改业务代码；证据写
``backend/data/acceptance/202612/batch3/a2b/``（gitignored）。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from futures_trading.trading.infrastructure.market_data.parquet_store import DATA_ROOT
from tests.support import backtest_equivalence_baseline as h
from tests.support import builtin_runtime_equivalence as eq

EQUIVALENCE_EVIDENCE_DIR = DATA_ROOT / "acceptance" / "202612" / "batch3" / "a2b"
BUSINESS_SECTIONS = ("synthetic", "real")


def collect_six_domains() -> dict[str, Any]:
    """采集经典/内置两侧的 D1-D6 输出（固定样本 + 真实 rb 各周期）。"""
    synthetic: dict[str, Any] = {}
    for case in h.synthetic_cases():
        classic, builtin, _result = eq.synthetic_fields(case)
        synthetic[case.name] = {"classic": classic, "builtin": builtin}

    real: dict[str, Any] = {}
    for interval in h.REAL_RB_INTERVALS:
        if eq.real_data_missing(interval):
            real[interval] = {"status": "BLOCKED"}
            continue
        classic, builtin, _report, _result = eq.real_fields(interval)
        real[interval] = {"classic": classic, "builtin": builtin}

    return {
        "env": h.environment_manifest(),
        "params": {
            "synthetic": "tests.support.backtest_equivalence_baseline.synthetic_cases",
            "real_rb": {
                "start": h.REAL_RB_START.isoformat(),
                "end": h.REAL_RB_END.isoformat(),
                "intervals": list(h.REAL_RB_INTERVALS),
                "params": dict(h.DEFAULT_PARAMS),
            },
            "cost_model": "tests.support.cost.legacy_cost_model(symbol='rb')",
        },
        "synthetic": synthetic,
        "real": real,
    }


def diff_payload(before: Mapping[str, Any], after: Mapping[str, Any]) -> list[str]:
    """只比较六域业务区块；env 元数据（commit/时间）不参与零漂移判定。"""
    diffs: list[str] = []
    for section in BUSINESS_SECTIONS:
        diffs.extend(
            h.diff_payload(before.get(section), after.get(section), f"$.{section}")
        )
    return diffs


def business_digest(payload: Mapping[str, Any]) -> str:
    """六域业务区块的稳定摘要（不含 env/commit/时间，供仓库内冻结断言）。"""
    body = {section: payload.get(section) for section in BUSINESS_SECTIONS}
    canonical = h._canonical_json(body)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def write_evidence(payload: Mapping[str, Any], name: str) -> Path:
    EQUIVALENCE_EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
    path = EQUIVALENCE_EVIDENCE_DIR / name
    path.write_text(
        json.dumps(h._jsonable(payload), ensure_ascii=False, indent=2, sort_keys=True),
        encoding="utf-8",
    )
    return path


def read_evidence(name: str) -> dict[str, Any]:
    path = EQUIVALENCE_EVIDENCE_DIR / name
    return json.loads(path.read_text(encoding="utf-8"))


def replay(name: str) -> list[str]:
    """采集当前实现并与已冻结的 before.json 比较，返回差异列表。"""
    after = collect_six_domains()
    write_evidence(after, name)
    return diff_payload(read_evidence("before.json"), after)


__all__ = [
    "EQUIVALENCE_EVIDENCE_DIR",
    "BUSINESS_SECTIONS",
    "business_digest",
    "collect_six_domains",
    "diff_payload",
    "read_evidence",
    "replay",
    "write_evidence",
]
