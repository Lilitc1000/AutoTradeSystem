#!/usr/bin/env python3
"""识别 L7 次主连在每个交易日的真实底层合约（只读诊断，不写生产文件）。

背景：`fetch_secondary_contract_map.py` 按日线成交量推断“次主力”，只能给出
候选/兜底，不能证明 L7 bar 来自哪张真实合约。本脚本直接用本地
`bars_l7/1m/<symbol>.parquet` 的 L7 分钟 bar 与 TQ 具体合约 1m bar 做精确
匹配（时间戳 + close/volume/close_oi），得到每个 bar 日对应的真实合约。

匹配口径（2026-11-28 实测）：
- TQ 1m `datetime` 是 UTC 纳秒纪元，统一转 `Asia/Shanghai` 后再比较；
  本脚本不做任何 +8 手工偏移。
- 核心字段 = `close` + `volume` + `close_oi`：TQ 1m 的 `open` 等于上一根
  close（不是本分钟第一笔），与 L7（TDX/ExHq）的分钟 open 系统性不同；
  `high/low` 也可能因两个数据源的 tick 差异偶发不等。因此 open/high/low
  只作为 `strict_matched` 辅助统计，不参与合约判定。
- 组键 = L7 bar 的 CST **自然日**（`ts.date()`）。L7 写入时夜盘已按 TDX
  口径归自然日（周五夜盘=周五、凌晨=次日自然日），对无夜盘品种（jd）即
  交易日；夜盘跨零点品种的凌晨段会单独成组，接入 roll_events 前需按
  `trading_day_of` 再做交易日合并（本批只输出诊断）。
- 1m 匹配不足（无合格候选）时，才用 L7 日线/该日末根 close+OI 与 TQ
  具体合约日线做近似，标记 `confidence=medium`；仍不唯一则 `unknown`。

输出结构（`--out`）：
  {"jd": {"2026-11-20": {"contract": "jd2612", "confidence": "exact",
                          "source": "exact_1m", "matched": 223,
                          "total": 225, "scores": [...]}, ...},
   "_audit": {...}}
`_audit` 是保留键（非品种），包含参数、L7 文件、候选数与失败原因；本批默认
只写 `/tmp`，**不写** `backend/data/l7_underlying_history.json`。

用法（app 容器内，TQ 凭证从环境变量读取，不打印）：
  PYTHONPATH=src python3 scripts/data/resolve_l7_underlying.py --symbols jd
  PYTHONPATH=src python3 scripts/data/resolve_l7_underlying.py \
      --symbols jd --days 8000 --out /tmp/l7_underlying_jd.json --dry-run
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, cast

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from futures_trading.common.contract_key import contract_key  # noqa: E402
from futures_trading.common.instrument_registry import get_instrument  # noqa: E402
from futures_trading.trading.infrastructure.parquet_store import DATA_ROOT  # noqa: E402

DEFAULT_SYMBOLS = "jd"
DEFAULT_L7_ROOT = DATA_ROOT / "bars_l7"
MAX_MINUTE_BARS = 8000  # TQ get_kline_serial 1m 单次上限
MAX_DAILY_BARS = 800
MIN_RATIO = 0.5
MIN_BARS = 3
DAILY_CLOSE_REL = 0.005
DAILY_OI_REL = 0.10
AUDIT_KEY = "_audit"
MIN_VALID_DATE = date(2000, 1, 1)
FLOAT_TOL = 1e-6
RATIO_TOL = 1e-9


@dataclass(frozen=True)
class L7Minute:
    """L7 1m bar（只保留匹配所需字段）。"""

    ts: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float
    open_interest: float


@dataclass(frozen=True)
class TqMinute:
    """TQ 具体合约 1m bar；ts 已归一为 CST naive 时间。"""

    ts: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float
    close_oi: float


@dataclass(frozen=True)
class TqDaily:
    """TQ 具体合约日线摘要；day 为 CST 交易日。"""

    day: date
    close: float
    close_oi: float


@dataclass(frozen=True)
class L7Daily:
    """L7 日线摘要（`bars_l7/day`，仅作日线近似的参考值）。"""

    day: date
    close: float
    volume: float
    open_interest: float


@dataclass(frozen=True)
class MinuteScore:
    """单合约单日的 1m 匹配得分。"""

    contract: str
    matched: int
    total: int
    strict_matched: int
    present: int
    oi_missing: int = 0

    @property
    def ratio(self) -> float:
        return self.matched / self.total if self.total else 0.0


@dataclass(frozen=True)
class DailyScore:
    """单合约单日的日线近似得分；distance 越小越接近。"""

    contract: str
    close_rel: float
    oi_rel: float
    oi_missing: bool = False

    @property
    def distance(self) -> float:
        return self.close_rel + self.oi_rel

    @property
    def exact(self) -> bool:
        return self.close_rel <= FLOAT_TOL and (self.oi_missing or self.oi_rel <= FLOAT_TOL)


@dataclass(frozen=True)
class L7Reference:
    """某日 L7 的收盘/持仓参考值（日线优先，缺失时用 1m 末根）。"""

    close: float
    open_interest: float
    source: str
    oi_known: bool


@dataclass(frozen=True)
class ContractChoice:
    """候选选择结果；contract 为 None 表示不判定。"""

    contract: str | None
    status: str  # exact|medium|ambiguous|none
    reason: str


@dataclass(frozen=True)
class DayResult:
    """单个 bar 日的最终判定；可直接序列化为输出条目。"""

    day: date
    contract: str | None
    confidence: str  # exact|medium|unknown
    source: str  # exact_1m|daily_approx|unknown
    matched: int
    total: int
    reason: str
    scores: tuple[MinuteScore, ...]
    daily_scores: tuple[DailyScore, ...]
    l7_reference: L7Reference | None

    def as_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "contract": self.contract,
            "confidence": self.confidence,
            "source": self.source,
            "matched": self.matched,
            "total": self.total,
            "reason": self.reason,
        }
        if self.scores:
            payload["scores"] = [
                {
                    "contract": score.contract,
                    "matched": score.matched,
                    "total": score.total,
                    "ratio": round(score.ratio, 6),
                    "strict_matched": score.strict_matched,
                    "present": score.present,
                    "oi_missing": score.oi_missing,
                }
                for score in self.scores
            ]
        if self.daily_scores:
            payload["daily_scores"] = [
                {
                    "contract": score.contract,
                    "close_rel": round(score.close_rel, 6),
                    "oi_rel": round(score.oi_rel, 6),
                    "distance": round(score.distance, 6),
                    "oi_missing": score.oi_missing,
                }
                for score in self.daily_scores
            ]
        if self.l7_reference is not None:
            payload["l7_reference"] = {
                "close": self.l7_reference.close,
                "open_interest": self.l7_reference.open_interest,
                "source": self.l7_reference.source,
                "oi_known": self.l7_reference.oi_known,
            }
        return payload


# ---------------------------------------------------------------------------
# 时间归一与 DataFrame 提取
# ---------------------------------------------------------------------------


def normalize_tq_minute_ts(raw_ns: object) -> datetime | None:
    """TQ 1m 纳秒时间戳（UTC 纪元）→ CST naive 时间。

    TQ 的 `datetime` 是 UTC 纳秒；容器内禁止自行 +8，必须显式
    `tz_convert("Asia/Shanghai")` 后再取 naive 值。
    """
    try:
        value = int(cast(Any, raw_ns))
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None
    stamp = pd.to_datetime(value, unit="ns", utc=True)
    if pd.isna(stamp):
        return None
    return cast(datetime, stamp.tz_convert("Asia/Shanghai").tz_localize(None).to_pydatetime())


def normalize_tq_daily_date(raw_ns: object) -> date | None:
    """TQ 日线纳秒时间戳 → CST 交易日。

    TQ 日线 timestamp 是 UTC 16:00（对应下一 CST 交易日 00:00），必须先转
    Asia/Shanghai 再取 date；直接 `dt.date()` 会得到前一自然日。
    """
    try:
        value = int(cast(Any, raw_ns))
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None
    stamp = pd.to_datetime(value, unit="ns", utc=True)
    if pd.isna(stamp):
        return None
    return cast(date, stamp.tz_convert("Asia/Shanghai").date())


def _to_float(value: object) -> float:
    """数值字段 → 有限 float；缺失/NaN/inf 统一记 0。"""
    try:
        number = float(cast(Any, value))
    except (TypeError, ValueError):
        return 0.0
    return number if math.isfinite(number) else 0.0


def _to_optional_float(value: object) -> float:
    """数值字段 → float；缺失/NaN/inf 保留 NaN（用于 OI 缺失判定）。"""
    try:
        number = float(cast(Any, value))
    except (TypeError, ValueError):
        return float("nan")
    return number if math.isfinite(number) else float("nan")


def _field(row: object, name: str) -> object:
    return getattr(row, name, None)


def extract_l7_minutes(frame: object) -> list[L7Minute]:
    """从 L7 1m DataFrame 提取分钟 bar；ts 无效的行丢弃。

    早期 L7 1m（10-27~11-02）的 `open_interest` 大量为 NaN，必须保留 NaN
    而不是记 0，否则会被误判成“OI 与真实合约不一致”。
    """
    if frame is None or bool(getattr(frame, "empty", True)):
        return []
    bars: list[L7Minute] = []
    for row in cast(Any, frame).itertuples(index=False):
        ts = pd.to_datetime(_field(row, "ts"), errors="coerce")
        if pd.isna(ts):
            continue
        bars.append(
            L7Minute(
                ts=cast(datetime, ts.to_pydatetime()),
                open=_to_float(_field(row, "open")),
                high=_to_float(_field(row, "high")),
                low=_to_float(_field(row, "low")),
                close=_to_float(_field(row, "close")),
                volume=_to_float(_field(row, "volume")),
                open_interest=_to_optional_float(_field(row, "open_interest")),
            )
        )
    bars.sort(key=lambda bar: bar.ts)
    return bars


def extract_l7_daily(frame: object) -> dict[date, L7Daily]:
    """从 L7 日线 DataFrame 提取 {交易日: L7Daily}；无效日期丢弃。"""
    if frame is None or bool(getattr(frame, "empty", True)):
        return {}
    out: dict[date, L7Daily] = {}
    for row in cast(Any, frame).itertuples(index=False):
        ts = pd.to_datetime(_field(row, "ts"), errors="coerce")
        if pd.isna(ts):
            continue
        day = cast(date, ts.date())
        if day <= MIN_VALID_DATE:
            continue
        out[day] = L7Daily(
            day=day,
            close=_to_float(_field(row, "close")),
            volume=_to_float(_field(row, "volume")),
            open_interest=_to_optional_float(_field(row, "open_interest")),
        )
    return out


def extract_tq_minutes(frame: object) -> list[TqMinute]:
    """从 TQ 1m DataFrame 提取分钟 bar；无效/1970 padding 行丢弃。"""
    if frame is None or bool(getattr(frame, "empty", True)):
        return []
    bars: list[TqMinute] = []
    for row in cast(Any, frame).itertuples(index=False):
        ts = normalize_tq_minute_ts(_field(row, "datetime"))
        if ts is None:
            continue
        bars.append(
            TqMinute(
                ts=ts,
                open=_to_float(_field(row, "open")),
                high=_to_float(_field(row, "high")),
                low=_to_float(_field(row, "low")),
                close=_to_float(_field(row, "close")),
                volume=_to_float(_field(row, "volume")),
                close_oi=_to_float(_field(row, "close_oi")),
            )
        )
    bars.sort(key=lambda bar: bar.ts)
    return bars


def extract_tq_daily(frame: object) -> dict[date, TqDaily]:
    """从 TQ 日线 DataFrame 提取 {交易日: TqDaily}；无效/1970 padding 丢弃。"""
    if frame is None or bool(getattr(frame, "empty", True)):
        return {}
    out: dict[date, TqDaily] = {}
    for row in cast(Any, frame).itertuples(index=False):
        day = normalize_tq_daily_date(_field(row, "datetime"))
        if day is None or day <= MIN_VALID_DATE:
            continue
        out[day] = TqDaily(
            day=day,
            close=_to_float(_field(row, "close")),
            close_oi=_to_float(_field(row, "close_oi")),
        )
    return out


# ---------------------------------------------------------------------------
# 分组、评分与候选选择
# ---------------------------------------------------------------------------


def group_l7_by_day(bars: Iterable[L7Minute]) -> dict[date, list[L7Minute]]:
    """按 bar ts 的 CST 自然日分组（夜盘归属见模块 docstring）。"""
    grouped: dict[date, list[L7Minute]] = {}
    for bar in bars:
        grouped.setdefault(bar.ts.date(), []).append(bar)
    for rows in grouped.values():
        rows.sort(key=lambda bar: bar.ts)
    return grouped


def _same(left: float, right: float) -> bool:
    return math.isfinite(left) and math.isfinite(right) and abs(left - right) <= FLOAT_TOL


def score_minutes(
    contract: str, l7_bars: Sequence[L7Minute], tq_by_ts: Mapping[datetime, TqMinute]
) -> MinuteScore:
    """单合约单日 1m 精确匹配：ts 存在且 close/volume/close_oi 相等。

    open/high/low 只累计到 strict_matched，不参与判定（见模块 docstring）。
    L7 自身 OI 缺失（NaN）时只比较 close+volume，并累计 `oi_missing`；
    缺失不是“不一致”，但也不能凭缺失 OI 证明 OI 一致。
    """
    matched = strict = present = oi_missing = 0
    for bar in l7_bars:
        candidate = tq_by_ts.get(bar.ts)
        if candidate is None:
            continue
        present += 1
        oi_known = math.isfinite(bar.open_interest)
        oi_match = (not oi_known) or _same(bar.open_interest, candidate.close_oi)
        if _same(bar.close, candidate.close) and _same(bar.volume, candidate.volume) and oi_match:
            matched += 1
            if not oi_known:
                oi_missing += 1
            if (
                _same(bar.open, candidate.open)
                and _same(bar.high, candidate.high)
                and _same(bar.low, candidate.low)
            ):
                strict += 1
    return MinuteScore(
        contract=contract,
        matched=matched,
        total=len(l7_bars),
        strict_matched=strict,
        present=present,
        oi_missing=oi_missing,
    )


def choose_from_minute_scores(
    scores: Mapping[str, MinuteScore], *, min_ratio: float = MIN_RATIO, min_bars: int = MIN_BARS
) -> ContractChoice:
    """按 1m 匹配比例选唯一领先合约；同比例/低于阈值均不判定。"""
    qualified = [
        score
        for score in scores.values()
        if score.total > 0 and score.matched >= min_bars and score.ratio >= min_ratio
    ]
    if not qualified:
        return ContractChoice(None, "none", "no_qualified_minute_match")
    qualified.sort(key=lambda score: (-score.ratio, -score.matched, contract_key(score.contract)))
    first = qualified[0]
    if len(qualified) > 1 and abs(qualified[1].ratio - first.ratio) <= RATIO_TOL:
        return ContractChoice(
            None, "ambiguous", f"tie:{first.contract}/{qualified[1].contract}"
        )
    return ContractChoice(first.contract, "exact", "")


def score_daily(
    contract: str, reference: L7Reference, bar: TqDaily | None
) -> DailyScore | None:
    """单个合约日线相对误差；无该日数据返回 None。

    L7 参考 OI 缺失时只比 close（`oi_missing=True`），不允许用 0 冒充。
    """
    if bar is None:
        return None
    close_base = abs(reference.close) if abs(reference.close) > FLOAT_TOL else 1.0
    oi_missing = not reference.oi_known
    if oi_missing:
        oi_rel = 0.0
    else:
        oi_base = abs(reference.open_interest) if abs(reference.open_interest) > FLOAT_TOL else 1.0
        oi_rel = abs(bar.close_oi - reference.open_interest) / oi_base
    return DailyScore(
        contract=contract,
        close_rel=abs(bar.close - reference.close) / close_base,
        oi_rel=oi_rel,
        oi_missing=oi_missing,
    )


def choose_from_daily_scores(scores: Mapping[str, DailyScore]) -> ContractChoice:
    """日线近似：优先完全相等，否则在阈值内取唯一最小距离。"""
    if not scores:
        return ContractChoice(None, "none", "no_daily_candidate")

    exact = [score for score in scores.values() if score.exact]
    if exact:
        exact.sort(key=lambda score: contract_key(score.contract))
        if len(exact) > 1:
            return ContractChoice(None, "ambiguous", f"tie:{exact[0].contract}/{exact[1].contract}")
        return ContractChoice(exact[0].contract, "medium", "daily_exact")

    qualified = [
        score
        for score in scores.values()
        if (
            score.oi_missing
            and score.close_rel <= FLOAT_TOL  # OI 缺失时只接受 close 完全相等
        )
        or (
            not score.oi_missing
            and score.close_rel <= DAILY_CLOSE_REL
            and score.oi_rel <= DAILY_OI_REL
        )
    ]
    if not qualified:
        return ContractChoice(None, "none", "no_daily_within_threshold")
    qualified.sort(key=lambda score: (score.distance, contract_key(score.contract)))
    first = qualified[0]
    if len(qualified) > 1 and abs(qualified[1].distance - first.distance) <= RATIO_TOL:
        return ContractChoice(
            None, "ambiguous", f"tie:{first.contract}/{qualified[1].contract}"
        )
    return ContractChoice(first.contract, "medium", "daily_nearest")


def resolve_day(
    day: date,
    l7_bars: Sequence[L7Minute],
    minute_index: Mapping[str, Mapping[datetime, TqMinute]],
    daily_by_contract: Mapping[str, Mapping[date, TqDaily]],
    l7_daily: Mapping[date, L7Daily],
    *,
    min_ratio: float = MIN_RATIO,
    min_bars: int = MIN_BARS,
) -> DayResult:
    """单个 bar 日：1m 精确匹配优先，失败后日线近似，仍不唯一则 unknown。"""
    minute_scores = {
        contract: score_minutes(contract, l7_bars, index)
        for contract, index in minute_index.items()
    }
    # 只保留有 ts 交集或数值匹配的候选，避免输出几十个全 0 合约
    visible = tuple(
        sorted(
            (
                score
                for score in minute_scores.values()
                if score.present > 0 or score.matched > 0
            ),
            key=lambda score: (-score.ratio, -score.matched, contract_key(score.contract)),
        )
    )

    choice = choose_from_minute_scores(minute_scores, min_ratio=min_ratio, min_bars=min_bars)
    if choice.status == "exact" and choice.contract is not None:
        score = minute_scores[choice.contract]
        reason = f"l7_oi_missing:{score.oi_missing}" if score.oi_missing else ""
        return DayResult(
            day=day,
            contract=choice.contract,
            confidence="exact",
            source="exact_1m",
            matched=score.matched,
            total=score.total,
            reason=reason,
            scores=visible,
            daily_scores=(),
            l7_reference=None,
        )
    if choice.status == "ambiguous":
        return DayResult(
            day=day,
            contract=None,
            confidence="unknown",
            source="unknown",
            matched=0,
            total=len(l7_bars),
            reason=f"minute_ambiguous:{choice.reason}",
            scores=visible,
            daily_scores=(),
            l7_reference=None,
        )

    reference = l7_reference_for(day, l7_bars, l7_daily)
    if reference is None:
        return DayResult(
            day=day,
            contract=None,
            confidence="unknown",
            source="unknown",
            matched=0,
            total=len(l7_bars),
            reason="no_l7_daily_reference",
            scores=visible,
            daily_scores=(),
            l7_reference=None,
        )

    daily_scores_raw = {
        contract: daily_score
        for contract, bars in daily_by_contract.items()
        if (daily_score := score_daily(contract, reference, bars.get(day))) is not None
    }
    daily_scores = tuple(
        sorted(
            daily_scores_raw.values(),
            key=lambda item: (item.distance, contract_key(item.contract)),
        )
    )
    daily_choice = choose_from_daily_scores(daily_scores_raw)
    if daily_choice.contract is not None and daily_choice.status == "medium":
        return DayResult(
            day=day,
            contract=daily_choice.contract,
            confidence="medium",
            source="daily_approx",
            matched=0,
            total=len(l7_bars),
            reason=daily_choice.reason,
            scores=visible,
            daily_scores=daily_scores[:5],
            l7_reference=reference,
        )
    reason = (
        f"daily_ambiguous:{daily_choice.reason}"
        if daily_choice.status == "ambiguous"
        else f"daily_unresolved:{daily_choice.reason}"
    )
    return DayResult(
        day=day,
        contract=None,
        confidence="unknown",
        source="unknown",
        matched=0,
        total=len(l7_bars),
        reason=reason,
        scores=visible,
        daily_scores=daily_scores[:5],
        l7_reference=reference,
    )


def l7_reference_for(
    day: date, l7_bars: Sequence[L7Minute], l7_daily: Mapping[date, L7Daily]
) -> L7Reference | None:
    """某日 L7 的收盘/持仓参考值：日线优先，缺失时用该日末根 1m。"""
    bar = l7_daily.get(day)
    if bar is not None:
        return L7Reference(
            bar.close, _to_float(bar.open_interest), "l7_day", math.isfinite(bar.open_interest)
        )
    last = max(l7_bars, key=lambda item: item.ts, default=None)
    if last is None:
        return None
    return L7Reference(
        last.close, _to_float(last.open_interest), "l7_last_1m", math.isfinite(last.open_interest)
    )


# ---------------------------------------------------------------------------
# 输出合并与审计
# ---------------------------------------------------------------------------


def merge_results(
    existing: Mapping[str, Mapping[str, Mapping[str, Any]]],
    new: Mapping[str, Mapping[str, Mapping[str, Any]]],
) -> dict[str, dict[str, dict[str, Any]]]:
    """旧结果为底、新结果覆盖同一品种同日；旧品种/旧日期原样保留。"""
    merged: dict[str, dict[str, dict[str, Any]]] = {
        symbol: {day: dict(entry) for day, entry in days.items()}
        for symbol, days in existing.items()
    }
    for symbol, days in new.items():
        target = merged.setdefault(symbol, {})
        for day, entry in days.items():
            target[day] = dict(entry)
    return merged


def _atomic_write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def default_out(symbols: Sequence[str]) -> Path:
    if len(symbols) == 1:
        return Path(f"/tmp/l7_underlying_{symbols[0]}.json")
    return Path("/tmp/l7_underlying.json")


# ---------------------------------------------------------------------------
# L7 / TQ 数据读取
# ---------------------------------------------------------------------------


def read_l7_minutes(l7_root: Path, symbol: str) -> tuple[list[L7Minute], Path]:
    """读取 L7 1m parquet；文件不存在/为空返回空列表。"""
    path = l7_root / "1m" / f"{symbol}.parquet"
    if not path.exists():
        return [], path
    frame = pd.read_parquet(path)
    return extract_l7_minutes(frame), path


def read_l7_daily(l7_root: Path, symbol: str) -> dict[date, L7Daily]:
    """读取 L7 日线 parquet；文件不存在/为空返回空映射。"""
    path = l7_root / "day" / f"{symbol}.parquet"
    if not path.exists():
        return {}
    frame = pd.read_parquet(path)
    return extract_l7_daily(frame)


def _normalize_contract(raw: object) -> str:
    text = str(raw or "")
    return text.split(".")[-1] if "." in text else text


def fetch_tq_data(
    api: Any, symbol: str, days: int, daily_days: int
) -> tuple[dict[str, Mapping[datetime, TqMinute]], dict[str, Mapping[date, TqDaily]], list[str]]:
    """拉取该品种全部具体合约的 1m/日线；单合约失败只记录、不中断。"""
    instrument = get_instrument(symbol)
    exchange = instrument.exchange.value
    try:
        quotes = api.query_quotes(
            ins_class="FUTURE", exchange_id=exchange, product_id=symbol
        )
    except Exception as exc:  # noqa: BLE001 - 拉取失败由调用方跳过该品种
        raise ValueError(f"query_quotes 失败：{str(exc)[:120]}") from exc

    minute_index: dict[str, Mapping[datetime, TqMinute]] = {}
    daily_map: dict[str, Mapping[date, TqDaily]] = {}
    failed: list[str] = []
    continuous = contract_key(f"{symbol}9999")
    for raw in quotes:
        contract = _normalize_contract(raw)
        if not contract or contract_key(contract) == continuous:
            continue
        tq_symbol = str(raw) if "." in str(raw) else f"{exchange}.{contract}"
        try:
            minute_frame = api.get_kline_serial(tq_symbol, 60, data_length=days)
            minute_bars = extract_tq_minutes(minute_frame)
            if minute_bars:
                minute_index[contract] = {bar.ts: bar for bar in minute_bars}
        except Exception as exc:  # noqa: BLE001 - 单合约 1m 失败继续
            failed.append(f"{contract}:1m:{str(exc)[:60]}")
        try:
            daily_frame = api.get_kline_serial(tq_symbol, 86400, data_length=daily_days)
            daily_bars = extract_tq_daily(daily_frame)
            if daily_bars:
                daily_map[contract] = daily_bars
        except Exception as exc:  # noqa: BLE001 - 单合约日线失败继续
            failed.append(f"{contract}:day:{str(exc)[:60]}")
    return minute_index, daily_map, failed


def build_symbol_output(
    *,
    l7_root: Path,
    symbol: str,
    days: int,
    daily_days: int,
    min_ratio: float,
    min_bars: int,
    api: Any,
) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """识别单个品种的全部 bar 日，返回 (日期条目, 审计)。"""
    l7_minutes, l7_path = read_l7_minutes(l7_root, symbol)
    audit: dict[str, Any] = {
        "l7_file": str(l7_path),
        "l7_exists": l7_path.exists(),
        "l7_bars": len(l7_minutes),
        "candidates": 0,
        "failed": [],
        "counts": {"exact": 0, "medium": 0, "unknown": 0},
    }
    if not l7_minutes:
        audit["skipped"] = "L7 1m 文件不存在或为空"
        return {}, audit

    l7_daily = read_l7_daily(l7_root, symbol)
    minute_index, daily_map, failed = fetch_tq_data(api, symbol, days, daily_days)
    audit.update(
        candidates=len(minute_index),
        daily_candidates=len(daily_map),
        failed=failed,
    )
    if not minute_index and not daily_map:
        audit["skipped"] = "未取得任何 TQ 具体合约行情"
        return {}, audit

    grouped = group_l7_by_day(l7_minutes)
    results: dict[str, dict[str, Any]] = {}
    for day in sorted(grouped):
        result = resolve_day(
            day,
            grouped[day],
            minute_index,
            daily_map,
            l7_daily,
            min_ratio=min_ratio,
            min_bars=min_bars,
        )
        results[day.isoformat()] = result.as_dict()
        audit["counts"][result.confidence] += 1
    audit["days"] = len(results)
    audit["date_range"] = [min(results), max(results)] if results else []
    return results, audit


def _load_existing(path: Path) -> dict[str, dict[str, dict[str, Any]]]:
    """读取已有输出（若存在）；损坏/结构异常时 fail-closed，不覆盖。"""
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"现有输出不可读/损坏：{exc}") from exc
    if not isinstance(raw, dict):
        raise ValueError("现有输出顶层不是对象")
    out: dict[str, dict[str, dict[str, Any]]] = {}
    for symbol, days in raw.items():
        if symbol == AUDIT_KEY:
            continue
        if not isinstance(days, dict):
            raise ValueError(f"品种 {symbol} 的日期映射不是对象")
        out[str(symbol)] = {
            str(day): dict(entry) for day, entry in days.items() if isinstance(entry, dict)
        }
    return out


def main() -> int:
    parser = argparse.ArgumentParser(
        description="用 L7 1m 与 TQ 具体合约精确匹配，识别 L7 每日真实底层合约"
    )
    parser.add_argument(
        "--symbols", default=DEFAULT_SYMBOLS, help=f"逗号分隔；默认 {DEFAULT_SYMBOLS}"
    )
    parser.add_argument("--days", type=int, default=MAX_MINUTE_BARS, help="TQ 1m 回溯根数（上限 8000）")
    parser.add_argument("--daily-days", type=int, default=MAX_DAILY_BARS, help="TQ 日线回溯根数（上限 800）")
    parser.add_argument("--l7-root", default=str(DEFAULT_L7_ROOT), help="L7 根目录（默认 data/bars_l7）")
    parser.add_argument("--out", default="", help="输出 JSON；默认 /tmp/l7_underlying_<symbol>.json")
    parser.add_argument("--min-ratio", type=float, default=MIN_RATIO, help="1m 最低匹配比例")
    parser.add_argument("--min-bars", type=int, default=MIN_BARS, help="1m 最低匹配根数")
    parser.add_argument("--dry-run", action="store_true", help="只打印摘要，不落盘")
    args = parser.parse_args()

    symbols = [item.strip() for item in args.symbols.split(",") if item.strip()]
    if not symbols:
        print("--symbols 为空", file=sys.stderr)
        return 2
    if args.days <= 0 or args.daily_days <= 0:
        print("--days / --daily-days 必须为正整数", file=sys.stderr)
        return 2

    days = min(args.days, MAX_MINUTE_BARS)
    if days != args.days:
        print(f"[警告] --days={args.days} 超过 1m 上限，按 {MAX_MINUTE_BARS} 处理")
    daily_days = min(args.daily_days, MAX_DAILY_BARS)
    if daily_days != args.daily_days:
        print(f"[警告] --daily-days={args.daily_days} 超过日线上限，按 {MAX_DAILY_BARS} 处理")

    user = os.getenv("TQ_USER", "")
    password = os.getenv("TQ_PASS", "")
    if not user or not password:
        print("缺少 TQ_USER / TQ_PASS", file=sys.stderr)
        return 2

    out_path = Path(args.out) if args.out else default_out(symbols)
    l7_root = Path(args.l7_root)

    from tqsdk import TqApi, TqAuth

    fetched: dict[str, dict[str, dict[str, Any]]] = {}
    audits: dict[str, Any] = {}
    api = TqApi(auth=TqAuth(user, password))
    try:
        for index, symbol in enumerate(symbols, start=1):
            print(f"[{index}/{len(symbols)}] {symbol}: 读取 L7 + TQ 具体合约 …", flush=True)
            try:
                rows, audit = build_symbol_output(
                    l7_root=l7_root,
                    symbol=symbol,
                    days=days,
                    daily_days=daily_days,
                    min_ratio=args.min_ratio,
                    min_bars=args.min_bars,
                    api=api,
                )
            except Exception as exc:  # noqa: BLE001 - 单品种失败不阻塞其它品种
                print(f"[跳过] {symbol}: {str(exc)[:120]}", flush=True)
                audits[symbol] = {"error": str(exc)[:200]}
                continue
            audits[symbol] = audit
            if not rows:
                print(f"[跳过] {symbol}: {audit.get('skipped', '无结果')}", flush=True)
                continue
            fetched[symbol] = rows
            counts = audit["counts"]
            print(
                f"[{symbol}] {audit['days']} 日 exact={counts['exact']} "
                f"medium={counts['medium']} unknown={counts['unknown']} "
                f"候选合约={audit['candidates']} 日线合约={audit.get('daily_candidates', 0)}",
                flush=True,
            )
            for day, entry in rows.items():
                contract = entry.get("contract") or "UNKNOWN"
                print(
                    f"  {day} {contract:<10} {entry['confidence']:<7} "
                    f"{entry['source']:<12} matched={entry['matched']}/{entry['total']}"
                    f" {entry.get('reason', '')}",
                    flush=True,
                )
    finally:
        api.close()

    if args.dry_run:
        print(f"[dry-run] 不写入 {out_path}；品种={len(fetched)}")
        return 0
    if not fetched:
        print("[保留] 没有拿到任何品种结果，不写文件", file=sys.stderr)
        return 1

    try:
        existing = _load_existing(out_path)
    except ValueError as exc:
        print(f"[拒绝替换] 现有输出损坏（{exc}），保留原文件", file=sys.stderr)
        return 1
    merged = merge_results(existing, fetched)
    payload: dict[str, Any] = {symbol: rows for symbol, rows in merged.items()}
    payload[AUDIT_KEY] = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "l7_root": str(l7_root),
        "days": days,
        "daily_days": daily_days,
        "min_ratio": args.min_ratio,
        "min_bars": args.min_bars,
        "symbols": audits,
    }
    _atomic_write_json(out_path, payload)
    print(f"已写入 {out_path}：品种={len(merged)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
