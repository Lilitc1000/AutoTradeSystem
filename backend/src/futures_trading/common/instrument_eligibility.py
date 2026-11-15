"""交易所适当性门槛映射与散户组评级（R-20/R-21）。

门槛依据是**交易所投资者适当性制度**的硬编码映射，**不是**用保证金率推导。
映射只在本模块维护：改口径只改 ``ELIGIBILITY_RULES`` 的品种集合与元数据，
API/前端契约不变。

分组语义：
- ``GATE_500K``：交易所要求 50 万验资/适当性门槛；
- ``GATE_100K``：交易所要求 10 万验资/适当性门槛；
- ``NO_GATE``：已注册商品中其余品种（内部值，API 序列化为 ``RETAIL``）；
- ``UNKNOWN``：映射缺失（未注册或无法归类），不参与排名、不默认。

散户排名只在 ``NO_GATE`` 组内进行：按 20 日日均成交额降序、同分按 symbol
升序；序位 1–20 → ``HIGH``、21–40 → ``MEDIUM``、41 及以后 → ``LOW``。
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from enum import StrEnum

from .instrument_registry import known_symbols


class EligibilityGroup(StrEnum):
    """交易所适当性门槛内部分组（``NO_GATE`` 不得直接暴露给前端）。"""

    GATE_500K = "GATE_500K"
    GATE_100K = "GATE_100K"
    NO_GATE = "NO_GATE"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True)
class EligibilityRule:
    """一条硬编码适当性映射，带可审计的来源元数据。"""

    group: EligibilityGroup
    exchange: str
    symbols: frozenset[str]
    source_url: str
    effective_date: date
    last_verified: date


# 系统口径生效/核验日期：2026-11-15 按用户冻结的品种映射写入。
# 交易所政策调整时只改本文件，并在提交说明中记录依据。
_EFFECTIVE_DATE = date(2026, 11, 15)
_LAST_VERIFIED = date(2026, 11, 15)

# ⚠️ 这是交易所适当性名单的硬编码映射，禁止改为「收盘价 × 乘数 × 保证金率」推导。
ELIGIBILITY_RULES: tuple[EligibilityRule, ...] = (
    EligibilityRule(
        group=EligibilityGroup.GATE_500K,
        exchange="CFFEX",
        symbols=frozenset({"IF", "IH", "IC", "IM", "T", "TF", "TS", "TL"}),
        source_url="http://www.cffex.com.cn/",
        effective_date=_EFFECTIVE_DATE,
        last_verified=_LAST_VERIFIED,
    ),
    EligibilityRule(
        group=EligibilityGroup.GATE_500K,
        exchange="INE",
        symbols=frozenset({"SC"}),
        source_url="https://www.ine.cn/",
        effective_date=_EFFECTIVE_DATE,
        last_verified=_LAST_VERIFIED,
    ),
    EligibilityRule(
        group=EligibilityGroup.GATE_100K,
        exchange="DCE",
        symbols=frozenset({"I", "P", "A", "B", "M", "Y"}),
        source_url="http://www.dce.com.cn/",
        effective_date=_EFFECTIVE_DATE,
        last_verified=_LAST_VERIFIED,
    ),
    EligibilityRule(
        group=EligibilityGroup.GATE_100K,
        exchange="CZCE",
        symbols=frozenset({"TA", "OI", "RM", "PK", "PX", "PR", "PF"}),
        source_url="http://www.czce.com.cn/",
        effective_date=_EFFECTIVE_DATE,
        last_verified=_LAST_VERIFIED,
    ),
    EligibilityRule(
        group=EligibilityGroup.GATE_100K,
        exchange="SHFE",
        symbols=frozenset({"NI"}),
        source_url="https://www.shfe.com.cn/",
        effective_date=_EFFECTIVE_DATE,
        last_verified=_LAST_VERIFIED,
    ),
    EligibilityRule(
        group=EligibilityGroup.GATE_100K,
        exchange="INE",
        symbols=frozenset({"NR", "LU", "BC", "EC"}),
        source_url="https://www.ine.cn/",
        effective_date=_EFFECTIVE_DATE,
        last_verified=_LAST_VERIFIED,
    ),
    EligibilityRule(
        group=EligibilityGroup.GATE_100K,
        exchange="GFEX",
        symbols=frozenset({"LC"}),
        source_url="http://www.gfex.com.cn/",
        effective_date=_EFFECTIVE_DATE,
        last_verified=_LAST_VERIFIED,
    ),
)

# 已注册商品中未被上方名单命中的，一律视为无交易所适当性门槛。
DEFAULT_RULE = EligibilityRule(
    group=EligibilityGroup.NO_GATE,
    exchange="*",
    symbols=frozenset(),
    source_url="https://www.cfachina.org/",
    effective_date=_EFFECTIVE_DATE,
    last_verified=_LAST_VERIFIED,
)

_RULE_BY_SYMBOL: dict[str, EligibilityRule] = {}
for _rule in ELIGIBILITY_RULES:
    for _symbol in _rule.symbols:
        if _symbol in _RULE_BY_SYMBOL:  # 配置错误立即失败，避免静默取后写规则
            raise ValueError(f"适当性映射重复品种: {_symbol}")
        _RULE_BY_SYMBOL[_symbol] = _rule

_REGISTERED_SYMBOLS = frozenset(symbol.upper() for symbol in known_symbols())

# 对外分组值：NO_GATE 只存在于内部，API 一律显示 RETAIL（INV-B7-L01）。
_PUBLIC_GROUP: dict[EligibilityGroup, str] = {
    EligibilityGroup.GATE_500K: "GATE_500K",
    EligibilityGroup.GATE_100K: "GATE_100K",
    EligibilityGroup.NO_GATE: "RETAIL",
    EligibilityGroup.UNKNOWN: "UNKNOWN",
}

_GROUP_LABEL: dict[EligibilityGroup, str] = {
    EligibilityGroup.GATE_500K: "50 万门槛",
    EligibilityGroup.GATE_100K: "10 万门槛",
    EligibilityGroup.NO_GATE: "散户可做",
    EligibilityGroup.UNKNOWN: "数据不足",
}

RETAIL_GRADE_HIGH = "HIGH"
RETAIL_GRADE_MEDIUM = "MEDIUM"
RETAIL_GRADE_LOW = "LOW"
RETAIL_GRADE_UNKNOWN = "UNKNOWN"

RETAIL_GRADE_LABEL: dict[str, str] = {
    RETAIL_GRADE_HIGH: "高",
    RETAIL_GRADE_MEDIUM: "中",
    RETAIL_GRADE_LOW: "低",
    RETAIL_GRADE_UNKNOWN: "数据不足",
}

REASON_TOP20 = "TOP20"
REASON_RANK_21_40 = "RANK_21_40"
REASON_RANK_BEYOND_40 = "RANK_BEYOND_40"
REASON_NO_SCORE = "NO_SCORE"
REASON_NOT_ELIGIBLE = "NOT_ELIGIBLE"
REASON_NO_MAPPING = "NO_MAPPING"

# 散户组排名档位边界（Top20 高 / 21–40 中 / 其余低）。
RETAIL_HIGH_MAX_RANK = 20
RETAIL_MEDIUM_MAX_RANK = 40


@dataclass(frozen=True)
class LiquidityEntry:
    """单个品种的组判定输入；``score`` 只对散户组有意义。"""

    symbol: str
    group: EligibilityGroup
    score: Decimal | None


@dataclass(frozen=True)
class LiquidityAssessment:
    """单个品种的对外分组、散户评级与旧字段兼容值。"""

    public_group: str
    group_label: str
    retail_rank: int | None
    retail_grade: str | None
    retail_grade_label: str | None
    retail_reason: str
    default_selected: bool
    legacy_tier: str


def classify_exchange_eligibility(
    symbol: str, *, registered: frozenset[str] | None = None
) -> EligibilityGroup:
    """按硬编码适当性映射分组；未注册品种返回 ``UNKNOWN``（映射缺失）。

    ``registered`` 便于单测注入；生产调用按注册表（大小写不敏感）。
    """
    key = symbol.strip().upper()
    if not key:
        return EligibilityGroup.UNKNOWN
    rule = _RULE_BY_SYMBOL.get(key)
    if rule is not None:
        return rule.group
    pool = _REGISTERED_SYMBOLS if registered is None else registered
    if key in pool:
        return EligibilityGroup.NO_GATE
    return EligibilityGroup.UNKNOWN


def public_eligibility_group(group: EligibilityGroup) -> str:
    """内部组 → 对外组值（``NO_GATE`` → ``RETAIL``）。"""
    return _PUBLIC_GROUP[group]


def eligibility_group_label(group: EligibilityGroup) -> str:
    """对外组的中文展示标签（前端不得直接显示内部枚举）。"""
    return _GROUP_LABEL[group]


def eligibility_metadata() -> list[dict[str, str]]:
    """映射表的审计元数据（source_url/effective_date/last_verified）。"""
    return [
        {
            "group": public_eligibility_group(rule.group),
            "exchange": rule.exchange,
            "source_url": rule.source_url,
            "effective_date": rule.effective_date.isoformat(),
            "last_verified": rule.last_verified.isoformat(),
        }
        for rule in (*ELIGIBILITY_RULES, DEFAULT_RULE)
    ]


def assess_liquidity(entries: Iterable[LiquidityEntry]) -> dict[str, LiquidityAssessment]:
    """计算散户组排名/评级/默认选择与旧六档兼容值。

    排名只在 ``NO_GATE`` 且评分有效（有限且 > 0）的品种内进行；排序键固定为
    ``(score DESC, symbol ASC)``，并列不共享名次，重复运行结果一致。
    10 万/50 万门槛组与 ``UNKNOWN`` 永不参与排名、不进入默认集合。
    """
    rows = list(entries)
    rankable: list[tuple[Decimal, str]] = []
    for row in rows:
        if row.group is not EligibilityGroup.NO_GATE:
            continue
        score = row.score
        if score is None or not score.is_finite() or score <= 0:
            continue
        rankable.append((score, row.symbol))
    rankable.sort(key=lambda item: (-item[0], item[1]))
    ranks = {symbol: index for index, (_, symbol) in enumerate(rankable, start=1)}
    return {row.symbol: _assess_one(row, ranks.get(row.symbol)) for row in rows}


def _assess_one(entry: LiquidityEntry, rank: int | None) -> LiquidityAssessment:
    group = entry.group
    if group is EligibilityGroup.GATE_500K:
        return LiquidityAssessment(
            public_group=_PUBLIC_GROUP[group],
            group_label=_GROUP_LABEL[group],
            retail_rank=None,
            retail_grade=None,
            retail_grade_label=None,
            retail_reason=REASON_NOT_ELIGIBLE,
            default_selected=False,
            legacy_tier="TIER_500K",
        )
    if group is EligibilityGroup.GATE_100K:
        return LiquidityAssessment(
            public_group=_PUBLIC_GROUP[group],
            group_label=_GROUP_LABEL[group],
            retail_rank=None,
            retail_grade=None,
            retail_grade_label=None,
            retail_reason=REASON_NOT_ELIGIBLE,
            default_selected=False,
            legacy_tier="TIER_100K",
        )
    if group is EligibilityGroup.UNKNOWN:
        return LiquidityAssessment(
            public_group=_PUBLIC_GROUP[group],
            group_label=_GROUP_LABEL[group],
            retail_rank=None,
            retail_grade=None,
            retail_grade_label=None,
            retail_reason=REASON_NO_MAPPING,
            default_selected=False,
            legacy_tier="UNKNOWN",
        )

    if rank is None:
        grade = RETAIL_GRADE_UNKNOWN
        reason = REASON_NO_SCORE
    elif rank <= RETAIL_HIGH_MAX_RANK:
        grade = RETAIL_GRADE_HIGH
        reason = REASON_TOP20
    elif rank <= RETAIL_MEDIUM_MAX_RANK:
        grade = RETAIL_GRADE_MEDIUM
        reason = REASON_RANK_21_40
    else:
        grade = RETAIL_GRADE_LOW
        reason = REASON_RANK_BEYOND_40
    return LiquidityAssessment(
        public_group=_PUBLIC_GROUP[group],
        group_label=_GROUP_LABEL[group],
        retail_rank=rank,
        retail_grade=grade,
        retail_grade_label=RETAIL_GRADE_LABEL[grade],
        retail_reason=reason,
        default_selected=grade in (RETAIL_GRADE_HIGH, RETAIL_GRADE_MEDIUM),
        legacy_tier=grade,
    )


__all__ = [
    "DEFAULT_RULE",
    "ELIGIBILITY_RULES",
    "RETAIL_GRADE_HIGH",
    "RETAIL_GRADE_LABEL",
    "RETAIL_GRADE_LOW",
    "RETAIL_GRADE_MEDIUM",
    "RETAIL_GRADE_UNKNOWN",
    "RETAIL_HIGH_MAX_RANK",
    "RETAIL_MEDIUM_MAX_RANK",
    "EligibilityGroup",
    "EligibilityRule",
    "LiquidityAssessment",
    "LiquidityEntry",
    "assess_liquidity",
    "classify_exchange_eligibility",
    "eligibility_group_label",
    "eligibility_metadata",
    "public_eligibility_group",
]
